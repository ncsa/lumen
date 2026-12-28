import hashlib
from http import HTTPStatus
from uuid import UUID

from flask import Blueprint, abort, g, jsonify, render_template, request, url_for
from sqlalchemy import case, func, select, update
from sqlalchemy.exc import IntegrityError

from lumen.blueprints.admin.routes import apply_coin_pool_edit, pool_values, record_pool_change
from lumen.blueprints.profile.routes import (
    _created_key_response,
    _get_profile_data,
    _new_key_fields,
    _requested_key_expiry,
    revoke_key_once,
    rotate_key_secret,
    set_key_ttl,
)
from lumen.decorators import admin_required, is_admin, login_required
from lumen.extensions import db
from lumen.models.api_key import KEY_TYPE_NORMAL, APIKey
from lumen.models.entity import Entity
from lumen.models.entity_balance import EntityBalance
from lumen.models.entity_limit import EntityLimit
from lumen.models.entity_manager import (
    EntityManager,
    get_managed_projects,
    get_project_owner,
    get_project_role,
    is_project_owner,
)
from lumen.models.entity_stat import EntityStat
from lumen.models.lookups import entity_by_uuid_or_404, key_by_uuid_or_404
from lumen.models.model_config import ModelConfig
from lumen.services.audit import (
    audit_action,
    project_ref,
    record_audit,
    record_changes,
    record_consent,
    record_key_created,
    text_change,
)
from lumen.services.consent import fill_consent
from lumen.services.key_expiry import key_ttl_choices
from lumen.services.llm import entity_has_unlimited_pool, get_model_access_status

projects_bp = Blueprint("projects", __name__)

# Must match the options rendered by the frontend per-page selector.
_VALID_PER_PAGE = {25, 50, 100, 200}
# Sentinel for "unlimited" sort key (mirrors admin/routes.py): -2 is the
# canonical "unlimited" value, encoded as BIGINT_MAX so it sorts last.
_BIGINT_MAX = 9223372036854775807
# Roles a project member can hold; the owner is a manager the project points at.
_MEMBER_ROLES = ("user", "manager")
# Members-list order on the project page.
_ROLE_RANK = {"owner": 0, "manager": 1, "user": 2}


def _require_project_access(entity_id: int, sid: int):
    """Abort 403 if entity_id is not an admin and does not manage project sid."""
    entity = db.session.get(Entity, entity_id)
    if not is_admin(entity):
        assoc = db.session.execute(
            select(EntityManager).filter_by(user_entity_id=entity_id, project_entity_id=sid)
        ).scalar_one_or_none()
        if not assoc:
            abort(HTTPStatus.FORBIDDEN)


def _require_project_admin(entity_id: int, sid: int):
    """Abort 403 unless caller is a global admin or the project's owner.

    Owner-level actions: add/remove managers, transfer ownership, toggle.
    Regular managers (non-owners) are rejected here.
    """
    entity = db.session.get(Entity, entity_id)
    if not is_admin(entity) and not is_project_owner(entity_id, sid):
        abort(HTTPStatus.FORBIDDEN)


def _require_project_manager(entity_id: int, sid: int):
    """Abort 403 unless caller is a global admin, the owner, or a manager.

    Manager-level actions: search for and add/remove plain users.
    Members with the 'user' role are rejected here.
    """
    entity = db.session.get(Entity, entity_id)
    if not is_admin(entity) and get_project_role(entity_id, sid) not in ("owner", "manager"):
        abort(HTTPStatus.FORBIDDEN)


def _can_administer(entity_id: int, sid: int) -> bool:
    """True for a global admin or the project's owner (owner-level rights)."""
    return is_admin(db.session.get(Entity, entity_id)) or is_project_owner(entity_id, sid)


def _is_plain_user(entity_id: int, sid: int) -> bool:
    """True if the caller is a project member with only the 'user' role.

    Global admins never count as plain users, even if they hold a 'user'
    membership row.
    """
    if is_admin(db.session.get(Entity, entity_id)):
        return False
    return get_project_role(entity_id, sid) == "user"


def _scoped_project_ids(entity_id, entity):
    """Full set of project ids visible to this caller (admins: all; others: managed)."""
    if is_admin(entity):
        return db.session.execute(
            select(Entity.id).where(Entity.entity_type == "project")
        ).scalars().all()
    return [c.id for c in get_managed_projects(entity_id)]


def _project_or_404(sid: UUID) -> Entity:
    """The project with this public uuid, else 404."""
    return entity_by_uuid_or_404(sid, "project")


def _record_role_change(member: Entity, project: Entity, old: str | None, new: str | None) -> None:
    """Record ``user / U / role / old / new / [project:P]``; None is no membership."""
    record_audit(member, "role", old, new, note=project_ref(project))


def _member_user_id(uid: UUID) -> int | None:
    """Integer id of the user with this public uuid, or None."""
    return db.session.scalar(select(Entity.id).where(Entity.uuid == uid, Entity.entity_type == "user"))


@projects_bp.route("/projects", methods=["GET"])
@login_required
def index():
    entity_id = g.entity_id
    entity = db.session.get(Entity, entity_id)

    # Summary cards reflect the full visible set, independent of the paginated table.
    project_ids = _scoped_project_ids(entity_id, entity)
    if project_ids:
        agg = db.session.execute(
            select(
                func.coalesce(func.sum(EntityStat.requests), 0),
                func.coalesce(func.sum(EntityStat.input_tokens + EntityStat.output_tokens), 0),
                func.coalesce(func.sum(EntityStat.cost), 0),
            ).where(EntityStat.entity_id.in_(project_ids))
        ).one()
        total_requests, total_tokens, total_cost = int(agg[0]), int(agg[1]), float(agg[2])
    else:
        total_requests = total_tokens = 0
        total_cost = 0.0

    return render_template(
        "projects.html",
        total_projects=len(project_ids),
        total_requests=total_requests,
        total_tokens=total_tokens,
        total_cost=total_cost,
    )


@projects_bp.route("/projects/data", methods=["GET"])
@login_required
def data():
    """Paginated project rows for the projects table (mirrors the admin users API)."""
    entity_id = g.entity_id
    entity = db.session.get(Entity, entity_id)
    admin = is_admin(entity)

    page = max(1, request.args.get("page", 1, type=int))
    per_page = request.args.get("per_page", 25, type=int)
    if per_page not in _VALID_PER_PAGE:
        per_page = 25
    sort = request.args.get("sort", "last_used")
    order = request.args.get("order", "desc")
    search = (request.args.get("search") or "").strip()

    mgr_sq = (
        select(
            EntityManager.project_entity_id.label("project_id"),
            func.count(EntityManager.id).label("mgr_count"),
        )
        .where(EntityManager.role == "manager")
        .group_by(EntityManager.project_entity_id)
        .subquery()
    )

    balance_sq = (
        select(
            EntityBalance.entity_id,
            EntityBalance.coins_left.label("coins_available"),
        )
        .subquery()
    )

    coins_avail_sort = case(
        (entity_has_unlimited_pool(Entity.id), _BIGINT_MAX),
        else_=func.coalesce(balance_sq.c.coins_available, 0),
    )

    stmt = (
        select(
            Entity,
            func.coalesce(EntityStat.requests, 0).label("requests"),
            func.coalesce(EntityStat.input_tokens + EntityStat.output_tokens, 0).label("tokens"),
            func.coalesce(EntityStat.cost, 0).label("cost"),
            func.coalesce(mgr_sq.c.mgr_count, 0).label("managers"),
            coins_avail_sort.label("coins_available"),
            EntityStat.last_used_at.label("last_used_at"),
        )
        .where(Entity.entity_type == "project")
        .outerjoin(EntityStat, Entity.id == EntityStat.entity_id)
        .outerjoin(mgr_sq, Entity.id == mgr_sq.c.project_id)
        .outerjoin(balance_sq, Entity.id == balance_sq.c.entity_id)
    )

    # Everyone sees disabled projects: admins see all, managers see theirs —
    # a manager must be able to reach a deactivated project to re-enable it.
    if not admin:
        managed_ids = [c.id for c in get_managed_projects(entity_id)]
        if not managed_ids:
            return jsonify({"projects": [], "total": 0, "page": page, "per_page": per_page})
        stmt = stmt.where(Entity.id.in_(managed_ids))

    if search:
        stmt = stmt.where(Entity.name.ilike(f"%{search}%"))

    sort_col = {
        "name": Entity.name,
        "managers": func.coalesce(mgr_sq.c.mgr_count, 0),
        "active": Entity.active,
        "last_used": EntityStat.last_used_at,
        "requests": func.coalesce(EntityStat.requests, 0),
        "tokens": func.coalesce(EntityStat.input_tokens + EntityStat.output_tokens, 0),
        "coins_available": coins_avail_sort,
        "cost": func.coalesce(EntityStat.cost, 0),
        "created": Entity.created_at,
    }.get(sort, Entity.name)
    direction = sort_col.desc().nullslast() if order == "desc" else sort_col.asc().nullslast()
    stmt = stmt.order_by(direction)

    # Count from the base Entity filters only: the outer joins are at most 1:1
    # and cannot change the row count — re-running them for the count is pure waste.
    count_stmt = select(func.count()).select_from(Entity).where(Entity.entity_type == "project")
    if not admin:
        count_stmt = count_stmt.where(Entity.id.in_(managed_ids))
    if search:
        count_stmt = count_stmt.where(Entity.name.ilike(f"%{search}%"))
    total = db.session.scalar(count_stmt)
    rows = db.session.execute(stmt.offset((page - 1) * per_page).limit(per_page)).all()

    # Per-row data for the inline edit dialog: whether the caller owns the
    # project, and the project's own coin limit (None = inherited pool).
    page_ids = [c.id for c, *_ in rows]
    limits = {
        lim.entity_id: lim
        for lim in db.session.execute(
            select(EntityLimit).where(EntityLimit.entity_id.in_(page_ids))
        ).scalars().all()
    } if page_ids else {}

    return jsonify({
        "projects": [
            {
                "id": str(c.uuid),
                "name": c.name,
                "managers": int(managers),
                "active": c.active,
                "last_used": last_used_at.strftime("%Y-%m-%dT%H:%M:%SZ") if last_used_at else None,
                "requests": int(requests),
                "tokens": int(tokens),
                "coins_available": -2 if float(coins_available) >= _BIGINT_MAX else float(coins_available),
                "cost": float(cost),
                "created": c.created_at.strftime("%Y-%m-%dT%H:%M:%SZ") if c.created_at else None,
                "detail_url": url_for("projects.detail", sid=c.uuid),
                "is_owner": c.owner_entity_id == entity_id,
                "max_coins": float(limits[c.id].max_coins) if c.id in limits else None,
                "refresh_coins": float(limits[c.id].refresh_coins) if c.id in limits else None,
            }
            for c, requests, tokens, cost, managers, coins_available, last_used_at in rows
        ],
        "total": total,
        "page": page,
        "per_page": per_page,
    })


@projects_bp.route("/projects/<uuid:sid>")
@login_required
def detail(sid):
    entity_id = g.entity_id
    project = _project_or_404(sid)
    sid = project.id
    _require_project_access(entity_id, sid)

    entity = db.session.get(Entity, entity_id)
    admin = is_admin(entity)
    caller_role = get_project_role(entity_id, sid)
    # Same rule as _is_plain_user, without re-querying the role.
    plain_user = not admin and caller_role == "user"

    data = _get_profile_data(sid)
    # Users see only the keys they created. The key rows are embedded in the
    # page, so the filter has to happen here, not in the template.
    if plain_user:
        data["api_keys"] = [k for k in data["api_keys"] if k.created_by_entity_id == entity_id]
        data["key_creators"] = {k.id: data["key_creators"][k.id] for k in data["api_keys"]}
        data["key_revokers"] = {k.id: data["key_revokers"][k.id] for k in data["api_keys"]}

    owner = get_project_owner(sid)
    owner_id = owner.id if owner else None
    # (member, role) pairs; the owner's stored role is 'manager', shown as 'owner'.
    members_stmt = (
        select(Entity, EntityManager.role)
        .join(EntityManager, EntityManager.user_entity_id == Entity.id)
        .where(EntityManager.project_entity_id == sid)
    )
    # Users see only the managers, the owner and themselves, never the other
    # users; like the keys, the member rows are embedded in the page.
    if plain_user:
        members_stmt = members_stmt.where(db.or_(
            EntityManager.role == "manager",
            Entity.id == project.owner_entity_id,
            Entity.id == entity_id,
        ))
    # Listed owner first, then managers, then users, A-Z within each group.
    members = sorted(
        (
            (member, "owner" if member.id == owner_id else role)
            for member, role in db.session.execute(members_stmt).all()
        ),
        key=lambda m: (_ROLE_RANK[m[1]], (m[0].name or "").lower()),
    )

    # Flags for the template only; the routes below enforce the same rules.
    can_manage = admin or caller_role == "owner"
    can_add_members = can_manage or caller_role == "manager"
    # Only members create keys (admins included), and the 'user'-role limit
    # applies to anyone who joined as 'user', as in create_project_key().
    can_create_keys = caller_role is not None
    key_limit_reached = (
        caller_role == "user"
        and project.owner_entity_id != entity_id
        and any(
            k.revoked_at is None and k.created_by_entity_id == entity_id
            for k in data["api_keys"]
        )
    )

    h = hashlib.md5(project.name.strip().lower().encode(), usedforsecurity=False).hexdigest()
    gravatar_url = f"https://www.gravatar.com/avatar/{h}?s=230&d=identicon&f=y"

    # The project's own limit row (not an inherited group/default pool), used to
    # prefill the edit dialog without materializing inherited values.
    project_limit = db.session.execute(
        select(EntityLimit).filter_by(entity_id=sid)
    ).scalar_one_or_none()

    # Only a key's creator may rotate it or edit its expiry; pass ids, not creator ids, to the page.
    rotatable_key_ids = {k.id for k in data["api_keys"] if k.created_by_entity_id == entity_id}

    return render_template(
        "project_detail.html",
        project=project,
        members=members,
        owner_id=owner_id,
        caller_role=caller_role,
        can_manage=can_manage,
        can_add_members=can_add_members,
        can_create_keys=can_create_keys,
        key_limit_reached=key_limit_reached,
        show_key_creators=not plain_user,
        can_acknowledge=not plain_user,
        gravatar_url=gravatar_url,
        project_limit=project_limit,
        rotatable_key_ids=rotatable_key_ids,
        key_ttl_choices=key_ttl_choices(),
        **data,
    )


@projects_bp.route("/projects/<uuid:sid>", methods=["PATCH"])
@login_required
def update_project(sid):
    """Edit a project's name/active (owner or admin) and coin pool (admin only)."""
    entity_id = g.entity_id
    project = _project_or_404(sid)
    sid = project.id
    _require_project_admin(entity_id, sid)

    data = request.get_json() or {}
    caller = db.session.get(Entity, entity_id)
    edits_pool = "max_coins" in data or "refresh_coins" in data
    if edits_pool and not is_admin(caller):
        return jsonify({"error": "Only administrators can change coin limits"}), HTTPStatus.FORBIDDEN

    name = None
    if "name" in data:
        name = (data.get("name") or "").strip()
        if not name:
            return jsonify({"error": "Project name required"}), HTTPStatus.BAD_REQUEST
        duplicate = db.session.execute(
            select(Entity).where(
                Entity.entity_type == "project", Entity.name == name, Entity.id != sid
            )
        ).scalar_one_or_none()
        if duplicate:
            return jsonify({"error": "A project with this name already exists"}), HTTPStatus.CONFLICT

    if edits_pool:
        # The pool edit reads the pool and records what it changes from that read.
        # Lock the project row first (it exists even when the pool does not yet), so
        # a concurrent save of the same pool waits for this one to commit and then
        # reads the pool as this one left it, instead of recording the same change.
        # FOR NO KEY UPDATE: the key is untouched, so foreign-key checks on the
        # project (billing, key creation) are not held off by this lock.
        db.session.execute(select(Entity.id).where(Entity.id == sid).with_for_update(key_share=True))
    # One save is one action: a single change (pool field or project field) is a
    # plain row, several are one "updated" parent with a child for each.
    with audit_action(project, "updated") as action:
        error = apply_coin_pool_edit(sid, data, parent=action)
        if not error:
            # Each field is written only where the row does not hold the new value yet,
            # and recorded only when that write happened: of two concurrent identical
            # edits, the one that finds the row already changed records nothing.
            changes = {}
            if name is not None and db.session.execute(
                update(Entity).where(Entity.id == sid, Entity.name != name)
                .values(name=name, initials=name[:2].upper())
            ).rowcount:
                # The name is free text, recorded only as a change marker (see text_change);
                # a project always has one, so a rename is always "(changed)".
                changes["name"] = (None, "(changed)")
            if "active" in data:
                active = bool(data["active"])
                if db.session.execute(
                    update(Entity).where(Entity.id == sid, Entity.active != active).values(active=active)
                ).rowcount:
                    changes["active"] = (not active, active)
            record_changes(project, changes, parent=action)
    if error:
        db.session.rollback()
        return jsonify({"error": error}), HTTPStatus.BAD_REQUEST
    db.session.commit()
    return jsonify({"ok": True, "name": project.name, "active": project.active})


@projects_bp.route("/projects/<uuid:sid>/toggle", methods=["POST"])
@login_required
def toggle_project(sid):
    entity_id = g.entity_id
    project = _project_or_404(sid)
    sid = project.id
    _require_project_admin(entity_id, sid)
    # Flipped in SQL and the new value read back in the same statement, so two
    # concurrent toggles apply (and record) opposite transitions.
    active = db.session.execute(
        update(Entity).where(Entity.id == sid).values(active=~Entity.active).returning(Entity.active)
    ).scalar_one()
    record_audit(project, "active", not active, active)
    db.session.commit()
    return jsonify({"active": active})


@projects_bp.route("/projects", methods=["POST"])
@admin_required
def create_project():
    data = request.get_json() or request.form
    name = (data.get("name") or "").strip()
    if not name:
        return jsonify({"error": "Project name required"}), HTTPStatus.BAD_REQUEST
    duplicate_id = db.session.scalar(
        select(Entity.id).where(
            Entity.entity_type == "project",
            Entity.name == name,
        ).limit(1)
    )
    if duplicate_id is not None:
        return jsonify({"error": "A project with this name already exists"}), HTTPStatus.CONFLICT

    owner_email = (data.get("owner_email") or "").strip()
    if not owner_email:
        return jsonify({"error": "Owner email required"}), HTTPStatus.BAD_REQUEST
    owner_user = db.session.execute(
        select(Entity).filter_by(email=owner_email, entity_type="user")
    ).scalar_one_or_none()
    if not owner_user:
        return jsonify({"error": "Owner user not found"}), HTTPStatus.NOT_FOUND

    # The owner pointer's FK into entity_managers is deferred, so the project
    # and the owner's membership row only have to agree at commit.
    project = Entity(
        entity_type="project",
        name=name,
        initials=name[:2].upper(),
        active=True,
        owner_entity_id=owner_user.id,
    )
    db.session.add(project)
    db.session.flush()

    db.session.add(EntityManager(
        user_entity_id=owner_user.id,
        project_entity_id=project.id,
    ))
    record_changes(project, {
        "name": text_change(None, project.name),
        "active": (None, project.active),
        "owner": (None, owner_user),
    }, action="created")

    db.session.commit()

    return jsonify({"id": str(project.uuid), "name": project.name}), HTTPStatus.CREATED


@projects_bp.route("/projects/<uuid:sid>", methods=["DELETE"])
@admin_required
def delete_project(sid):
    project = _project_or_404(sid)
    # Deleting only deactivates. Guarded on the project still being active, so a
    # repeat, or the second of two concurrent deletes, changes and records nothing.
    # The owner is read back from the updated row, not the project loaded above, so
    # an ownership transfer committed in between names the new owner.
    owner_id = db.session.execute(
        update(Entity).where(Entity.id == project.id, Entity.active.is_(True)).values(active=False)
        .returning(Entity.owner_entity_id)
    ).scalar_one_or_none()
    if owner_id is not None:
        # A "deleted" parent with the last values as children, the coin pool included
        # (as delete_group records it).
        limit = db.session.execute(
            select(EntityLimit).where(EntityLimit.entity_id == project.id)
        ).scalar_one_or_none()
        with audit_action(project, "deleted") as deleted:
            record_changes(project, {
                "active": (True, None),
                "owner": (db.session.get(Entity, owner_id), None),
            }, parent=deleted)
            record_pool_change(pool_values(limit), None, project, parent=deleted)
    db.session.commit()
    return "", HTTPStatus.NO_CONTENT


@projects_bp.route("/projects/<uuid:sid>/users/search")
@login_required
def search_project_users(sid):
    entity_id = g.entity_id
    sid = _project_or_404(sid).id
    _require_project_manager(entity_id, sid)

    q = (request.args.get("q") or "").strip()
    if len(q) < 2:
        return jsonify({"users": []})

    existing_ids = {
        a.user_entity_id
        for a in db.session.execute(select(EntityManager).filter_by(project_entity_id=sid)).scalars().all()
    }

    stmt = (
        select(Entity)
        .where(
            Entity.entity_type == "user",
            Entity.active == True,  # noqa: E712 — SQL comparison, not a truth check
            db.or_(Entity.email.ilike(f"%{q}%"), Entity.name.ilike(f"%{q}%")),
        )
        .order_by(Entity.name)
        .limit(10)
    )
    if existing_ids:
        stmt = stmt.where(~Entity.id.in_(existing_ids))

    users = db.session.execute(stmt).scalars().all()
    return jsonify({"users": [{"id": str(u.uuid), "name": u.name, "email": u.email} for u in users]})


@projects_bp.route("/projects/<uuid:sid>/users", methods=["POST"])
@login_required
def add_project_member(sid):
    entity_id = g.entity_id
    project = _project_or_404(sid)
    sid = project.id
    _require_project_manager(entity_id, sid)

    data = request.get_json() or {}
    email = (data.get("email") or "").strip()
    if not email:
        return jsonify({"error": "Email required"}), HTTPStatus.BAD_REQUEST
    # Only an omitted role defaults to user; "", null and other values are rejected.
    role = data.get("role", "user")
    if role not in _MEMBER_ROLES:
        return jsonify({"error": "Role must be 'user' or 'manager'"}), HTTPStatus.BAD_REQUEST
    if role == "manager" and not _can_administer(entity_id, sid):
        return jsonify({"error": "Only the owner can add managers"}), HTTPStatus.FORBIDDEN

    user = db.session.execute(select(Entity).filter_by(email=email, entity_type="user")).scalar_one_or_none()
    if not user:
        return jsonify({"error": "User not found"}), HTTPStatus.NOT_FOUND

    existing = db.session.execute(
        select(EntityManager).filter_by(user_entity_id=user.id, project_entity_id=sid)
    ).scalar_one_or_none()
    if existing:
        return jsonify({"error": "User is already a member of this project"}), HTTPStatus.CONFLICT

    new_assoc = EntityManager(user_entity_id=user.id, project_entity_id=sid, role=role)
    db.session.add(new_assoc)
    _record_role_change(user, project, None, role)
    db.session.commit()

    return jsonify(
        {"user_id": str(user.uuid), "name": user.name, "email": user.email, "role": role}
    ), HTTPStatus.CREATED


@projects_bp.route("/projects/<uuid:sid>/users/<uuid:uid>", methods=["DELETE"])
@login_required
def remove_project_member(sid, uid):
    entity_id = g.entity_id
    project = _project_or_404(sid)
    sid = project.id
    _require_project_manager(entity_id, sid)

    uid = _member_user_id(uid)
    if uid is None:
        return jsonify({"error": "Not found"}), HTTPStatus.NOT_FOUND

    # Lock the target's membership row so the role checked below cannot change
    # under a concurrent promotion (no-op on SQLite).
    target_assoc = db.session.execute(
        select(EntityManager)
        .filter_by(user_entity_id=uid, project_entity_id=sid)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if not target_assoc:
        return jsonify({"error": "Not found"}), HTTPStatus.NOT_FOUND

    db.session.refresh(project)
    if project.owner_entity_id == uid:
        db.session.rollback()
        return jsonify({"error": "Transfer ownership before removing the owner"}), HTTPStatus.CONFLICT

    if target_assoc.role == "manager" and not _can_administer(entity_id, sid):
        db.session.rollback()
        return jsonify({"error": "Only the owner can remove managers"}), HTTPStatus.FORBIDDEN

    _record_role_change(db.session.get(Entity, uid), project, target_assoc.role, None)
    db.session.delete(target_assoc)
    try:
        db.session.commit()
    except IntegrityError:
        # fk_entities_owner_membership: ownership moved to this user concurrently.
        db.session.rollback()
        return jsonify({"error": "Transfer ownership before removing the owner"}), HTTPStatus.CONFLICT
    return "", HTTPStatus.NO_CONTENT


@projects_bp.route("/projects/<uuid:sid>/users/<uuid:uid>", methods=["PATCH"])
@login_required
def update_project_member(sid, uid):
    """Promote a user to manager or demote a manager to user (owner or admin)."""
    entity_id = g.entity_id
    project = _project_or_404(sid)
    sid = project.id
    _require_project_admin(entity_id, sid)

    member_uuid = uid
    uid = _member_user_id(uid)
    if uid is None:
        return jsonify({"error": "Not found"}), HTTPStatus.NOT_FOUND

    data = request.get_json() or {}
    role = data.get("role")
    if role not in _MEMBER_ROLES:
        return jsonify({"error": "Role must be 'user' or 'manager'"}), HTTPStatus.BAD_REQUEST

    # Lock the membership row so a concurrent transfer to this member, or a key
    # they are creating, cannot interleave with a demotion (no-op on SQLite).
    target_assoc = db.session.execute(
        select(EntityManager)
        .filter_by(user_entity_id=uid, project_entity_id=sid)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if not target_assoc:
        return jsonify({"error": "Not found"}), HTTPStatus.NOT_FOUND

    db.session.refresh(project)
    if project.owner_entity_id == uid and role != "manager":
        db.session.rollback()
        return jsonify({"error": "The owner cannot be demoted; transfer ownership first"}), HTTPStatus.CONFLICT

    if role == "user":
        # A user may hold one active key; refuse rather than revoke the extras.
        active_keys = db.session.scalar(
            select(func.count(APIKey.id)).where(
                APIKey.entity_id == sid,
                APIKey.created_by_entity_id == uid,
                APIKey.revoked_at.is_(None),
            )
        )
        if active_keys > 1:
            db.session.rollback()
            return jsonify({
                "error": f"This manager has {active_keys} active API keys and users can have only one; "
                         "revoke the extra keys first",
            }), HTTPStatus.CONFLICT

    if target_assoc.role != role:
        _record_role_change(db.session.get(Entity, uid), project, target_assoc.role, role)
    target_assoc.role = role
    db.session.commit()
    return jsonify({"user_id": str(member_uuid), "role": role}), HTTPStatus.OK


@projects_bp.route("/projects/<uuid:sid>/owner", methods=["POST"])
@login_required
def transfer_ownership(sid):
    entity_id = g.entity_id
    project = _project_or_404(sid)
    sid = project.id
    _require_project_admin(entity_id, sid)

    data = request.get_json() or {}
    new_owner_uuid = data.get("user_id")
    if not new_owner_uuid:
        return jsonify({"error": "user_id required"}), HTTPStatus.BAD_REQUEST
    try:
        new_owner_uuid = UUID(str(new_owner_uuid))
    except ValueError:
        return jsonify({"error": "User not found"}), HTTPStatus.NOT_FOUND

    new_owner = db.session.execute(
        select(Entity).where(Entity.uuid == new_owner_uuid, Entity.entity_type == "user")
    ).scalar_one_or_none()
    if not new_owner:
        return jsonify({"error": "User not found"}), HTTPStatus.NOT_FOUND

    # Lock the target's membership row so a concurrent demotion cannot leave
    # a 'user' as owner (no-op on SQLite).
    new_assoc = db.session.execute(
        select(EntityManager)
        .filter_by(user_entity_id=new_owner.id, project_entity_id=sid)
        .with_for_update()
    ).scalar_one_or_none()
    if new_assoc is None or new_assoc.role != "manager":
        return jsonify(
            {"error": "The new owner must already be a manager of this project"}
        ), HTTPStatus.BAD_REQUEST
    # A non-admin was authorized as the owner, so only their ownership may be
    # handed on: re-reading the pointer here could pick up an owner that a
    # concurrent transfer installed after the authorization check.
    entity = db.session.get(Entity, entity_id)
    old_owner_id = project.owner_entity_id if is_admin(entity) else entity_id
    if old_owner_id == new_owner.id:
        return jsonify({"error": "User is already the owner"}), HTTPStatus.CONFLICT

    # Compare-and-set on the owner pointer: a concurrent transfer that
    # committed first leaves no row matching the owner we read.
    moved = db.session.execute(
        update(Entity)
        .where(Entity.id == sid, Entity.owner_entity_id == old_owner_id)
        .values(owner_entity_id=new_owner.id)
    ).rowcount
    if moved != 1:
        db.session.rollback()
        return jsonify({"error": "Ownership changed concurrently; reload and try again"}), HTTPStatus.CONFLICT
    record_audit(project, "owner", db.session.get(Entity, old_owner_id), new_owner)
    try:
        db.session.commit()
    except IntegrityError:
        # fk_entities_owner_membership: the new owner was removed concurrently.
        db.session.rollback()
        return jsonify({"error": "Ownership changed concurrently; reload and try again"}), HTTPStatus.CONFLICT
    return jsonify({"owner_id": str(new_owner.uuid)}), HTTPStatus.OK


@projects_bp.route("/projects/<uuid:sid>/keys", methods=["POST"])
@login_required
def create_project_key(sid):
    entity_id = g.entity_id
    project = _project_or_404(sid)
    sid = project.id

    # Authorize from the caller's locked membership row, not an earlier read:
    # a removal that commits first leaves no row, so the caller is refused;
    # concurrent creates cannot both pass the one-key check; and a demotion
    # cannot interleave with a manager's create (the lock is a no-op on SQLite).
    # Only members create keys, global admins included: an admin joins the
    # project first, and the role they joined with decides, as for anyone else.
    role = db.session.scalar(
        select(EntityManager.role)
        .filter_by(user_entity_id=entity_id, project_entity_id=sid)
        .with_for_update()
    )
    if role is None:
        db.session.rollback()
        return jsonify({"error": "join the project to create a key in it"}), HTTPStatus.FORBIDDEN
    db.session.refresh(project)
    if role == "user" and project.owner_entity_id != entity_id:
        has_key = db.session.scalar(
            select(APIKey.id).where(
                APIKey.entity_id == sid,
                APIKey.created_by_entity_id == entity_id,
                APIKey.revoked_at.is_(None),
            ).limit(1)
        )
        if has_key is not None:
            db.session.rollback()
            return jsonify({"error": "Users can have only one API key"}), HTTPStatus.CONFLICT

    data = request.get_json() or {}
    name = (data.get("name") or "").strip()
    key = (data.get("key") or "").strip()

    # Project keys are always normal keys.
    if data.get("type") not in (None, "", KEY_TYPE_NORMAL):
        return jsonify({"error": "Project keys can only be normal keys"}), HTTPStatus.BAD_REQUEST
    expires_at, error = _requested_key_expiry(data)
    if error:
        return error
    fields, error = _new_key_fields(key)
    if error:
        return error

    api_key = APIKey(
        entity_id=sid,
        created_by_entity_id=entity_id,
        name=name or "Unnamed Key",
        expires_at=expires_at,
        **fields,
    )
    db.session.add(api_key)
    db.session.flush()
    record_key_created(api_key, project)
    db.session.commit()

    return _created_key_response(api_key, key)


@projects_bp.route("/projects/<uuid:sid>/keys/<uuid:kid>", methods=["DELETE"])
@login_required
def delete_project_key_removed(sid, kid):
    # Keys are revoked, not deleted; answer the old URL with 405 instead of 404.
    return jsonify({"error": "Use POST /projects/<sid>/keys/<id>/revoke"}), HTTPStatus.METHOD_NOT_ALLOWED


@projects_bp.route("/projects/<uuid:sid>/keys/<uuid:kid>/revoke", methods=["POST"])
@login_required
def revoke_project_key(sid, kid):
    entity_id = g.entity_id
    sid = _project_or_404(sid).id
    _require_project_access(entity_id, sid)

    api_key = key_by_uuid_or_404(kid)
    if api_key.entity_id != sid:
        return jsonify({"error": "Not found"}), HTTPStatus.NOT_FOUND
    # 404, not 403: users cannot see other members' keys, so do not confirm they exist.
    if _is_plain_user(entity_id, sid) and api_key.created_by_entity_id != entity_id:
        return jsonify({"error": "Not found"}), HTTPStatus.NOT_FOUND

    revoke_key_once(api_key, entity_id)
    db.session.commit()
    return "", HTTPStatus.NO_CONTENT


@projects_bp.route("/projects/<uuid:sid>/keys/<uuid:kid>/rotate", methods=["POST"])
@login_required
def rotate_project_key(sid, kid):
    entity_id = g.entity_id
    sid = _project_or_404(sid).id
    _require_project_access(entity_id, sid)

    api_key = key_by_uuid_or_404(kid)
    if api_key.entity_id != sid:
        return jsonify({"error": "Not found"}), HTTPStatus.NOT_FOUND
    # Only the key's creator may rotate it; legacy keys with no creator cannot be rotated.
    if api_key.created_by_entity_id != entity_id:
        return jsonify({"error": "Forbidden"}), HTTPStatus.FORBIDDEN

    return rotate_key_secret(api_key)


@projects_bp.route("/projects/<uuid:sid>/keys/<uuid:kid>/ttl", methods=["POST"])
@login_required
def edit_project_key_ttl(sid, kid):
    entity_id = g.entity_id
    sid = _project_or_404(sid).id
    _require_project_access(entity_id, sid)

    api_key = key_by_uuid_or_404(kid)
    if api_key.entity_id != sid:
        return jsonify({"error": "Not found"}), HTTPStatus.NOT_FOUND
    # Same rule as rotation: only the key's creator may change its expiry.
    if api_key.created_by_entity_id != entity_id:
        return jsonify({"error": "Forbidden"}), HTTPStatus.FORBIDDEN

    return set_key_ttl(api_key)


@projects_bp.route("/projects/<uuid:sid>/consent/<path:model_name>", methods=["POST"])
@login_required
def project_consent(sid, model_name):
    entity_id = g.entity_id
    project = _project_or_404(sid)
    sid = project.id
    # Acknowledging a model binds the whole project, so plain users cannot.
    _require_project_manager(entity_id, sid)

    config = db.first_or_404(select(ModelConfig).where(ModelConfig.model_name == model_name, ModelConfig.active))

    access_status = get_model_access_status(sid, config.id)
    if access_status == "blocked":
        abort(HTTPStatus.NOT_FOUND)
    if access_status != "needs_ack":
        return jsonify({"error": "Model does not require acknowledgement for this project"}), HTTPStatus.BAD_REQUEST

    # Each missing timestamp is set by one transaction only, so a concurrent repeat records nothing.
    _, changes = fill_consent(sid, config)
    record_consent(project, config.model_name, changes, "web")
    db.session.commit()

    return jsonify({"ok": True}), HTTPStatus.OK

import hashlib
from http import HTTPStatus
from uuid import UUID

from flask import Blueprint, abort, g, jsonify, render_template, request, url_for
from sqlalchemy import func, select
from sqlalchemy import update as sa_update
from sqlalchemy.exc import IntegrityError

from lumen.blueprints.admin.routes import apply_group_coin_pool_edit, pool_values, record_pool_change
from lumen.decorators import admin_required, is_admin, login_required
from lumen.extensions import db
from lumen.models.entity import Entity
from lumen.models.group import Group
from lumen.models.group_limit import GroupLimit
from lumen.models.group_member import (
    GroupMember,
    get_group_owner,
    is_group_owner,
)
from lumen.models.group_rule import GroupRule
from lumen.models.lookups import group_by_uuid_or_404
from lumen.services.audit import audit_action, record_audit, record_changes, text_change

groups_bp = Blueprint("groups", __name__)

# Must match the options rendered by the frontend per-page selector.
_VALID_PER_PAGE = {25, 50, 100, 200}


def _member_entity(raw) -> Entity | None:
    """The user or project whose public uuid is raw (a request-body value), else None."""
    try:
        u = UUID(str(raw))
    except ValueError:
        return None
    return db.session.execute(
        select(Entity).where(Entity.uuid == u, Entity.entity_type.in_(("user", "project")))
    ).scalar_one_or_none()


def _require_group_access(entity_id: int, gid: int):
    """Abort 403 if entity_id is not an admin and is not a member of group gid."""
    entity = db.session.get(Entity, entity_id)
    if not is_admin(entity):
        assoc = db.session.execute(
            select(GroupMember).filter_by(entity_id=entity_id, group_id=gid)
        ).scalar_one_or_none()
        if not assoc:
            abort(HTTPStatus.FORBIDDEN)


def _require_group_admin(entity_id: int, gid: int):
    """Abort 403 unless caller is a global admin or the group's owner.

    Owner-level actions: add/remove members, transfer ownership, edit the
    profile, toggle. Regular members are rejected here.
    """
    entity = db.session.get(Entity, entity_id)
    if not is_admin(entity) and not is_group_owner(entity_id, gid):
        abort(HTTPStatus.FORBIDDEN)


def _scoped_group_ids(entity_id, entity):
    """Full set of group ids visible to this caller (admins: all; others: member of)."""
    if is_admin(entity):
        return db.session.execute(select(Group.id)).scalars().all()
    return db.session.execute(
        select(GroupMember.group_id).where(GroupMember.entity_id == entity_id)
    ).scalars().all()


def _owned_group_ids(group_ids=None):
    """Ids of groups that have an owner.

    A group with no owner has nobody accountable for its membership, so its
    member list is withheld from everyone but admins —
    otherwise any member of a large ownerless group (e.g. one created by a
    config.yaml group rule) could enumerate the whole directory through it.
    """
    stmt = select(GroupMember.group_id).where(
        GroupMember.is_owner == True  # noqa: E712 — SQL comparison, not a truth check
    ).distinct()
    if group_ids is not None:
        stmt = stmt.where(GroupMember.group_id.in_(group_ids))
    return set(db.session.execute(stmt).scalars().all())


def _reject_auto_membership(group):
    """409 for manual membership changes on an auto-join group, or None.

    An auto-join group's membership is entirely rule-driven: the reconciler
    adds and removes members at login, so hand-edits would either be undone at
    the member's next login or linger unremovable. Turn auto-join off first to
    manage members by hand.
    """
    if group.auto_join:
        return jsonify(
            {"error": "Membership of this group is managed by its auto-join rules"}
        ), HTTPStatus.CONFLICT
    return None


def _lock_group(gid):
    """Lock the group row for an owner or member change and return it as committed.

    Owner transfers and member removals read the memberships and then change them;
    holding the group row (FOR NO KEY UPDATE, so member inserts, which only share
    the key, still go through) makes two of them run one after the other, the
    second reading what the first committed. The group is reloaded under the lock,
    so callers re-check auto_join and the caller's rights on it.
    """
    return db.session.execute(
        select(Group).where(Group.id == gid).with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    ).scalar_one()


def _recheck_group_admin(entity_id, gid):
    """403 unless the caller is still a global admin or the group's owner, or None.

    Run under the group lock: an owner whose request waited behind a transfer away
    from them is no longer the owner, so their stale change is refused.
    """
    if not is_admin(db.session.get(Entity, entity_id)) and not is_group_owner(entity_id, gid):
        return jsonify({"error": "You are no longer the owner of this group"}), HTTPStatus.FORBIDDEN
    return None


_RULE_MATCHES = {"contains", "equals"}


def _parse_rules(raw):
    """Validate a rules payload into GroupRule rows (not yet bound to a group).

    Each entry needs a non-empty field, a match of 'contains' or 'equals', and
    a non-empty value — an empty value with 'contains' would match everyone.
    Returns (rows, error): rows is a list of GroupRule, error a message or None.
    """
    if not isinstance(raw, list):
        return None, "rules must be a list"
    rows = []
    for rule in raw:
        if not isinstance(rule, dict):
            return None, "each rule must be an object"
        field = (rule.get("field") or "").strip()
        match = (rule.get("match") or "").strip()
        value = (rule.get("value") or "").strip()
        if not field:
            return None, "each rule needs a field"
        if match not in _RULE_MATCHES:
            return None, "each rule's match must be 'contains' or 'equals'"
        if not value:
            return None, "each rule needs a value"
        rows.append(GroupRule(field=field, match=match, value=value))
    return rows, None


def _rules_change(old_rules, new_rules):
    """The ``(old, new)`` audit pair for a group's rule set; equal values when unchanged.

    Rule fields and values are typed text (a value is an identity-provider claim value,
    so it can be an email, a name or a secret), and erasure only scrubs tokens, so only
    the number of rules is written: ``0 → 2``. The full rules are compared, ignoring
    order, so a change that keeps the count records ``(changed)``.
    """
    def full(rules):
        return sorted((r.field, r.match, r.value) for r in rules)

    old, new = full(old_rules), full(new_rules)
    if old == new:
        return None, None
    if len(old) == len(new):
        return None, "(changed)"
    return len(old), len(new)


def _member_count_sq(group_ids=None):
    stmt = select(
        GroupMember.group_id.label("group_id"),
        func.count(GroupMember.id).label("member_count"),
    )
    if group_ids is not None:
        stmt = stmt.where(GroupMember.group_id.in_(group_ids))
    return stmt.group_by(GroupMember.group_id).subquery()


@groups_bp.route("/groups", methods=["GET"])
@login_required
def index():
    entity_id = g.entity_id
    entity = db.session.get(Entity, entity_id)

    # Summary cards reflect the full visible set, independent of the paginated table.
    group_ids = _scoped_group_ids(entity_id, entity)
    total_members = db.session.scalar(
        select(func.count()).select_from(GroupMember).where(GroupMember.group_id.in_(group_ids))
    ) if group_ids else 0

    return render_template(
        "groups.html",
        total_groups=len(group_ids),
        total_members=total_members,
    )


@groups_bp.route("/groups/data", methods=["GET"])
@login_required
def data():
    """Paginated group rows for the groups table (mirrors /projects/data)."""
    entity_id = g.entity_id
    entity = db.session.get(Entity, entity_id)
    admin = is_admin(entity)

    page = max(1, request.args.get("page", 1, type=int))
    per_page = request.args.get("per_page", 25, type=int)
    if per_page not in _VALID_PER_PAGE:
        per_page = 25
    sort = request.args.get("sort", "name")
    order = request.args.get("order", "asc")
    search = (request.args.get("search") or "").strip()

    # Resolve visibility first so the member count below only scans the
    # caller's groups; an unscoped aggregate over every membership dominates
    # the query.
    visible_ids = None
    if not admin:
        visible_ids = _scoped_group_ids(entity_id, entity)
        if not visible_ids:
            return jsonify({"groups": [], "total": 0, "page": page, "per_page": per_page})

    member_sq = _member_count_sq(visible_ids)

    stmt = (
        select(
            Group,
            member_sq.c.member_count.label("members"),
            GroupLimit.max_coins.label("max_coins"),
            GroupLimit.refresh_coins.label("refresh_coins"),
        )
        .outerjoin(member_sq, Group.id == member_sq.c.group_id)
        .outerjoin(GroupLimit, Group.id == GroupLimit.group_id)
    )

    # Everyone sees inactive groups: admins see all, members see theirs — an
    # owner must be able to reach a deactivated group to re-enable it.
    if visible_ids is not None:
        stmt = stmt.where(Group.id.in_(visible_ids))

    if search:
        stmt = stmt.where(Group.name.ilike(f"%{search}%"))

    sort_col = {
        "name": Group.name,
        "members": member_sq.c.member_count,
        "active": Group.active,
        "max_coins": GroupLimit.max_coins,
        "refresh_coins": GroupLimit.refresh_coins,
        "created": Group.created_at,
    }.get(sort, Group.name)
    direction = sort_col.desc().nullslast() if order == "desc" else sort_col.asc().nullslast()
    stmt = stmt.order_by(direction)

    # Count from the base Group filters only: the member count subquery is
    # grouped by group_id, so the outer left joins are at most 1:1 and cannot
    # change the row count — re-running them for the count is pure waste.
    count_stmt = select(func.count()).select_from(Group)
    if visible_ids is not None:
        count_stmt = count_stmt.where(Group.id.in_(visible_ids))
    if search:
        count_stmt = count_stmt.where(Group.name.ilike(f"%{search}%"))
    total = db.session.scalar(count_stmt)
    rows = db.session.execute(stmt.offset((page - 1) * per_page).limit(per_page)).all()

    # Per-row data for the inline edit dialog: whether the caller owns the group.
    owner_ids = {
        m.group_id
        for m in db.session.execute(
            select(GroupMember).filter_by(entity_id=entity_id, is_owner=True)
        ).scalars().all()
    }
    page_ids = [grp.id for grp, *_ in rows]
    has_owner = _owned_group_ids(page_ids) if page_ids else set()

    return jsonify({
        "groups": [
            {
                "id": str(grp.uuid),
                "name": grp.name,
                "description": grp.description,
                "members": int(members or 0),
                "active": grp.active,
                "auto_join": grp.auto_join,
                "has_owner": grp.id in has_owner,
                "max_coins": float(max_coins) if max_coins is not None else None,
                "refresh_coins": float(refresh_coins) if refresh_coins is not None else None,
                "created": grp.created_at.strftime("%Y-%m-%dT%H:%M:%SZ") if grp.created_at else None,
                "detail_url": url_for("groups.detail", gid=grp.uuid),
                "is_owner": grp.id in owner_ids,
            }
            for grp, members, max_coins, refresh_coins in rows
        ],
        "total": total,
        "page": page,
        "per_page": per_page,
    })


@groups_bp.route("/groups/<uuid:gid>")
@login_required
def detail(gid):
    entity_id = g.entity_id
    group = group_by_uuid_or_404(gid)
    gid = group.id
    _require_group_access(entity_id, gid)

    owner = get_group_owner(gid)
    owner_id = owner.id if owner else None
    entity = db.session.get(Entity, entity_id)
    can_manage = is_admin(entity) or owner_id == entity_id

    # An ownerless group does not expose its member list to a non-admin
    # (see _owned_group_ids). The member count alone is not sensitive and is
    # always shown.
    show_members = is_admin(entity) or owner_id is not None

    member_count = db.session.scalar(
        select(func.count()).select_from(GroupMember).where(GroupMember.group_id == gid)
    )

    h = hashlib.md5(group.name.strip().lower().encode(), usedforsecurity=False).hexdigest()
    gravatar_url = f"https://www.gravatar.com/avatar/{h}?s=230&d=identicon&f=y"

    group_limit = db.session.execute(
        select(GroupLimit).filter_by(group_id=gid)
    ).scalar_one_or_none()

    return render_template(
        "group_detail.html",
        group=group,
        owner_uuid=str(owner.uuid) if owner else None,
        caller_uuid=str(entity.uuid),
        can_manage=can_manage,
        gravatar_url=gravatar_url,
        group_limit=group_limit,
        member_count=member_count,
        show_members=show_members,
    )


@groups_bp.route("/groups/<uuid:gid>", methods=["PATCH"])
@login_required
def update_group(gid):
    """Edit a group's name/description/active (owner or admin) and coin pool (admin only)."""
    entity_id = g.entity_id
    group = group_by_uuid_or_404(gid)
    gid = group.id
    _require_group_admin(entity_id, gid)

    data = request.get_json() or {}
    caller = db.session.get(Entity, entity_id)
    if ("max_coins" in data or "refresh_coins" in data) and not is_admin(caller):
        return jsonify({"error": "Only administrators can change coin limits"}), HTTPStatus.FORBIDDEN
    before = {"name": group.name, "description": group.description, "active": group.active}

    name = None
    if "name" in data:
        name = (data.get("name") or "").strip()
        if not name:
            return jsonify({"error": "Group name required"}), HTTPStatus.BAD_REQUEST
        duplicate = db.session.execute(
            select(Group).where(Group.name == name, Group.id != gid)
        ).scalar_one_or_none()
        if duplicate:
            return jsonify({"error": "A group with this name already exists"}), HTTPStatus.CONFLICT

    # One change is a plain row; several (pool fields included) one "updated" action.
    # The pool edit runs first and the group fields are set only once it succeeded,
    # so a rejected pool leaves nothing dirty or recorded to flush before the rollback.
    try:
        with audit_action(group, "updated") as action:
            error = apply_group_coin_pool_edit(gid, data, parent=action)
            if not error:
                if name is not None:
                    group.name = name
                if "description" in data:
                    group.description = (data.get("description") or "").strip() or None
                if "active" in data:
                    group.active = bool(data["active"])
                record_changes(group, {
                    "name": text_change(before["name"], group.name),
                    "description": text_change(before["description"], group.description),
                    "active": (before["active"], group.active),
                }, parent=action)
        if error:
            db.session.rollback()
            return jsonify({"error": error}), HTTPStatus.BAD_REQUEST
        db.session.commit()
    except IntegrityError:
        # The duplicate-name SELECT above can lose a race with a concurrent rename,
        # and two first saves of a pool can both insert it.
        db.session.rollback()
        return jsonify({"error": "The group changed concurrently; reload and try again"}), HTTPStatus.CONFLICT
    return jsonify({"ok": True, "name": group.name, "active": group.active})


@groups_bp.route("/groups/<uuid:gid>/toggle", methods=["POST"])
@login_required
def toggle_group(gid):
    entity_id = g.entity_id
    group = group_by_uuid_or_404(gid)
    gid = group.id
    _require_group_admin(entity_id, gid)
    # Flipped in SQL and the new value read back in the same statement, so two
    # concurrent toggles apply (and record) opposite transitions.
    active = db.session.execute(
        sa_update(Group).where(Group.id == gid).values(active=~Group.active).returning(Group.active)
    ).scalar_one()
    record_audit(group, "active", not active, active)
    db.session.commit()
    return jsonify({"active": active})


@groups_bp.route("/groups", methods=["POST"])
@admin_required
def create_group():
    """Create a group (admin only). The admin may name an owner and set the group's coin pool."""
    data = request.get_json() or request.form
    name = (data.get("name") or "").strip()
    if not name:
        return jsonify({"error": "Group name required"}), HTTPStatus.BAD_REQUEST

    auto_join = bool(data.get("auto_join"))
    rules, error = _parse_rules(data.get("rules") or [])
    if error:
        return jsonify({"error": error}), HTTPStatus.BAD_REQUEST
    if auto_join and not rules:
        return jsonify({"error": "Auto-join requires at least one rule"}), HTTPStatus.BAD_REQUEST
    if auto_join and (data.get("owner_email") or "").strip():
        return jsonify(
            {"error": "An auto-join group cannot have an owner; its membership is rule-driven"}
        ), HTTPStatus.BAD_REQUEST

    duplicate = db.session.execute(select(Group).where(Group.name == name)).scalar_one_or_none()
    if duplicate:
        return jsonify({"error": "A group with this name already exists"}), HTTPStatus.CONFLICT

    owner_user = None
    owner_email = (data.get("owner_email") or "").strip()
    if owner_email:
        owner_user = db.session.execute(
            select(Entity).filter_by(email=owner_email, entity_type="user")
        ).scalar_one_or_none()
        if not owner_user:
            return jsonify({"error": "Owner user not found"}), HTTPStatus.NOT_FOUND

    group = Group(
        name=name,
        description=(data.get("description") or "").strip() or None,
        active=True,
        auto_join=auto_join,
    )
    db.session.add(group)
    try:
        db.session.flush()
        for rule in rules:
            rule.group_id = group.id
            db.session.add(rule)

        if owner_user:
            db.session.add(GroupMember(group_id=group.id, entity_id=owner_user.id, is_owner=True))
        # A "created" row with one child per initial field; fields still at their
        # default (no owner, auto-join off, no rules, no pool) are left out.
        created = record_audit(group, "created")
        record_changes(group, {
            "name": text_change(None, group.name),
            "description": text_change(None, group.description),
            "active": (None, group.active),
            "owner": (None, owner_user),
            "auto_join": (None, auto_join or None),
            "rules": (None, len(rules) or None),
        }, parent=created)

        error = apply_group_coin_pool_edit(group.id, data, parent=created)
        if error:
            db.session.rollback()
            return jsonify({"error": error}), HTTPStatus.BAD_REQUEST

        db.session.commit()
    except IntegrityError:
        # The duplicate-name SELECT above can lose a race with a concurrent
        # create; the unique constraint on groups.name then fires here.
        db.session.rollback()
        return jsonify({"error": "A group with this name already exists"}), HTTPStatus.CONFLICT
    return jsonify({"id": str(group.uuid), "name": group.name}), HTTPStatus.CREATED


@groups_bp.route("/groups/<uuid:gid>/rules", methods=["PUT"])
@admin_required
def set_group_rules(gid):
    """Replace a group's auto-join rules. Admin only.

    Rules pull members in based on identity-provider claims at login, so they
    are organization policy — group owners manage members, not rules. Turning
    auto_join off keeps the stored rules dormant; turning it on requires at
    least one rule (matching fails closed on an empty set, so an auto group
    without rules would just be misleading UI).
    """
    group = group_by_uuid_or_404(gid)
    gid = group.id
    data = request.get_json() or {}

    auto_join = bool(data.get("auto_join"))
    rules, error = _parse_rules(data.get("rules") or [])
    if error:
        return jsonify({"error": error}), HTTPStatus.BAD_REQUEST
    if auto_join and not rules:
        return jsonify({"error": "Auto-join requires at least one rule"}), HTTPStatus.BAD_REQUEST

    # An auto-join group is fully automatic: membership comes from the rules
    # alone, so it can have neither an owner nor hand-picked members. Both
    # would be stranded — unremovable through the UI, and the reconciler
    # never touches manual rows.
    if auto_join:
        if get_group_owner(gid) is not None:
            return jsonify(
                {"error": "An auto-join group cannot have an owner; its membership is rule-driven"}
            ), HTTPStatus.CONFLICT
        manual = db.session.execute(
            select(GroupMember).filter_by(group_id=gid, config_managed=False).limit(1)
        ).scalar_one_or_none()
        if manual is not None:
            return jsonify(
                {"error": "Remove manually added members before enabling auto-join; membership becomes rule-driven"}
            ), HTTPStatus.CONFLICT

    # Turning auto-join OFF freezes the current roster: auto-assigned rows
    # become manual so the login reconciler (which deletes config_managed
    # memberships whose group is no longer desired) doesn't drain the group
    # one sign-in at a time. This is exactly the flow the membership-locked
    # 409 tells admins to use.
    if group.auto_join and not auto_join:
        db.session.execute(
            sa_update(GroupMember)
            .where(GroupMember.group_id == gid, GroupMember.config_managed == True)  # noqa: E712
            .values(config_managed=False)
        )

    record_changes(group, {
        "auto_join": (group.auto_join, auto_join),
        "rules": _rules_change(group.rules, rules),
    })
    group.rules = rules
    group.auto_join = auto_join
    db.session.commit()
    return jsonify({
        "auto_join": group.auto_join,
        "rules": [{"field": r.field, "match": r.match, "value": r.value} for r in group.rules],
    })


@groups_bp.route("/groups/<uuid:gid>", methods=["DELETE"])
@login_required
def delete_group(gid):
    """Soft-delete: deactivate. Unlike projects, the owner may do this too."""
    entity_id = g.entity_id
    group = group_by_uuid_or_404(gid)
    gid = group.id
    _require_group_admin(entity_id, gid)
    # Deleting only deactivates. Guarded on the group still being active, so a
    # repeat, or the second of two concurrent deletes, changes and records nothing.
    if db.session.execute(
        sa_update(Group).where(Group.id == gid, Group.active.is_(True)).values(active=False)
        .returning(Group.id)
    ).scalar_one_or_none() is not None:
        # The UPDATE holds the row lock now; read the last values from the database,
        # not from the group loaded above.
        db.session.refresh(group)
        # A "deleted" row with one child per last value still set (always active).
        # The name and description are free text and never written; the target
        # names the group.
        deleted = record_audit(group, "deleted")
        record_changes(group, {
            "active": (True, None),
            "owner": (get_group_owner(gid), None),
            "auto_join": (group.auto_join or None, None),
            "rules": (len(group.rules) or None, None),
        }, parent=deleted)
        record_pool_change(pool_values(group.limit), None, group, parent=deleted)
    db.session.commit()
    return "", HTTPStatus.NO_CONTENT


# ---------------------------------------------------------------------------
# Members
# ---------------------------------------------------------------------------

@groups_bp.route("/groups/<uuid:gid>/members/data")
@login_required
def members_data(gid):
    """Paginated member rows for the Members tab."""
    entity_id = g.entity_id
    gid = group_by_uuid_or_404(gid).id
    _require_group_access(entity_id, gid)
    # The member list of an ownerless group is admin-only: without this the
    # UI restriction would be trivially bypassable by calling the API directly.
    entity = db.session.get(Entity, entity_id)
    if not is_admin(entity) and get_group_owner(gid) is None:
        abort(HTTPStatus.FORBIDDEN)

    page = max(1, request.args.get("page", 1, type=int))
    per_page = request.args.get("per_page", 25, type=int)
    if per_page not in _VALID_PER_PAGE:
        per_page = 25
    sort = request.args.get("sort", "name")
    order = request.args.get("order", "asc")
    search = (request.args.get("search") or "").strip()

    stmt = (
        select(GroupMember, Entity)
        .join(Entity, Entity.id == GroupMember.entity_id)
        .where(GroupMember.group_id == gid)
    )
    if search:
        stmt = stmt.where(db.or_(Entity.name.ilike(f"%{search}%"), Entity.email.ilike(f"%{search}%")))

    sort_col = {
        "name": Entity.name,
        "email": Entity.email,
        "type": Entity.entity_type,
        "owner": GroupMember.is_owner,
        "joined": GroupMember.joined_at,
    }.get(sort, Entity.name)
    direction = sort_col.desc().nullslast() if order == "desc" else sort_col.asc().nullslast()
    stmt = stmt.order_by(direction)

    # Count from the base membership filters only — no need to re-run the
    # ordered join query just to count its rows.
    count_stmt = (
        select(func.count())
        .select_from(GroupMember)
        .join(Entity, Entity.id == GroupMember.entity_id)
        .where(GroupMember.group_id == gid)
    )
    if search:
        count_stmt = count_stmt.where(db.or_(Entity.name.ilike(f"%{search}%"), Entity.email.ilike(f"%{search}%")))
    total = db.session.scalar(count_stmt)
    rows = db.session.execute(stmt.offset((page - 1) * per_page).limit(per_page)).all()

    # Only an admin may view another user's profile page (the route is
    # admin-only), and only users have profiles — projects link to their own
    # detail page. So user names are linked to profiles for admins only.
    admin = is_admin(entity)

    def member_url(e: Entity) -> str | None:
        return url_for("admin.user_profile", eid=e.uuid) if (admin and e.entity_type == "user") else None

    return jsonify({
        "members": [
            {
                "id": str(e.uuid),
                "name": e.name,
                "email": e.email,
                "type": e.entity_type,
                "active": e.active,
                "is_owner": m.is_owner,
                "config_managed": m.config_managed,
                "joined": m.joined_at.strftime("%Y-%m-%dT%H:%M:%SZ") if m.joined_at else None,
                "profile_url": member_url(e),
            }
            for m, e in rows
        ],
        "total": total,
        "page": page,
        "per_page": per_page,
    })


@groups_bp.route("/groups/<uuid:gid>/members/search")
@login_required
def search_group_members(gid):
    """Users and projects matching q that are not already members."""
    entity_id = g.entity_id
    gid = group_by_uuid_or_404(gid).id
    _require_group_admin(entity_id, gid)

    q = (request.args.get("q") or "").strip()
    if len(q) < 2:
        return jsonify({"entities": []})

    existing_ids = db.session.execute(
        select(GroupMember.entity_id).where(GroupMember.group_id == gid)
    ).scalars().all()

    stmt = (
        select(Entity)
        .where(
            Entity.active == True,  # noqa: E712 — SQL comparison, not a truth check
            db.or_(Entity.email.ilike(f"%{q}%"), Entity.name.ilike(f"%{q}%")),
        )
        .order_by(Entity.name)
        .limit(10)
    )
    if existing_ids:
        stmt = stmt.where(~Entity.id.in_(existing_ids))

    entities = db.session.execute(stmt).scalars().all()
    return jsonify({
        "entities": [
            {"id": str(e.uuid), "name": e.name, "email": e.email, "type": e.entity_type}
            for e in entities
        ]
    })


@groups_bp.route("/groups/<uuid:gid>/members", methods=["POST"])
@login_required
def add_group_member(gid):
    entity_id = g.entity_id
    group = group_by_uuid_or_404(gid)
    gid = group.id
    _require_group_admin(entity_id, gid)
    error = _reject_auto_membership(group)
    if error:
        return error

    data = request.get_json() or {}
    member_uuid = data.get("entity_id")
    if not member_uuid:
        return jsonify({"error": "entity_id required"}), HTTPStatus.BAD_REQUEST

    member = _member_entity(member_uuid)
    if not member:
        return jsonify({"error": "Entity not found"}), HTTPStatus.NOT_FOUND
    # The typeahead only offers active entities; enforce the same rule here so
    # it cannot be bypassed by POSTing an id directly.
    if not member.active:
        return jsonify({"error": "Entity is deactivated"}), HTTPStatus.BAD_REQUEST

    existing = db.session.execute(
        select(GroupMember).filter_by(entity_id=member.id, group_id=gid)
    ).scalar_one_or_none()
    if existing:
        return jsonify({"error": "Already a member of this group"}), HTTPStatus.CONFLICT

    db.session.add(GroupMember(group_id=gid, entity_id=member.id))
    record_audit(member, "group", None, group)
    try:
        db.session.commit()
    except IntegrityError:
        # The existing-membership SELECT above can lose a race with a
        # concurrent add; UNIQUE(group_id, entity_id) then fires here.
        db.session.rollback()
        return jsonify({"error": "Already a member of this group"}), HTTPStatus.CONFLICT

    return jsonify({
        "entity_id": str(member.uuid), "name": member.name, "email": member.email, "type": member.entity_type,
    }), HTTPStatus.CREATED


@groups_bp.route("/groups/<uuid:gid>/members/<uuid:eid>", methods=["DELETE"])
@login_required
def remove_group_member(gid, eid):
    """Remove a member.

    config_managed memberships (stamped by OAuth auto-assignment) are removable
    too — an owner must be able to curate their own group. If the group rule
    still matches, the membership is re-added at that user's next login.
    """
    entity_id = g.entity_id
    group = group_by_uuid_or_404(gid)
    gid = group.id
    _require_group_admin(entity_id, gid)
    group = _lock_group(gid)
    error = _recheck_group_admin(entity_id, gid) or _reject_auto_membership(group)
    if error:
        return error

    target = db.session.execute(
        select(GroupMember)
        .join(Entity, Entity.id == GroupMember.entity_id)
        .where(Entity.uuid == eid, GroupMember.group_id == gid)
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if not target:
        return jsonify({"error": "Not found"}), HTTPStatus.NOT_FOUND

    if target.is_owner:
        return jsonify({"error": "Transfer ownership before removing the owner"}), HTTPStatus.CONFLICT

    record_audit(target.entity, "group", group, None)
    db.session.delete(target)
    db.session.commit()
    return "", HTTPStatus.NO_CONTENT


@groups_bp.route("/groups/<uuid:gid>/owner/search")
@login_required
def search_owner_candidates(gid):
    """User members of the group who could become its owner.

    The Change Owner dialog searches here: only existing members qualify
    (ownership is a promotion, not an invitation), only users can own a
    group, and the current owner is excluded.
    """
    entity_id = g.entity_id
    group = group_by_uuid_or_404(gid)
    gid = group.id
    _require_group_admin(entity_id, gid)
    error = _reject_auto_membership(group)
    if error:
        return error

    q = (request.args.get("q") or "").strip()
    if len(q) < 2:
        return jsonify({"entities": []})

    entities = db.session.execute(
        select(Entity)
        .join(GroupMember, GroupMember.entity_id == Entity.id)
        .where(
            GroupMember.group_id == gid,
            GroupMember.is_owner == False,  # noqa: E712 — SQL comparison, not a truth check
            Entity.entity_type == "user",
            Entity.active == True,  # noqa: E712 — SQL comparison, not a truth check
            db.or_(Entity.email.ilike(f"%{q}%"), Entity.name.ilike(f"%{q}%")),
        )
        .order_by(Entity.name)
        .limit(10)
    ).scalars().all()
    return jsonify({
        "entities": [
            {"id": str(e.uuid), "name": e.name, "email": e.email, "type": e.entity_type}
            for e in entities
        ]
    })


@groups_bp.route("/groups/<uuid:gid>/owner", methods=["POST"])
@login_required
def transfer_ownership(gid):
    entity_id = g.entity_id
    group = group_by_uuid_or_404(gid)
    gid = group.id
    _require_group_admin(entity_id, gid)
    error = _reject_auto_membership(group)
    if error:
        return error

    data = request.get_json() or {}
    new_owner_uuid = data.get("entity_id")
    if not new_owner_uuid:
        return jsonify({"error": "entity_id required"}), HTTPStatus.BAD_REQUEST

    new_owner = _member_entity(new_owner_uuid)
    if not new_owner:
        return jsonify({"error": "User not found"}), HTTPStatus.NOT_FOUND
    if new_owner.entity_type != "user":
        return jsonify({"error": "Only a user can own a group"}), HTTPStatus.BAD_REQUEST
    if not new_owner.active:
        return jsonify({"error": "User is deactivated"}), HTTPStatus.BAD_REQUEST

    # Read the owner and the new owner's membership under the group lock, so a
    # concurrent transfer to the same user finds it already done instead of
    # recording it twice.
    group = _lock_group(gid)
    error = _reject_auto_membership(group)
    if error:
        return error

    old_owner_assoc = db.session.execute(
        select(GroupMember).filter_by(group_id=gid, is_owner=True)
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()

    new_assoc = db.session.execute(
        select(GroupMember).filter_by(entity_id=new_owner.id, group_id=gid)
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if new_assoc is None:
        return jsonify(
            {"error": "The new owner must already be a member of this group"}
        ), HTTPStatus.BAD_REQUEST
    if new_assoc is old_owner_assoc:
        return jsonify({"error": "User is already the owner"}), HTTPStatus.CONFLICT
    # After the same-target check, so a repeat of a transfer that already happened
    # stays a 409 whoever sent it.
    error = _recheck_group_admin(entity_id, gid)
    if error:
        return error

    old_owner = old_owner_assoc.entity if old_owner_assoc else None
    record_audit(group, "owner", old_owner, new_owner)
    if old_owner_assoc:
        # Demote and flush BEFORE promoting: SQLAlchemy flushes UPDATEs in
        # primary-key order, so promoting a lower-id row first would
        # transiently put two owners under the non-deferrable unique index
        # and fail every transfer to an older member.
        old_owner_assoc.is_owner = False
        db.session.flush()
    new_assoc.is_owner = True
    # Ownership is a deliberate act: without this, a membership stamped
    # config_managed by OAuth auto-assignment would be deleted by login
    # reconciliation when the rule stops matching — silently removing the
    # group's owner.
    new_assoc.config_managed = False

    try:
        db.session.commit()
    except IntegrityError:
        # uq_group_members_owner: a concurrent transfer committed first.
        db.session.rollback()
        return jsonify({"error": "Ownership changed concurrently; reload and try again"}), HTTPStatus.CONFLICT
    return jsonify({"owner_id": str(new_owner.uuid)}), HTTPStatus.OK

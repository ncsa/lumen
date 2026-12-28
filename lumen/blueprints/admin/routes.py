import json
import os
from decimal import Decimal, InvalidOperation
from http import HTTPStatus
from uuid import UUID

import yaml
from flask import Blueprint, current_app, jsonify, redirect, render_template, request, session, url_for
from sqlalchemy import case, func, select, update
from sqlalchemy.exc import IntegrityError

from lumen.blueprints.profile.routes import (
    _all_groups_for_picker,
    _entity_groups,
    _get_profile_data,
    _gravatar_url,
    _memberships_by_entity,
)
from lumen.commands import write_config_yaml
from lumen.decorators import admin_required
from lumen.extensions import db
from lumen.models.api_key import KEY_TYPE_ADMIN, KEY_TYPE_MONITORING, KEY_TYPE_NORMAL
from lumen.models.audit_log import AUDIT_TARGETS
from lumen.models.entity import Entity
from lumen.models.entity_balance import EntityBalance
from lumen.models.entity_limit import EntityLimit
from lumen.models.entity_stat import EntityStat
from lumen.models.group import Group
from lumen.models.group_limit import GroupLimit
from lumen.models.group_member import GroupMember
from lumen.models.lookups import entity_by_uuid_or_404
from lumen.models.model_config import ModelConfig
from lumen.services import model_cache
from lumen.services.audit import audit_action, record_audit, record_changes, record_config_change
from lumen.services.audit_view import audit_keys, audit_page
from lumen.services.config_watcher import (
    RESTART_REQUIRED,
    _find_unrestorable_masks,
    mask_config_secrets,
    restore_config_secrets,
    validate_config_structure,
)
from lumen.services.key_expiry import ADMIN_KEY_MAX_TTL, count_keys_over_cap, parse_key_ttl
from lumen.services.llm import best_group_pool_limit, entity_has_unlimited_pool, get_pool_limit
from lumen.timeutils import utcnow

admin_bp = Blueprint("admin", __name__, url_prefix="/admin")

# Sentinel for "unlimited" sort key: NULL coins_left rows sort last by mapping to BIGINT_MAX.
# -2 is the canonical "unlimited" value; this encodes it as a sortable integer column.
_BIGINT_MAX = 9223372036854775807
# Must match the options rendered by the frontend per-page selector.
_VALID_PER_PAGE = {25, 50, 100, 200}


# Coin fields must fit Numeric(12, 6): 6 integer digits and 6 decimal places.
_COIN_MAX_MAGNITUDE = Decimal(10) ** 6
_COIN_QUANTUM = Decimal("0.000001")


class _ClearPool:
    """Sentinel: blank max_coins in the payload — delete the pool row."""


def _parse_coin_pool_edit(data):
    """Validate max_coins/refresh_coins from a UI edit payload.

    Shared by the entity and group pool editors so the validation rules cannot
    drift apart. Returns (result, error): result is None when the payload has
    nothing to apply, _ClearPool when a blank max_coins asks for the pool row
    to be deleted, or a (max_coins, refresh_coins) Decimal pair (either may be
    None for "leave unchanged"); error is a message string or None.
    """
    present = {k: data[k] for k in ("max_coins", "refresh_coins") if k in data}
    if not present:
        return None, None

    def _blank(v):
        return v is None or v == ""

    if "max_coins" in present and _blank(present["max_coins"]):
        return _ClearPool, None

    values = {}
    for key, raw in present.items():
        if _blank(raw):
            continue
        try:
            parsed_val = Decimal(str(raw))
        except InvalidOperation:
            return None, f"{key} must be a number"
        if not parsed_val.is_finite():
            return None, f"{key} must be a number"
        values[key] = parsed_val
    if not values:
        return None, None
    max_coins = values.get("max_coins")
    refresh_coins = values.get("refresh_coins")
    if max_coins is not None and max_coins != -2 and max_coins < 0:
        return None, "max_coins must be -2 (unlimited) or >= 0"
    if refresh_coins is not None and refresh_coins < 0:
        return None, "refresh_coins must be >= 0"
    if any(v.copy_abs() >= _COIN_MAX_MAGNITUDE for v in values.values()):
        return None, "coin values must be less than 1,000,000"
    # The column would round away the extra digits, so the stored amount (and the
    # audit row) would differ from what was typed.
    if any(v != v.quantize(_COIN_QUANTUM) for v in values.values()):
        return None, "coin values allow at most 6 decimal places"
    return (max_coins, refresh_coins), None


def _coins(value):
    """A coin amount as short audit text: None stays None, -2 is "unlimited", any zero is "0", no trailing zeros."""
    if value is None:
        return None
    value = Decimal(str(value))
    if value.is_zero():
        return "0"  # -0 and 0.000000 are the same stored amount
    return "unlimited" if value == -2 else format(value.normalize(), "f")


_NO_POOL = {"max_coins": None, "refresh_coins": None, "starting_coins": None, "config_managed": False}


def pool_values(limit):
    """What a pool edit can change on an EntityLimit/GroupLimit (or None: no pool), as audit values.

    starting_coins (what Reset coins refills to) and config_managed (an EntityLimit
    taken over from config.yaml) are included because a save can change them even
    when max_coins and refresh_coins stay the same.
    """
    if limit is None:
        return dict(_NO_POOL)
    values = {k: _coins(getattr(limit, k)) for k in ("max_coins", "refresh_coins", "starting_coins")}
    if isinstance(limit, EntityLimit):
        values["config_managed"] = bool(limit.config_managed)
    return values


def record_pool_change(before, limit, target, parent=None):
    """Audit a pool edit under the pool owner's target; ``before`` is ``pool_values`` of the pool before it.

    ``limit`` is the pool after the edit (None: no pool). One changed field is a plain
    row, several an ``updated`` action; with ``parent`` (an added row or an
    audit_action collector) every changed field is its child.
    """
    after = pool_values(limit)
    keys = list(after) + [k for k in before if k not in after]
    record_changes(target, {k: (before.get(k, _NO_POOL[k]), after.get(k, _NO_POOL[k])) for k in keys},
                   parent=parent)


def apply_coin_pool_edit(entity_id, data, parent=None):
    """Validate max_coins/refresh_coins from a UI edit payload and upsert the
    entity's coin pool as UI-managed (config_managed=False).

    Keys absent from the payload leave the pool untouched. A blank
    (empty/null) max_coins clears the entity's own pool — the row is deleted
    so the entity falls back to its group/default pool. A blank refresh_coins
    leaves the current rate unchanged (0 when creating a new pool). Lowering
    max_coins clamps the entity's current balance. The UI exposes no separate
    starting value, so starting_coins (what reset-tokens refills to) tracks
    max_coins whenever a finite max is set. Returns an error message, or None
    on success (caller commits).
    """
    parsed, error = _parse_coin_pool_edit(data)
    if error:
        return error
    if parsed is None:
        return None
    if parsed is _ClearPool:
        limit = db.session.execute(
            select(EntityLimit).filter_by(entity_id=entity_id)
        ).scalar_one_or_none()
        if limit is not None:
            record_pool_change(pool_values(limit), None, db.session.get(Entity, entity_id), parent)
            db.session.delete(limit)
        return None
    max_coins, refresh_coins = parsed

    limit = db.session.execute(
        select(EntityLimit).filter_by(entity_id=entity_id)
    ).scalar_one_or_none()
    before = pool_values(limit)
    if limit is None:
        if max_coins is None:
            return "max_coins is required when no coin pool exists yet"
        limit = EntityLimit(entity_id=entity_id, starting_coins=0, refresh_coins=0)
        db.session.add(limit)
    if max_coins is not None:
        limit.max_coins = max_coins
        if max_coins >= 0:
            limit.starting_coins = max_coins
    if refresh_coins is not None:
        limit.refresh_coins = refresh_coins
    limit.config_managed = False
    record_pool_change(before, limit, db.session.get(Entity, entity_id), parent)

    if max_coins is not None and max_coins >= 0:
        balance = db.session.execute(
            select(EntityBalance).filter_by(entity_id=entity_id)
        ).scalar_one_or_none()
        if balance and balance.coins_left > max_coins:
            balance.coins_left = max_coins
    return None


def _clamp_group_member_balances(group_id):
    """Clamp member balances after a group pool edit lowers the ceiling.

    Members without their own EntityLimit spend against a group pool, and
    nothing else corrects a balance above a lowered max: the refill job's
    _least() only runs when refresh_coins > 0. A member may belong to several
    groups, so each is clamped to the best pool across their active groups —
    not blindly to this group's new max.
    """
    db.session.flush()  # make the just-edited GroupLimit visible below
    member_ids = db.session.execute(
        select(GroupMember.entity_id).where(GroupMember.group_id == group_id)
    ).scalars().all()
    if not member_ids:
        return
    own_limit_ids = set(db.session.execute(
        select(EntityLimit.entity_id).where(EntityLimit.entity_id.in_(member_ids))
    ).scalars().all())
    pooled_ids = [eid for eid in member_ids if eid not in own_limit_ids]
    if not pooled_ids:
        return
    limits_by_entity: dict = {}
    for eid, gl in db.session.execute(
        select(GroupMember.entity_id, GroupLimit)
        .join(Group, Group.id == GroupMember.group_id)
        .join(GroupLimit, GroupLimit.group_id == GroupMember.group_id)
        .where(GroupMember.entity_id.in_(pooled_ids), Group.active == True)  # noqa: E712 — SQL comparison, not a truth check
    ).all():
        limits_by_entity.setdefault(eid, []).append(gl)
    td = current_app.config.get("TOKEN_DEFAULTS") or {}
    default_max = float(td.get("max", 0) or 0)
    ids_by_max: dict = {}
    for eid in pooled_ids:
        pool = best_group_pool_limit(limits_by_entity.get(eid, []))
        if pool is not None:
            max_coins = float(pool[0])
        elif default_max > 0:
            # No group pool left: the member's effective ceiling is the
            # global defaults.tokens pool.
            max_coins = default_max
        else:
            # No pool at all (defaults blocked/unset): spending is already
            # impossible, so the stale balance is inert.
            continue
        if max_coins < 0:  # -2 = unlimited
            continue
        ids_by_max.setdefault(max_coins, []).append(eid)
    for max_coins, ids in ids_by_max.items():
        db.session.execute(
            update(EntityBalance)
            .where(EntityBalance.entity_id.in_(ids), EntityBalance.coins_left > max_coins)
            .values(coins_left=max_coins)
        )


def apply_group_coin_pool_edit(group_id, data, parent=None):
    """Validate max_coins/refresh_coins from a UI edit payload and upsert the
    group's coin pool.

    Same contract as apply_coin_pool_edit, for GroupLimit instead of
    EntityLimit: keys absent from the payload leave the pool untouched, a
    blank max_coins deletes the row so members fall back to their own or the
    default pool, and starting_coins tracks max_coins whenever a finite max is
    set (token_refill reads starting_coins). Lowering max_coins clamps the
    balances of members governed by group pools. Returns an error message, or
    None on success (caller commits).
    """
    parsed, error = _parse_coin_pool_edit(data)
    if error:
        return error
    if parsed is None:
        return None
    if parsed is _ClearPool:
        limit = db.session.execute(
            select(GroupLimit).filter_by(group_id=group_id)
        ).scalar_one_or_none()
        if limit is not None:
            record_pool_change(pool_values(limit), None, db.session.get(Group, group_id), parent)
            db.session.delete(limit)
            # Members fall back to their other pools (or defaults.tokens) —
            # clamp them to the new, lower ceiling just like an edit would.
            _clamp_group_member_balances(group_id)
        return None
    max_coins, refresh_coins = parsed

    limit = db.session.execute(
        select(GroupLimit).filter_by(group_id=group_id)
    ).scalar_one_or_none()
    before = pool_values(limit)
    if limit is None:
        if max_coins is None:
            return "max_coins is required when no coin pool exists yet"
        limit = GroupLimit(group_id=group_id, starting_coins=0, refresh_coins=0)
        db.session.add(limit)
    if max_coins is not None:
        limit.max_coins = max_coins
        if max_coins >= 0:
            limit.starting_coins = max_coins
    if refresh_coins is not None:
        limit.refresh_coins = refresh_coins
    record_pool_change(before, limit, db.session.get(Group, group_id), parent)

    if max_coins is not None and max_coins >= 0:
        _clamp_group_member_balances(group_id)
    return None


# ---------------------------------------------------------------------------
# Users
# ---------------------------------------------------------------------------

@admin_bp.route("/users")
@admin_required
def users():
    total_users = db.session.scalar(
        select(func.count()).select_from(Entity).filter_by(entity_type="user")
    )
    stats = db.session.execute(
        select(
            func.coalesce(func.sum(EntityStat.requests), 0),
            func.coalesce(func.sum(EntityStat.input_tokens + EntityStat.output_tokens), 0),
            func.coalesce(func.sum(EntityStat.cost), 0),
        )
        .join(Entity, EntityStat.entity_id == Entity.id)
        # The ghost holds the merged usage of every erased user. Counting it keeps
        # these totals from dropping on each erasure and in line with /usage and
        # /metrics; the count above and the table below stay users-only.
        .where(Entity.entity_type.in_(("user", "ghost")))
    ).one()
    total_requests, total_tokens, total_cost = stats
    return render_template(
        "admin/users.html",
        total_users=total_users,
        total_requests=int(total_requests),
        total_tokens=int(total_tokens),
        total_cost=float(total_cost),
        all_groups=_all_groups_for_picker(),
    )


@admin_bp.route("/users/<uuid:eid>/toggle", methods=["POST"])
@admin_required
def toggle_user(eid):
    entity = entity_by_uuid_or_404(eid, "user")
    # Flipped in SQL and the new value read back in the same statement, so two
    # concurrent toggles apply (and record) opposite transitions.
    active = db.session.execute(
        update(Entity).where(Entity.id == entity.id).values(active=~Entity.active).returning(Entity.active)
    ).scalar_one()
    record_audit(entity, "active", not active, active)
    db.session.commit()
    return jsonify({"active": active})


def _parse_group_ids(raw, key):
    """Resolve a list of group uuids from the edit payload to group ids; returns (ids, error).

    A malformed or unknown uuid is an error (the caller answers 400).
    """
    if raw is None:
        return set(), None
    if not isinstance(raw, list) or not all(isinstance(g, str) for g in raw):
        return None, f"{key} must be a list of group ids"
    try:
        uuids = {UUID(g) for g in raw}
    except ValueError:
        return None, "Unknown group id"
    if not uuids:
        return set(), None
    ids = set(db.session.execute(select(Group.id).where(Group.uuid.in_(uuids))).scalars().all())
    if len(ids) != len(uuids):
        return None, "Unknown group id"
    return ids, None


def apply_group_membership_edit(entity_id, data):
    """Apply add_group_ids/remove_group_ids from the Edit User dialog.

    Only the groups the admin touched change, so memberships added or removed
    elsewhere since the dialog loaded are left alone. Adding an existing
    membership or removing a missing one is a no-op. Memberships of auto-join
    groups are rule-driven and cannot be added or removed by hand, and the
    owner of a group cannot be removed. Returns (error, HTTPStatus) or
    (None, None) on success (caller commits).
    """
    add_ids, error = _parse_group_ids(data.get("add_group_ids"), "add_group_ids")
    if error:
        return error, HTTPStatus.BAD_REQUEST
    remove_ids, error = _parse_group_ids(data.get("remove_group_ids"), "remove_group_ids")
    if error:
        return error, HTTPStatus.BAD_REQUEST
    if add_ids & remove_ids:
        return "A group cannot be both added and removed", HTTPStatus.BAD_REQUEST
    touched = add_ids | remove_ids
    if not touched:
        return None, None
    groups = {
        g.id: g for g in db.session.execute(select(Group).where(Group.id.in_(touched))).scalars().all()
    }
    if len(groups) != len(touched):
        return "Unknown group id", HTTPStatus.BAD_REQUEST
    for gid in touched:
        if groups[gid].auto_join:
            return (f"Membership of {groups[gid].name} is managed by its auto-join rules",
                    HTTPStatus.CONFLICT)
    current = {
        m.group_id: m for m in db.session.execute(
            select(GroupMember).where(GroupMember.entity_id == entity_id, GroupMember.group_id.in_(touched))
        ).scalars().all()
    }
    added = add_ids - current.keys()
    removed = remove_ids & current.keys()
    for gid in removed:
        if current[gid].is_owner:
            return (f"Transfer ownership of {groups[gid].name} before removing the owner",
                    HTTPStatus.CONFLICT)
    if not added and not removed:
        return None, None
    # In group order, so two edits of the same memberships take their locks in the
    # same order and cannot deadlock.
    for gid in sorted(added):
        db.session.add(GroupMember(group_id=gid, entity_id=entity_id))
    for gid in sorted(removed):
        db.session.delete(current[gid])
    # One "group" row per membership added or removed, under a "groups" action when several.
    entity = db.session.get(Entity, entity_id)
    with audit_action(entity, "groups") as action:
        record_changes(entity, [("group", (None, groups[gid])) for gid in sorted(added)]
                       + [("group", (groups[gid], None)) for gid in sorted(removed)], parent=action)
    return None, None


@admin_bp.route("/users/<uuid:eid>", methods=["PATCH"])
@admin_required
def update_user(eid):
    """Edit a user's active flag, coin pool and groups from the Edit User dialog."""
    entity = entity_by_uuid_or_404(eid, "user")
    data = request.get_json() or {}
    # Lock the user row (FOR NO KEY UPDATE, so membership inserts still go through)
    # and reload it, so two saves run one after the other and each records the
    # active flag and the pool from what the other committed.
    entity = db.session.execute(
        select(Entity).where(Entity.id == entity.id).with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    ).scalar_one()
    try:
        # The pool fields and the active flag are one action: a plain row for one change,
        # an "updated" action for several. Group memberships are their own action.
        # Both actions flush when they record several rows, so the whole edit is inside
        # the handler as well as the commit.
        with audit_action(entity, "updated") as action:
            error = apply_coin_pool_edit(entity.id, data, parent=action)
            if not error and "active" in data:
                record_changes(entity, {"active": (entity.active, bool(data["active"]))}, parent=action)
                entity.active = bool(data["active"])
        if error:
            db.session.rollback()
            return jsonify({"error": error}), HTTPStatus.BAD_REQUEST
        error, status = apply_group_membership_edit(entity.id, data)
        if error:
            db.session.rollback()
            return jsonify({"error": error}), status
        db.session.commit()
    except IntegrityError:
        # A concurrent add of the same membership trips UNIQUE(group_id, entity_id),
        # and two first saves of a pool can both insert it.
        db.session.rollback()
        return jsonify({"error": "The user changed concurrently; reload and retry"}), HTTPStatus.CONFLICT
    return jsonify({"ok": True, "active": entity.active})


@admin_bp.route("/users/<uuid:eid>/reset-tokens", methods=["POST"])
@admin_required
def reset_user_tokens(eid):
    """Refill a user's balance to its starting coins."""
    return _reset_tokens(entity_by_uuid_or_404(eid, "user"))


@admin_bp.route("/entities/<uuid:eid>/reset-tokens", methods=["POST"])
@admin_required
def reset_entity_tokens(eid):
    """Refill a project's balance to its starting coins (the projects Reset coins button)."""
    return _reset_tokens(entity_by_uuid_or_404(eid, "project"))


def _reset_tokens(entity):
    """Refill an entity's (user or project) balance to its starting coins."""
    eid = entity.id
    pool = get_pool_limit(entity.id)
    if pool is None:
        return jsonify({"error": "No coin pool configured"}), HTTPStatus.BAD_REQUEST
    max_coins, _refresh, starting_coins = pool
    if max_coins == -2:
        return jsonify({"error": "User has unlimited coins"}), HTTPStatus.BAD_REQUEST
    new_balance = starting_coins
    balance = db.session.execute(select(EntityBalance).filter_by(entity_id=eid)).scalar_one_or_none()
    record_changes(entity, {"coins_left": (_coins(balance.coins_left) if balance else None, _coins(new_balance))},
                   note="admin reset")
    if balance:
        balance.coins_left = new_balance
        balance.last_refill_at = utcnow()
    else:
        balance = EntityBalance(
            entity_id=eid, coins_left=new_balance, last_refill_at=utcnow()
        )
        db.session.add(balance)
    db.session.commit()
    return jsonify({"coins_available": new_balance})


@admin_bp.route("/users/<uuid:eid>/profile")
@admin_required
def user_profile(eid):
    entity = entity_by_uuid_or_404(eid, "user")
    eid = entity.id
    data = _get_profile_data(eid)
    # The user's own limit row (not an inherited group/default pool), used to
    # prefill the edit dialog without materializing inherited values.
    user_limit = db.session.execute(
        select(EntityLimit).filter_by(entity_id=eid)
    ).scalar_one_or_none()
    return render_template(
        "profile.html",
        **data,
        viewing_user=entity,
        profile_entity=entity,
        gravatar_url=_gravatar_url(entity.email, size=230),
        profile_groups=_entity_groups(eid),
        user_limit=user_limit,
        all_groups=_all_groups_for_picker(),
        user_memberships=_memberships_by_entity([eid]).get(eid, []),
    )


# ---------------------------------------------------------------------------
# Users API
# ---------------------------------------------------------------------------

@admin_bp.route("/api/users")
@admin_required
def api_users():
    page = max(1, request.args.get("page", 1, type=int))
    per_page = request.args.get("per_page", 25, type=int)
    if per_page not in _VALID_PER_PAGE:
        per_page = 25
    sort = request.args.get("sort", "last_used")
    order = request.args.get("order", "desc")
    search = request.args.get("search", "").strip()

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
            func.coalesce(EntityStat.input_tokens + EntityStat.output_tokens, 0).label("tokens_used"),
            func.coalesce(EntityStat.cost, 0).label("cost"),
            coins_avail_sort.label("coins_available"),
            EntityStat.last_used_at.label("last_used_at"),
        )
        .where(Entity.entity_type == "user")
        .outerjoin(EntityStat, Entity.id == EntityStat.entity_id)
        .outerjoin(balance_sq, Entity.id == balance_sq.c.entity_id)
    )

    if search:
        like = f"%{search}%"
        stmt = stmt.where(Entity.name.ilike(like) | Entity.email.ilike(like))

    sort_col = {
        "name": Entity.name,
        "active": Entity.active,
        "joined": Entity.created_at,
        "last_used": EntityStat.last_used_at,
        "requests": func.coalesce(EntityStat.requests, 0),
        "tokens_used": func.coalesce(EntityStat.input_tokens + EntityStat.output_tokens, 0),
        "cost": func.coalesce(EntityStat.cost, 0),
        "coins_available": coins_avail_sort,
    }.get(sort, Entity.name)

    direction = sort_col.desc().nullslast() if order == "desc" else sort_col.asc().nullslast()
    stmt = stmt.order_by(direction)

    # Count from the base Entity filters only: the outer joins are at most 1:1
    # and cannot change the row count — re-running them for the count is pure waste.
    count_stmt = select(func.count()).select_from(Entity).where(Entity.entity_type == "user")
    if search:
        count_stmt = count_stmt.where(Entity.name.ilike(like) | Entity.email.ilike(like))
    total = db.session.scalar(count_stmt)
    rows = db.session.execute(stmt.offset((page - 1) * per_page).limit(per_page)).all()

    # The user's own coin limit (None = inherited pool), for the edit dialog.
    page_ids = [entity.id for entity, *_ in rows]
    limits = {
        lim.entity_id: lim
        for lim in db.session.execute(
            select(EntityLimit).where(EntityLimit.entity_id.in_(page_ids))
        ).scalars().all()
    } if page_ids else {}
    memberships = _memberships_by_entity(page_ids)

    return jsonify({
        "users": [
            {
                "id": str(entity.uuid),
                "name": entity.name,
                "active": entity.active,
                "max_coins": float(limits[entity.id].max_coins) if entity.id in limits else None,
                "refresh_coins": float(limits[entity.id].refresh_coins) if entity.id in limits else None,
                "groups": memberships.get(entity.id, []),
                "joined": entity.created_at.strftime("%Y-%m-%dT%H:%M:%SZ") if entity.created_at else None,
                "last_used": last_used_at.strftime("%Y-%m-%dT%H:%M:%SZ") if last_used_at else None,
                "requests": int(requests),
                "tokens_used": int(tokens_used),
                "cost": float(cost),
                "coins_available": -2 if float(coins_available) >= _BIGINT_MAX else float(coins_available),
            }
            for entity, requests, tokens_used, cost, coins_available, last_used_at in rows
        ],
        "total": total,
        "page": page,
        "per_page": per_page,
    })


@admin_bp.route("/analytics")
@admin_required
def analytics():
    return redirect(url_for("profile.usage"))


@admin_bp.route("/config")
@admin_required
def config_editor():
    config_path = current_app.config["CONFIG_YAML"]
    editor_enabled = current_app.config.get("CONFIG_EDITOR", True)
    # Read-only when the editor is disabled by config, or the file is not writable.
    config_readonly = (not editor_enabled) or (not os.access(config_path, os.W_OK))
    return render_template(
        "admin/config.html",
        current_email=session.get("entity_email", ""),
        restart_required=RESTART_REQUIRED,
        config_readonly=config_readonly,
        editor_disabled=not editor_enabled,
    )


@admin_bp.route("/api/config")
@admin_required
def config_api_get():
    config_path = current_app.config["CONFIG_YAML"]
    try:
        with open(config_path) as f:
            data = yaml.safe_load(f) or {}
    except OSError as e:
        return jsonify({"error": str(e)}), HTTPStatus.INTERNAL_SERVER_ERROR
    mask_config_secrets(data)
    return jsonify(data)


# api.keys maximum TTL setting -> (key type, cap when the setting is blank).
_KEY_MAX_TTL_SETTINGS = {
    "max_ttl": (KEY_TYPE_NORMAL, 0),
    "max_admin_ttl": (KEY_TYPE_ADMIN, ADMIN_KEY_MAX_TTL),
    "max_monitor_ttl": (KEY_TYPE_MONITORING, 0),
}


@admin_bp.route("/api/config/key-clamp-count")
@admin_required
def config_key_clamp_count():
    """Live keys a proposed api.keys maximum TTL would shorten, per setting given.

    Query parameters are any of max_ttl, max_admin_ttl and max_monitor_ttl, in
    the config format; blank means the setting's unset default. The config
    editor asks this before saving a lowered maximum.
    """
    if not current_app.config.get("CONFIG_EDITOR", True):
        return jsonify({"error": "Config editor is disabled"}), HTTPStatus.FORBIDDEN
    caps = {}
    for name, (key_type, unset) in _KEY_MAX_TTL_SETTINGS.items():
        if name not in request.args:
            continue
        value = request.args[name].strip()
        try:
            caps[name] = (key_type, parse_key_ttl(value) if value else unset)
        except ValueError as e:
            return jsonify({"error": f"api.keys.{name}: {e}"}), HTTPStatus.BAD_REQUEST
    counts = count_keys_over_cap({key_type: cap for key_type, cap in caps.values()})
    return jsonify({name: counts[key_type] for name, (key_type, _) in caps.items()})


@admin_bp.route("/api/users/search")
@admin_required
def users_search_api():
    """Typeahead search over existing user entities by name or email (config editor)."""
    q = (request.args.get("q") or "").strip()
    if len(q) < 2:
        return jsonify({"users": []})
    stmt = (
        select(Entity)
        .where(
            Entity.entity_type == "user",
            db.or_(Entity.email.icontains(q, autoescape=True), Entity.name.icontains(q, autoescape=True)),
        )
        .order_by(Entity.name)
        .limit(10)
    )
    users = db.session.execute(stmt).scalars().all()
    return jsonify({"users": [{"id": str(u.uuid), "name": u.name, "email": u.email} for u in users if u.email]})


def _model_access_payload(mc):
    """JSON payload describing a model's owner for the Access dialog."""
    owner = db.session.get(Entity, mc.owner_entity_id) if mc.owner_entity_id else None
    return {
        "owner": {"name": owner.name, "email": owner.email} if owner else None,
    }


def apply_model_access_edit(mc, data):
    """Set a model's owner from an Access dialog payload.

    owner_email blank/null makes the model public. Any other key (such as the
    retired group_ids) is ignored. Returns an error message, or None on
    success (caller commits).
    """
    if "owner_email" not in data:
        return None
    owner_email = (data.get("owner_email") or "").strip()
    owner = None
    if owner_email:
        owner = db.session.execute(
            select(Entity).where(
                Entity.entity_type == "user",
                db.func.lower(Entity.email) == owner_email.lower(),
            )
        ).scalar_one_or_none()
        if owner is None:
            return "no user with that email"
    old_owner = db.session.get(Entity, mc.owner_entity_id) if mc.owner_entity_id else None
    record_changes(mc, {
        "owner": (old_owner, owner),
        "access": ("restricted" if old_owner else "public", "restricted" if owner else "public"),
    })
    mc.owner_entity_id = owner.id if owner else None
    return None


def _model_by_name_or_404(model_name):
    return db.first_or_404(select(ModelConfig).where(ModelConfig.model_name == model_name))


@admin_bp.route("/api/models/<path:model_name>/access")
@admin_required
def model_access_api_get(model_name):
    """Owner for the model detail Access dialog."""
    mc = _model_by_name_or_404(model_name)
    return jsonify(_model_access_payload(mc))


@admin_bp.route("/api/models/<path:model_name>/access", methods=["PATCH"])
@admin_required
def model_access_api_patch(model_name):
    """Update a model's owner from the Access dialog."""
    mc = _model_by_name_or_404(model_name)
    data = request.get_json(force=True, silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Expected a JSON object"}), HTTPStatus.BAD_REQUEST
    error = apply_model_access_edit(mc, data)
    if error:
        return jsonify({"error": error}), HTTPStatus.BAD_REQUEST
    db.session.commit()
    model_cache.refresh(current_app._get_current_object())
    return jsonify(_model_access_payload(mc))


@admin_bp.route("/api/sync_model", methods=["POST"])
@admin_required
def sync_model_api():
    from lumen.services.config_watcher import MASK
    from lumen.services.model_sync import sync_model
    model_def = request.get_json(force=True, silent=True)
    if not isinstance(model_def, dict):
        return jsonify({"error": "Expected a JSON object"}), HTTPStatus.BAD_REQUEST
    # The browser sends endpoint api_keys masked as MASK; the sync probe needs
    # the real key to authenticate against the endpoint. Restore from on-disk
    # config by matching model name + endpoint URL before probing.
    config_path = current_app.config["CONFIG_YAML"]
    try:
        with open(config_path) as f:
            on_disk = yaml.safe_load(f) or {}
    except OSError:
        on_disk = {}
    disk_model = next((m for m in on_disk.get("models", [])
                       if isinstance(m, dict) and m.get("name") == model_def.get("name")), None)
    if disk_model:
        disk_keys = {(ep.get("url", "").rstrip("/") or ""): ep.get("api_key")
                     for ep in disk_model.get("endpoints", []) if isinstance(ep, dict)}
        for ep in model_def.get("endpoints", []):
            if ep.get("api_key") == MASK:
                restored = disk_keys.get((ep.get("url", "") or "").rstrip("/"))
                if restored:
                    ep["api_key"] = restored
    result = sync_model(model_def)
    return jsonify(result)


@admin_bp.route("/api/config", methods=["POST"])
@admin_required
def config_api_post():
    if not current_app.config.get("CONFIG_EDITOR", True):
        return jsonify({"error": "Config editor is disabled"}), HTTPStatus.FORBIDDEN
    data = request.get_json(force=True, silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Invalid payload — expected a JSON object"}), HTTPStatus.BAD_REQUEST
    config_path = current_app.config["CONFIG_YAML"]
    # Re-read on-disk config so sentinel-masked secrets are preserved on save.
    # Missing file (fresh install / briefly absent path) → nothing to restore from.
    try:
        with open(config_path) as f:
            on_disk = yaml.safe_load(f) or {}
    except OSError:
        on_disk = {}
    restore_config_secrets(data, on_disk)
    # Reject any MASK that could not be restored (e.g. model/url changed) so the
    # literal "********" never reaches config.yaml.  Names the offending field(s).
    unrestorable = _find_unrestorable_masks(data)
    if unrestorable:
        return jsonify({
            "error": "Could not restore masked secret(s) — the model/url may have "
                     "changed. Re-enter: " + ", ".join(unrestorable),
        }), HTTPStatus.BAD_REQUEST
    # Reject structurally broken configs (missing model name/costs/endpoint url)
    # before they reach disk — they pass the version check but break the next
    # model sync or startup.
    structure_errors = validate_config_structure(data)
    if structure_errors:
        return jsonify({"error": "Invalid config: " + "; ".join(structure_errors)}), HTTPStatus.BAD_REQUEST
    # Written only once the file is: a failed write returns before the commit.
    # Compared with the config as config_api_get sent it: an unquoted YAML date goes
    # to the editor, and comes back, as text, which is no change.
    sent = json.loads(current_app.json.dumps(on_disk))
    with audit_action("config", "config save") as parent:
        record_config_change(sent, data, parent, models=True)
    try:
        write_config_yaml(config_path, data)
    except OSError as e:
        db.session.rollback()
        return jsonify({"error": str(e)}), HTTPStatus.INTERNAL_SERVER_ERROR
    db.session.commit()
    return jsonify({"ok": True})


# ---------------------------------------------------------------------------
# Audit log
# ---------------------------------------------------------------------------

@admin_bp.route("/audit")
@admin_required
def audit():
    model_names = db.session.execute(select(ModelConfig.model_name).order_by(ModelConfig.model_name)).scalars().all()
    return render_template(
        "admin/audit.html",
        targets=AUDIT_TARGETS,
        keys=audit_keys(),
        model_names=model_names,
    )


@admin_bp.route("/api/audit")
@admin_required
def api_audit():
    """One page of audit log actions, newest first by default, with every reference on the page resolved."""
    page = max(1, request.args.get("page", 1, type=int))
    per_page = request.args.get("per_page", 25, type=int)
    if per_page not in _VALID_PER_PAGE:
        per_page = 25
    order = "asc" if request.args.get("order") == "asc" else "desc"
    try:
        data = audit_page(request.args, page, per_page, order)
    except ValueError:
        return jsonify({"error": "from and to must be ISO dates"}), HTTPStatus.BAD_REQUEST
    return jsonify({**data, "page": page, "per_page": per_page, "order": order})


@admin_bp.route("/api/audit/targets")
@admin_required
def audit_targets_api():
    """Typeahead over projects or groups by name, for the audit log's target filter."""
    kind = request.args.get("type", "")
    q = (request.args.get("q") or "").strip()
    if len(q) < 2 or kind not in ("project", "group"):
        return jsonify({"users": []})
    if kind == "project":
        stmt = (select(Entity.uuid, Entity.name)
                .where(Entity.entity_type == "project", Entity.name.icontains(q, autoescape=True))
                .order_by(Entity.name))
    else:
        stmt = select(Group.uuid, Group.name).where(Group.name.icontains(q, autoescape=True)).order_by(Group.name)
    matches = db.session.execute(stmt.limit(10)).all()
    # Shaped like /admin/api/users/search so user-search.js can show it.
    return jsonify({"users": [{"id": str(uid), "name": name} for uid, name in matches]})

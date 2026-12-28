import hashlib
import re
import secrets
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from uuid import UUID

from flask import Blueprint, abort, g, jsonify, redirect, render_template, request, session, url_for
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import aliased

from lumen.decorators import is_admin as _is_admin
from lumen.decorators import is_admin_eligible, login_required
from lumen.extensions import db
from lumen.models.api_key import KEY_PREFIXES, KEY_TYPE_NORMAL, KEY_TYPES, APIKey
from lumen.models.conversation import Conversation
from lumen.models.entity import Entity
from lumen.models.entity_balance import EntityBalance
from lumen.models.entity_limit import EntityLimit
from lumen.models.entity_manager import get_managed_projects
from lumen.models.entity_stat import EntityStat
from lumen.models.group import Group
from lumen.models.group_member import GroupMember
from lumen.models.lookups import key_by_uuid_or_404
from lumen.models.message import Message
from lumen.models.model_config import ModelConfig
from lumen.models.model_endpoint import ModelEndpoint
from lumen.models.model_stat import ModelStat
from lumen.models.request_log import RequestLog
from lumen.services.audit import record_audit, record_consent, record_key_created
from lumen.services.consent import fill_consent
from lumen.services.crypto import hash_api_key
from lumen.services.key_expiry import key_expires_at, key_ttl_choices, resolve_key_ttl, revoke_if_expired
from lumen.services.llm import bulk_model_access_info, get_model_access_status, get_pool_limit, model_notices
from lumen.services.stats_cutover import get_fold_state
from lumen.timeutils import as_utc_aware, as_utc_naive, utcnow

profile_bp = Blueprint("profile", __name__)


def _gravatar_url(email: str, size: int = 80) -> str:
    h = hashlib.md5((email or "").strip().lower().encode(), usedforsecurity=False).hexdigest()
    return f"https://www.gravatar.com/avatar/{h}?s={size}&d=mp"


def _entity_groups(eid: int) -> list:
    return db.session.execute(
        select(Group).join(GroupMember, Group.id == GroupMember.group_id)
        .where(GroupMember.entity_id == eid)
        .order_by(Group.name)
    ).scalars().all()


def _all_groups_for_picker() -> list[dict]:
    """Every group, for the Edit User dialog's group picker suggestions (id is the group's uuid)."""
    return [
        {"id": str(g.uuid), "name": g.name, "active": g.active, "auto_join": g.auto_join}
        for g in db.session.execute(select(Group).order_by(Group.name)).scalars().all()
    ]


def _memberships_by_entity(entity_ids: list[int]) -> dict[int, list[dict]]:
    """Each entity's groups as picker pills ({id, name, auto_join, is_owner}, id the group's uuid), keyed by entity id."""
    result: dict[int, list[dict]] = {}
    if not entity_ids:
        return result
    for eid, group, is_owner in db.session.execute(
        select(GroupMember.entity_id, Group, GroupMember.is_owner)
        .join(Group, Group.id == GroupMember.group_id)
        .where(GroupMember.entity_id.in_(entity_ids))
        .order_by(Group.name)
    ).all():
        result.setdefault(eid, []).append(
            {"id": str(group.uuid), "name": group.name, "auto_join": group.auto_join, "is_owner": is_owner}
        )
    return result


def _endpoint_status(eps: list) -> str:
    """Map a model's endpoints to a health status: down / degraded / ok."""
    healthy = sum(1 for e in eps if e.healthy)
    if not eps or healthy == 0:
        return "down"
    if healthy < len(eps):
        return "degraded"
    return "ok"


def _fetch_model_context(eid: int):
    """Fetch visible active models, their endpoints, and access/consent info once.

    Shared by _build_model_usage and _build_model_access_list so a profile page
    resolves model access and endpoints a single time instead of twice.
    """
    all_models = db.session.execute(
        select(ModelConfig).where(ModelConfig.active).order_by(ModelConfig.model_name)
    ).scalars().all()
    model_ids = [mc.id for mc in all_models]
    access_statuses, consent_map = bulk_model_access_info(eid, model_ids)
    all_models = [mc for mc in all_models if access_statuses.get(mc.id) != "blocked"]
    model_ids = [mc.id for mc in all_models]
    eps_by_model: dict = {}
    if model_ids:
        for ep in db.session.execute(
            select(ModelEndpoint).where(ModelEndpoint.model_config_id.in_(model_ids), ModelEndpoint.active.is_(True))
        ).scalars().all():
            eps_by_model.setdefault(ep.model_config_id, []).append(ep)
    return all_models, eps_by_model, access_statuses, consent_map


def _build_model_access_list(usage_by_model, all_models, eps_by_model, access_statuses, consent_map) -> list:
    """Merge access status, model health, and usage stats for every model."""
    result = []
    for mc in all_models:
        access_status = access_statuses.get(mc.id, "allowed")
        consented = (mc.id in consent_map) if access_status == "needs_ack" else None
        u = usage_by_model.get(mc.model_name, {})
        model_status = "disabled" if not mc.active else _endpoint_status(eps_by_model.get(mc.id, []))
        notice, early_notice = model_notices(mc) if access_status == "needs_ack" else (None, None)
        result.append({
            "model_name": mc.model_name,
            "model_url": url_for("models_page.detail", model_name=mc.model_name),
            "notice": notice,
            "early_notice": early_notice,
            "consent_at": consent_map.get(mc.id) if access_status == "needs_ack" else None,
            "access_status": access_status,
            "consented": consented,
            "model_status": model_status,
            "requests": u.get("requests", 0),
            "input_tokens": u.get("input_tokens", 0),
            "output_tokens": u.get("output_tokens", 0),
            "cost": u.get("cost", 0.0),
            "last_used_at": u.get("last_used_at"),
        })
    return result


def _fetch_chat_stats(eid: int):
    chat_agg = db.session.execute(
        select(
            func.sum(ModelStat.requests),
            func.sum(ModelStat.input_tokens),
            func.sum(ModelStat.output_tokens),
            func.sum(ModelStat.cost),
            func.max(ModelStat.last_used_at),
        ).filter_by(entity_id=eid, source="chat")
    ).one()
    # Lifetime conversations started, not a row count: the counter survives
    # deleting conversations and disabling storage.
    conversation_count = db.session.scalar(
        select(EntityStat.conversations).filter_by(entity_id=eid)
    ) or 0
    return chat_agg, conversation_count


def _fetch_model_usage_rows(eid: int):
    return db.session.execute(
        select(
            ModelStat.model_config_id,
            func.sum(ModelStat.requests),
            func.sum(ModelStat.input_tokens),
            func.sum(ModelStat.output_tokens),
            func.sum(ModelStat.cost),
            func.max(ModelStat.last_used_at),
        )
        .where(ModelStat.entity_id == eid)
        .group_by(ModelStat.model_config_id)
    ).all()


def _fetch_live_tail(eid: int, since):
    """The entity's request_logs from ``since`` on, per (model, source).

    Only rows billing left to the fold (``stats_deferred``) count: an unmarked
    row was bumped into the tables already, by an older pod or before the
    cutover. Each row is (model_config_id, source, requests, input_tokens,
    output_tokens, cost, last time as naive UTC).
    """
    rows = db.session.execute(
        select(
            RequestLog.model_config_id,
            RequestLog.source,
            func.count(),
            func.coalesce(func.sum(RequestLog.input_tokens), 0),
            func.coalesce(func.sum(RequestLog.output_tokens), 0),
            func.coalesce(func.sum(RequestLog.cost), 0),
            func.max(RequestLog.time),
        )
        .where(RequestLog.entity_id == eid, RequestLog.time >= as_utc_aware(since),
               RequestLog.stats_deferred.is_(True))
        .group_by(RequestLog.model_config_id, RequestLog.source)
    ).all()
    return [(*row[:6], as_utc_naive(row[6])) for row in rows]


def _add_usage(row, tail_rows):
    """``row`` (requests, input tokens, output tokens, cost, last used) plus ``tail_rows``."""
    requests, input_tokens, output_tokens, cost, last = (
        (row[0] or 0), (row[1] or 0), (row[2] or 0), (row[3] or 0),
        as_utc_naive(row[4]) if row[4] is not None else None,
    )
    for t in tail_rows:
        requests += t[2]
        input_tokens += t[3]
        output_tokens += t[4]
        cost += t[5]
        last = t[6] if last is None or t[6] > last else last
    return requests, input_tokens, output_tokens, cost, last


#: How often a live-tail read is repeated when a fold pass commits in the middle.
_LIVE_TAIL_ATTEMPTS = 3


def _read_with_live_tail(read_folded, read_tail):
    """``(read_folded(), read_tail(folded_until))``, read as one consistent view.

    The watermark is read before and after: a fold pass committing in between
    moves rows from the tail into the tables mid-read, so the tail would count
    them twice or not at all. Such a read is repeated, and the tail of a read
    that never validates is dropped: the folded tables alone (a few minutes
    behind) never double count. The tail is None before the stats cutover too,
    when billing keeps the tables exact.
    """
    folded = None
    for _ in range(_LIVE_TAIL_ATTEMPTS):
        since = get_fold_state().folded_until
        folded = read_folded()
        if since is None:
            return folded, None
        tail = read_tail(since)
        if get_fold_state().folded_until == since:
            return folded, tail
    return folded, None


def _fetch_usage(eid: int, live_tail: bool):
    """Chat stats, conversation count and per-model usage rows for ``eid``.

    With ``live_tail``, after the stats cutover, the entity's own request_logs
    since ``folded_until`` (not folded yet) are added on top of the folded
    tables, so the totals are exact rather than a few minutes behind.
    """
    def read_folded():
        return (*_fetch_chat_stats(eid), _fetch_model_usage_rows(eid))

    if not live_tail:
        return read_folded()
    (chat_agg, conversation_count, usage_rows), tail = _read_with_live_tail(
        read_folded, lambda since: _fetch_live_tail(eid, since),
    )
    if not tail:
        return chat_agg, conversation_count, usage_rows
    chat_agg = _add_usage(chat_agg, [t for t in tail if t[1] == "chat"])
    by_model = {r[0]: r[1:] for r in usage_rows}
    for mid in {t[0] for t in tail if t[0] is not None}:
        by_model[mid] = _add_usage(by_model.get(mid, (0, 0, 0, 0, None)), [t for t in tail if t[0] == mid])
    usage_rows = [(mid, *u) for mid, u in by_model.items()]
    return chat_agg, conversation_count, usage_rows


def _fetch_last_used_at(eid: int):
    """The entity's folded ``last_used_at`` (a column read, never a cached ORM row)."""
    return db.session.scalar(select(EntityStat.last_used_at).where(EntityStat.entity_id == eid))


def _build_model_usage(usage_rows, all_models, eps_by_model, access_statuses):
    active_ids = {mc.id for mc in all_models if mc.active}
    accessible_model_ids = {mid for mid in active_ids if access_statuses.get(mid) != "blocked"}

    usage_by_id = {r[0]: r for r in usage_rows}

    # all_models is already ordered by name; keep accessible-active models and any
    # model the entity has usage on (which may now be inactive).
    models_to_show_ids = accessible_model_ids | set(usage_by_id)
    all_relevant_models = [mc for mc in all_models if mc.id in models_to_show_ids]

    model_usage = []
    for mc in all_relevant_models:
        u = usage_by_id.get(mc.id)
        has_access = mc.id in accessible_model_ids
        status = "disabled" if not has_access else _endpoint_status(eps_by_model.get(mc.id, []))
        model_usage.append({
            "model_name": mc.model_name,
            "requests": int(u[1] or 0) if u else 0,
            "input_tokens": int(u[2] or 0) if u else 0,
            "output_tokens": int(u[3] or 0) if u else 0,
            "cost": float(u[4] or 0) if u else 0.0,
            "last_used_at": u[5] if u else None,
            "status": status,
            "disabled": status == "disabled",
        })

    total_tokens_used = sum((r[2] or 0) + (r[3] or 0) for r in usage_rows)
    total_cost = sum(float(r[4] or 0) for r in usage_rows)
    return model_usage, total_tokens_used, total_cost


def _build_coin_pool(eid: int):
    pool = get_pool_limit(eid)
    if pool is None:
        return None
    max_coins, refresh_coins, starting = pool
    balance = db.session.execute(select(EntityBalance).filter_by(entity_id=eid)).scalar_one_or_none()
    coins_left = float(balance.coins_left) if balance else starting
    last_refill_at = balance.last_refill_at if balance else None
    return {
        "coin_limit": max_coins,
        "coins_left": coins_left,
        "coins_per_hour": refresh_coins,
        "next_refill": (last_refill_at + timedelta(hours=1)) if (refresh_coins > 0 and last_refill_at) else None,
    }


def _build_project_list(eid: int) -> list:
    """Active project entities this user manages, with aggregated usage stats.

    Skips non-user entities (e.g. when _get_profile_data is called for a
    project via projects.detail), since projects don't manage other projects.
    """
    entity = db.session.get(Entity, eid)
    if entity is None or entity.entity_type != "user":
        return []
    projects = get_managed_projects(eid)
    if not projects:
        return []
    stat_rows = db.session.execute(
        select(
            EntityStat.entity_id.label("eid"),
            func.coalesce(EntityStat.requests, 0).label("requests"),
            func.coalesce(EntityStat.input_tokens + EntityStat.output_tokens, 0).label("tokens"),
            func.coalesce(EntityStat.cost, 0).label("cost"),
        ).where(EntityStat.entity_id.in_([p.id for p in projects]))
    ).all()
    stats = {r.eid: r for r in stat_rows}
    return [
        {
            "id": str(p.uuid),
            "name": p.name,
            "detail_url": url_for("projects.detail", sid=p.uuid),
            "requests": int(getattr(stats.get(p.id), "requests", 0)),
            "tokens": int(getattr(stats.get(p.id), "tokens", 0)),
            "cost": float(getattr(stats.get(p.id), "cost", 0)),
            "created_at": p.created_at,
        }
        for p in projects
    ]


def _get_profile_data(eid: int, live_tail: bool = False) -> dict:
    """Everything the profile page shows for ``eid``.

    ``live_tail`` adds the requests the stats fold has not reached yet to the
    chat stats and per-model usage; only the user's own /profile asks for it.
    """
    chat_agg, conversation_count, usage_rows = _fetch_usage(eid, live_tail)
    # One query per page view: the creator's and revoker's name/email ride along
    # via outer joins instead of per-key lookups when rendering the key table.
    revoker = aliased(Entity)
    key_rows = db.session.execute(
        select(APIKey, Entity.name.label("creator_name"), Entity.email.label("creator_email"),
               revoker.name.label("revoker_name"), revoker.email.label("revoker_email"))
        .outerjoin(Entity, APIKey.created_by_entity_id == Entity.id)
        .outerjoin(revoker, APIKey.revoked_by_entity_id == revoker.id)
        .filter(APIKey.entity_id == eid)
        .order_by(APIKey.created_at)
    ).all()
    api_keys = [row[0] for row in key_rows]
    key_creators = {
        key.id: ("Unknown" if key.created_by_entity_id is None
                 else creator_name or creator_email or "Unknown")
        for key, creator_name, creator_email, _, _ in key_rows
    }
    # None when nobody is recorded (legacy keys, OAuth replay, deleted revoker).
    key_revokers = {
        key.id: (None if key.revoked_by_entity_id is None else revoker_name or revoker_email)
        for key, _, _, revoker_name, revoker_email in key_rows
    }
    # Fetch model context once and build both the usage list and the access list from it.
    all_models, eps_by_model, access_statuses, consent_map = _fetch_model_context(eid)
    model_usage, total_tokens_used, total_cost = _build_model_usage(usage_rows, all_models, eps_by_model, access_statuses)
    usage_by_model = {u["model_name"]: u for u in model_usage}
    model_access_list = _build_model_access_list(usage_by_model, all_models, eps_by_model, access_statuses, consent_map)
    coin_pool = _build_coin_pool(eid)
    project_list = _build_project_list(eid)
    return {
        "chat_agg": chat_agg,
        "conversation_count": conversation_count,
        "api_keys": api_keys,
        "key_creators": key_creators,
        "key_revokers": key_revokers,
        "model_usage": model_usage,
        "model_access_list": model_access_list,
        "coin_pool": coin_pool,
        "project_list": project_list,
        "status": {"total_tokens_used": total_tokens_used, "total_cost": total_cost},
        # The per-model rows behind status and model_usage, for profile_json's totals.
        "usage_rows": usage_rows,
    }


@profile_bp.route("/profile")
@login_required
def index():
    entity_id = g.entity_id
    data = _get_profile_data(entity_id, live_tail=True)

    profile_entity = db.session.get(Entity, entity_id)
    # The user's own limit row (not an inherited group/default pool), used to
    # prefill the admin edit dialog without materializing inherited values.
    user_limit = db.session.execute(
        select(EntityLimit).filter_by(entity_id=entity_id)
    ).scalar_one_or_none()
    # Group picker data for the admin-only Edit User dialog.
    admin = _is_admin(profile_entity)
    return render_template(
        "profile.html", **data,
        profile_entity=profile_entity,
        gravatar_url=_gravatar_url(profile_entity.email if profile_entity else "", size=230),
        profile_groups=_entity_groups(entity_id),
        admin_eligible=is_admin_eligible(profile_entity),
        admin_mode=bool(session.get("admin_mode")),
        user_limit=user_limit,
        all_groups=_all_groups_for_picker() if admin else [],
        user_memberships=_memberships_by_entity([entity_id]).get(entity_id, []) if admin else [],
        key_ttl_choices=key_ttl_choices(),
        key_ttl_choice_sets={t: key_ttl_choices(key_type=t) for t in KEY_TYPES},
    )


@profile_bp.route("/profile/project/<uuid:sid>")
@login_required
def project_profile_page(sid):
    return redirect(url_for("projects.detail", sid=sid), HTTPStatus.MOVED_PERMANENTLY)


def requested_key_type(value):
    """The key type a create/generate request asks for: (type, None) or (None, error response).

    No type gives a normal key. An unknown type gets 400; an admin or
    monitoring key needs an admin with admin mode on, otherwise 403.
    """
    if value is None or value == "":
        return KEY_TYPE_NORMAL, None
    if value not in KEY_TYPES:
        return None, (jsonify({"error": "Invalid key type"}), HTTPStatus.BAD_REQUEST)
    if value != KEY_TYPE_NORMAL and not _is_admin(g.entity):
        return None, (jsonify({"error": "Only admins in admin mode can create this key type"}), HTTPStatus.FORBIDDEN)
    return value, None


def _reserved_prefix(key: str) -> bool:
    """True when ``key`` starts with the prefix of an admin or monitoring key."""
    return any(key.startswith(p) for t, p in KEY_PREFIXES.items() if t != KEY_TYPE_NORMAL)


@profile_bp.route("/profile/keys/generate")
@login_required
def generate_key():
    key_type, error = requested_key_type(request.args.get("type"))
    if error:
        return error
    key = KEY_PREFIXES[key_type] + secrets.token_urlsafe(32)
    # A random normal key could (very rarely) look like an admin or monitoring one.
    while key_type == KEY_TYPE_NORMAL and _reserved_prefix(key):  # pragma: no cover - probability ~1.5e-11 for random token_urlsafe(32)
        key = KEY_PREFIXES[key_type] + secrets.token_urlsafe(32)
    return jsonify({"key": key})


_CLIENT_KEY_RE = re.compile(r"sk_[A-Za-z0-9_-]{32,}")


def _new_key_fields(key: str, key_type: str = KEY_TYPE_NORMAL):
    """Validate a client-supplied raw key of ``key_type`` for create/rotate.

    Returns ({"key_hash", "key_hint"}, None) on success, or (None, error response).
    """
    # Same shape as /profile/keys/generate mints, so a client cannot pick a
    # trivially guessable secret.
    if not _CLIENT_KEY_RE.fullmatch(key):
        return None, (jsonify({"error": "Invalid key"}), HTTPStatus.BAD_REQUEST)
    # The prefix must match the type, so a key never looks like another type.
    if not key.startswith(KEY_PREFIXES[key_type]) or (key_type == KEY_TYPE_NORMAL and _reserved_prefix(key)):
        return None, (jsonify({"error": "Key prefix does not match the key type"}), HTTPStatus.BAD_REQUEST)

    fields = key_secret_fields(key, key_type)
    if db.session.execute(select(APIKey).filter_by(key_hash=fields["key_hash"])).scalar_one_or_none():
        return None, (jsonify({"error": "Key already exists"}), HTTPStatus.CONFLICT)

    return fields, None


def key_secret_fields(key: str, key_type: str = KEY_TYPE_NORMAL) -> dict:
    """The stored columns for a raw key: its hash and the hint shown in the UI.

    The hint keeps the type's whole prefix plus four characters, so an admin
    or monitoring key is recognisable (``sk_admin_abcd...wxyz``).
    """
    head = len(KEY_PREFIXES[key_type]) + 4
    return {"key_hash": hash_api_key(key), "key_hint": f"{key[:head]}...{key[-4:]}"}


def set_key_secret(api_key_id: int, key: str, key_type: str = KEY_TYPE_NORMAL, **values) -> bool:
    """Replace an active key's secret in place, keeping its id, name and usage stats.

    Guarded on the key still being active, so a concurrent revoke wins. Extra
    column values are set in the same update. Returns False when no active key
    was updated. Does not commit; raises IntegrityError if the secret is taken.
    """
    result = db.session.execute(
        update(APIKey)
        .where(APIKey.id == api_key_id, APIKey.revoked_at.is_(None))
        .values(**key_secret_fields(key, key_type), **values)
    )
    return result.rowcount > 0


def _requested_key_expiry(data: dict, key_type: str = KEY_TYPE_NORMAL):
    """expires_at for a new key of ``key_type`` from the request's optional ``ttl`` (seconds).

    Returns (expires_at, None), or (None, error response) when the ttl is not
    allowed for the type (see resolve_key_ttl). No ttl gives the type's default.
    """
    try:
        ttl = resolve_key_ttl(data.get("ttl"), key_type)
    except ValueError as e:
        return None, (jsonify({"error": str(e)}), HTTPStatus.BAD_REQUEST)
    return key_expires_at(ttl), None


def _created_key_response(api_key: APIKey, key: str):
    """201 response for a newly created key, with its expiry (null = never)."""
    expires_at = api_key.expires_at.strftime("%Y-%m-%dT%H:%M:%SZ") if api_key.expires_at else None
    return jsonify({"id": str(api_key.uuid), "name": api_key.name, "key": key, "expires_at": expires_at}), HTTPStatus.CREATED


def rotate_key_secret(api_key: APIKey):
    """Replace api_key's secret with the request's key, keeping usage stats and type. Commits.

    The new key's prefix must match the key's type, and an admin or monitoring
    key can only be rotated by an admin in admin mode, as when it is created.
    """
    if api_key.key_type != KEY_TYPE_NORMAL and not _is_admin(g.entity):
        return jsonify({"error": "Only admins in admin mode can rotate this key type"}), HTTPStatus.FORBIDDEN
    if api_key.revoked_at is not None or revoke_if_expired(api_key):
        return jsonify({"error": "Key is revoked"}), HTTPStatus.CONFLICT

    data = request.get_json()
    key = data.get("key") if isinstance(data, dict) else None
    if not isinstance(key, str):
        return jsonify({"error": "Invalid key"}), HTTPStatus.BAD_REQUEST

    key = key.strip()
    _, error = _new_key_fields(key, api_key.key_type)
    if error:
        return error

    try:
        updated = set_key_secret(api_key.id, key, api_key.key_type)
        if updated:
            record_audit(api_key, "rotated")
        db.session.commit()
    except IntegrityError:
        # A concurrent create/rotate committed the same secret after the duplicate check.
        db.session.rollback()
        return jsonify({"error": "Key already exists"}), HTTPStatus.CONFLICT
    if not updated:
        return jsonify({"error": "Key is revoked"}), HTTPStatus.CONFLICT
    return jsonify({"id": str(api_key.uuid), "name": api_key.name, "key": key}), HTTPStatus.OK


def _key_expiry_state(api_key_id: int):
    """The key's ``(revoked_at, expires_at)`` as committed now, for set_key_ttl's compare-and-set."""
    return db.session.execute(
        select(APIKey.revoked_at, APIKey.expires_at).where(APIKey.id == api_key_id)
    ).one()


def set_key_ttl(api_key: APIKey):
    """Set api_key's expiry to now + the request's ``ttl`` (seconds; 0 = never). Commits.

    A revoked or overdue key gets 409; a ttl not allowed for the key's type
    (see resolve_key_ttl) gets 400. The expiry of an admin or monitoring key
    can only be changed by an admin in admin mode, as when it is created.
    """
    if api_key.key_type != KEY_TYPE_NORMAL and not _is_admin(g.entity):
        return jsonify({"error": "Only admins in admin mode can change this key type"}), HTTPStatus.FORBIDDEN
    if api_key.revoked_at is not None or revoke_if_expired(api_key):
        return jsonify({"error": "Key is revoked"}), HTTPStatus.CONFLICT

    data = request.get_json(silent=True)
    if not isinstance(data, dict) or data.get("ttl") is None:
        return jsonify({"error": "ttl is required"}), HTTPStatus.BAD_REQUEST
    try:
        expires_at = key_expires_at(resolve_key_ttl(data["ttl"], api_key.key_type))
    except ValueError as e:
        return jsonify({"error": str(e)}), HTTPStatus.BAD_REQUEST

    # Compare-and-set on the expiry this request read, guarded on revoked_at so a
    # concurrent revoke or the expirer wins. A concurrent TTL change that commits
    # first makes the update match nothing; read again and retry from its value, so
    # the audit row's old value is the one actually replaced, and a second identical
    # reset records nothing. Each retry follows another writer's commit, so it ends.
    while True:
        current = _key_expiry_state(api_key.id)
        if current.revoked_at is not None or current.expires_at == expires_at:
            break
        # "= NULL" is never true in SQL, so a key with no expiry is matched with IS NULL.
        same_expiry = (APIKey.expires_at.is_(None) if current.expires_at is None
                       else APIKey.expires_at == current.expires_at)
        if db.session.execute(
            update(APIKey)
            .where(APIKey.id == api_key.id, APIKey.revoked_at.is_(None), same_expiry)
            .values(expires_at=expires_at)
        ).rowcount:
            record_audit(api_key, "expires_at", current.expires_at, expires_at)
            break
    db.session.commit()
    if current.revoked_at is not None:
        return jsonify({"error": "Key is revoked"}), HTTPStatus.CONFLICT
    expires = expires_at.strftime("%Y-%m-%dT%H:%M:%SZ") if expires_at else None
    return jsonify({"id": str(api_key.uuid), "name": api_key.name, "expires_at": expires}), HTTPStatus.OK


@profile_bp.route("/profile/keys", methods=["POST"])
@login_required
def create_key():
    entity_id = g.entity_id
    data = request.get_json() or {}
    name = (data.get("name") or "").strip()
    key = (data.get("key") or "").strip()

    key_type, error = requested_key_type(data.get("type"))
    if error:
        return error
    expires_at, error = _requested_key_expiry(data, key_type)
    if error:
        return error
    fields, error = _new_key_fields(key, key_type)
    if error:
        return error

    api_key = APIKey(
        entity_id=entity_id,
        created_by_entity_id=entity_id,
        name=name or "Unnamed Key",
        expires_at=expires_at,
        key_type=key_type,
        **fields,
    )
    db.session.add(api_key)
    db.session.flush()
    record_key_created(api_key, g.entity)
    db.session.commit()

    return _created_key_response(api_key, key)


@profile_bp.route("/profile/keys/<uuid:kid>", methods=["DELETE"])
@login_required
def delete_key_removed(kid):
    # Keys are revoked, not deleted; answer the old URL with 405 instead of 404.
    return jsonify({"error": "Use POST /profile/keys/<id>/revoke"}), HTTPStatus.METHOD_NOT_ALLOWED


@profile_bp.route("/profile/keys/<uuid:kid>/revoke", methods=["POST"])
@login_required
def revoke_key(kid):
    entity_id = g.entity_id
    api_key = key_by_uuid_or_404(kid)

    if api_key.entity_id != entity_id:
        return jsonify({"error": "Forbidden"}), HTTPStatus.FORBIDDEN

    revoke_key_once(api_key, entity_id)
    db.session.commit()
    return "", HTTPStatus.NO_CONTENT


@profile_bp.route("/profile/keys/<uuid:kid>/rotate", methods=["POST"])
@login_required
def rotate_key(kid):
    entity_id = g.entity_id
    api_key = key_by_uuid_or_404(kid)

    if api_key.entity_id != entity_id:
        return jsonify({"error": "Forbidden"}), HTTPStatus.FORBIDDEN

    return rotate_key_secret(api_key)


@profile_bp.route("/profile/keys/<uuid:kid>/ttl", methods=["POST"])
@login_required
def edit_key_ttl(kid):
    entity_id = g.entity_id
    api_key = key_by_uuid_or_404(kid)

    if api_key.entity_id != entity_id:
        return jsonify({"error": "Forbidden"}), HTTPStatus.FORBIDDEN

    return set_key_ttl(api_key)


def revoke_key_once(api_key: APIKey, revoked_by_id: int) -> bool:
    """Revoke ``api_key`` now unless it is already revoked, and record it. Does not commit.

    Guarded on revoked_at in SQL, so of two concurrent revokes only the first writes,
    keeps its time and revoker, and gets the audit row. Returns True when this call
    revoked the key.
    """
    now = utcnow()
    revoked = db.session.execute(
        update(APIKey)
        .where(APIKey.id == api_key.id, APIKey.revoked_at.is_(None))
        .values(revoked_at=now, revoked_by_entity_id=revoked_by_id)
    ).rowcount
    if revoked:
        record_audit(api_key, "revoked_at", None, now)
    return bool(revoked)


def _purge_conversations(entity_id: int) -> int:
    """Delete all conversations (and their messages) for an entity. Caller commits."""
    db.session.execute(delete(Message).where(
        Message.conversation_id.in_(select(Conversation.id).where(Conversation.entity_id == entity_id))
    ))
    result = db.session.execute(delete(Conversation).where(Conversation.entity_id == entity_id))
    return result.rowcount


@profile_bp.route("/profile/conversations", methods=["DELETE"])
@login_required
def purge_conversations():
    deleted = _purge_conversations(g.entity_id)
    # The count is what this DELETE removed, so a concurrent purge records only its own share.
    if deleted:
        record_audit(g.entity, "conversations", deleted, 0)
    db.session.commit()
    return jsonify({"deleted": deleted})


@profile_bp.route("/profile/settings/store-conversations", methods=["POST"])
@login_required
def set_store_conversations():
    data = request.get_json() or {}
    enabled = data.get("enabled")
    if not isinstance(enabled, bool):
        return jsonify({"error": "'enabled' must be a boolean"}), HTTPStatus.BAD_REQUEST

    # Set in SQL only where the flag differs, so of two concurrent identical toggles only
    # the one that changed it records the change.
    changed = db.session.execute(
        update(Entity).where(Entity.id == g.entity_id, Entity.store_conversations.is_not(enabled))
        .values(store_conversations=enabled)
    ).rowcount
    deleted = 0 if enabled else _purge_conversations(g.entity_id)
    if changed:
        note = f"{deleted} conversation{'' if deleted == 1 else 's'} deleted" if deleted else None
        record_audit(g.entity, "store_conversations", not enabled, enabled, note=note)
    elif deleted:
        # Storing was already off, but a chat stream that started while it was on
        # saved a conversation after the switch; this repeat disable deleted it.
        record_audit(g.entity, "conversations", deleted, 0)
    db.session.commit()
    return jsonify({"store_conversations": enabled, "deleted": deleted})


@profile_bp.route("/profile/settings/admin-mode", methods=["POST"])
@login_required
def set_admin_mode():
    entity = db.session.get(Entity, g.entity_id)
    if not is_admin_eligible(entity):
        return jsonify({"error": "Forbidden"}), HTTPStatus.FORBIDDEN

    data = request.get_json() or {}
    enabled = data.get("enabled")
    if not isinstance(enabled, bool):
        return jsonify({"error": "'enabled' must be a boolean"}), HTTPStatus.BAD_REQUEST

    session["admin_mode"] = enabled
    # The nav cache stores is_admin; drop it so the header re-renders with the new mode.
    session.pop("_nav", None)
    return jsonify({"admin_mode": enabled})


@profile_bp.route("/profile/consent/<path:model_name>", methods=["POST"])
@login_required
def user_consent(model_name):
    entity_id = g.entity_id
    config = db.first_or_404(select(ModelConfig).where(ModelConfig.model_name == model_name, ModelConfig.active))

    access_status = get_model_access_status(entity_id, config.id)
    if access_status == "blocked":
        abort(HTTPStatus.NOT_FOUND)
    if access_status != "needs_ack":
        return jsonify({"error": "Model does not require acknowledgement for this user"}), HTTPStatus.BAD_REQUEST

    # Each missing timestamp is set by one transaction only, so a concurrent repeat records nothing.
    _, changes = fill_consent(entity_id, config)
    record_consent(g.entity, config.model_name, changes, "web")
    db.session.commit()

    return jsonify({"ok": True}), HTTPStatus.OK


# ---------------------------------------------------------------------------
# Usage / Analytics
# ---------------------------------------------------------------------------

_USAGE_PERIODS = {
    "week":  {"offset": timedelta(days=7),   "bucket": "1 day",   "trunc": "day"},
    "month": {"offset": timedelta(days=30),  "bucket": "1 day",   "trunc": "day"},
    "year":  {"offset": timedelta(days=365), "bucket": "1 week",  "trunc": "week"},
    "all":   {"offset": None,                "bucket": "1 month", "trunc": "month"},
}
_VALID_BUCKETS = frozenset(cfg["bucket"] for cfg in _USAGE_PERIODS.values())
_VALID_TRUNC   = frozenset(cfg["trunc"]  for cfg in _USAGE_PERIODS.values())


def _usage_period_start(period_str):
    """Start of the window, floored to the hour, or to the UTC day for ``year``.

    The alignment is load-bearing, not cosmetic. Every aggregate this module
    reads buckets by ``time_bucket(width, time)``, the bucket's start: one hour
    for ``request_counts_hourly_by_entity``, ``request_counts_hourly`` and
    ``request_counts_hourly_total``, one day for ``request_counts_daily`` and
    ``request_counts_daily_by_entity``. On an unaligned start ``bucket >= :start``
    and the raw ``time >= :start`` are not the same predicate — a request at
    09:45 has ``bucket = 09:00``, so with ``start = 09:30`` the raw rows count it
    and the aggregate drops it, along with everything else in the window's first
    partial bucket. Flooring to the widest bucket a period reads makes the two
    predicates identical, because for a width-aligned ``S``,
    ``time_bucket(width, time) >= S`` is true exactly when ``time >= S``.

    ``year`` is floored to the UTC day because both its arms read a daily view:
    ``request_counts_daily`` org-wide, ``request_counts_daily_by_entity``
    per entity. The per-entity heatmap reads the hourly entity aggregate but gets
    the same start, so every chart on the page shows the same window. ``all``
    has no start.

    The cost is that a window can reach up to 59 minutes (a day, for ``year``)
    further back than its name suggests. That is invisible at the page's bucket
    widths (1 day / 1 week / 1 month) and is the same widening for every chart
    on the page, per-entity and org-wide alike, which is the point.
    """
    cfg = _USAGE_PERIODS.get(period_str, _USAGE_PERIODS["week"])
    if cfg["offset"] is None:
        return None
    start = (datetime.now(timezone.utc) - cfg["offset"]).replace(
        minute=0, second=0, microsecond=0
    )
    if period_str == "year":
        start = start.replace(hour=0)
    return start


def _org_usage_view(period_str):
    """The org-wide aggregate the summary, requests, tokens and models charts read.

    ``year`` and ``all`` read ``request_counts_daily``: their chart buckets (1
    week, 1 month) are whole UTC days, so re-bucketing daily rows gives the same
    series as hourly rows at a 24th of the rows. ``week`` and ``month`` read
    ``request_counts_hourly``, whose start is only hour-aligned. The heatmap
    does not use this: it needs the hour of day but no model or source, so for
    every period it reads ``request_counts_hourly_total``, the hourly view
    summed over models and sources.
    """
    if period_str in ("year", "all"):
        return "request_counts_daily"
    return "request_counts_hourly"


def _entity_usage_view(period_str):
    """The per-entity aggregate the summary, requests, tokens and models charts read.

    The per-entity twin of ``_org_usage_view``: ``year`` and ``all`` read
    ``request_counts_daily_by_entity``, ``week`` and ``month`` read
    ``request_counts_hourly_by_entity``. The per-entity heatmap does not use
    this: it needs the hour of day, so it always reads the hourly entity view.
    """
    if period_str in ("year", "all"):
        return "request_counts_daily_by_entity"
    return "request_counts_hourly_by_entity"


def _usage_period_bucket(period_str):
    cfg = _USAGE_PERIODS.get(period_str, _USAGE_PERIODS["week"])
    return cfg["bucket"], cfg["trunc"]


def _usage_entity_id():
    """Return entity_id to filter by.

    Non-admins always see their own data (backend enforcement).
    Admins: entity param (a user or project uuid) > mine=1 param > None (all
    users). A malformed or unknown entity uuid is a 404, not a silent fallback
    to all users.
    """
    entity = db.session.get(Entity, g.entity_id)
    if not _is_admin(entity):
        return g.entity_id
    public_id = request.args.get("entity")
    if public_id:
        try:
            u = UUID(public_id)
        except ValueError:
            abort(HTTPStatus.NOT_FOUND)
        return db.first_or_404(select(Entity.id).where(Entity.uuid == u))
    if request.args.get("mine") == "1":
        return g.get("entity_id")
    return None


# --- Per-entity usage source -------------------------------------------------
#
# The five per-entity /usage queries below read only the per-entity continuous
# aggregates: ``request_counts_daily_by_entity`` for the summary, requests,
# tokens and models charts over ``year`` and ``all`` (``_entity_usage_view``),
# ``request_counts_hourly_by_entity`` for the other periods and for the heatmap
# over every period. History older than a refresh policy's ``start_offset`` is
# visible through a view only once ``flask upgrade`` or
# ``flask backfill-aggregate`` has materialised it (``flask check-aggregate``
# reports whether it has); per-user charts no longer fall back to raw
# ``request_logs``.


# ``request_logs.entity_id`` is now ON DELETE RESTRICT, so an entity with raw
# rows can no longer be deleted. It used to be SET NULL: an entity deleted then
# had its raw rows nulled, but the aggregate materialised the id at refresh time
# and never re-evaluates the foreign key, so it keeps that entity's groups for
# as long as the view lives. Every per-entity query carries this clause so such
# a deleted entity answers with nothing, the same as its raw rows do, rather
# than with whatever history happened to be materialised before the delete.
# For an entity that still exists it is one primary-key probe, evaluated once.
_ENTITY_STILL_EXISTS = " AND EXISTS (SELECT 1 FROM entities WHERE id = :eid)"


# --- /v1/me ------------------------------------------------------------------

_MONTH_RE = re.compile(r"(\d{4})-(\d{2})")


def _month_period(value):
    """``(name, start, end)`` of the UTC calendar month ``value`` (``YYYY-MM``).

    ``None`` is the current UTC month. ``start`` and ``end`` are aware UTC
    datetimes, ``[1st 00:00, 1st of the next month 00:00)``. Anything else
    raises ValueError.
    """
    if value is None:
        now = utcnow()
        year, month = now.year, now.month
    else:
        m = _MONTH_RE.fullmatch(value)
        if not m:
            raise ValueError(value)
        year, month = int(m[1]), int(m[2])
    # datetime() raises ValueError for month 0 or 13, year 0 and a 9999-12 end.
    start = datetime(year, month, 1, tzinfo=timezone.utc)
    end = datetime(year + month // 12, month % 12 + 1, 1, tzinfo=timezone.utc)
    return f"{year:04d}-{month:02d}", start, end


def _fetch_month_usage_rows(eid: int, start, end):
    """Per-model usage rows of ``eid`` in ``[start, end)``, shaped like ``_fetch_model_usage_rows``.

    Reads ``request_counts_hourly_by_entity`` (PostgreSQL only). The month's
    boundaries are hour-aligned, so ``bucket >= :start AND bucket < :end``
    selects exactly the raw rows with ``start <= time < end``; the view is
    real-time, so the current hour is included. Older months are there once
    ``flask upgrade`` has backfilled them. No last-used time (None).
    """
    return db.session.execute(text(
        "SELECT model_config_id, COALESCE(SUM(requests), 0), COALESCE(SUM(input_tokens), 0), "
        "COALESCE(SUM(output_tokens), 0), COALESCE(SUM(cost), 0), NULL "
        "FROM request_counts_hourly_by_entity "
        "WHERE entity_id = :eid AND bucket >= :start AND bucket < :end" + _ENTITY_STILL_EXISTS +
        " GROUP BY model_config_id"
    ), {"eid": eid, "start": start, "end": end}).all()


def _iso(dt):
    """A datetime as ISO-8601 UTC with a trailing ``Z``; None stays None."""
    return None if dt is None else as_utc_naive(dt).isoformat() + "Z"


def _usage_totals(usage_rows) -> dict:
    input_tokens = sum(int(r[2] or 0) for r in usage_rows)
    output_tokens = sum(int(r[3] or 0) for r in usage_rows)
    return {
        "requests": sum(int(r[1] or 0) for r in usage_rows),
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": input_tokens + output_tokens,
        "cost": sum(float(r[4] or 0) for r in usage_rows),
    }


def profile_json(entity: Entity, period=None, session_admin_mode=None) -> dict:
    """The ``/v1/me`` body: ``entity``'s profile, with usage for ``period``.

    ``period`` is ``"YYYY-MM"`` (a UTC calendar month), ``None`` (the current
    one) or ``"all"`` (lifetime, the figures ``/profile`` shows); anything else
    raises ValueError. A month needs PostgreSQL: elsewhere its ``model_usage``
    and ``totals`` are None and ``usage_available`` is false. Every lifetime
    counter sits under a ``lifetime`` key. ``session_admin_mode`` is the
    session's admin mode, reported for admin-eligible users on session calls;
    leave it None for a key call.
    """
    eid = entity.id
    if period == "all":
        period_obj = {"name": "all", "start": None, "end": None, "usage_available": True}
    else:
        name, start, end = _month_period(period)
        period_obj = {"name": name, "start": _iso(start), "end": _iso(end),
                      "usage_available": db.engine.dialect.name == "postgresql"}

    data = _get_profile_data(eid, live_tail=True)
    if period == "all":
        usage_rows, model_usage = data["usage_rows"], data["model_usage"]
    elif period_obj["usage_available"]:
        usage_rows = _fetch_month_usage_rows(eid, start, end)
        all_models, eps_by_model, access_statuses, _ = _fetch_model_context(eid)
        model_usage, _, _ = _build_model_usage(usage_rows, all_models, eps_by_model, access_statuses)
    else:
        usage_rows = model_usage = None

    admin_eligible = is_admin_eligible(entity)
    user = {
        "id": str(entity.uuid),
        "name": entity.name,
        "email": entity.email,
        "active": entity.active,
        "store_conversations": entity.store_conversations,
        "gravatar_url": _gravatar_url(entity.email or "", size=230),
        "groups": [g.name for g in _entity_groups(eid)],
        "admin_eligible": admin_eligible,
    }
    if session_admin_mode is not None and admin_eligible:
        user["admin_mode"] = bool(session_admin_mode)

    coin_pool = data["coin_pool"]
    chat_agg = data["chat_agg"]
    return {
        "user": user,
        "period": period_obj,
        "totals": None if usage_rows is None else _usage_totals(usage_rows),
        "model_usage": None if model_usage is None else [
            {
                "model_name": u["model_name"],
                "requests": u["requests"],
                "input_tokens": u["input_tokens"],
                "output_tokens": u["output_tokens"],
                "total_tokens": u["input_tokens"] + u["output_tokens"],
                "cost": u["cost"],
                "status": u["status"],
            }
            for u in model_usage
        ],
        "model_access": [
            {
                "model_name": row["model_name"],
                "model_url": row["model_url"],
                "access_status": row["access_status"],
                "consented": row["consented"],
                "consent_at": _iso(row["consent_at"]),
                "notice": row["notice"],
                "early_notice": row["early_notice"],
                "model_status": row["model_status"],
                "lifetime": {"last_used_at": _iso(row["last_used_at"])},
            }
            for row in data["model_access_list"]
        ],
        "coin_pool": None if coin_pool is None else {
            "coin_limit": coin_pool["coin_limit"],
            "coins_left": coin_pool["coins_left"],
            "coins_per_hour": coin_pool["coins_per_hour"],
            "next_refill": _iso(coin_pool["next_refill"]),
        },
        "projects": [
            {
                "id": p["id"],
                "name": p["name"],
                "detail_url": p["detail_url"],
                "created_at": _iso(p["created_at"]),
                "lifetime": {"requests": p["requests"], "tokens": p["tokens"], "cost": p["cost"]},
            }
            for p in data["project_list"]
        ],
        "api_keys": [
            {
                "id": str(k.uuid),
                "name": k.name,
                "key_hint": k.key_hint,
                "key_type": k.key_type,
                "created_at": _iso(k.created_at),
                "last_used_at": _iso(k.last_used_at),
                "expires_at": _iso(k.expires_at),
                "revoked_at": _iso(k.revoked_at),
                "created_by": data["key_creators"].get(k.id),
                "revoked_by": data["key_revokers"].get(k.id),
                "client_id": k.client_id,
                "requested_by": k.requested_by,
                "lifetime": {
                    "requests": k.requests or 0,
                    "input_tokens": k.input_tokens or 0,
                    "output_tokens": k.output_tokens or 0,
                    "total_tokens": (k.input_tokens or 0) + (k.output_tokens or 0),
                    "cost": float(k.cost or 0),
                },
            }
            for k in data["api_keys"]
        ],
        "lifetime": {
            "conversation_count": int(data["conversation_count"]),
            "chat": {
                "requests": int(chat_agg[0] or 0),
                "input_tokens": int(chat_agg[1] or 0),
                "output_tokens": int(chat_agg[2] or 0),
                "cost": float(chat_agg[3] or 0),
                "last_used_at": _iso(chat_agg[4]),
            },
        },
    }


@profile_bp.route("/usage")
@login_required
def usage():
    return render_template("usage.html")


@profile_bp.route("/api/usage/summary")
@login_required
def usage_summary():
    if db.engine.dialect.name != "postgresql":
        return jsonify({"requests": 0, "tokens": 0, "cost": 0.0, "new_users": 0, "last_active": None})
    period = request.args.get("period", "week")
    start = _usage_period_start(period)
    eid = _usage_entity_id()
    view = _org_usage_view(period)
    entity_view = _entity_usage_view(period)

    if eid:
        params = {"eid": eid}
        where = "WHERE entity_id = :eid" + _ENTITY_STILL_EXISTS
        if start is not None:
            params["start"] = start
            where += " AND bucket >= :start"
        # `bucket >= :start` selects exactly the raw rows with `time >= :start`
        # only because ``_usage_period_start`` floors to the hour (the day for year).
        agg_sql = f"""
            SELECT
                COALESCE(SUM(requests), 0),
                COALESCE(SUM(input_tokens + output_tokens), 0),
                COALESCE(SUM(cost), 0.0)
            FROM {entity_view}
            {where}
        """
        row = db.session.execute(text(agg_sql), params).one()
        # The folded value only: /usage reads no request_logs (see #167).
        last_used_at = _fetch_last_used_at(eid)
        last_active = last_used_at.isoformat() + "Z" if last_used_at else None
        new_users = 0
    elif start is not None:
        row = db.session.execute(text(f"""
            SELECT
                COALESCE(SUM(requests), 0),
                COALESCE(SUM(input_tokens + output_tokens), 0),
                COALESCE(SUM(cost), 0.0)
            FROM {view}
            WHERE bucket >= :start
        """), {"start": start}).one()
        new_users = db.session.scalar(
            select(func.count(Entity.id)).where(
                Entity.entity_type == "user",
                Entity.created_at >= start,
            )
        )
        last_active = None
    else:
        row = db.session.execute(text(f"""
            SELECT
                COALESCE(SUM(requests), 0),
                COALESCE(SUM(input_tokens + output_tokens), 0),
                COALESCE(SUM(cost), 0.0)
            FROM {view}
        """)).one()
        new_users = db.session.scalar(
            select(func.count(Entity.id)).where(Entity.entity_type == "user")
        )
        last_active = None

    return jsonify({
        "requests": int(row[0]),
        "tokens": int(row[1]),
        "cost": float(row[2]),
        "new_users": int(new_users),
        "last_active": last_active,
    })


@profile_bp.route("/api/usage/users/new")
@login_required
def usage_users_new():
    if db.engine.dialect.name != "postgresql":
        return jsonify([])
    period = request.args.get("period", "week")
    if period not in _USAGE_PERIODS:
        abort(HTTPStatus.BAD_REQUEST)
    start = _usage_period_start(period)
    _, trunc = _usage_period_bucket(period)
    if trunc not in _VALID_TRUNC:
        abort(HTTPStatus.BAD_REQUEST)

    if start is not None:
        rows = db.session.execute(text("""
            SELECT date_trunc(:trunc, created_at) AS period, COUNT(*) AS count
            FROM entities
            WHERE entity_type = 'user' AND created_at >= :start
            GROUP BY 1 ORDER BY 1
        """), {"trunc": trunc, "start": start}).all()
    else:
        rows = db.session.execute(text("""
            SELECT date_trunc(:trunc, created_at) AS period, COUNT(*) AS count
            FROM entities
            WHERE entity_type = 'user'
            GROUP BY 1 ORDER BY 1
        """), {"trunc": trunc}).all()

    return jsonify([{"period": r[0].isoformat(), "count": int(r[1])} for r in rows])


@profile_bp.route("/api/usage/users/cumulative")
@login_required
def usage_users_cumulative():
    if db.engine.dialect.name != "postgresql":
        return jsonify([])
    period = request.args.get("period", "week")
    if period not in _USAGE_PERIODS:
        abort(HTTPStatus.BAD_REQUEST)
    start = _usage_period_start(period)
    _, trunc = _usage_period_bucket(period)
    if trunc not in _VALID_TRUNC:
        abort(HTTPStatus.BAD_REQUEST)

    if start is not None:
        rows = db.session.execute(text("""
            WITH baseline AS (
                SELECT COUNT(*) AS prior
                FROM entities
                WHERE entity_type = 'user' AND created_at < :start
            ),
            buckets AS (
                SELECT date_trunc(:trunc, created_at) AS period, COUNT(*) AS new_count
                FROM entities
                WHERE entity_type = 'user' AND created_at >= :start
                GROUP BY 1
            )
            SELECT period,
                   (SELECT prior FROM baseline) + SUM(new_count) OVER (ORDER BY period) AS cumulative
            FROM buckets ORDER BY period
        """), {"trunc": trunc, "start": start}).all()
    else:
        rows = db.session.execute(text("""
            WITH buckets AS (
                SELECT date_trunc(:trunc, created_at) AS period, COUNT(*) AS new_count
                FROM entities
                WHERE entity_type = 'user'
                GROUP BY 1
            )
            SELECT period, SUM(new_count) OVER (ORDER BY period) AS cumulative
            FROM buckets ORDER BY period
        """), {"trunc": trunc}).all()

    return jsonify([{"period": r[0].isoformat(), "count": int(r[1])} for r in rows])


@profile_bp.route("/api/usage/requests")
@login_required
def usage_requests():
    if db.engine.dialect.name != "postgresql":
        return jsonify([])
    period = request.args.get("period", "week")
    start = _usage_period_start(period)
    bucket, _ = _usage_period_bucket(period)
    if bucket not in _VALID_BUCKETS:
        abort(HTTPStatus.BAD_REQUEST)
    eid = _usage_entity_id()
    view = _org_usage_view(period)
    entity_view = _entity_usage_view(period)

    if eid:
        params = {"bucket": bucket, "eid": eid}
        where = "WHERE entity_id = :eid" + _ENTITY_STILL_EXISTS
        if start is not None:
            params["start"] = start
            where += " AND bucket >= :start"
        agg_sql = f"""
            SELECT time_bucket(CAST(:bucket AS INTERVAL), bucket) AS period, SUM(requests) AS count
            FROM {entity_view}
            {where}
            GROUP BY 1 ORDER BY 1
        """
        rows = db.session.execute(text(agg_sql), params).all()
    elif start is not None:
        rows = db.session.execute(text(f"""
            SELECT time_bucket(CAST(:bucket AS INTERVAL), bucket) AS period, SUM(requests) AS count
            FROM {view}
            WHERE bucket >= :start
            GROUP BY 1 ORDER BY 1
        """), {"bucket": bucket, "start": start}).all()
    else:
        rows = db.session.execute(text(f"""
            SELECT time_bucket(CAST(:bucket AS INTERVAL), bucket) AS period, SUM(requests) AS count
            FROM {view}
            GROUP BY 1 ORDER BY 1
        """), {"bucket": bucket}).all()

    return jsonify([{"period": r[0].isoformat(), "count": int(r[1])} for r in rows])


@profile_bp.route("/api/usage/tokens")
@login_required
def usage_tokens():
    if db.engine.dialect.name != "postgresql":
        return jsonify([])
    period = request.args.get("period", "week")
    start = _usage_period_start(period)
    bucket, _ = _usage_period_bucket(period)
    if bucket not in _VALID_BUCKETS:
        abort(HTTPStatus.BAD_REQUEST)
    eid = _usage_entity_id()
    view = _org_usage_view(period)
    entity_view = _entity_usage_view(period)

    if eid:
        params = {"bucket": bucket, "eid": eid}
        where = "WHERE entity_id = :eid" + _ENTITY_STILL_EXISTS
        if start is not None:
            params["start"] = start
            where += " AND bucket >= :start"
        agg_sql = f"""
            SELECT time_bucket(CAST(:bucket AS INTERVAL), bucket) AS period,
                   SUM(input_tokens + output_tokens) AS tokens
            FROM {entity_view}
            {where}
            GROUP BY 1 ORDER BY 1
        """
        rows = db.session.execute(text(agg_sql), params).all()
    elif start is not None:
        rows = db.session.execute(text(f"""
            SELECT time_bucket(CAST(:bucket AS INTERVAL), bucket) AS period,
                   SUM(input_tokens + output_tokens) AS tokens
            FROM {view}
            WHERE bucket >= :start
            GROUP BY 1 ORDER BY 1
        """), {"bucket": bucket, "start": start}).all()
    else:
        rows = db.session.execute(text(f"""
            SELECT time_bucket(CAST(:bucket AS INTERVAL), bucket) AS period,
                   SUM(input_tokens + output_tokens) AS tokens
            FROM {view}
            GROUP BY 1 ORDER BY 1
        """), {"bucket": bucket}).all()

    return jsonify([{"period": r[0].isoformat(), "count": int(r[1])} for r in rows])


@profile_bp.route("/api/usage/models")
@login_required
def usage_models():
    if db.engine.dialect.name != "postgresql":
        return jsonify([])
    period = request.args.get("period", "week")
    start = _usage_period_start(period)
    eid = _usage_entity_id()
    view = _org_usage_view(period)
    entity_view = _entity_usage_view(period)

    if eid:
        params = {"eid": eid}
        where = "WHERE rl.entity_id = :eid" + _ENTITY_STILL_EXISTS
        if start is not None:
            params["start"] = start
            where += " AND rl.bucket >= :start"
        agg_sql = f"""
            SELECT mc.model_name, SUM(rl.requests) AS requests
            FROM {entity_view} rl
            JOIN model_configs mc ON rl.model_config_id = mc.id
            {where}
            GROUP BY mc.model_name ORDER BY requests DESC
        """
        rows = db.session.execute(text(agg_sql), params).all()
    elif start is not None:
        rows = db.session.execute(text(f"""
            SELECT mc.model_name, SUM(rch.requests) AS requests
            FROM {view} rch
            JOIN model_configs mc ON rch.model_config_id = mc.id
            WHERE rch.bucket >= :start
            GROUP BY mc.model_name ORDER BY requests DESC
        """), {"start": start}).all()
    else:
        rows = db.session.execute(text(f"""
            SELECT mc.model_name, SUM(rch.requests) AS requests
            FROM {view} rch
            JOIN model_configs mc ON rch.model_config_id = mc.id
            GROUP BY mc.model_name ORDER BY requests DESC
        """)).all()

    return jsonify([{"model": r[0], "requests": int(r[1])} for r in rows])


@profile_bp.route("/api/usage/heatmap")
@login_required
def usage_heatmap():
    if db.engine.dialect.name != "postgresql":
        return jsonify([])
    period = request.args.get("period", "week")
    start = _usage_period_start(period)
    eid = _usage_entity_id()

    if eid:
        params = {"eid": eid}
        where = "WHERE entity_id = :eid" + _ENTITY_STILL_EXISTS
        if start is not None:
            params["start"] = start
            where += " AND bucket >= :start"
        # EXTRACT(HOUR FROM bucket) is why the aggregate buckets hourly: on a
        # daily bucket every row would collapse to hour 0 and the 7x24 grid
        # would silently become a single column.
        agg_sql = f"""
            SELECT
                EXTRACT(DOW FROM bucket)  AS dow,
                EXTRACT(HOUR FROM bucket) AS hour,
                SUM(requests) AS count
            FROM request_counts_hourly_by_entity
            {where}
            GROUP BY 1, 2
        """
        rows = db.session.execute(text(agg_sql), params).all()
    elif start is not None:
        rows = db.session.execute(text("""
            SELECT
                EXTRACT(DOW FROM bucket)  AS dow,
                EXTRACT(HOUR FROM bucket) AS hour,
                SUM(requests) AS count
            FROM request_counts_hourly_total
            WHERE bucket >= :start
            GROUP BY 1, 2
        """), {"start": start}).all()
    else:
        rows = db.session.execute(text("""
            SELECT
                EXTRACT(DOW FROM bucket)  AS dow,
                EXTRACT(HOUR FROM bucket) AS hour,
                SUM(requests) AS count
            FROM request_counts_hourly_total
            GROUP BY 1, 2
        """)).all()

    return jsonify([{"dow": int(r[0]), "hour": int(r[1]), "count": int(r[2])} for r in rows])

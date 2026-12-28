"""Read the audit log for the admin page: filters, one page of actions, and their references.

Kept apart from the admin routes so the append-only guard (tests/unit/test_audit_append_only.py),
which follows every name bound from AuditLog through a module, has only read paths to follow here.
"""
import re
from datetime import date, datetime, time, timedelta, timezone
from uuid import UUID

from flask import url_for
from sqlalchemy import false, func, or_, select

from lumen.extensions import db
from lumen.models.api_key import APIKey
from lumen.models.audit_log import AUDIT_TARGETS, AuditLog
from lumen.models.entity import Entity
from lumen.models.group import Group
from lumen.models.model_config import ModelConfig

# A user, project or group named in an audit value: [user:<uuid>], [project:<uuid>], [group:<uuid>].
_AUDIT_TOKEN = re.compile(r"\[(user|project|group):([^\]\s]+)\]")
_AUDIT_UUID_TYPES = ("user", "project", "group", "key")
# The display label of a reference that no longer resolves. Every erased user looks the same.
_AUDIT_MISSING = {
    "user": "Erased user",
    "project": "deleted project",
    "group": "deleted group",
    "key": "deleted key",
    "model": "deleted model",
}
_ERASED_REF = "user:erased"
# The columns that hold values, where users appear as tokens.
AUDIT_KEYS_LIMIT = 500
_VALUE_COLUMNS = (AuditLog.old_value, AuditLog.new_value, AuditLog.note)


def _uuid_or_none(value):
    try:
        return UUID(str(value))
    except ValueError:
        return None


_DATE_ONLY = re.compile(r"\d{4}-\d{2}-\d{2}")


def _audit_datetime(value, end):
    """Naive-UTC bound for the from/to filters, or None when ``to`` is past the last representable day.

    A bare date (YYYY-MM-DD) is a whole day, so as ``to`` it ends at the next midnight;
    anything else is an exact ISO timestamp, converted to UTC when it has an offset.
    Raises ValueError for a malformed or unrepresentable value.
    """
    if _DATE_ONLY.fullmatch(value):
        parsed = datetime.combine(date.fromisoformat(value), time())
        if not end:
            return parsed
        try:
            return parsed + timedelta(days=1)
        except OverflowError:
            return None  # to=9999-12-31: no upper bound
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is not None:
        try:
            parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
        except OverflowError as e:
            raise ValueError(f"{value!r} is out of range") from e
    return parsed


def _user_uuid(value):
    """The canonical uuid string of the user ``value`` names, or None for anything else.

    An erased or unknown user names nobody, so filtering by them gives an empty
    page even where a stale reference to their uuid is stored.
    """
    user_uuid = _uuid_or_none(value)
    if user_uuid is None:
        return None
    existing = db.session.scalar(select(Entity.uuid).where(Entity.uuid == user_uuid, Entity.entity_type == "user"))
    return str(existing) if existing else None


def _id_clause(target, ref):
    """The WHERE clause for the ``id`` filter of a ``target`` kind; ``false()`` when it names nothing."""
    if target not in AUDIT_TARGETS:
        # An id is only meaningful with its kind: a bare one would match any kind of ref,
        # including a stored uuid of a user who no longer exists.
        return false()
    if target in ("config", "system"):
        return AuditLog.target_ref.startswith(ref, autoescape=True)
    if target == "user":
        target_user = _user_uuid(ref)
        return AuditLog.target_ref == target_user if target_user else false()
    if target in _AUDIT_UUID_TYPES:
        target_uuid = _uuid_or_none(ref)
        return AuditLog.target_ref == str(target_uuid) if target_uuid else false()
    return AuditLog.target_ref == ref


def _filters(args):
    """WHERE clauses on audit_logs rows for the filters in ``args``; a value that names nothing gives ``false()``.

    Raises ValueError for a malformed from/to date.
    """
    clauses = []
    target = args.get("target", "").strip()
    if target:
        clauses.append(AuditLog.target == target if target in AUDIT_TARGETS else false())
    if ref := args.get("id", "").strip():
        clauses.append(_id_clause(target, ref))
    if actor := args.get("actor", "").strip():
        if actor == "system":
            clauses.append(AuditLog.actor_entity_id.is_(None))
        else:
            actor_uuid = _uuid_or_none(actor)
            actor_id = db.session.scalar(
                select(Entity.id).where(Entity.uuid == actor_uuid, Entity.entity_type == "user")
            ) if actor_uuid else None
            clauses.append(AuditLog.actor_entity_id == actor_id if actor_id else false())
    if key := args.get("key", "").strip():
        clauses.append(AuditLog.key == key)
    if involves := args.get("involves", "").strip():
        involves_uuid = _user_uuid(involves)
        token = f"[user:{involves_uuid}]"
        clauses.append(or_(*(column.contains(token, autoescape=True) for column in (AuditLog.key, *_VALUE_COLUMNS)))
                       if involves_uuid else false())
    if q := args.get("q", "").strip():
        clauses.append(or_(*(column.icontains(q, autoescape=True) for column in (AuditLog.key, *_VALUE_COLUMNS))))
    if start := args.get("from", "").strip():
        clauses.append(AuditLog.created_at >= _audit_datetime(start, end=False))
    if (stop := args.get("to", "").strip()) and (stop_at := _audit_datetime(stop, end=True)) is not None:
        clauses.append(AuditLog.created_at < stop_at)
    return clauses


def _owner_url(entity):
    if entity.entity_type == "project":
        return url_for("projects.detail", sid=entity.uuid)
    return url_for("admin.user_profile", eid=entity.uuid)


def _resolve_refs(wanted):
    """``{"<type>:<ref>": {type, name, email, url}}`` for every ``(type, ref)`` in ``wanted``.

    One query per type. A reference that does not resolve gets its "deleted …" label
    and no url; every user that does not resolve is the same "Erased user".
    """
    by_type = {}
    for kind, ref in wanted:
        by_type.setdefault(kind, set()).add(ref)
    found = {}

    def uuids(kind):
        return {u for u in (_uuid_or_none(r) for r in by_type.get(kind, ())) if u}

    if ids := uuids("user"):
        for e in db.session.execute(
            select(Entity).where(Entity.uuid.in_(ids), Entity.entity_type == "user")
        ).scalars():
            found[f"user:{e.uuid}"] = {"type": "user", "name": e.name, "email": e.email, "url": _owner_url(e)}
    if ids := uuids("project"):
        for e in db.session.execute(
            select(Entity).where(Entity.uuid.in_(ids), Entity.entity_type == "project")
        ).scalars():
            found[f"project:{e.uuid}"] = {"type": "project", "name": e.name, "url": _owner_url(e)}
    if ids := uuids("group"):
        for g in db.session.execute(select(Group).where(Group.uuid.in_(ids))).scalars():
            found[f"group:{g.uuid}"] = {
                "type": "group", "name": g.name, "url": url_for("groups.detail", gid=g.uuid),
            }
    if ids := uuids("key"):
        for api_key, owner in db.session.execute(
            select(APIKey, Entity).join(Entity, APIKey.entity_id == Entity.id).where(APIKey.uuid.in_(ids))
        ).all():
            # The ghost holds the keys of erased users: still a key, but its owner has no page.
            url = None if owner.entity_type == "ghost" else _owner_url(owner)
            found[f"key:{api_key.uuid}"] = {"type": "key", "name": api_key.name, "url": url}
    if names := by_type.get("model"):
        for name in db.session.execute(
            select(ModelConfig.model_name).where(ModelConfig.model_name.in_(names))
        ).scalars():
            found[f"model:{name}"] = {
                "type": "model", "name": name, "url": url_for("models_page.detail", model_name=name),
            }
    for path in by_type.get("config", ()):
        found[f"config:{path}"] = {"type": "config", "name": path, "url": None}
    for name in by_type.get("system", ()):
        found[f"system:{name}"] = {"type": "system", "name": name, "url": None}

    refs = {}
    for kind, ref in wanted:
        key = f"{kind}:{ref}"
        canonical = f"{kind}:{_uuid_or_none(ref)}" if kind in _AUDIT_UUID_TYPES else key
        refs[key] = found.get(canonical) or {"type": kind, "name": _AUDIT_MISSING[kind], "url": None}
        if kind == "user":
            refs[key].setdefault("email", None)
    return refs


def _entry(log, actor_uuid, actor_type, matched):
    """One row as the page shows it, with ``actor`` / ``ref`` as keys into refs."""
    if log.actor_entity_id is None:
        actor = None
    elif actor_type in ("user", "project"):
        actor = f"{actor_type}:{actor_uuid}"
    else:
        actor = _ERASED_REF  # the ghost: every erased user is the same "Erased user"
    if log.target_ref is not None:
        ref = f"{log.target}:{log.target_ref}"
    else:
        ref = _ERASED_REF if log.target == "user" else None  # the "erased" row names nobody
    return {
        "time": log.created_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "actor": actor,
        "target": log.target,
        "id": log.target_ref,
        "ref": ref,
        "key": log.key,
        "old_value": log.old_value,
        "new_value": log.new_value,
        "note": log.note,
        "match": matched,
    }


def _wanted_refs(entry):
    """Every ``(type, ref)`` an entry names: its actor, its object and the tokens in its text."""
    wanted = {tuple(ref.split(":", 1)) for ref in (entry["actor"], entry["ref"]) if ref}
    for text in (entry["key"], entry["old_value"], entry["new_value"], entry["note"]):
        if text:
            wanted |= set(_AUDIT_TOKEN.findall(text))
    return wanted


def audit_keys():
    """The keys in the log, sorted, for the key filter's suggestions.

    A key with brackets names a user, project or list item (``role [user:<uuid>]``,
    ``endpoints[2]``): one per thing, so they are left out, and the list is capped.
    """
    stmt = (select(AuditLog.key).where(AuditLog.key.is_not(None), ~AuditLog.key.contains("["))
            .distinct().order_by(AuditLog.key).limit(AUDIT_KEYS_LIMIT))
    return db.session.scalars(stmt).all()


_POOL_KEYS = frozenset({"max_coins", "refresh_coins", "starting_coins", "config_managed"})
_CONSENT_KEYS = frozenset({"consent", "consented_at", "early_access_at"})
_TARGET_LABELS = {
    "user": "User",
    "project": "Project",
    "group": "Group",
    "key": "API key",
    "model": "Model",
    "config": "Config",
    "system": "System",
}


def _describe_action(action):
    """Short, human-readable summary of what happened for an audit action."""
    target = action["target"]
    key = action["key"] or ""
    old = action["old_value"]
    new = action["new_value"]
    note = action["note"] or ""
    child_keys = {c["key"] for c in action["children"] if c["key"]}

    if target == "config":
        if key == "config.yaml reload" or note == "reload":
            return "Config reloaded"
        if key == "config.yaml sync":
            if note == "startup":
                return "Models synced at startup"
            if note == "init-db":
                return "Models synced via init-db"
            return "Models synced"
        if key == "config save":
            return "Config saved"
        return "Config updated"

    if target == "user":
        if key == "signup":
            return "User signed up"
        if key == "erased":
            return "User erased"
        if key == "auto-join" or (key == "group" and note == "auto-join"):
            return "User login"
        if key == "active":
            return "User activated" if new == "on" else "User deactivated"
        if key == "name":
            return "User name updated"
        if key == "groups":
            return "User groups updated"
        if key == "group":
            return "Group member added" if old is None else "Group member removed"
        if key == "role":
            if old is None:
                return "Project member added"
            return "Project member removed" if new is None else "Project member role changed"
        if key == "coins_left":
            return "Initial coin balance set" if note == "initial balance" else "User coins reset"
        if key in _POOL_KEYS:
            return "User coin pool updated"
        if key in _CONSENT_KEYS:
            return "Model acknowledged"
        if key == "oauth_consent":
            return "OAuth request approved" if new == "approved" else "OAuth request denied"
        if key == "conversation":
            return "Conversation deleted"
        if key == "conversations":
            return "All conversations deleted"
        if key == "store_conversations":
            return "Conversation storage enabled" if new == "on" else "Conversation storage disabled"
        return "User updated"

    if target == "group":
        if key == "created":
            return "Group created"
        if key == "deleted":
            return "Group deleted"
        if key == "active":
            return "Group activated" if new == "on" else "Group deactivated"
        if key == "owner":
            return "Group owner changed"
        if key in ("auto_join", "rules"):
            return "Group rules updated"
        if key in _POOL_KEYS:
            return "Group coin pool updated"
        if key == "group":
            return "Group member added" if old is None else "Group member removed"
        return "Group updated"

    if target == "project":
        if key == "created":
            return "Project created"
        if key == "deleted":
            return "Project deleted"
        if key == "active":
            return "Project activated" if new == "on" else "Project deactivated"
        if key == "owner":
            return "Project owner changed"
        if key == "coins_left":
            return "Project coins reset"
        if key in _POOL_KEYS:
            return "Project coin pool updated"
        if key in _CONSENT_KEYS:
            return "Model acknowledged"
        if key == "oauth_consent":
            return "OAuth request approved" if new == "approved" else "OAuth request denied"
        return "Project updated"

    if target == "key":
        via = " via OAuth" if note == "via OAuth" else ""
        if key == "created":
            return f"API key created{via}"
        if key == "rotated":
            return f"API key rotated{via}"
        if key == "revoked_at":
            if note == "OAuth code replay":
                return "API key revoked (OAuth code replay)"
            return f"API key revoked{via}"
        if key == "expires_at":
            return "API key expiry changed"
        if key == "max TTL clamp":
            return "API key expiry clamped"
        return "API key updated"

    if target == "model":
        if key == "created":
            return "Model created"
        if key == "deleted":
            return "Model deleted"
        if key == "reassigned to":
            return "Model history reassigned"
        if key in ("owner", "access") or (key == "updated" and "owner" in child_keys
                                          and child_keys <= {"owner", "access", "disabled"}):
            return "Model access changed"
        return "Model updated"

    if target == "system":
        if key in ("upgrade", "schema"):
            return "Database upgraded"
        if key == "backfill-aggregate":
            return "Aggregate backfilled"
        if key == "check-stats --fix":
            return "Stats drift repaired"
        return "System updated"

    return f"{_TARGET_LABELS.get(target, target.capitalize())} updated"


def audit_page(args, page, per_page, order):
    """One page of actions matching the filters in ``args``, in ``order`` ("asc" or "desc") of time.

    An action is a parent row with its children, or a single row. It matches when its
    parent or any child matches every filter, and is then returned whole; with filters
    set, each row's ``match`` says whether it matched itself. Returns ``{"actions",
    "refs", "total", "filtered"}``: ``total`` counts actions, each action is its row with
    ``summary`` and ``children`` (oldest first), and ``actor`` / ``ref`` are keys into
    ``refs``, which names every user, project, group, key, model and config section on
    the page and in the filters. Raises ValueError for a malformed from/to date.
    """
    clauses = _filters(args)
    # The action of a row is its parent, or the row itself.
    action_of_match = select(func.coalesce(AuditLog.part_of, AuditLog.id)).where(*clauses)
    actions = select(AuditLog.id).where(AuditLog.id.in_(action_of_match) if clauses else AuditLog.part_of.is_(None))
    total = db.session.scalar(select(func.count()).select_from(actions.subquery()))
    # A page past the last one is empty; the offset never reaches SQL, where a huge one overflows.
    offset = (page - 1) * per_page
    action_ids = []
    if offset < total:
        newest_first = order != "asc"
        ordered = actions.order_by(
            AuditLog.created_at.desc() if newest_first else AuditLog.created_at.asc(),
            AuditLog.id.desc() if newest_first else AuditLog.id.asc(),
        )
        action_ids = db.session.scalars(ordered.offset(offset).limit(per_page)).all()

    in_page = or_(AuditLog.id.in_(action_ids), AuditLog.part_of.in_(action_ids))
    matched = set(db.session.scalars(select(AuditLog.id).where(in_page, *clauses))) if clauses and action_ids else set()
    rows = db.session.execute(
        select(AuditLog, Entity.uuid, Entity.entity_type)
        .outerjoin(Entity, AuditLog.actor_entity_id == Entity.id)
        .where(in_page)
        .order_by(AuditLog.id)
    ).all() if action_ids else []

    # (action, is the action's own row, entry), in row order: a parent before its children.
    entries = [(log.part_of or log.id, log.part_of is None, _entry(log, actor_uuid, actor_type, log.id in matched))
               for log, actor_uuid, actor_type in rows]
    heads = {action: entry for action, own, entry in entries if own}
    children = {}
    wanted = set()
    for action, own, entry in entries:
        wanted |= _wanted_refs(entry)
        if not own:
            children.setdefault(action, []).append(entry)
    result = [
        {**action_row, "summary": _describe_action(action_row)}
        for action in action_ids
        if action in heads
        for action_row in ({**heads[action], "children": children.get(action, [])},)
    ]
    # The users and the object in the filters too, so the page can show what it is filtered by.
    for name in ("actor", "involves"):
        if (value := args.get(name, "").strip()) and value != "system":
            wanted.add(("user", value))
    target, ref = args.get("target", ""), args.get("id", "").strip()
    if ref and target in _AUDIT_MISSING:
        wanted.add((target, ref))
    return {"actions": result, "refs": _resolve_refs(wanted), "total": total, "filtered": bool(clauses)}

"""Read the audit log for the admin page: filters, one page of rows, and their references.

Kept apart from the admin routes so the append-only guard (tests/unit/test_audit_append_only.py),
which follows every name bound from AuditLog through a module, has only read paths to follow here.
"""
import re
from datetime import date, datetime, time, timedelta, timezone
from uuid import UUID

from flask import url_for
from sqlalchemy import false, func, select

from lumen.extensions import db
from lumen.models.api_key import APIKey
from lumen.models.audit_log import AUDIT_TARGET_TYPES, AuditLog
from lumen.models.entity import Entity
from lumen.models.group import Group
from lumen.models.model_config import ModelConfig

# A user, project or group named in an audit message: [user:<uuid>], [project:<uuid>], [group:<uuid>].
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


def _filters(args):
    """WHERE clauses for the audit log filters; a value that names nothing gives ``false()``.

    Raises ValueError for a malformed from/to date.
    """
    clauses = []
    if category := args.get("category", "").strip():
        clauses.append(AuditLog.category == category)
    if actor := args.get("actor", "").strip():
        if actor == "system":
            clauses.append(AuditLog.actor_entity_id.is_(None))
        else:
            actor_uuid = _uuid_or_none(actor)
            actor_id = db.session.scalar(
                select(Entity.id).where(Entity.uuid == actor_uuid, Entity.entity_type == "user")
            ) if actor_uuid else None
            clauses.append(AuditLog.actor_entity_id == actor_id if actor_id else false())
    target_type = args.get("target_type", "").strip()
    if target_type:
        clauses.append(AuditLog.target_type == target_type)
    if target := args.get("target", "").strip():
        if target_type not in AUDIT_TARGET_TYPES:
            # A target is only meaningful with its type: a bare one would match any kind of
            # ref, including a stored uuid of a user who no longer exists.
            clauses.append(false())
        elif target_type == "config":
            clauses.append(AuditLog.target_ref.startswith(target, autoescape=True))
        elif target_type == "user":
            target_user = _user_uuid(target)
            clauses.append(AuditLog.target_ref == target_user if target_user else false())
        elif target_type in _AUDIT_UUID_TYPES:
            target_uuid = _uuid_or_none(target)
            clauses.append(AuditLog.target_ref == str(target_uuid) if target_uuid else false())
        else:
            clauses.append(AuditLog.target_ref == target)
    if involves := args.get("involves", "").strip():
        involves_uuid = _user_uuid(involves)
        clauses.append(
            AuditLog.message.contains(f"[user:{involves_uuid}]", autoescape=True) if involves_uuid else false()
        )
    if q := args.get("q", "").strip():
        clauses.append(AuditLog.message.icontains(q, autoescape=True))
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

    refs = {}
    for kind, ref in wanted:
        key = f"{kind}:{ref}"
        canonical = f"{kind}:{_uuid_or_none(ref)}" if kind in _AUDIT_UUID_TYPES else key
        refs[key] = found.get(canonical) or {"type": kind, "name": _AUDIT_MISSING[kind], "url": None}
        if kind == "user":
            refs[key].setdefault("email", None)
    return refs


def audit_page(args, page, per_page, order):
    """One page of audit_logs matching the filters in ``args``, in ``order`` ("asc" or "desc") of time.

    Returns ``{"entries", "refs", "total"}``: each entry's raw message and target, with
    ``actor`` / ``target`` as keys into ``refs``, which names every user, project, group,
    key, model and config path on the page and in the filters. Raises ValueError for a
    malformed from/to date.
    """
    clauses = _filters(args)
    stmt = (
        select(AuditLog, Entity.uuid, Entity.entity_type)
        .outerjoin(Entity, AuditLog.actor_entity_id == Entity.id)
        .where(*clauses)
    )
    if order == "asc":
        stmt = stmt.order_by(AuditLog.created_at.asc(), AuditLog.id.asc())
    else:
        stmt = stmt.order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
    total = db.session.scalar(select(func.count()).select_from(AuditLog).where(*clauses))
    # A page past the last one is empty; the offset never reaches SQL, where a huge one overflows.
    offset = (page - 1) * per_page
    rows = db.session.execute(stmt.offset(offset).limit(per_page)).all() if offset < total else []

    wanted = set()
    entries = []
    for log, actor_uuid, actor_type in rows:
        if log.actor_entity_id is None:
            actor = None
        elif actor_type == "user":
            actor = f"user:{actor_uuid}"
        else:
            actor = _ERASED_REF  # the ghost: every erased user is the same "Erased user"
        if log.target_type is None:
            target = None
        elif log.target_ref is None:
            target = _ERASED_REF if log.target_type == "user" else None
        else:
            target = f"{log.target_type}:{log.target_ref}"
        for ref in (actor, target):
            if ref:
                wanted.add(tuple(ref.split(":", 1)))
        wanted |= set(_AUDIT_TOKEN.findall(log.message))
        entries.append({
            "time": log.created_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "category": log.category,
            "actor": actor,
            "target_type": log.target_type,
            "target_ref": log.target_ref,
            "target": target,
            "message": log.message,
        })
    # The users and the target in the filters too, so the page can show who it is filtered by.
    for name in ("actor", "involves"):
        if (value := args.get(name, "").strip()) and value != "system":
            wanted.add(("user", value))
    target_type, target = args.get("target_type", ""), args.get("target", "").strip()
    if target and target_type in _AUDIT_MISSING:
        wanted.add((target_type, target))
    return {"entries": entries, "refs": _resolve_refs(wanted), "total": total}

"""Write rows to the append-only audit log (audit_logs).

Messages never contain a user's name or email: a user appears only as the
token ``[user:<uuid>]`` from ``user_ref``, resolved to the current name when
the log is viewed. Projects and groups appear as ``[project:<uuid>]`` /
``[group:<uuid>]`` the same way.
"""

from datetime import date, datetime

from flask import g, has_request_context

from lumen.extensions import db
from lumen.models.api_key import APIKey
from lumen.models.audit_log import AuditLog
from lumen.models.entity import Entity
from lumen.models.group import Group
from lumen.models.model_config import ModelConfig

# What erasure puts in place of an erased user's token; the same for every erased user.
ERASED_USER_TOKEN = "[user:erased]"

# config.yaml paths whose values are never written to the log, only "(changed)". Kept equal
# to config_watcher.SENSITIVE_KEYS by a test (importing it here would be circular).
SECRET_PATHS = frozenset({
    "app.secret_key",
    "app.encryption_key",
    "app.database.url",
    "oauth2.client_secret",
    "api.prometheus.token",
    "api.prometheus.debug_token",
    "api.monitoring.token",
    "rate_limiting.storage_url",
})
# Field names that are secret wherever they appear (an endpoint's api_key, for one).
SECRET_NAMES = frozenset({"api_key", "client_secret"})

MAX_VALUE_LENGTH = 200


def _target(target):
    """``(target_type, target_ref)`` for a record_audit target."""
    if target is None:
        return None, None
    if isinstance(target, Entity):
        return target.entity_type, str(target.uuid)
    if isinstance(target, Group):
        return "group", str(target.uuid)
    if isinstance(target, APIKey):
        return "key", str(target.uuid)
    if isinstance(target, ModelConfig):
        return "model", target.model_name
    if isinstance(target, tuple) and len(target) == 2 and target[0] == "config":
        return "config", target[1]
    raise TypeError(f"not an audit target: {target!r}")


def record_audit(category, message, actor=None, target=None):
    """Add an audit row to the session; the caller's commit writes it.

    Never commits, so the row is written together with the change it records,
    and a rollback drops both. ``actor`` is the Entity that made the change;
    when omitted it is the logged-in user of the current request, or None (the
    system) outside a request. Routes authenticated by an API key pass it
    explicitly, because there ``g.entity`` can be a project. ``target`` is what
    the change affected: an Entity (user or project), Group, APIKey or
    ModelConfig, or a ``("config", path)`` tuple.
    """
    if actor is None and has_request_context():
        actor = g.get("entity")
    target_type, target_ref = _target(target)
    db.session.add(AuditLog(
        category=category,
        message=message,
        actor_entity_id=actor.id if actor is not None else None,
        target_type=target_type,
        target_ref=target_ref,
    ))


def user_ref(entity):
    """The token that names a user in an audit message: ``[user:<uuid>]``."""
    return f"[user:{entity.uuid}]"


def project_ref(project):
    """The token that names a project in an audit message: ``[project:<uuid>]``."""
    return f"[project:{project.uuid}]"


def group_ref(group):
    """The token that names a group in an audit message: ``[group:<uuid>]``."""
    return f"[group:{group.uuid}]"


def _is_secret(field):
    return field in SECRET_PATHS or field.rsplit(".", 1)[-1] in SECRET_NAMES


def _render(value):
    if value is None:
        return "—"
    if isinstance(value, bool):
        return "on" if value else "off"
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Entity):
        return project_ref(value) if value.entity_type == "project" else user_ref(value)
    if isinstance(value, Group):
        return group_ref(value)
    if isinstance(value, (list, tuple, set, frozenset)):
        return ", ".join(_render(v) for v in value) if value else "—"
    text = str(value)
    if len(text) > MAX_VALUE_LENGTH:
        text = text[:MAX_VALUE_LENGTH - 1] + "…"
    return text


def format_changes(changes):
    """``field: old → new; …`` for the fields of ``{field: (old, new)}`` that changed.

    Returns "" when nothing changed, so a caller can skip a no-op save. Values
    render as short text: None as —, booleans as on/off, datetimes in ISO UTC,
    lists comma-joined, users, projects and groups as their tokens; each value is
    cut to 200 characters. A secret field (see SECRET_PATHS / SECRET_NAMES) shows
    only "(changed)", never its values.
    """
    parts = []
    for field, (old, new) in changes.items():
        if old == new:
            continue
        if _is_secret(field):
            parts.append(f"{field}: (changed)")
        else:
            parts.append(f"{field}: {_render(old)} → {_render(new)}")
    return "; ".join(parts)

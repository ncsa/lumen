"""Write rows to the append-only audit log (audit_logs).

Messages never contain a user's name or email: a user appears only as the
token ``[user:<uuid>]`` from ``user_ref``, resolved to the current name when
the log is viewed. Projects and groups appear as ``[project:<uuid>]`` /
``[group:<uuid>]`` the same way.
"""

from collections.abc import Mapping
from datetime import date, datetime, timezone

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


def text_change(field, old, new):
    """``field: (set)`` / ``(cleared)`` / ``(changed)`` for free text, or "" when unchanged.

    Names and descriptions of groups, projects and keys are typed by people and can
    hold a name, an email or a secret. Erasure only scrubs ``[user:…]`` tokens, so the
    text itself is never written; the viewer shows the current name through the target.
    Empty and None count as the same (no text).
    """
    if (old or None) == (new or None):
        return ""
    if not old:
        return f"{field}: (set)"
    return f"{field}: (cleared)" if not new else f"{field}: (changed)"


def join_changes(*parts):
    """Audit message parts joined with "; ", leaving out the empty ones."""
    return "; ".join(p for p in parts if p)


def key_created_message(api_key, owner, via=""):
    """``created <type> key for [user:U]|[project:P], expires <ISO>`` (or ``, never expires``).

    The key's name is typed by people, so it is left out like other free text (see
    text_change); the viewer shows the key's current name through the target. ``owner``
    is the entity the key belongs to; ``via`` is appended as-is, for example " via OAuth".
    """
    expiry = f"expires {_render(api_key.expires_at)}" if api_key.expires_at else "never expires"
    return f"created {api_key.key_type} key for {_render(owner)}{via}, {expiry}"


def _is_secret(field):
    # A path under a secret one (a mapping where config.yaml expects the secret) is secret too.
    return (field.rsplit(".", 1)[-1] in SECRET_NAMES
            or any(field == p or field.startswith((p + ".", p + "[")) for p in SECRET_PATHS))


def _render(value):
    if value is None:
        return "—"
    if isinstance(value, bool):
        return "on" if value else "off"
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            value = value.astimezone(timezone.utc)
        return value.strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Entity):
        return project_ref(value) if value.entity_type == "project" else user_ref(value)
    if isinstance(value, Group):
        return group_ref(value)
    if isinstance(value, Mapping):
        # A mapping can hold a secret under any key (an endpoint's api_key); only a
        # flat dotted field name can be checked, so callers pass one per value.
        raise TypeError("format_changes takes flat values: pass one dotted field per value, not a mapping")
    if isinstance(value, (list, tuple, set, frozenset)):
        items = sorted(value, key=str) if isinstance(value, (set, frozenset)) else value
        return ", ".join(_render(v) for v in items) if value else "—"
    return str(value)


def _bounded(text):
    """``text`` cut to MAX_VALUE_LENGTH characters with …, never through a ``[kind:uuid]`` token.

    A token cut in half could no longer be found and scrubbed by erasure, so the cut
    moves back to the start of a token it would split.
    """
    if len(text) <= MAX_VALUE_LENGTH:
        return text
    cut = text[:MAX_VALUE_LENGTH - 1]
    open_at = cut.rfind("[")
    if open_at > cut.rfind("]"):
        cut = cut[:open_at]
    return cut + "…"


def format_changes(changes):
    """``field: old → new; …`` for the fields of ``{field: (old, new)}`` that changed.

    Returns "" when nothing changed, so a caller can skip a no-op save. Values
    render as short text: None as —, booleans as on/off, datetimes in ISO UTC,
    lists comma-joined, users, projects and groups as their tokens; each rendered
    side is cut to 200 characters. A secret field (see SECRET_PATHS / SECRET_NAMES)
    shows only "(changed)", never its values. Values must be flat: a mapping raises
    TypeError, since a secret nested in it could not be recognised by its field name.
    """
    parts = []
    for field, (old, new) in changes.items():
        if _is_secret(field):
            if old != new:
                parts.append(f"{field}: (changed)")
            continue
        # Rendered even when unchanged, so a mapping is refused whatever the data.
        old_text, new_text = _bounded(_render(old)), _bounded(_render(new))
        if old != new:
            parts.append(f"{field}: {old_text} → {new_text}")
    return "; ".join(parts)


def _list_key(items):
    """How config_changes names the items of a list: by ``name``, by ``url``, or by position.

    A list of mappings that all carry a unique ``name`` (models) is keyed by it, one
    that all carry a unique ``url`` (endpoints) by that, so a reorder is no change and
    a path names the model or endpoint. Anything else is keyed by position.
    """
    for field in ("name", "url"):
        keys = [item.get(field) if isinstance(item, Mapping) else None for item in items]
        if all(isinstance(k, str) for k in keys) and len(set(keys)) == len(keys):
            return keys
    return [str(i) for i in range(len(items))]


def _flatten(value, path, out):
    if isinstance(value, Mapping):
        for key, item in value.items():
            _flatten(item, f"{path}.{key}" if path else str(key), out)
    elif isinstance(value, list) and any(isinstance(item, (Mapping, list)) for item in value):
        for key, item in zip(_list_key(value), value):
            _flatten(item, f"{path}[{key}]", out)
    else:
        out[path] = value
    return out


def config_changes(old, new):
    """``{dotted path: (old, new)}`` for every leaf of a config.yaml mapping that differs.

    Nested mappings become dotted paths (``rate_limiting.chat``), lists of mappings
    are keyed as in ``_list_key`` (``models[m1].endpoints[http://a].api_key``), and
    lists of plain values stay one value. A leaf only on one side is paired with
    None. Paths follow the order of ``new``, then those only in ``old``. The result
    goes to format_changes, which shows a secret path only as "(changed)".
    """
    before, after = _flatten(old or {}, "", {}), _flatten(new or {}, "", {})
    paths = list(after) + [p for p in before if p not in after]
    return {p: (before.get(p), after.get(p)) for p in paths if before.get(p) != after.get(p)}


def record_config_change(old, new, actor=None):
    """Add one ``config`` audit row for the change from config ``old`` to ``new``; never commits.

    The target is the first changed top-level section and the message lists every
    changed dotted path as old → new, secrets as "(changed)". Writes nothing when
    the two are equal. Returns whether a row was added.
    """
    changes = config_changes(old, new)
    if not changes:
        return False
    section = next(iter(changes)).split(".", 1)[0].split("[", 1)[0]
    record_audit("config", format_changes(changes), actor=actor, target=("config", section))
    return True

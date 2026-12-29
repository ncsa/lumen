"""Write rows to the append-only audit log (audit_logs).

Each row records one change: the kind of object (``target``) and its id
(``target_ref``), the field (``key``), its old and new value and an optional
note. Rows of one action point at that action's parent row through
``part_of``. Values never contain a user's name or email: a user appears only
as the token ``[user:<uuid>]``, resolved to the current name when the log is
viewed; projects and groups appear as ``[project:<uuid>]`` / ``[group:<uuid>]``.
Rows are only ever inserted here; only lumen/services/erasure.py removes them.
"""

from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from urllib.parse import urlsplit

from flask import g, has_request_context

from lumen.extensions import db
from lumen.models.api_key import APIKey
from lumen.models.audit_log import AUDIT_TARGETS, AuditLog
from lumen.models.entity import Entity
from lumen.models.group import Group
from lumen.models.model_config import ModelConfig
from lumen.timeutils import utcnow

# What erasure puts in place of an erased user's token; the same for every erased user.
ERASED_USER_TOKEN = "[user:erased]"

# Parent keys that only group changes and never stand alone without children.
CONTAINER_ACTIONS = frozenset({
    "config.yaml reload",
    "config.yaml sync",
    "config save",
    "max TTL clamp",
    "auto-join",
    "updated",
    "groups",
    "consent",
    "upgrade",
})

# config.yaml paths whose values are never written to the log, only "(changed)". Kept a
# superset of config_watcher.SENSITIVE_KEYS by a test (importing it here would be circular).
SECRET_PATHS = frozenset({
    "app.secret_key",
    "app.encryption_key",
    "app.database.url",
    "oauth2.client_secret",
    "api.prometheus.token",
    "api.prometheus.debug_token",
    "api.opentelemetry.headers",
    "api.monitoring.token",
    "rate_limiting.storage_url",
})
# Field names that are secret wherever they appear (an endpoint's api_key, for one).
SECRET_NAMES = frozenset({"api_key", "client_secret"})
# config.yaml field names holding free text an admin types (a model's description or notice, an
# announcement): a name, an email or a secret could be in it, so it shows only as "(changed)".
FREE_TEXT_NAMES = frozenset({"description", "notice", "ack_message", "announcement", "graylist_default_notice"})
# config.yaml paths whose values name users by email: their changes show only as "(changed)",
# so no row holds an address that erasure could not scrub.
IDENTITY_PATHS = frozenset({"admins", "app.dev_user", "app.email_themes"})
EMAIL_PLACEHOLDER = "(email)"
# The path config_changes reports top-level keys holding an email address under.
EMAIL_KEYS_PATH = "(keys with an email address)"

MAX_VALUE_LENGTH = 200


@dataclass(frozen=True)
class _Hidden:
    """A value that is never rendered, only reported as (set), (changed) or (cleared)."""
    value: object


@dataclass(frozen=True)
class _Literal:
    """A config value that renders as fixed text: ``null``, ``{}`` or ``[]``."""
    text: str

    def __str__(self):
        return self.text


# A config path present on one side only; renders blank.
_UNSET = _Literal("")


def format_coins(value):
    """A coin amount as short audit text: None stays None, -2 is "unlimited", any zero is "0", no trailing zeros."""
    if value is None:
        return None
    value = Decimal(str(value))
    if value.is_zero():
        return "0"  # -0 and 0.000000 are the same stored amount
    return "unlimited" if value == -2 else format(value.normalize(), "f")


def user_ref(entity):
    """The token that names a user in an audit value: ``[user:<uuid>]``, or ``[user:erased]`` for the ghost."""
    return ERASED_USER_TOKEN if entity.entity_type == "ghost" else f"[user:{entity.uuid}]"


def project_ref(project):
    """The token that names a project in an audit value: ``[project:<uuid>]``."""
    return f"[project:{project.uuid}]"


def group_ref(group):
    """The token that names a group in an audit value: ``[group:<uuid>]``."""
    return f"[group:{group.uuid}]"


def _target(target):
    """``(target, target_ref)`` for a record_audit target.

    An Entity (user or project), Group, APIKey or ModelConfig gives its kind and
    public id; a ``(kind, ref)`` tuple is taken as-is; a bare kind has no id. An id
    holding an email address (a model named after someone) or a URL with credentials is dropped.
    """
    kind, ref = _kind_and_ref(target)
    return kind, None if not ref or _email_spans(ref) or has_url_secret(ref) else ref[:128]


def _kind_and_ref(target):
    if isinstance(target, Entity):
        return ("project" if target.entity_type == "project" else "user"), str(target.uuid)
    if isinstance(target, Group):
        return "group", str(target.uuid)
    if isinstance(target, APIKey):
        return "key", str(target.uuid)
    if isinstance(target, ModelConfig):
        return "model", target.model_name
    if isinstance(target, tuple) and len(target) == 2 and target[0] in AUDIT_TARGETS:
        return target[0], None if target[1] is None else str(target[1])
    if isinstance(target, str) and target in AUDIT_TARGETS:
        return target, None
    raise TypeError(f"not an audit target: {target!r}")


def _email_spans(text):
    """``(start, end)`` of every email address in ``text``, in one linear pass.

    An address is a run of characters other than whitespace, ``@``, ``:`` and ``/``,
    then ``@``, then a domain (letters, digits, ``.`` and ``-``) that has a dot with
    a character on each side. Each scan stops at the neighbouring ``@``, so every
    character is looked at a bounded number of times, however long the text.
    """
    spans = []
    at = text.find("@")
    while at != -1:
        start, floor = at, spans[-1][1] if spans else 0
        while start > floor and not text[start - 1].isspace() and text[start - 1] not in "@:/":
            start -= 1
        end = at + 1
        while end < len(text) and (text[end].isalnum() or text[end] in ".-"):
            end += 1
        while end > at + 1 and text[end - 1] in ".-":  # a full stop ending a sentence
            end -= 1
        if start < at and "." in text[at + 2:end - 1]:
            spans.append((start, end))
        at = text.find("@", at + 1)
    return spans


def redact_emails(text):
    """``text`` with every email address replaced by ``(email)``."""
    spans = _email_spans(text)
    if not spans:
        return text
    parts, last = [], 0
    for start, end in spans:
        parts += [text[last:start], EMAIL_PLACEHOLDER]
        last = end
    return "".join(parts) + text[last:]


def _urls(text):
    """``(start, end)`` of every ``scheme://…`` URL in ``text``, in one linear pass.

    A URL runs to the next whitespace: brackets, ``;``, ``(``, ``)``, ``,`` and quotes
    can all occur inside one, so stopping earlier could leave a query behind.
    """
    spans = []
    sep = text.find("://")
    while sep != -1:
        start, floor = sep, spans[-1][1] if spans else 0
        while start > floor and (text[start - 1].isalnum() or text[start - 1] in "+.-"):
            start -= 1
        while start < sep and not text[start].isalpha():  # a scheme starts with a letter: -https:// is https://
            start += 1
        if start == sep:  # no scheme: look for the next ://, which may still be in this run
            sep = text.find("://", sep + 3)
            continue
        end = sep + 3
        while end < len(text) and not text[end].isspace():
            end += 1
        spans.append((start, end))
        sep = text.find("://", end)
    return spans


def _url_parts(url):
    """``(url without credentials, whether it had any)``: user info, query and fragment are credentials.

    Anything up to the last ``@`` before the query is dropped as user info, even when
    the ``@`` sits in the path: an ambiguous URL loses more than it needs to, never less.
    """
    scheme, _, rest = url.partition("://")
    cut = min(i for i in (rest.find("?"), rest.find("#"), len(rest)) if i != -1)
    head = rest[:cut]
    return f"{scheme}://{head.rpartition('@')[2]}", "@" in head or cut != len(rest)


def endpoint_label(url):
    """An endpoint ``url`` as ``scheme://host[:port]/path``, or None when it does not parse cleanly.

    Whitespace anywhere makes it unparsable: urlsplit drops tabs and newlines, and the
    URL scan stops at whitespace, so either could otherwise miss a query behind one.
    """
    if any(c.isspace() for c in url):
        return None
    try:
        parts = urlsplit(url)
        parts.port  # raises ValueError for a port that is not a number in range
    except ValueError:
        return None
    label = f"{parts.scheme}://{parts.netloc.rpartition('@')[2]}{parts.path}"
    if not parts.scheme or not parts.hostname or has_url_secret(label):
        return None
    return label


def has_url_secret(text):
    """Whether ``text`` holds a URL with user info, a query or a fragment (which can carry a credential)."""
    return isinstance(text, str) and any(_url_parts(text[a:b])[1] for a, b in _urls(text))


def strip_url_secrets(text):
    """``text`` with the user info, query and fragment of every URL removed."""
    spans = _urls(text)
    if not spans:
        return text
    parts, last = [], 0
    for start, end in spans:
        parts += [text[last:start], _url_parts(text[start:end])[0]]
        last = end
    return "".join(parts) + text[last:]


def _under(field, paths):
    return any(field == p or field.startswith((p + ".", p + "[")) for p in paths)


def _is_identity(field):
    return _under(field, IDENTITY_PATHS)


def _is_secret(field):
    # A path under a secret one (a mapping where config.yaml expects the secret) is secret too.
    return field.rsplit(".", 1)[-1] in SECRET_NAMES or _under(field, SECRET_PATHS)


def _is_free_text(field):
    return field.rsplit(".", 1)[-1] in FREE_TEXT_NAMES


def _render(value):
    """One value as short text, or None (blank).

    Booleans render as on/off, datetimes in ISO UTC, lists comma-joined (— when
    empty), users, projects and groups as their tokens. A mapping raises TypeError:
    a secret nested in it could not be recognised by its key, so callers pass one
    dotted key per value.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return "on" if value else "off"
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            value = value.astimezone(timezone.utc)
        return value.strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Entity):
        return project_ref(value) if value.entity_type == "project" else user_ref(value)  # the ghost: [user:erased]
    if isinstance(value, Group):
        return group_ref(value)
    if isinstance(value, Mapping):
        raise TypeError("audit values must be flat: pass one dotted key per value, not a mapping")
    if isinstance(value, (list, tuple, set, frozenset)):
        items = sorted(value, key=str) if isinstance(value, (set, frozenset)) else value
        return ", ".join(_render(v) or "—" for v in items) if value else "—"
    return str(value) or None


_TOKEN_PREFIXES = ("[user:", "[project:", "[group:")


def _bounded(text):
    """``text`` cut to MAX_VALUE_LENGTH characters with …, never through a ``[kind:uuid]`` token.

    A token cut in half could no longer be found and scrubbed by erasure, so the cut
    moves back to the start of a token it would split; any other ``[`` (an endpoint
    key's) is cut through.
    """
    if len(text) <= MAX_VALUE_LENGTH:
        return text
    cut = text[:MAX_VALUE_LENGTH - 1]
    open_at = cut.rfind("[")
    tail = cut[open_at:]
    if open_at > cut.rfind("]") and any(p.startswith(tail) or tail.startswith(p) for p in _TOKEN_PREFIXES):
        cut = cut[:open_at]
    return cut + "…"


def _text(value):
    """A key, value or note as stored: rendered, emails redacted, bounded; None when blank."""
    text = _render(value)
    return None if text is None else _bounded(redact_emails(strip_url_secrets(text)))


def _blank(value):
    return value is None or value == "" or value == _UNSET


def _masked(old, new):
    """``(None, "(set)" / "(cleared)" / "(changed)")`` for a value that is never shown; ``(None, None)`` if both are blank."""
    if _blank(old) and _blank(new):
        return None, None
    if _blank(old):
        return None, "(set)"
    return None, "(cleared)" if _blank(new) else "(changed)"


def _is_url_key(key):
    """Whether ``key`` names a URL setting: its last dotted part ends in ``url`` (``url``, ``app.github_url``) or is ``endpoint``."""
    name = key.rsplit(".", 1)[-1].lower() if isinstance(key, str) else ""
    return name.endswith("url") or name == "endpoint"


def _unparsed_url(value):
    """Whether ``value`` is a URL setting that does not parse cleanly (no scheme, a space in it, …)."""
    return isinstance(value, str) and value != "" and endpoint_label(value) is None


def _over_stripped(url):
    """An unparsed ``url`` cut after its first ``?``, ``=`` or ``#``, with everything up to its last ``@`` dropped.

    It cannot be told reliably where its user info, query or fragment are, so it loses
    more than it needs to, never less. When its last ``@`` comes after the cut, the
    user info itself holds one of those characters and None is returned: the value is
    masked whole, since neither side of the ``@`` is known to be safe.
    """
    cuts = [i for i in (url.find("?"), url.find("="), url.find("#")) if i != -1]
    cut = min(cuts) + 1 if cuts else len(url)
    at = url.rfind("@")
    if at >= cut:
        return None
    return url[at + 1:cut]


def _values(key, old, new):
    """The stored ``(old_value, new_value)`` of a change to ``key``: masked when secret, or a URL with credentials."""
    if (isinstance(key, str) and _is_secret(key)) or isinstance(old, _Hidden) or isinstance(new, _Hidden):
        return _masked(old.value if isinstance(old, _Hidden) else old,
                       new.value if isinstance(new, _Hidden) else new)
    if _is_url_key(key) and (_unparsed_url(old) or _unparsed_url(new)):
        old_cut, new_cut = (_over_stripped(v) if _unparsed_url(v) else v for v in (old, new))
        if old_cut == new_cut or any(not cut and not _blank(v) for cut, v in ((old_cut, old), (new_cut, new))):
            # The change is all in the part cut off, or nothing of a URL is left to show.
            return _masked(old, new)
        return _text(old_cut), _text(new_cut)
    old_text, new_text = _render(old), _render(new)
    if has_url_secret(old_text) or has_url_secret(new_text):
        # A URL carrying a credential in its user info or query is shown only as changed.
        return _masked(old_text, new_text)
    return _text(old), _text(new)


def _unchanged(old, new):
    """Whether ``old`` → ``new`` is no change: equal, both blank (None, empty, unset) or both NaN.

    ``True == 1`` in Python, so a bool against a number is a change all the same.
    """
    old, new = (v.value if isinstance(v, _Hidden) else v for v in (old, new))
    if _blank(old) and _blank(new):
        return True
    if isinstance(old, float) and isinstance(new, float) and old != old and new != new:
        return True
    return isinstance(old, bool) == isinstance(new, bool) and old == new


def text_change(old, new):
    """The ``(old, new)`` pair to record for free text: never the text itself.

    Names and descriptions of groups, projects and keys are typed by people and can
    hold a name, an email or a secret, which erasure could not scrub. The pair is
    ``(None, "(set)")``, ``(None, "(cleared)")`` or ``(None, "(changed)")``, or
    ``(None, None)`` when unchanged (empty and None count as the same), which
    record_changes drops.
    """
    if (old or None) == (new or None):
        return None, None
    return _masked(old, new)


# Sentinel for ``actor=SYSTEM``: forces a system row (``actor_entity_id=None``) even inside a request context.
SYSTEM = object()


def _actor_id(actor):
    """The actor's entity id: None for SYSTEM, else ``actor``, else the logged-in user of the request, else None."""
    if actor is SYSTEM:
        return None
    if actor is None and has_request_context():
        actor = g.get("entity")
    return actor.id if actor is not None else None


class AuditAction:
    """The collector audit_action yields; pass it as ``parent`` / ``part_of``.

    It keeps the action's rows (as column values) until the block ends, so nothing
    about the action is in the session before.
    """

    def __init__(self, target, action, note, actor_id):
        self.target, self.target_ref = _target(target)
        self.key = _text(action)
        self.note = _text(note)
        self.actor_entity_id = actor_id
        self.created_at = utcnow()
        self.rows = []


def _fields(target, key, old, new, note):
    kind, ref = _target(target)
    old_value, new_value = _values(key, old, new)
    return {"target": kind, "target_ref": ref, "key": _text(key), "old_value": old_value,
            "new_value": new_value, "note": _text(note)}


def _check_parent(parent):
    """Refuse a child row as a parent: actions nest one level only, which erasure relies on."""
    if isinstance(parent, AuditLog) and parent.part_of is not None:
        raise ValueError("an audit child row cannot be a parent: actions nest one level only")


def record_audit(target, key=None, old=None, new=None, note=None, actor=None, part_of=None, created_at=None):
    """Add one audit row to the session and return it; the caller's commit writes it.

    Never commits, so the row is written together with the change it records, and a
    rollback drops both. ``target`` is what the change affected: an Entity (user or
    project), Group, APIKey or ModelConfig, a ``(kind, id)`` tuple, or a bare kind.
    ``key`` is the field that changed, or the action for a parent row. ``old`` and
    ``new`` are rendered as in _render, masked when ``key`` is secret, and cut to 200
    characters; email addresses become ``(email)`` in the key, both values and
    ``note``. ``actor`` is the Entity that made the change; when omitted it is the
    logged-in user of the current request, or None (the system) outside a request.

    ``part_of`` makes the row a child: of an added parent row, whose actor and
    ``created_at`` it takes, or of an audit_action collector, which keeps the row
    until its block ends (the function then returns None). A child row is refused
    as ``part_of`` (ValueError): actions nest one level only.
    """
    _check_parent(part_of)
    fields = _fields(target, key, old, new, note)
    if isinstance(part_of, AuditAction):
        part_of.rows.append(fields)
        return None
    if part_of is not None:
        if part_of.id is None:
            db.session.flush()
        fields.update(part_of=part_of.id, actor_entity_id=part_of.actor_entity_id, created_at=part_of.created_at)
    else:
        fields.update(actor_entity_id=_actor_id(actor), created_at=created_at or utcnow())
    row = AuditLog(**fields)
    db.session.add(row)
    return row


def record_changes(target, changes, action=None, note=None, actor=None, parent=None):
    """Record the fields of ``changes`` that changed, as one plain row or as one action.

    ``changes`` is ``{key: (old, new)}``, or a list of ``(key, (old, new))`` pairs when
    a key repeats (one ``group`` per membership). Unchanged fields are dropped, then:

    - nothing left: nothing is written;
    - with ``parent`` (an added parent row or an audit_action collector): every
      change is added as its child, each with ``note``; ``action`` is not used, and
      a child row as ``parent`` raises ValueError;
    - one left and no ``action``: one plain row with ``note``;
    - otherwise: a parent row (``key=action``, ``updated`` when none is given, with
      ``note``) and one child per change, all sharing one ``created_at`` and actor.

    Never commits. Returns the rows added to the session (none for a collector).
    """
    _check_parent(parent)
    pairs = changes.items() if isinstance(changes, Mapping) else changes
    changed = [(key, pair) for key, pair in pairs if not _unchanged(*pair)]
    if not changed:
        return []
    if parent is None and action is None and len(changed) == 1:
        key, (old, new) = changed[0]
        return [record_audit(target, key, old, new, note=note, actor=actor)]
    rows = []
    if parent is None:
        parent = record_audit(target, action or "updated", note=note, actor=actor)
        rows.append(parent)
        note = None
    for key, (old, new) in changed:
        rows.append(record_audit(target, key, old, new, note=note, part_of=parent))
    return [row for row in rows if row is not None]


def record_key_created(api_key, owner, note=None, actor=None):
    """Record a new key: a ``created`` parent with ``owner``, ``key_type`` and ``expires_at`` children.

    ``owner`` is the user or project the key belongs to. The key's name is typed by
    people, so it is left out like other free text (see text_change); the viewer shows
    the key's current name through the target. A key that never expires shows
    ``never``. ``note`` is ``via OAuth`` for a key minted by an OAuth approval. Never
    commits; the key must be flushed so it has its uuid.
    """
    return record_changes(api_key, {
        "owner": (None, owner),
        "key_type": (None, api_key.key_type),
        "expires_at": (None, api_key.expires_at or "never"),
    }, action="created", note=note, actor=actor)


def record_consent(target, model_name, changes, via, actor=None):
    """Record the consent timestamps one call set, for the user or project ``target``.

    ``changes`` is ``{"consented_at" / "early_access_at": (None, time)}`` for the
    timestamps this call set (see services.consent.fill_consent); nothing is written
    when it is empty. One timestamp is one row, two are a ``consent`` parent with
    both as children. The note names the model and the path: ``m1, web`` or ``m1, api``.
    Never commits.
    """
    changed = sum(1 for old, new in changes.values() if old != new)
    return record_changes(target, changes, action="consent" if changed > 1 else None,
                          note=f"{model_name}, {via}", actor=actor)


@contextmanager
def audit_action(target, action, note=None, actor=None):
    """Collect the rows of an action whose changes come from several places.

    Yields a collector to pass as ``parent`` (record_changes, record_config_change) or
    ``part_of`` (record_audit). Nothing about the action is in the session while the
    block runs. When the block ends:

    - no rows collected: nothing is added;
    - one row: it is added as a plain row, with the action's note when it has none;
    - two or more: the parent row (``key=action``) is added and flushed for its id,
      then the children with ``part_of`` set.

    When the block raises, nothing is added and the exception propagates. Never
    commits, updates or deletes: committing is the caller's job, once, after the block.
    """
    collector = AuditAction(target, action, note, _actor_id(actor))
    yield collector
    shared = {"actor_entity_id": collector.actor_entity_id, "created_at": collector.created_at}
    if len(collector.rows) == 1:
        fields = collector.rows[0]
        db.session.add(AuditLog(**{**fields, **shared, "note": fields["note"] or collector.note}))
    elif collector.rows:
        parent = AuditLog(target=collector.target, target_ref=collector.target_ref, key=collector.key,
                          note=collector.note, **shared)
        db.session.add(parent)
        db.session.flush()
        db.session.add_all([AuditLog(**fields, **shared, part_of=parent.id) for fields in collector.rows])


def _names_someone(text):
    return isinstance(text, str) and bool(_email_spans(text))


def _list_key(items):
    """How config_changes names the items of a list: by ``name``, by ``url``, or by position.

    A list of mappings that all carry a unique ``name`` (models) is keyed by it, one
    that all carry a unique ``url`` (endpoints) by that, so a reorder is no change and
    a path names the model or endpoint. A URL is parsed whole and used as scheme, host,
    port and path only: user info, query and fragment can carry a credential. Anything
    else, a URL that does not parse cleanly, or a key holding an email address, is
    keyed by position.
    """
    for field in ("name", "url"):
        keys = [item.get(field) if isinstance(item, Mapping) else None for item in items]
        if not all(isinstance(k, str) for k in keys):
            continue
        keys = [endpoint_label(k) if field == "url" else strip_url_secrets(k) for k in keys]
        if None not in keys and not any(_names_someone(k) for k in keys) and len(set(keys)) == len(keys):
            return keys
    return [str(i) for i in range(len(items))]


def _flatten(value, path, out):
    """``{dotted path: leaf}`` of a config.yaml value; see config_changes."""
    if path and (_is_secret(path) or _is_identity(path) or _is_free_text(path)):
        # Opaque: its keys and values are never looked at, however it is shaped.
        out[path] = _Hidden(value)
    elif isinstance(value, Mapping) and value:
        if not path and any(_names_someone(key) for key in value):
            # Top-level keys holding an address go into one opaque entry; the rest as usual.
            named = {k: v for k, v in value.items() if _names_someone(k)}
            out[EMAIL_KEYS_PATH] = _Hidden(named)
            for key, item in value.items():
                if key not in named:
                    _flatten(item, str(key), out)
        elif any(_names_someone(key) for key in value):
            out[path] = _Hidden(value)  # keyed by email address, like app.email_themes
        else:
            for key, item in value.items():
                _flatten(item, f"{path}.{key}" if path else str(key), out)
    elif isinstance(value, list) and any(isinstance(item, (Mapping, list)) for item in value):
        for key, item in zip(_list_key(value), value):
            _flatten(item, f"{path}[{key}]", out)
    elif value is None or value == {} or value == []:
        out[path] = _Literal("null" if value is None else "{}" if value == {} else "[]")
    elif any(_names_someone(v) or has_url_secret(v) for v in (value if isinstance(value, list) else [value])):
        out[path] = _Hidden(value)
    else:
        out[path] = value
    return out


def config_changes(old, new):
    """``{dotted path: (old, new)}`` for every leaf of a config.yaml mapping that differs.

    Nested mappings become dotted paths (``rate_limiting.chat``), lists of mappings
    are keyed as in ``_list_key`` (``models[m1].endpoints[http://a].api_key``), and
    lists of plain values stay one value. A path only on one side is paired with an
    unset value (blank), which differs from an explicit null (``null``), ``{}`` and
    ``[]``; an empty value that gains items (``models: []`` → a model), or the
    reverse, is reported only through the items' paths. Secret paths, paths that name users (IDENTITY_PATHS) and any key or value
    holding an email address are opaque: they show only as (set), (changed) or
    (cleared). Paths follow the order of ``new``, then those only in ``old``.
    """
    before = _flatten(old, "", {}) if old else {}
    after = _flatten(new, "", {}) if new else {}
    paths = list(after) + [p for p in before if p not in after]
    changes = {p: (before.get(p, _UNSET), after.get(p, _UNSET)) for p in paths}
    return {p: pair for p, pair in changes.items()
            if not _unchanged(*pair) and not _placeholder_for(p, pair, before, after)}


_PLACEHOLDERS = (_Literal("[]"), _Literal("{}"), _Literal("null"))


def _expanded(flat, path):
    return any(p.startswith((path + "[", path + ".")) for p in flat)


def _placeholder_for(path, pair, before, after):
    """Whether ``pair`` only says that an empty value (``[]``, ``{}``, null) became items, or the reverse.

    ``models: []`` → one model flattens to ``models`` going from ``[]`` to unset plus
    the model's own paths; those paths already record the change, so the placeholder
    is not a change of its own.
    """
    old, new = pair
    return ((old in _PLACEHOLDERS and new == _UNSET and _expanded(after, path))
            or (new in _PLACEHOLDERS and old == _UNSET and _expanded(before, path)))


def _model_names(config):
    """The names config_changes gives the models of a config.yaml mapping (see _list_key)."""
    models = config.get("models") if isinstance(config, Mapping) else None
    if isinstance(models, list) and any(isinstance(m, (Mapping, list)) for m in models):
        return set(_list_key(models))
    return set()


def record_config_change(old, new, parent, models=True):
    """Add one child of ``parent`` per changed path between config ``old`` and ``new``.

    - A path outside ``models`` is a ``config`` row: id = its top-level section,
      key = the dotted path.
    - ``models[m1].<field>`` is a ``model`` row: id = ``m1``, key = ``<field>``. A
      model added or removed in the file is one ``created`` / ``deleted`` row.
    - With ``models=False`` the ``models`` section is skipped altogether: the model
      sync records those changes itself.

    ``parent`` is an audit_action collector or an added parent row. Never commits.
    Returns the number of rows recorded.
    """
    before, after = _model_names(old), _model_names(new)
    count, seen = 0, set()
    for path, (old_value, new_value) in config_changes(old, new).items():
        section = path.split(".", 1)[0].split("[", 1)[0]
        if section == "models" and not models:
            continue
        if path.startswith("models["):
            names = [n for n in before | after if path.startswith(f"models[{n}]")]
            name = max(names, key=len) if names else path[len("models["):].partition("]")[0]
            field = path[len(f"models[{name}]"):]
            if (name in after) != (name in before):
                if name in seen:
                    continue
                seen.add(name)
                record_audit(("model", name), "created" if name in after else "deleted", part_of=parent)
            else:
                record_audit(("model", name), field.lstrip("."), old_value, new_value, part_of=parent)
        else:
            record_audit(("config", section), path, old_value, new_value, part_of=parent)
        count += 1
    return count

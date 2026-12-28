"""API key expiry: the TTL limits per key type, and revoking keys once they expire.

Each key type has its own maximum TTL (0 = no limit, which allows "never"):

- normal: ``api.keys.max_ttl`` (the deprecated ``api.keys.ttl`` is its
  fallback); no limit when unset;
- admin: ``api.keys.max_admin_ttl``; one week when unset;
- monitoring: ``api.keys.max_monitor_ttl``; no limit when unset.

A key's default TTL is ``api.keys.default_ttl`` (0 = never), lowered to the
type's maximum when it is larger ("never" counts as larger than any finite
maximum). Without ``default_ttl``, the default is the type's maximum, or
"never" when the type has no limit.

An expired key is simply revoked: ``revoked_at`` is set to its ``expires_at``
and ``revoked_by_entity_id`` stays NULL (a system revocation), so every
liveness check keeps testing ``revoked_at`` alone. The background expirer does
this within a minute; ``revoke_if_expired`` closes that gap where a request
must not see an overdue key as live.

Lowering a type's maximum also shortens its existing live keys: the expirer
lowers ``expires_at`` to now plus the maximum wherever it is later (or NULL,
"never"). This only goes one way; raising a maximum again restores nothing.
"""

import logging
import re
import threading
import time
from datetime import datetime, timedelta
from typing import Optional

from flask import current_app
from sqlalchemy import func, or_, select, text, update

from lumen.extensions import db
from lumen.models.api_key import KEY_TYPE_ADMIN, KEY_TYPE_MONITORING, KEY_TYPE_NORMAL, APIKey
from lumen.services.audit import SYSTEM, audit_action, record_audit
from lumen.timeutils import utcnow

logger = logging.getLogger(__name__)

EXPIRE_INTERVAL = 60
# Upper bound on any TTL, so a typo like 999999999w cannot overflow the expiry datetime.
MAX_KEY_TTL = 100 * 365 * 86400
# Default of api.keys.max_admin_ttl: the longest TTL of an admin key when unset.
ADMIN_KEY_MAX_TTL = 7 * 86400
# PostgreSQL advisory lock key clamp_key_expiry holds until it commits. Any fixed
# bigint no other code in the database uses (see commands.STATS_WALK_LOCK_KEY).
CLAMP_LOCK_KEY = 7_172_093_405_175

_TTL_RE = re.compile(r"(0|([0-9]+)([hdw]))")
_TTL_UNIT_SECONDS = {"h": 3600, "d": 86400, "w": 7 * 86400}

# Preset TTLs (seconds, label) offered by the "Expires after" dropdown.
KEY_TTL_PRESETS = [
    (86400, "1 day"),
    (7 * 86400, "7 days"),
    (30 * 86400, "30 days"),
    (90 * 86400, "90 days"),
    (365 * 86400, "1 year"),
]


def parse_key_ttl(value) -> int:
    """Seconds for an ``api.keys`` TTL value: ``0`` or ``<n>h``/``<n>d``/``<n>w``.

    Raises ValueError for anything else (garbage, negative, blank, a bare number,
    or more than MAX_KEY_TTL).
    """
    if isinstance(value, bool):
        raise ValueError(f"invalid key TTL {value!r}")
    match = _TTL_RE.fullmatch(str(value).strip()) if isinstance(value, (int, str)) else None
    if not match:
        raise ValueError(f"invalid key TTL {value!r}")
    if match.group(1) == "0":
        return 0
    seconds = int(match.group(2)) * _TTL_UNIT_SECONDS[match.group(3)]
    if seconds > MAX_KEY_TTL:
        raise ValueError(f"key TTL {value!r} exceeds 100 years")
    return seconds


def key_type_caps() -> dict[str, int]:
    """The live maximum TTL in seconds per key type (0 = no limit)."""
    return {
        KEY_TYPE_NORMAL: current_app.config.get("KEY_TTL", 0),
        KEY_TYPE_ADMIN: current_app.config.get("KEY_MAX_ADMIN_TTL", ADMIN_KEY_MAX_TTL),
        KEY_TYPE_MONITORING: current_app.config.get("KEY_MAX_MONITOR_TTL", 0),
    }


def _key_ttl_limits(key_type: str) -> tuple[int, bool, int]:
    """``(longest, never_allowed, default)`` TTL in seconds for a key type (0 = never)."""
    caps = key_type_caps()
    cap = caps.get(key_type, caps[KEY_TYPE_NORMAL])
    default = current_app.config.get("KEY_DEFAULT_TTL")
    if default is None:
        default = cap
    elif cap and (default == 0 or default > cap):
        default = cap
    if cap:
        return cap, False, default
    return MAX_KEY_TTL, True, default


def resolve_key_ttl(requested: Optional[int] = None, key_type: str = KEY_TYPE_NORMAL) -> int:
    """The TTL in seconds (0 = never) for a new or edited key of ``key_type``.

    Nothing requested gives the type's default. Otherwise the request must be
    at most the type's longest TTL, and 0 (never) only where the type allows
    it (see the module docstring). Raises ValueError for a disallowed request.
    """
    longest, never_allowed, default = _key_ttl_limits(key_type)
    if requested is None:
        return default
    if isinstance(requested, bool) or not isinstance(requested, int) or requested < 0:
        raise ValueError("ttl must be a whole number of seconds, 0 or more")
    if requested == 0 and not never_allowed:
        kind = "admin keys" if key_type == KEY_TYPE_ADMIN else "keys"
        raise ValueError(f"{kind} must expire: ttl cannot be 0 (never)")
    if requested > longest:
        raise ValueError(f"ttl cannot exceed {longest} seconds")
    return requested


def _ttl_label(seconds: int) -> str:
    """Human label for a TTL that is not a preset, in the largest whole unit."""
    for unit, size in (("year", 365 * 86400), ("week", 7 * 86400), ("day", 86400), ("hour", 3600)):
        if seconds % size == 0:
            n = seconds // size
            return f"{n} {unit}{'' if n == 1 else 's'}"
    return f"{seconds} seconds"


def key_ttl_choices(selected: Optional[int] = None, key_type: str = KEY_TYPE_NORMAL) -> list[tuple[int, str, bool]]:
    """``(seconds, label, selected)`` options for the "Expires after" dropdown.

    Where the type allows "never" (0): every preset plus "Never". Otherwise the
    presets up to the type's longest TTL, plus that longest TTL itself, which
    is always offered. The type's default is pre-selected; a ``selected`` TTL
    the type allows is pre-selected instead, and offered even when it is not
    a preset.
    """
    longest, never_allowed, default = _key_ttl_limits(key_type)
    if never_allowed:
        choices = [(s, label, False) for s, label in KEY_TTL_PRESETS] + [(0, "Never", False)]
    else:
        choices = [(s, label, False) for s, label in KEY_TTL_PRESETS if s <= longest]
        if not any(s == longest for s, _, _ in choices):
            choices.append((longest, _ttl_label(longest), False))
    try:
        selected = default if selected is None else resolve_key_ttl(selected, key_type)
    except ValueError:
        selected = default
    if not any(s == selected for s, _, _ in choices):
        choices.append((selected, _ttl_label(selected), False))
        # Ascending, with "Never" (0) last.
        choices.sort(key=lambda c: c[0] or float("inf"))
    return [(s, label, s == selected) for s, label, _ in choices]


def key_expires_at(ttl: int) -> Optional[datetime]:
    """Absolute expiry for a key given its TTL from now; None when ttl is 0 (never).

    Whole seconds, the resolution expiries are shown and audited at: two resets in
    the same second give the same expiry, so the second changes and records nothing.
    """
    return (utcnow() + timedelta(seconds=ttl)).replace(microsecond=0) if ttl else None


def expire_keys() -> int:
    """Revoke every live key whose expiry has passed. Idempotent; always commits."""
    revoked = db.session.execute(
        update(APIKey)
        .where(APIKey.revoked_at.is_(None), APIKey.expires_at <= utcnow())
        .values(revoked_at=APIKey.expires_at)
    ).rowcount
    db.session.commit()
    return revoked


def _over_cap(key_type: str, limit: datetime):
    """Live keys of ``key_type`` that expire later than ``limit``, or never."""
    return (
        APIKey.key_type == key_type,
        APIKey.revoked_at.is_(None),
        or_(APIKey.expires_at.is_(None), APIKey.expires_at > limit),
    )


def count_keys_over_cap(caps: dict[str, int]) -> dict[str, int]:
    """How many live keys per type ``clamp_key_expiry`` would shorten under ``caps``.

    ``caps`` maps key types to a maximum TTL in seconds; a cap of 0 (no limit)
    shortens nothing.
    """
    now = utcnow()
    counts = {}
    for key_type, cap in caps.items():
        counts[key_type] = db.session.execute(
            select(func.count()).select_from(APIKey).where(*_over_cap(key_type, now + timedelta(seconds=cap)))
        ).scalar_one() if cap else 0
    return counts


def clamp_key_expiry() -> dict[str, int]:
    """Lower every live key's expiry to at most now plus its type's maximum TTL.

    Never keys count as later than any maximum. Guarded, so a second or a
    concurrent run changes nothing more. Logs one warning when keys change;
    always commits. Returns the number of keys shortened per type.

    On PostgreSQL concurrent runs (one per replica) take CLAMP_LOCK_KEY first and
    read the time only once they hold it: a run that read it before waiting would
    find the keys the other run clamped a moment later still over its own, earlier
    limit, and clamp and audit them a second time.
    """
    if db.engine.dialect.name == "postgresql":
        db.session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": CLAMP_LOCK_KEY})
    now = utcnow()
    shortened = {}
    # One action per run: a parent with one expires_at child per shortened key, a
    # plain row for a single key, nothing when no key changed.
    with audit_action("key", "max TTL clamp", actor=SYSTEM) as parent:
        for key_type, cap in key_type_caps().items():
            if not cap:
                continue
            limit = now + timedelta(seconds=cap)
            # Locked, so a concurrent run waits and then finds them no longer over the cap;
            # the guarded UPDATE returns only the keys this run shortened, one audit row each.
            keys = db.session.execute(
                select(APIKey).where(*_over_cap(key_type, limit)).order_by(APIKey.id).with_for_update()
            ).scalars().all()
            if not keys:
                continue
            old_expiry = {key.id: key.expires_at for key in keys}
            shortened_ids = set(db.session.execute(
                update(APIKey)
                .where(APIKey.id.in_(old_expiry), *_over_cap(key_type, limit))
                .values(expires_at=limit)
                .returning(APIKey.id)
            ).scalars())
            for key in keys:
                if key.id in shortened_ids:
                    record_audit(key, "expires_at", old_expiry[key.id], limit, part_of=parent)
            if shortened_ids:
                shortened[key_type] = len(shortened_ids)
    db.session.commit()
    if shortened:
        logger.warning(
            "Shortened API keys to their type's maximum TTL: %s",
            ", ".join(f"{key_type} {count}" for key_type, count in shortened.items()),
        )
    return shortened


def revoke_if_expired(api_key: APIKey) -> bool:
    """Revoke ``api_key`` now if it is live but past its expiry. Commits if it does.

    Returns True when the key was overdue as loaded, so the caller must reject it.
    """
    now = utcnow()
    if api_key.revoked_at is not None or api_key.expires_at is None or api_key.expires_at > now:
        return False
    # Guarded like expire_keys on the row as it is now, not as it was loaded: a
    # concurrent manual revoke is never overwritten, and a key an OAuth overwrite
    # refreshed in the meantime (new secret, new expiry) is left alone.
    db.session.execute(
        update(APIKey)
        .where(APIKey.id == api_key.id, APIKey.revoked_at.is_(None), APIKey.expires_at <= now)
        .values(revoked_at=APIKey.expires_at)
    )
    db.session.commit()
    db.session.refresh(api_key)
    return True


def start_key_expirer(app):
    """Background daemon that revokes expired keys and shortens keys over their type's
    maximum TTL, at startup and then every 60 s."""

    def run():
        while True:
            try:
                with app.app_context():
                    expire_keys()
                    clamp_key_expiry()
            except Exception:
                logger.exception("key expirer error")
            time.sleep(EXPIRE_INTERVAL)

    t = threading.Thread(target=run, daemon=True)
    t.start()

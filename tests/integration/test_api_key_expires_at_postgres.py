"""``api_keys.expires_at`` as the migration chain builds it.

The SQLite suite builds the schema with ``create_all`` and never runs Alembic,
so keeping existing keys unexpiring, the column comments and the index are only
provable here (as is the clamp's guarded UPDATE on PostgreSQL), on a database the real chain migrated over existing rows. The
module steps its private database back below the revision and up again, so it
runs against ``pg_migrated_isolated`` and leaves it at head.
"""
from datetime import datetime, timedelta

import pytest
from sqlalchemy import text

from lumen.extensions import db
from lumen.services.key_expiry import clamp_key_expiry, count_keys_over_cap, key_type_caps
from lumen.timeutils import utcnow
from tests.integration.conftest import migrate_db, pg_app

pytestmark = pytest.mark.postgres

_BEFORE = "5006b6594383"
_REVISION = "b1c2d3e4f5a6"
_CREATED = datetime(2026, 1, 1, 12, 0, 0)
_EXPIRES_AT_COMMENT = (
    "UTC time the key expires and is revoked (revoked_at set to this value); "
    "null if the key never expires"
)
_REVOKED_BY_COMMENT = (
    "Entity (user) that revoked this key; null while usable, for keys revoked before "
    "this column existed, for system revocations (OAuth code replay, key expiry), or if the revoker was deleted"
)
_OLD_REVOKED_BY_COMMENT = (
    "Entity (user) that revoked this key; null while usable, for keys revoked before "
    "this column existed, for system revocations (OAuth code replay), or if the revoker was deleted"
)


def _seed(engine):
    with engine.begin() as conn:
        entity_id = conn.execute(text(
            "INSERT INTO entities (entity_type, name, initials, active) "
            "VALUES ('user', 'expires-at', 'EA', true) RETURNING id"
        )).scalar()
        for name, revoked_at in [("live", None), ("revoked", _CREATED)]:
            conn.execute(text(
                "INSERT INTO api_keys (entity_id, name, key_hash, requests, input_tokens,"
                " output_tokens, audio_seconds, cost, created_at, revoked_at)"
                " VALUES (:e, :name, :name, 0, 0, 0, 0, 0, :created, :revoked_at)"
            ), {"e": entity_id, "name": name, "created": _CREATED, "revoked_at": revoked_at})


def _comments(conn):
    return dict(conn.execute(text("""
        SELECT attname, col_description('api_keys'::regclass, attnum)
        FROM pg_attribute
        WHERE attrelid = 'api_keys'::regclass AND attname IN ('expires_at', 'revoked_by_entity_id')
    """)).all())


def _has_index(conn):
    return conn.execute(text(
        "SELECT COUNT(*) FROM pg_indexes WHERE tablename = 'api_keys' AND indexname = 'ix_api_keys_expires_at'"
    )).scalar() == 1


def test_upgrade_keeps_existing_keys_unexpiring_and_downgrade_drops_column(pg_migrated_isolated):
    url, engine = pg_migrated_isolated
    migrate_db(url, "downgrade", _BEFORE)
    _seed(engine)
    engine.dispose()

    migrate_db(url, "upgrade", _REVISION)
    with engine.connect() as conn:
        expires = dict(conn.execute(text("SELECT name, expires_at FROM api_keys")).all())
        assert _comments(conn) == {"expires_at": _EXPIRES_AT_COMMENT, "revoked_by_entity_id": _REVOKED_BY_COMMENT}
        assert _has_index(conn)
    assert expires == {"live": None, "revoked": None}
    engine.dispose()

    migrate_db(url, "downgrade", _BEFORE)
    with engine.connect() as conn:
        columns = set(conn.execute(text(
            "SELECT column_name FROM information_schema.columns WHERE table_name = 'api_keys'"
        )).scalars())
        assert _comments(conn) == {"revoked_by_entity_id": _OLD_REVOKED_BY_COMMENT}
        assert not _has_index(conn)
    assert "expires_at" not in columns
    engine.dispose()

    migrate_db(url, "upgrade", "head")


def test_clamp_key_expiry_on_postgres(pg_migrated_isolated):
    """The guarded clamp UPDATE on a migrated database: Never and over-cap keys only, once."""
    url, engine = pg_migrated_isolated
    migrate_db(url, "upgrade", "head")
    now = utcnow()
    with engine.begin() as conn:
        # The clamp covers every key in the table: drop the keys the migration test above
        # seeded (its live Never key would be shortened too) so the counts below are this test's own.
        conn.execute(text("DELETE FROM api_keys"))
        entity_id = conn.execute(text(
            "INSERT INTO entities (entity_type, name, initials, active) "
            "VALUES ('user', 'clamp', 'CL', true) RETURNING id"
        )).scalar()
        for name, key_type, expires_at, revoked_at in [
            ("n-never", "normal", None, None),
            ("n-year", "normal", now + timedelta(days=365), None),
            ("n-week", "normal", now + timedelta(days=7), None),
            ("n-revoked", "normal", None, now),
            ("a-week", "admin", now + timedelta(days=7), None),
            ("m-never", "monitoring", None, None),
        ]:
            conn.execute(text(
                "INSERT INTO api_keys (entity_id, name, key_hash, key_type, requests, input_tokens,"
                " output_tokens, audio_seconds, cost, created_at, expires_at, revoked_at)"
                " VALUES (:e, :name, :name, :t, 0, 0, 0, 0, 0, :created, :expires_at, :revoked_at)"
            ), {"e": entity_id, "name": name, "t": key_type, "created": now,
                "expires_at": expires_at, "revoked_at": revoked_at})
    engine.dispose()

    with pg_app(url) as app, app.app_context():
        try:
            app.config.update(KEY_TTL=30 * 86400, KEY_MAX_ADMIN_TTL=86400, KEY_MAX_MONITOR_TTL=0)
            assert count_keys_over_cap(key_type_caps()) == {"normal": 2, "admin": 1, "monitoring": 0}
            assert clamp_key_expiry() == {"normal": 2, "admin": 1}
            assert clamp_key_expiry() == {}
        finally:
            db.session.remove()
            db.engine.dispose()

    with engine.connect() as conn:
        expires = dict(conn.execute(text(
            "SELECT name, expires_at FROM api_keys WHERE entity_id = :e"), {"e": entity_id}).all())
    engine.dispose()
    limit = now + timedelta(days=30)
    assert expires["n-never"] == expires["n-year"]
    assert limit <= expires["n-never"] < limit + timedelta(minutes=1)
    assert expires["n-week"] < limit
    assert expires["n-revoked"] is None
    assert now + timedelta(days=1) <= expires["a-week"] < now + timedelta(days=1, minutes=1)
    assert expires["m-never"] is None

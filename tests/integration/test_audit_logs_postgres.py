"""``audit_logs`` as the migration chain builds it.

The SQLite suite builds the schema with ``create_all`` and never runs Alembic,
so the column types and comments, the category and target-type checks, the
indexes and the actor FK's ``ON DELETE RESTRICT`` are only provable here.
"""
import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from lumen.models.audit_log import AuditLog

from .conftest import migrate_db

pytestmark = pytest.mark.postgres

_BEFORE = "e9a1c3d5f7b2"
_REVISION = "f2b4d6e8a0c1"
_COLUMNS = {
    "id": ("integer", True),
    "created_at": ("timestamp without time zone", True),
    "actor_entity_id": ("integer", False),
    "category": ("character varying(32)", True),
    "target_type": ("character varying(16)", False),
    "target_ref": ("character varying(128)", False),
    "message": ("text", True),
}


def _table_exists(conn):
    return conn.execute(text("SELECT to_regclass('audit_logs')")).scalar() is not None


def _columns(conn):
    return {
        name: (sql_type, not_null, comment)
        for name, sql_type, not_null, comment in conn.execute(text("""
            SELECT attname, format_type(atttypid, atttypmod), attnotnull,
                   col_description('audit_logs'::regclass, attnum)
            FROM pg_attribute
            WHERE attrelid = 'audit_logs'::regclass AND attnum > 0 AND NOT attisdropped
        """)).all()
    }


def test_upgrade_creates_audit_logs_and_downgrade_drops_it(pg_migrated_isolated):
    url, engine = pg_migrated_isolated
    migrate_db(url, "downgrade", _BEFORE)
    with engine.connect() as conn:
        assert not _table_exists(conn)
    engine.dispose()

    migrate_db(url, "upgrade", _REVISION)
    with engine.connect() as conn:
        columns = _columns(conn)
        assert set(columns) == set(_COLUMNS)
        for name, (sql_type, not_null) in _COLUMNS.items():
            assert columns[name] == (sql_type, not_null, AuditLog.__table__.columns[name].comment), name
        assert conn.execute(text("SELECT obj_description('audit_logs'::regclass, 'pg_class')")).scalar() \
            == AuditLog.__table__.comment
        indexes = set(conn.execute(text(
            "SELECT indexname FROM pg_indexes WHERE tablename = 'audit_logs'")).scalars())
        assert {"ix_audit_logs_created_at", "ix_audit_logs_actor_entity_id_created_at",
                "ix_audit_logs_target_type_target_ref_created_at"} <= indexes
        fk = conn.execute(text("""
            SELECT con.confdeltype, con.confrelid::regclass::text FROM pg_constraint con
            WHERE con.contype = 'f' AND con.conrelid = 'audit_logs'::regclass
        """)).one()
        assert tuple(fk) == ("r", "entities")
    with engine.begin() as conn:
        actor = conn.execute(text(
            "INSERT INTO entities (entity_type, email, name, initials, active, uuid)"
            " VALUES ('user', 'audit-mig@example.com', 'Audit Mig', 'AM', true, gen_random_uuid())"
            " RETURNING id"
        )).scalar_one()
        conn.execute(text(
            "INSERT INTO audit_logs (created_at, actor_entity_id, category, target_type, target_ref, message)"
            " VALUES (now() AT TIME ZONE 'utc', :a, 'user', 'user', 'some-uuid', 'joined')"
        ), {"a": actor})
    # RESTRICT: a user who still has audit rows cannot be deleted.
    with pytest.raises(IntegrityError, match="audit_logs"):
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM entities WHERE id = :a"), {"a": actor})
    for column, value, check in [("category", "'nonsense'", "ck_audit_logs_category"),
                                 ("target_type", "'nonsense'", "ck_audit_logs_target_type")]:
        values = {"category": "'user'", "target_type": "NULL", column: value}
        with pytest.raises(IntegrityError, match=check):
            with engine.begin() as conn:
                conn.execute(text(
                    "INSERT INTO audit_logs (created_at, category, target_type, message)"
                    f" VALUES (now() AT TIME ZONE 'utc', {values['category']}, {values['target_type']}, 'x')"
                ))
    engine.dispose()

    migrate_db(url, "downgrade", _BEFORE)
    with engine.connect() as conn:
        assert not _table_exists(conn)
    engine.dispose()

    migrate_db(url, "upgrade", "head")

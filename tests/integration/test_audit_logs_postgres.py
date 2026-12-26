"""``audit_logs`` as the migration chain builds it.

The SQLite suite builds the schema with ``create_all`` and never runs Alembic,
so the column types and comments, the target check, the indexes and the
``ON DELETE RESTRICT`` of the actor and part_of FKs are only provable here.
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
    "part_of": ("integer", False),
    "target": ("character varying(16)", True),
    "target_ref": ("character varying(128)", False),
    "key": ("character varying(255)", False),
    "old_value": ("text", False),
    "new_value": ("text", False),
    "note": ("character varying(255)", False),
}
_INDEXES = {
    "audit_logs_pkey": "(id)",
    "ix_audit_logs_created_at": "(created_at)",
    "ix_audit_logs_actor_entity_id_created_at": "(actor_entity_id, created_at)",
    "ix_audit_logs_target_target_ref_created_at": "(target, target_ref, created_at)",
    "ix_audit_logs_target_key_created_at": "(target, key, created_at)",
    "ix_audit_logs_part_of": "(part_of)",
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
        indexes = {
            name: definition[definition.rindex("("):]
            for name, definition in conn.execute(text(
                "SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'audit_logs'")).all()
        }
        assert indexes == _INDEXES
        fks = conn.execute(text("""
            SELECT a.attname, con.confdeltype, con.confrelid::regclass::text FROM pg_constraint con
            JOIN pg_attribute a ON a.attrelid = con.conrelid AND a.attnum = con.conkey[1]
            WHERE con.contype = 'f' AND con.conrelid = 'audit_logs'::regclass
        """)).all()
        assert sorted(tuple(fk) for fk in fks) == [("actor_entity_id", "r", "entities"),
                                                   ("part_of", "r", "audit_logs")]
    with engine.begin() as conn:
        actor = conn.execute(text(
            "INSERT INTO entities (entity_type, email, name, initials, active, uuid)"
            " VALUES ('user', 'audit-mig@example.com', 'Audit Mig', 'AM', true, gen_random_uuid())"
            " RETURNING id"
        )).scalar_one()
        parent = conn.execute(text(
            "INSERT INTO audit_logs (created_at, actor_entity_id, target, target_ref, key)"
            " VALUES (now() AT TIME ZONE 'utc', :a, 'user', 'some-uuid', 'signup') RETURNING id"
        ), {"a": actor}).scalar_one()
        conn.execute(text(
            "INSERT INTO audit_logs (created_at, actor_entity_id, part_of, target, target_ref, key, new_value, note)"
            " VALUES (now() AT TIME ZONE 'utc', :a, :p, 'user', 'some-uuid', 'group', '[group:g]', 'auto-join')"
        ), {"a": actor, "p": parent})
    # RESTRICT: a user who still has audit rows cannot be deleted, nor a parent that still has children.
    with pytest.raises(IntegrityError, match="audit_logs"):
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM entities WHERE id = :a"), {"a": actor})
    with pytest.raises(IntegrityError, match="audit_logs_part_of_fkey"):
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM audit_logs WHERE id = :p"), {"p": parent})
    with pytest.raises(IntegrityError, match="ck_audit_logs_target"):
        with engine.begin() as conn:
            conn.execute(text(
                "INSERT INTO audit_logs (created_at, target, key) VALUES (now() AT TIME ZONE 'utc', 'chat', 'x')"))
    engine.dispose()

    migrate_db(url, "downgrade", _BEFORE)
    with engine.connect() as conn:
        assert not _table_exists(conn)
    engine.dispose()

    migrate_db(url, "upgrade", "head")

"""The constraints of ``audit_logs`` that only PostgreSQL enforces.

The SQLite suite builds the schema with ``create_all`` and does not enforce
foreign keys, so the ``ON DELETE RESTRICT`` of the actor and part_of FKs and the
target check are only provable here, on the migrated head schema. The schema
itself (types, indexes) is compared with the models, and the migration
round-tripped, by test_migrations_postgres.py; the comments are checked here.
"""
import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from lumen.models.audit_log import AuditLog

pytestmark = pytest.mark.postgres


def _refused(conn, sql, params, match):
    """``sql`` fails with an IntegrityError matching ``match``; the transaction stays usable."""
    with pytest.raises(IntegrityError, match=match):
        with conn.begin_nested():
            conn.execute(text(sql), params)


def test_actor_and_parent_are_restrict_and_target_is_checked(pg_migrated):
    with pg_migrated.connect() as conn, conn.begin() as outer:
        actor = conn.execute(text(
            "INSERT INTO entities (entity_type, email, name, initials, active, uuid)"
            " VALUES ('user', 'audit-pg@example.com', 'Audit PG', 'AP', true, gen_random_uuid())"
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

        # A user who still has audit rows cannot be deleted, nor a parent that still has children.
        _refused(conn, "DELETE FROM entities WHERE id = :a", {"a": actor}, "audit_logs")
        _refused(conn, "DELETE FROM audit_logs WHERE id = :p", {"p": parent}, "audit_logs_part_of_fkey")
        # The new system target is allowed; unknown targets are refused.
        conn.execute(text(
            "INSERT INTO audit_logs (created_at, target, target_ref, key)"
            " VALUES (now() AT TIME ZONE 'utc', 'system', 'database', 'upgrade')"
        ))
        _refused(conn, "INSERT INTO audit_logs (created_at, target, key) VALUES (now() AT TIME ZONE 'utc', 'chat', 'x')",
                 {}, "ck_audit_logs_target")
        outer.rollback()  # the database is shared by the session: leave nothing behind


def test_audit_logs_carries_its_comments(pg_migrated):
    """The table and every column carry the model's comment (the log is read by people)."""
    with pg_migrated.connect() as conn:
        table = conn.execute(text("SELECT obj_description('audit_logs'::regclass, 'pg_class')")).scalar()
        columns = dict(conn.execute(text(
            "SELECT attname, col_description('audit_logs'::regclass, attnum) FROM pg_attribute"
            " WHERE attrelid = 'audit_logs'::regclass AND attnum > 0 AND NOT attisdropped")).all())
    assert table == AuditLog.__table__.comment
    assert columns == {c.name: c.comment for c in AuditLog.__table__.columns}

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory


def test_project_device_revision_round_trip():
    revision = ScriptDirectory("migrations").get_revision("c476a1b2c3d4").module
    engine = sa.create_engine("sqlite://")
    try:
        with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
            conn.exec_driver_sql("CREATE TABLE entities (id INTEGER PRIMARY KEY, entity_type TEXT)")
            conn.exec_driver_sql("CREATE TABLE auth_requests (id INTEGER PRIMARY KEY)")
            conn.exec_driver_sql("CREATE TABLE api_keys (id INTEGER PRIMARY KEY, entity_id INTEGER, client_id TEXT, revoked_at DATETIME)")
            conn.exec_driver_sql("INSERT INTO entities VALUES (1,'user'),(2,'project')")
            conn.exec_driver_sql("INSERT INTO auth_requests VALUES (1)")
            revision.upgrade()
            assert sa.inspect(conn).has_table("project_invitations")
            assert conn.exec_driver_sql("SELECT project_id FROM auth_requests").one() == (None,)
            conn.exec_driver_sql("INSERT INTO auth_requests VALUES (2,2)")
            conn.exec_driver_sql("INSERT INTO api_keys VALUES (1,1,'cli',NULL),(2,2,NULL,NULL),(3,2,'cli',NULL)")
            revision.downgrade()
            assert not sa.inspect(conn).has_table("project_invitations")
            assert conn.exec_driver_sql("SELECT * FROM auth_requests").all() == [(1,)]
            assert conn.exec_driver_sql("SELECT id FROM api_keys WHERE revoked_at IS NULL ORDER BY id").all() == [(1,), (2,)]
    finally:
        engine.dispose()

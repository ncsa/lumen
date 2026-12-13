"""The scheduling-overrides revision on real PostgreSQL.

Steps this module's database back to the previous head, seeds a model and an
endpoint, upgrades and checks the new columns are nullable, NULL on existing
rows and carry their comments, then downgrades and checks they are gone. A
second test checks the model and the migrated schema agree, so ``db.create_all``
and an upgraded database build the same thing.
"""

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import text

from lumen.models.model_config import ModelConfig

from .conftest import migrate_db

pytestmark = pytest.mark.postgres

PREVIOUS = "b7c9d1e3f5a7"
NEW = {
    "model_configs": ["sched_max_inflight", "sched_max_queue", "sched_max_wait",
                      "sched_affinity_ttl", "sched_affinity_grace"],
    "model_endpoints": ["max_inflight"],
}


def _columns(conn):
    """{(table, column): (is_nullable, data_type, comment)} for the new columns that exist."""
    rows = conn.execute(text(
        "SELECT c.table_name, c.column_name, c.is_nullable, c.data_type, "
        "col_description((c.table_schema || '.' || c.table_name)::regclass, c.ordinal_position) "
        "FROM information_schema.columns c "
        "WHERE c.table_name IN ('model_configs', 'model_endpoints') "
        "AND c.column_name IN ('sched_max_inflight', 'sched_max_queue', 'sched_max_wait', "
        "'sched_affinity_ttl', 'sched_affinity_grace', 'max_inflight')"
    )).all()
    return {(t, c): (n, d, comment) for t, c, n, d, comment in rows}


def test_autogenerate_proposes_no_scheduling_changes(pg_migrated_isolated):
    _, engine = pg_migrated_isolated
    with engine.connect() as conn:
        diffs = compare_metadata(MigrationContext.configure(conn), ModelConfig.metadata)
    flat = [d for diff in diffs for d in (diff if isinstance(diff, list) else [diff])]
    assert [d for d in flat if "sched_" in repr(d) or "max_inflight" in repr(d)] == []


def test_upgrade_adds_nullable_columns_and_downgrade_drops_them(pg_migrated_isolated):
    url, engine = pg_migrated_isolated
    migrate_db(url, "downgrade", PREVIOUS)
    with engine.connect() as conn:
        assert _columns(conn) == {}

    with engine.begin() as conn:
        model_id = conn.execute(text(
            "INSERT INTO model_configs (model_name, input_cost_per_million, output_cost_per_million,"
            " needs_ack, early_access, disabled) VALUES ('sched-mig', 1, 2, false, false, false) RETURNING id"
        )).scalar()
        conn.execute(text(
            "INSERT INTO model_endpoints (model_config_id, url, api_key, active, healthy)"
            " VALUES (:m, 'http://gpu/v1', 'k', true, false)"
        ), {"m": model_id})

    migrate_db(url, "upgrade", "head")

    with engine.connect() as conn:
        columns = _columns(conn)
        assert set(columns) == {(t, c) for t, cs in NEW.items() for c in cs}
        for (table, column), (nullable, data_type, comment) in columns.items():
            assert nullable == "YES"
            assert comment.startswith("Scheduling: ")
            assert data_type == ("double precision" if column in {
                "sched_max_wait", "sched_affinity_ttl", "sched_affinity_grace"} else "integer")
        assert conn.execute(text(
            "SELECT sched_max_inflight, sched_max_queue, sched_max_wait, sched_affinity_ttl,"
            " sched_affinity_grace FROM model_configs WHERE id = :m"
        ), {"m": model_id}).one() == (None,) * 5
        assert conn.execute(text(
            "SELECT max_inflight FROM model_endpoints WHERE model_config_id = :m"
        ), {"m": model_id}).scalar() is None

    migrate_db(url, "downgrade", PREVIOUS)
    with engine.connect() as conn:
        assert _columns(conn) == {}
    migrate_db(url, "upgrade", "head")

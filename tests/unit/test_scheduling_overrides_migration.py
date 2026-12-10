"""Round-trip the scheduling-overrides revision on SQLite.

The full chain is PostgreSQL-only (see
``tests/integration/test_scheduling_overrides_migration_postgres.py``), but each
revision must stay dialect-portable. This runs the revision's upgrade() and
downgrade() against SQLite tables built from the current models minus the new
columns, as the previous head left them.
"""
import importlib.util
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from lumen.models.model_config import ModelConfig
from lumen.models.model_endpoint import ModelEndpoint

_REVISION_PATH = (
    Path(__file__).resolve().parents[2]
    / "migrations" / "versions" / "9652623e424c_scheduling_overrides.py"
)
MODEL_COLUMNS = {"sched_max_inflight", "sched_max_queue", "sched_max_wait",
                 "sched_affinity_ttl", "sched_affinity_grace"}


def _revision_module():
    spec = importlib.util.spec_from_file_location("scheduling_overrides_revision", _REVISION_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _old_table(metadata, model, dropped):
    """``model``'s table as plain columns, without ``dropped`` or any foreign key."""
    return sa.Table(
        model.__tablename__, metadata,
        *[sa.Column(c.name, c.type, primary_key=c.primary_key, nullable=c.nullable)
          for c in model.__table__.columns if c.name not in dropped],
    )


def _run(engine, fn):
    with engine.connect() as conn:
        ctx = MigrationContext.configure(conn)
        with ctx.begin_transaction():
            with Operations.context(ctx):
                fn()
        conn.commit()


@pytest.fixture
def engine(tmp_path):
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'scheduling_overrides_rev.db'}")
    metadata = sa.MetaData()
    _old_table(metadata, ModelConfig, MODEL_COLUMNS)
    _old_table(metadata, ModelEndpoint, {"max_inflight"})
    metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(sa.text(
            "INSERT INTO model_configs (id, model_name, input_cost_per_million, output_cost_per_million,"
            " needs_ack, early_access, disabled) VALUES (1, 'm', 1, 2, 0, 0, 0)"
        ))
        conn.execute(sa.text(
            "INSERT INTO model_endpoints (id, model_config_id, url, api_key, active, healthy)"
            " VALUES (1, 1, 'http://gpu/v1', 'k', 1, 0)"
        ))
    yield engine
    engine.dispose()


def _columns(engine, table):
    return {c["name"]: c for c in sa.inspect(engine).get_columns(table)}


def test_upgrade_adds_nullable_columns_and_downgrade_drops_them(engine):
    module = _revision_module()
    _run(engine, module.upgrade)

    model_cols = _columns(engine, "model_configs")
    endpoint_cols = _columns(engine, "model_endpoints")
    assert MODEL_COLUMNS <= set(model_cols)
    assert "max_inflight" in endpoint_cols
    assert all(model_cols[name]["nullable"] for name in MODEL_COLUMNS)
    assert endpoint_cols["max_inflight"]["nullable"]
    with engine.connect() as conn:
        # Existing rows read NULL: "use the global default".
        assert conn.execute(sa.text(
            f"SELECT {', '.join(sorted(MODEL_COLUMNS))} FROM model_configs"
        )).one() == (None,) * len(MODEL_COLUMNS)
        assert conn.execute(sa.text("SELECT max_inflight FROM model_endpoints")).scalar() is None

    _run(engine, module.downgrade)
    assert not MODEL_COLUMNS & set(_columns(engine, "model_configs"))
    assert "max_inflight" not in _columns(engine, "model_endpoints")
    with engine.connect() as conn:
        assert conn.execute(sa.text("SELECT count(*) FROM model_endpoints")).scalar() == 1


def test_migration_comments_match_the_models():
    module = _revision_module()
    for name, type_, comment in module._MODEL_COLUMNS:
        column = ModelConfig.__table__.columns[name]
        assert column.comment == comment
        assert type(column.type) is type(type_)
    assert ModelEndpoint.__table__.columns["max_inflight"].comment == module._ENDPOINT_COMMENT

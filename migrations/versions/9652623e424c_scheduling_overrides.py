"""Add per-model scheduling overrides and endpoint max_inflight

Revision ID: 9652623e424c
Revises: b7c9d1e3f5a7
Create Date: 2026-12-10 00:00:00.000000

Nullable columns synced from config.yaml (models[].scheduling and
models[].endpoints[].max_inflight). NULL means "use the global default", so
existing rows need no backfill. batch_alter_table keeps the statements portable.
"""

import sqlalchemy as sa
from alembic import op

revision = "9652623e424c"
down_revision = "b7c9d1e3f5a7"
branch_labels = None
depends_on = None

_MODEL_COLUMNS = [
    ("sched_max_inflight", sa.Integer(),
     "Scheduling: requests running at once per endpoint; NULL = use scheduling.defaults.max_inflight"),
    ("sched_max_queue", sa.Integer(),
     "Scheduling: requests waiting for this model (0 = no queue); NULL = use scheduling.defaults.max_queue"),
    ("sched_max_wait", sa.Float(),
     "Scheduling: seconds a request may wait in the queue; NULL = use scheduling.defaults.max_wait"),
    ("sched_affinity_ttl", sa.Float(),
     "Scheduling: seconds a session prefers its last endpoint (0 = off); NULL = use scheduling.defaults.affinity_ttl"),
    ("sched_affinity_grace", sa.Float(),
     "Scheduling: seconds to wait for the preferred endpoint (0 = never); NULL = use scheduling.defaults.affinity_grace"),
]
_ENDPOINT_COMMENT = "Scheduling: requests running at once on this endpoint; NULL = use the model or global default"


def upgrade():
    with op.batch_alter_table("model_configs") as batch_op:
        for name, type_, comment in _MODEL_COLUMNS:
            batch_op.add_column(sa.Column(name, type_, nullable=True, comment=comment))
    with op.batch_alter_table("model_endpoints") as batch_op:
        batch_op.add_column(sa.Column("max_inflight", sa.Integer(), nullable=True, comment=_ENDPOINT_COMMENT))


def downgrade():
    with op.batch_alter_table("model_endpoints") as batch_op:
        batch_op.drop_column("max_inflight")
    with op.batch_alter_table("model_configs") as batch_op:
        for name, _type, _comment in reversed(_MODEL_COLUMNS):
            batch_op.drop_column(name)

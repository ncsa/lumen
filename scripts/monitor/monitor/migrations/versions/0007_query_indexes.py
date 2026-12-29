"""query indexes

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-28

`daily_stats` gains an index on `(model, source, day)` for the per-model reads
that do not lead on `day`: the dashboard's latest row per model, the totals
run's watermarks and the model detail page. `samples` gains an index on
`sampled_at` for the retention prune and the latest-probe lookup, which do not
filter on `model`. Neither changes any data.

"""
from alembic import op

# revision identifiers, used by Alembic.
revision = '0007'
down_revision = '0006'
branch_labels = None
depends_on = None


def upgrade():
    op.create_index('ix_daily_stats_model_source_day', 'daily_stats', ['model', 'source', 'day'])
    op.create_index('ix_samples_sampled_at', 'samples', ['sampled_at'])


def downgrade():
    op.drop_index('ix_samples_sampled_at', table_name='samples')
    op.drop_index('ix_daily_stats_model_source_day', table_name='daily_stats')

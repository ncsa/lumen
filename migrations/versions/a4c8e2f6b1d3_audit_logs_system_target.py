"""Allow 'system' as an audit_logs target

Revision ID: a4c8e2f6b1d3
Revises: f2b4d6e8a0c1
Create Date: 2026-12-28 00:00:00.000000

Adds 'system' to audit_logs.target so operator maintenance commands
(flask upgrade, check-stats --fix, backfill-aggregate) record their
actions cleanly under target='system'.
"""

import sqlalchemy as sa
from alembic import op

revision = "a4c8e2f6b1d3"
down_revision = "f2b4d6e8a0c1"
branch_labels = None
depends_on = None

_OLD_CHECK = "target IN ('user', 'project', 'group', 'key', 'model', 'config')"
_NEW_CHECK = "target IN ('user', 'project', 'group', 'key', 'model', 'config', 'system')"

_OLD_TARGET_COMMENT = "Kind of object the change affected: user, project, group, key, model or config"
_NEW_TARGET_COMMENT = "Kind of object the change affected: user, project, group, key, model, config or system"
_OLD_REF_COMMENT = ("Public id of the affected object: a uuid, a model_name or a top-level config section; "
                    "null when there is none. Never a name or email, and not a foreign key")
_NEW_REF_COMMENT = ("Public id of the affected object: a uuid, a model_name, a top-level config section or "
                    "a system component; null when there is none. Never a name or email, and not a foreign key")


def upgrade():
    op.drop_constraint("ck_audit_logs_target", "audit_logs", type_="check")
    op.create_check_constraint("ck_audit_logs_target", "audit_logs", _NEW_CHECK)
    op.alter_column("audit_logs", "target", existing_type=sa.String(16), nullable=False,
                    comment=_NEW_TARGET_COMMENT)
    op.alter_column("audit_logs", "target_ref", existing_type=sa.String(128), nullable=True,
                    comment=_NEW_REF_COMMENT)


def downgrade():
    op.alter_column("audit_logs", "target_ref", existing_type=sa.String(128), nullable=True,
                    comment=_OLD_REF_COMMENT)
    op.alter_column("audit_logs", "target", existing_type=sa.String(16), nullable=False,
                    comment=_OLD_TARGET_COMMENT)
    op.drop_constraint("ck_audit_logs_target", "audit_logs", type_="check")
    op.create_check_constraint("ck_audit_logs_target", "audit_logs", _OLD_CHECK)

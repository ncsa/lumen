"""Add the audit_logs table

Revision ID: f2b4d6e8a0c1
Revises: e9a1c3d5f7b2
Create Date: 2026-12-14 00:00:00.000000

One row per change to Lumen's configuration: who made it (null for the
system), when, a category and a message. Users appear in messages only as
[user:<uuid>] tokens. The actor FK is ON DELETE SET NULL as a safety net;
erase-entity moves an erased user's rows to the ghost entity first.

SQLite dev uses ``create_all`` + stamp head and never runs this chain, so
only the PostgreSQL path needs to be correct.
"""

import sqlalchemy as sa
from alembic import op

revision = "f2b4d6e8a0c1"
down_revision = "e9a1c3d5f7b2"
branch_labels = None
depends_on = None

_TABLE_COMMENT = "Audit log of every change to Lumen's configuration, and of users' chat deletions; append-only"
_COMMENTS = {
    "id": "Primary key",
    "created_at": "UTC timestamp when the change was made",
    "actor_entity_id": ("Entity that made the change; null when the system made it "
                        "(startup, config watcher, background jobs, CLI)"),
    "category": "Kind of change: user, group, project, key, coins, model, config or chat",
    "message": "What changed; users appear only as [user:<uuid>] tokens, never by name or email",
}


def upgrade():
    op.create_table(
        "audit_logs",
        sa.Column("id", sa.Integer(), primary_key=True, comment=_COMMENTS["id"]),
        sa.Column("created_at", sa.DateTime(), nullable=False, comment=_COMMENTS["created_at"]),
        sa.Column("actor_entity_id", sa.Integer(), sa.ForeignKey("entities.id", ondelete="SET NULL"),
                  nullable=True, comment=_COMMENTS["actor_entity_id"]),
        sa.Column("category", sa.String(32), nullable=False, comment=_COMMENTS["category"]),
        sa.Column("message", sa.Text(), nullable=False, comment=_COMMENTS["message"]),
        sa.CheckConstraint(
            "category IN ('user', 'group', 'project', 'key', 'coins', 'model', 'config', 'chat')",
            name="ck_audit_logs_category",
        ),
        comment=_TABLE_COMMENT,
    )
    op.create_index("ix_audit_logs_created_at", "audit_logs", ["created_at"])
    op.create_index("ix_audit_logs_actor_entity_id_created_at", "audit_logs", ["actor_entity_id", "created_at"])


def downgrade():
    op.drop_index("ix_audit_logs_actor_entity_id_created_at", table_name="audit_logs")
    op.drop_index("ix_audit_logs_created_at", table_name="audit_logs")
    op.drop_table("audit_logs")

"""Add the append-only audit_logs table

Revision ID: f2b4d6e8a0c1
Revises: e9a1c3d5f7b2
Create Date: 2026-12-14 00:00:00.000000

One row per changed field: when, who made it (null for the system), the kind
of object (target) and its public id (not a foreign key), the field (key), its
old and new value and an optional note. Rows of one action point at the
action's parent row through part_of. Users appear in values only as
[user:<uuid>] tokens. Both foreign keys are ON DELETE RESTRICT: erase-entity
removes the erased user's traces from the table, children before parents,
before it deletes the user.

SQLite dev uses ``create_all`` + stamp head and never runs this chain, so
only the PostgreSQL path needs to be correct.
"""

import sqlalchemy as sa
from alembic import op

revision = "f2b4d6e8a0c1"
down_revision = "e9a1c3d5f7b2"
branch_labels = None
depends_on = None

_TABLE_COMMENT = "Append-only audit log: one row per changed field, grouped into actions through part_of"
_COMMENTS = {
    "id": "Primary key",
    "created_at": "UTC timestamp when the change was made; the same for every row of one action",
    "actor_entity_id": ("Entity that made the change; null when the system made it (startup, config watcher, "
                        "background jobs, CLI). RESTRICT: erase-entity moves an erased user's rows to the ghost first"),
    "part_of": ("Parent row of the action this row belongs to; null for a parent row or a single-row action. "
                "One level only: a parent is never itself a child"),
    "target": "Kind of object the change affected: user, project, group, key, model, config or system",
    "target_ref": ("Public id of the affected object: a uuid, a model_name, a top-level config section or "
                   "a system component; null when there is none. Never a name or email, and not a foreign key"),
    "key": ("Field that changed (a column or a dotted config path); for a parent row the action "
            "(signup, created, deleted, config save, ...)"),
    "old_value": ("Value before the change, as short text; null when there was none. Users appear only as "
                  "[user:<uuid>] tokens; secrets and free text are never stored"),
    "new_value": ("Value after the change, as short text; (set), (changed) or (cleared) for secrets and "
                  "free text; null when there is none"),
    "note": "Extra information for the viewer only, for example auto-join, reload or web; usually null",
}
_INDEXES = {
    "ix_audit_logs_created_at": ["created_at"],
    "ix_audit_logs_actor_entity_id_created_at": ["actor_entity_id", "created_at"],
    "ix_audit_logs_target_target_ref_created_at": ["target", "target_ref", "created_at"],
    "ix_audit_logs_target_key_created_at": ["target", "key", "created_at"],
    "ix_audit_logs_part_of": ["part_of"],
}


def upgrade():
    op.create_table(
        "audit_logs",
        sa.Column("id", sa.Integer(), primary_key=True, comment=_COMMENTS["id"]),
        sa.Column("created_at", sa.DateTime(), nullable=False, comment=_COMMENTS["created_at"]),
        sa.Column("actor_entity_id", sa.Integer(), sa.ForeignKey("entities.id", ondelete="RESTRICT"),
                  nullable=True, comment=_COMMENTS["actor_entity_id"]),
        sa.Column("part_of", sa.Integer(), sa.ForeignKey("audit_logs.id", ondelete="RESTRICT"),
                  nullable=True, comment=_COMMENTS["part_of"]),
        sa.Column("target", sa.String(16), nullable=False, comment=_COMMENTS["target"]),
        sa.Column("target_ref", sa.String(128), nullable=True, comment=_COMMENTS["target_ref"]),
        sa.Column("key", sa.String(255), nullable=True, comment=_COMMENTS["key"]),
        sa.Column("old_value", sa.Text(), nullable=True, comment=_COMMENTS["old_value"]),
        sa.Column("new_value", sa.Text(), nullable=True, comment=_COMMENTS["new_value"]),
        sa.Column("note", sa.String(255), nullable=True, comment=_COMMENTS["note"]),
        sa.CheckConstraint(
            "target IN ('user', 'project', 'group', 'key', 'model', 'config', 'system')",
            name="ck_audit_logs_target",
        ),
        comment=_TABLE_COMMENT,
    )
    for name, columns in _INDEXES.items():
        op.create_index(name, "audit_logs", columns)


def downgrade():
    for name in reversed(list(_INDEXES)):
        op.drop_index(name, table_name="audit_logs")
    op.drop_table("audit_logs")

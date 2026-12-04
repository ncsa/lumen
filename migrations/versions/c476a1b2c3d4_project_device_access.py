"""Pending project invitations and project-scoped device approval."""
from alembic import op
import sqlalchemy as sa

revision = "c476a1b2c3d4"
down_revision = "b7c9d1e3f5a7"
branch_labels = depends_on = None


def upgrade():
    op.create_table(
        "project_invitations",
        sa.Column("id", sa.Integer(), primary_key=True, comment="Primary key"),
        sa.Column("uuid", sa.Uuid(), nullable=False, unique=True, comment="Opaque identifier for external use only"),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("entities.id", ondelete="CASCADE"), nullable=False, comment="Inviting project"),
        sa.Column("email", sa.String(256), nullable=False, comment="Exact email the provider must verify"),
        sa.UniqueConstraint("email", "project_id", name="uq_project_invitation"),
        comment="Pending user-role memberships claimed by verified email",
    )
    with op.batch_alter_table("auth_requests") as batch:
        batch.add_column(sa.Column("project_id", sa.Integer(), comment="Project owning the device key; null for personal keys"))
        batch.create_foreign_key("fk_auth_request_project", "entities", ["project_id"], ["id"], ondelete="CASCADE")


def downgrade():
    # Older workers must never redeem these requests as personal keys, or
    # accept membership-bound keys after losing the revocation logic.
    op.execute("DELETE FROM auth_requests WHERE project_id IS NOT NULL")
    op.execute("UPDATE api_keys SET revoked_at = CURRENT_TIMESTAMP WHERE revoked_at IS NULL AND client_id IS NOT NULL "
               "AND entity_id IN (SELECT id FROM entities WHERE entity_type = 'project')")
    with op.batch_alter_table("auth_requests") as batch:
        batch.drop_constraint("fk_auth_request_project", type_="foreignkey")
        batch.drop_column("project_id")
    op.drop_table("project_invitations")

from datetime import datetime
from typing import Optional

from sqlalchemy.orm import Mapped, mapped_column

from lumen.timeutils import utcnow

from ..extensions import db

AUDIT_CATEGORIES = ("user", "group", "project", "key", "coins", "model", "config", "chat")


class AuditLog(db.Model):
    """One change to Lumen's configuration: who did it, when, and what.

    Rows are written by lumen.services.audit.record_audit in the same
    transaction as the change, and are never updated or deleted, except that
    erase-entity moves an erased user's rows to the ghost entity. Messages name
    users only by their UUID token ([user:<uuid>]), never by name or email.
    """

    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(db.Integer, primary_key=True, comment="Primary key")
    created_at: Mapped[datetime] = mapped_column(db.DateTime, default=utcnow, nullable=False, comment="UTC timestamp when the change was made")
    actor_entity_id: Mapped[Optional[int]] = mapped_column(db.Integer, db.ForeignKey("entities.id", ondelete="SET NULL"), comment="Entity that made the change; null when the system made it (startup, config watcher, background jobs, CLI)")
    category: Mapped[str] = mapped_column(db.String(32), nullable=False, comment="Kind of change: user, group, project, key, coins, model, config or chat")
    message: Mapped[str] = mapped_column(db.Text, nullable=False, comment="What changed; users appear only as [user:<uuid>] tokens, never by name or email")

    __table_args__ = (
        db.CheckConstraint(
            "category IN (" + ", ".join(f"'{c}'" for c in AUDIT_CATEGORIES) + ")",
            name="ck_audit_logs_category",
        ),
        db.Index("ix_audit_logs_created_at", "created_at"),
        db.Index("ix_audit_logs_actor_entity_id_created_at", "actor_entity_id", "created_at"),
        {"comment": "Audit log of every change to Lumen's configuration, and of users' chat deletions; append-only"},
    )

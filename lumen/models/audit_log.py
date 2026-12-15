from datetime import datetime
from typing import Optional

from sqlalchemy.orm import Mapped, mapped_column

from lumen.timeutils import utcnow

from ..extensions import db

AUDIT_CATEGORIES = ("user", "group", "project", "key", "coins", "model", "config", "chat")
AUDIT_TARGET_TYPES = ("user", "project", "group", "key", "model", "config")


def _in(column, values):
    return f"{column} IN (" + ", ".join(f"'{v}'" for v in values) + ")"


class AuditLog(db.Model):
    """One change to Lumen's configuration: who did it, to what, when, and what changed.

    Append-only: rows are written by lumen.services.audit.record_audit in the
    same transaction as the change, and no app path updates or deletes them.
    The single exception is erase-entity (lumen/services/erasure.py), which
    removes every trace of the erased user. Messages name users only by their
    UUID token ([user:<uuid>]), never by name or email.
    """

    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(db.Integer, primary_key=True, comment="Primary key")
    created_at: Mapped[datetime] = mapped_column(db.DateTime, default=utcnow, nullable=False, comment="UTC timestamp when the change was made")
    actor_entity_id: Mapped[Optional[int]] = mapped_column(db.Integer, db.ForeignKey("entities.id", ondelete="RESTRICT"), comment="Entity that made the change; null when the system made it (startup, config watcher, background jobs, CLI). RESTRICT: erase-entity moves an erased user's rows to the ghost first")
    category: Mapped[str] = mapped_column(db.String(32), nullable=False, comment="Kind of change: user, group, project, key, coins, model, config or chat")
    target_type: Mapped[Optional[str]] = mapped_column(db.String(16), comment="Kind of thing the change affected: user, project, group, key, model or config; null when there is none")
    target_ref: Mapped[Optional[str]] = mapped_column(db.String(128), comment="Public id of the affected thing: a uuid, a model_name or a config path; never a name or email, and not a foreign key")
    message: Mapped[str] = mapped_column(db.Text, nullable=False, comment="What changed, with old and new values; users appear only as [user:<uuid>] tokens, never by name or email")

    __table_args__ = (
        db.CheckConstraint(_in("category", AUDIT_CATEGORIES), name="ck_audit_logs_category"),
        db.CheckConstraint(_in("target_type", AUDIT_TARGET_TYPES), name="ck_audit_logs_target_type"),
        db.Index("ix_audit_logs_created_at", "created_at"),
        db.Index("ix_audit_logs_actor_entity_id_created_at", "actor_entity_id", "created_at"),
        db.Index("ix_audit_logs_target_type_target_ref_created_at", "target_type", "target_ref", "created_at"),
        {"comment": "Append-only audit log of every change to Lumen's configuration, and of users' chat deletions"},
    )

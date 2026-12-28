from datetime import datetime
from typing import Optional

from sqlalchemy.orm import Mapped, mapped_column

from lumen.timeutils import utcnow

from ..extensions import db

AUDIT_TARGETS = ("user", "project", "group", "key", "model", "config", "system")


class AuditLog(db.Model):
    """One change: when, who, the kind of object and its id, the field, its old and new value.

    Rows of one action point at the action's parent row through part_of (one level
    only). Append-only: rows are added by lumen.services.audit in the same transaction
    as the change, and no app path updates or deletes them. The single exception is
    erase-entity (lumen/services/erasure.py), which removes every trace of the erased
    user. Values name users only by their UUID token ([user:<uuid>]), never by name or
    email.
    """

    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(db.Integer, primary_key=True, comment="Primary key")
    created_at: Mapped[datetime] = mapped_column(db.DateTime, default=utcnow, nullable=False, comment="UTC timestamp when the change was made; the same for every row of one action")
    actor_entity_id: Mapped[Optional[int]] = mapped_column(db.Integer, db.ForeignKey("entities.id", ondelete="RESTRICT"), comment="Entity that made the change; null when the system made it (startup, config watcher, background jobs, CLI). RESTRICT: erase-entity moves an erased user's rows to the ghost first")
    part_of: Mapped[Optional[int]] = mapped_column(db.Integer, db.ForeignKey("audit_logs.id", ondelete="RESTRICT"), comment="Parent row of the action this row belongs to; null for a parent row or a single-row action. One level only: a parent is never itself a child")
    target: Mapped[str] = mapped_column(db.String(16), nullable=False, comment="Kind of object the change affected: user, project, group, key, model, config or system")
    target_ref: Mapped[Optional[str]] = mapped_column(db.String(128), comment="Public id of the affected object: a uuid, a model_name, a top-level config section or a system component; null when there is none. Never a name or email, and not a foreign key")
    key: Mapped[Optional[str]] = mapped_column(db.String(255), comment="Field that changed (a column or a dotted config path); for a parent row the action (signup, created, deleted, config save, ...)")
    old_value: Mapped[Optional[str]] = mapped_column(db.Text, comment="Value before the change, as short text; null when there was none. Users appear only as [user:<uuid>] tokens; secrets and free text are never stored")
    new_value: Mapped[Optional[str]] = mapped_column(db.Text, comment="Value after the change, as short text; (set), (changed) or (cleared) for secrets and free text; null when there is none")
    note: Mapped[Optional[str]] = mapped_column(db.String(255), comment="Extra information for the viewer only, for example auto-join, reload or web; usually null")

    __table_args__ = (
        db.CheckConstraint("target IN (" + ", ".join(f"'{t}'" for t in AUDIT_TARGETS) + ")",
                           name="ck_audit_logs_target"),
        db.Index("ix_audit_logs_created_at", "created_at"),
        db.Index("ix_audit_logs_actor_entity_id_created_at", "actor_entity_id", "created_at"),
        db.Index("ix_audit_logs_target_target_ref_created_at", "target", "target_ref", "created_at"),
        db.Index("ix_audit_logs_target_key_created_at", "target", "key", "created_at"),
        db.Index("ix_audit_logs_part_of", "part_of"),
        {"comment": "Append-only audit log: one row per changed field, grouped into actions through part_of"},
    )

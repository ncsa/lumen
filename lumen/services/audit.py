"""Write rows to the audit log (audit_logs).

Messages never contain a user's name or email: a user appears only as the
token ``[user:<uuid>]`` from ``user_ref``, resolved to the current name when
the log is viewed. Projects and groups carry their name at the time of the
change plus a token, so the viewer can show the current name and a deleted
one still reads sensibly.
"""

from flask import g, has_request_context

from lumen.extensions import db
from lumen.models.audit_log import AuditLog


def record_audit(category, message, actor=None):
    """Add an audit row to the session; the caller's commit writes it.

    Never commits, so the row is written together with the change it records,
    and a rollback drops both. ``actor`` is the Entity that made the change;
    when omitted it is the logged-in user of the current request, or None (the
    system) outside a request. Routes authenticated by an API key pass it
    explicitly, because there ``g.entity`` can be a project.
    """
    if actor is None and has_request_context():
        actor = g.get("entity")
    db.session.add(AuditLog(
        category=category,
        message=message,
        actor_entity_id=actor.id if actor is not None else None,
    ))


def user_ref(entity):
    """The token that names a user in an audit message: ``[user:<uuid>]``."""
    return f"[user:{entity.uuid}]"


def group_ref(group):
    """A group in an audit message: its current name and ``[group:<uuid>]``."""
    return f"{group.name} [group:{group.uuid}]"


def project_ref(project):
    """A project in an audit message: its current name and ``[project:<uuid>]``."""
    return f"{project.name} [project:{project.uuid}]"

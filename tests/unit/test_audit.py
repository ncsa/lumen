"""record_audit and the ref helpers in lumen/services/audit.py, and the audit_logs model."""
import pytest
from flask import g
from sqlalchemy.exc import IntegrityError

from lumen.extensions import db
from lumen.models.audit_log import AuditLog
from lumen.models.entity import Entity
from lumen.models.group import Group
from lumen.services.audit import group_ref, project_ref, record_audit, user_ref
from tests.conftest import assert_audit_names_no_one, audit_rows, make_project


def _user(name="Audrey Auditor", email="audrey.auditor@example.com"):
    user = Entity(entity_type="user", email=email, name=name, initials="AA", active=True)
    db.session.add(user)
    db.session.commit()
    return user


def test_actor_defaults_to_the_session_user(app):
    with app.app_context():
        user = _user()
        with app.test_request_context("/"):
            g.entity = user
            record_audit("user", "did a thing")
        db.session.commit()
        assert audit_rows() == [("user", user.id, "did a thing")]


def test_actor_is_none_in_a_request_without_a_user(app):
    with app.app_context():
        with app.test_request_context("/"):
            g.entity = None
            record_audit("config", "anonymous")
        db.session.commit()
        assert audit_rows() == [("config", None, "anonymous")]


def test_actor_is_none_outside_a_request(app):
    with app.app_context():
        record_audit("model", "system change")
        db.session.commit()
        assert audit_rows() == [("model", None, "system change")]


def test_explicit_actor_wins_over_the_session_user(app):
    with app.app_context():
        session_user = _user()
        other = _user("Other Person", "other.person@example.com")
        with app.test_request_context("/"):
            g.entity = session_user
            record_audit("key", "made by other", actor=other)
        db.session.commit()
        assert audit_rows() == [("key", other.id, "made by other")]


def test_record_audit_never_commits_and_a_rollback_writes_nothing(app):
    with app.app_context():
        record_audit("user", "rolled back")
        db.session.rollback()
        assert audit_rows() == []


def test_created_at_is_set(app):
    with app.app_context():
        record_audit("user", "timed")
        db.session.commit()
        row = db.session.execute(db.select(AuditLog)).scalar_one()
        assert row.created_at is not None
        assert row.created_at.tzinfo is None


def test_unknown_category_is_refused(app):
    with app.app_context():
        record_audit("nonsense", "bad category")
        with pytest.raises(IntegrityError):
            db.session.commit()
        db.session.rollback()


def test_refs(app):
    with app.app_context():
        user = _user()
        group = Group(name="Auditors", active=True)
        db.session.add(group)
        db.session.commit()
        project = make_project("Ledger Lab")
        assert user_ref(user) == f"[user:{user.uuid}]"
        assert group_ref(group) == f"Auditors [group:{group.uuid}]"
        assert project_ref(project) == f"Ledger Lab [project:{project.uuid}]"


def test_user_ref_keeps_name_and_email_out_of_messages(app):
    with app.app_context():
        user = _user()
        record_audit("user", f"{user_ref(user)} joined", actor=user)
        db.session.commit()
        assert_audit_names_no_one(user)


def test_no_pii_assertion_catches_a_name(app):
    """The shared assertion later sub-issues rely on actually fails on a leak."""
    with app.app_context():
        user = _user()
        record_audit("user", f"{user.name} joined", actor=user)
        db.session.commit()
        with pytest.raises(AssertionError, match="names"):
            assert_audit_names_no_one(user)

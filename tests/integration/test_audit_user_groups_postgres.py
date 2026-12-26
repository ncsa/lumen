"""Two real Edit User saves adding the same groups at once: one wins, one gets 409 (#862).

SQLite serialises whole transactions, so the race between two saves that have both
read the user's memberships only happens on PostgreSQL: there the second save's
membership INSERT waits on the first one's and then trips UNIQUE(group_id, entity_id).
"""
import threading
import uuid
from http import HTTPStatus

import pytest
from sqlalchemy import func, select

from lumen.blueprints.admin import routes as admin_routes
from lumen.extensions import db
from lumen.models.audit_log import AuditLog
from lumen.models.entity import Entity
from lumen.models.group import Group
from lumen.models.group_member import GroupMember
from tests.conftest import entity_uuid

from .conftest import pg_app as make_pg_app

pytestmark = pytest.mark.postgres


@pytest.fixture(scope="module")
def pg_app(pg_migrated_isolated):
    with make_pg_app(pg_migrated_isolated[0]) as application:
        application.config["TESTING"] = True
        application.config["WTF_CSRF_ENABLED"] = False
        with application.app_context():
            assert db.engine.dialect.name == "postgresql", "the test app is not on PostgreSQL"
        yield application


def _user(app, email):
    with app.app_context():
        user = Entity(entity_type="user", email=email, name="User", initials="US", active=True)
        db.session.add(user)
        db.session.commit()
        return user.id, str(user.uuid)


def _group(app):
    with app.app_context():
        group = Group(name=f"g-{uuid.uuid4().hex[:10]}", active=True, auto_join=False)
        db.session.add(group)
        db.session.commit()
        return str(group.uuid)


def _admin_client(app, admin_id):
    client = app.test_client()
    with client.session_transaction() as sess:
        sess["entity_uuid"] = entity_uuid(app, admin_id)
        sess["admin_mode"] = True
    return client


def test_two_concurrent_group_edits_give_one_save_and_one_conflict(pg_app, monkeypatch):
    """Both saves have read the user's memberships (none) before either inserts.

    The barrier sits where the "groups" audit action opens, after the memberships
    were read and added to the session and before anything is flushed. Both saves
    then insert the same two memberships: the loser must get the 409, with nothing
    of its own written, rather than an uncaught IntegrityError.
    """
    admin_id, _ = _user(pg_app, pg_app.config["YAML_DATA"]["admins"][0])
    user_id, user_uuid = _user(pg_app, f"{uuid.uuid4().hex[:10]}@example.invalid")
    groups = [_group(pg_app), _group(pg_app)]
    barrier = threading.Barrier(2, timeout=30)
    real_action = admin_routes.audit_action

    def wait_before_groups(target, action, *args, **kwargs):
        if action == "groups":
            barrier.wait()
        return real_action(target, action, *args, **kwargs)

    monkeypatch.setattr(admin_routes, "audit_action", wait_before_groups)
    clients = [_admin_client(pg_app, admin_id) for _ in range(2)]
    responses = [None, None]

    def save(i):
        responses[i] = clients[i].patch(f"/admin/users/{user_uuid}", json={"add_group_ids": groups})

    threads = [threading.Thread(target=save, args=(i,)) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert not any(thread.is_alive() for thread in threads), "a save never finished"

    assert sorted(r.status_code for r in responses) == [HTTPStatus.OK, HTTPStatus.CONFLICT]
    with pg_app.app_context():
        members = db.session.execute(
            select(func.count()).select_from(GroupMember).where(GroupMember.entity_id == user_id)
        ).scalar_one()
        assert members == 2
        rows = db.session.execute(
            select(AuditLog.id, AuditLog.key, AuditLog.old_value, AuditLog.new_value, AuditLog.part_of)
            .where(AuditLog.target == "user", AuditLog.target_ref == user_uuid)
            .order_by(AuditLog.id)
        ).all()
        parent = rows[0]
        assert (parent.key, parent.part_of) == ("groups", None)
        assert sorted((r.key, r.old_value, r.new_value, r.part_of) for r in rows[1:]) == sorted(
            ("group", None, f"[group:{g}]", parent.id) for g in groups)

"""Edit User saves racing other membership writes record each membership once (#862).

SQLite serialises whole transactions, so these races only happen on PostgreSQL:
two saves of one user run one after the other on the user row lock, and a
membership added by another route between the read and the insert trips
UNIQUE(group_id, entity_id).
"""
import threading
import uuid
from http import HTTPStatus

import pytest
from sqlalchemy import func, insert, select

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


def _admin(app):
    """The configured admin, created on first use (the app is shared by the module)."""
    email = app.config["YAML_DATA"]["admins"][0]
    with app.app_context():
        admin = db.session.execute(select(Entity).filter_by(email=email)).scalar_one_or_none()
        if admin is not None:
            return admin.id
    return _user(app, email)[0]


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


def _run_together(barrier, *calls):
    """Run each call in its own thread and return their results, in order.

    A call that raises aborts the barrier, so the other one stops waiting at once,
    and the first error is raised here instead of being lost in its thread.
    """
    results = [None] * len(calls)
    errors = []

    def run(i):
        try:
            results[i] = calls[i]()
        except BaseException as exc:  # noqa: BLE001 - re-raised in the test thread below
            errors.append(exc)
            barrier.abort()

    threads = [threading.Thread(target=run, args=(i,)) for i in range(len(calls))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert not any(thread.is_alive() for thread in threads), "a request never finished"
    if errors:
        raise errors[0]
    return results


def _user_rows(app, user_uuid):
    with app.app_context():
        return db.session.execute(
            select(AuditLog.id, AuditLog.key, AuditLog.old_value, AuditLog.new_value, AuditLog.part_of)
            .where(AuditLog.target == "user", AuditLog.target_ref == user_uuid)
            .order_by(AuditLog.id)
        ).all()


def _memberships(app, user_id):
    with app.app_context():
        return db.session.execute(
            select(func.count()).select_from(GroupMember).where(GroupMember.entity_id == user_id)
        ).scalar_one()


def test_two_concurrent_group_edits_record_the_memberships_once(pg_app, monkeypatch):
    """Both saves have loaded the user before either reads its memberships.

    The barrier sits in the user lookup, before the user row lock. The second save
    waits on the lock, then reads the memberships the first one committed and adds
    and records nothing, rather than inserting them again.
    """
    admin_id = _admin(pg_app)
    user_id, user_uuid = _user(pg_app, f"{uuid.uuid4().hex[:10]}@example.invalid")
    groups = [_group(pg_app), _group(pg_app)]
    barrier = threading.Barrier(2, timeout=30)
    real_lookup = admin_routes.entity_by_uuid_or_404

    def lookup_then_wait(*args):
        entity = real_lookup(*args)
        barrier.wait()
        return entity

    monkeypatch.setattr(admin_routes, "entity_by_uuid_or_404", lookup_then_wait)
    clients = [_admin_client(pg_app, admin_id) for _ in range(2)]
    responses = _run_together(barrier, *(
        lambda c=c: c.patch(f"/admin/users/{user_uuid}", json={"add_group_ids": groups}) for c in clients))

    assert [r.status_code for r in responses] == [HTTPStatus.OK, HTTPStatus.OK]
    assert _memberships(pg_app, user_id) == 2
    rows = _user_rows(pg_app, user_uuid)
    parent = rows[0]
    assert (parent.key, parent.part_of) == ("groups", None)
    assert sorted((r.key, r.old_value, r.new_value, r.part_of) for r in rows[1:]) == sorted(
        ("group", None, f"[group:{g}]", parent.id) for g in groups)


def test_membership_added_elsewhere_after_the_read_is_a_conflict(pg_app, monkeypatch):
    """The group page adds the user to one of the groups after the save read the memberships.

    The save's INSERT then trips UNIQUE(group_id, entity_id) when the "groups" action
    flushes: it must answer 409 and write nothing of its own, not raise.
    """
    admin_id = _admin(pg_app)
    user_id, user_uuid = _user(pg_app, f"{uuid.uuid4().hex[:10]}@example.invalid")
    groups = [_group(pg_app), _group(pg_app)]
    with pg_app.app_context():
        first_group_id = db.session.execute(select(Group.id).where(Group.uuid == uuid.UUID(groups[0]))).scalar_one()
    real_action = admin_routes.audit_action

    def add_elsewhere_then_record(target, action, *args, **kwargs):
        if action == "groups":
            with db.engine.begin() as conn:
                conn.execute(insert(GroupMember).values(group_id=first_group_id, entity_id=user_id))
        return real_action(target, action, *args, **kwargs)

    monkeypatch.setattr(admin_routes, "audit_action", add_elsewhere_then_record)
    resp = _admin_client(pg_app, admin_id).patch(f"/admin/users/{user_uuid}", json={"add_group_ids": groups})

    assert resp.status_code == HTTPStatus.CONFLICT
    assert _memberships(pg_app, user_id) == 1
    assert _user_rows(pg_app, user_uuid) == []

"""Two real group toggles at once record opposite transitions (#862).

SQLite serialises whole transactions, so the race between two toggles that have
both read the group's flag only happens on PostgreSQL: there the second toggle's
UPDATE waits on the first one's row lock and then runs against the row as the
first one left it.
"""
import threading
import uuid
from http import HTTPStatus

import pytest
from sqlalchemy import select

from lumen.blueprints.groups import routes as groups_routes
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


def _owned_group(app):
    """A group and its owner; returns ``(owner id, group id, group uuid string)``."""
    with app.app_context():
        owner = Entity(entity_type="user", email=f"{uuid.uuid4().hex[:10]}@example.invalid", name="Owner",
                       initials="OW", active=True)
        group = Group(name=f"group-{uuid.uuid4().hex[:10]}", active=True)
        db.session.add_all([owner, group])
        db.session.flush()
        db.session.add(GroupMember(group_id=group.id, entity_id=owner.id, is_owner=True))
        db.session.commit()
        return owner.id, group.id, str(group.uuid)


def _client_as(app, user_id):
    client = app.test_client()
    with client.session_transaction() as sess:
        sess["entity_uuid"] = entity_uuid(app, user_id)
    return client


def test_two_concurrent_toggles_record_opposite_transitions(pg_app, monkeypatch):
    """Both requests have loaded the group (active) before either writes.

    The barrier sits in the authorization check, which runs after the group was
    loaded and before the flip, so both requests reach their write having read
    "on". A flip computed from that read would make both write "off" and record
    "on → off" twice; the flip done in SQL makes the second one write "on".
    """
    owner_id, group_id, group_uuid = _owned_group(pg_app)
    barrier = threading.Barrier(2, timeout=30)
    real_check = groups_routes._require_group_admin

    def check_then_wait(*args):
        real_check(*args)
        barrier.wait()

    monkeypatch.setattr(groups_routes, "_require_group_admin", check_then_wait)
    clients = [_client_as(pg_app, owner_id) for _ in range(2)]
    responses = [None, None]

    def toggle(i):
        responses[i] = clients[i].post(f"/groups/{group_uuid}/toggle")

    threads = [threading.Thread(target=toggle, args=(i,)) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert not any(thread.is_alive() for thread in threads), "a toggle never finished"

    assert sorted(r.status_code for r in responses) == [HTTPStatus.OK, HTTPStatus.OK]
    assert sorted(r.get_json()["active"] for r in responses) == [False, True]
    with pg_app.app_context():
        changes = db.session.execute(
            select(AuditLog.key, AuditLog.old_value, AuditLog.new_value, AuditLog.part_of)
            .where(AuditLog.target == "group", AuditLog.target_ref == group_uuid)
            .order_by(AuditLog.id)
        ).all()
        assert [tuple(c) for c in changes] == [("active", "on", "off", None), ("active", "off", "on", None)]
        assert db.session.get(Group, group_id).active is True

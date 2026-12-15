"""Two real project toggles at once record opposite transitions (#862).

SQLite serialises whole transactions, so the race between two toggles that have
both read the project's flag only happens on PostgreSQL: there the second
toggle's UPDATE waits on the first one's row lock and then runs against the row
as the first one left it.
"""
import threading
import uuid
from http import HTTPStatus

import pytest
from sqlalchemy import select

from lumen.blueprints.projects import routes as projects_routes
from lumen.extensions import db
from lumen.models.audit_log import AuditLog
from lumen.models.entity import Entity
from lumen.models.entity_manager import EntityManager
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


def _owned_project(app):
    """A project and its owner; returns ``(owner id, project id, project uuid string)``."""
    with app.app_context():
        owner = Entity(entity_type="user", email=f"{uuid.uuid4().hex[:10]}@example.invalid", name="Owner",
                       initials="OW", active=True)
        db.session.add(owner)
        db.session.flush()
        project = Entity(entity_type="project", name=f"proj-{uuid.uuid4().hex[:10]}", initials="PR",
                         active=True, owner_entity_id=owner.id)
        db.session.add(project)
        db.session.flush()
        db.session.add(EntityManager(user_entity_id=owner.id, project_entity_id=project.id))
        db.session.commit()
        return owner.id, project.id, str(project.uuid)


def _client_as(app, user_id):
    client = app.test_client()
    with client.session_transaction() as sess:
        sess["entity_uuid"] = entity_uuid(app, user_id)
    return client


def test_two_concurrent_toggles_record_opposite_transitions(pg_app, monkeypatch):
    """Both requests have loaded the project (active) before either writes.

    The barrier sits in the authorization check, which runs after the project was
    loaded and before the flip, so both requests reach their write having read
    "on". A flip computed from that read would make both write "off" and record
    "on → off" twice; the flip done in SQL makes the second one write "on".
    """
    owner_id, project_id, project_uuid = _owned_project(pg_app)
    barrier = threading.Barrier(2, timeout=30)
    real_check = projects_routes._require_project_admin

    def check_then_wait(*args):
        real_check(*args)
        barrier.wait()

    monkeypatch.setattr(projects_routes, "_require_project_admin", check_then_wait)
    clients = [_client_as(pg_app, owner_id) for _ in range(2)]
    responses = [None, None]

    def toggle(i):
        responses[i] = clients[i].post(f"/projects/{project_uuid}/toggle")

    threads = [threading.Thread(target=toggle, args=(i,)) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert not any(thread.is_alive() for thread in threads), "a toggle never finished"

    assert sorted(r.status_code for r in responses) == [HTTPStatus.OK, HTTPStatus.OK]
    assert sorted(r.get_json()["active"] for r in responses) == [False, True]
    with pg_app.app_context():
        messages = db.session.execute(
            select(AuditLog.message).where(AuditLog.target_type == "project", AuditLog.target_ref == project_uuid)
            .order_by(AuditLog.id)
        ).scalars().all()
        assert messages == ["active: on → off", "active: off → on"]
        assert db.session.get(Entity, project_id).active is True

"""Two real admin toggles of one user at once record opposite transitions (#862).

SQLite serialises whole transactions, so the race between two toggles that have
both read the user's flag only happens on PostgreSQL: there the second toggle's
UPDATE waits on the first one's row lock and then runs against the row as the
first one left it.
"""
import threading
import uuid
from http import HTTPStatus

import pytest
from sqlalchemy import select

from lumen.blueprints.admin import routes as admin_routes
from lumen.extensions import db
from lumen.models.audit_log import AuditLog
from lumen.models.entity import Entity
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


def test_two_concurrent_toggles_record_opposite_transitions(pg_app, monkeypatch):
    """Both requests have loaded the user (active) before either writes.

    The barrier sits in the user lookup, after the user was loaded and before the
    flip, so both requests reach their write having read "on". A flip computed from
    that read would make both write "off" and record "on → off" twice; the flip done
    in SQL makes the second one write "on".
    """
    admin_id, _ = _user(pg_app, pg_app.config["YAML_DATA"]["admins"][0])
    user_id, user_uuid = _user(pg_app, f"{uuid.uuid4().hex[:10]}@example.invalid")
    barrier = threading.Barrier(2, timeout=30)
    real_lookup = admin_routes.entity_by_uuid_or_404

    def lookup_then_wait(*args):
        entity = real_lookup(*args)
        barrier.wait()
        return entity

    monkeypatch.setattr(admin_routes, "entity_by_uuid_or_404", lookup_then_wait)
    clients = [_admin_client(pg_app, admin_id) for _ in range(2)]
    responses = _run_together(barrier, *(
        lambda c=c: c.post(f"/admin/users/{user_uuid}/toggle") for c in clients))

    assert sorted(r.status_code for r in responses) == [HTTPStatus.OK, HTTPStatus.OK]
    assert sorted(r.get_json()["active"] for r in responses) == [False, True]
    with pg_app.app_context():
        changes = db.session.execute(
            select(AuditLog.key, AuditLog.old_value, AuditLog.new_value, AuditLog.part_of)
            .where(AuditLog.target == "user", AuditLog.target_ref == user_uuid)
            .order_by(AuditLog.id)
        ).all()
        assert [tuple(c) for c in changes] == [("active", "on", "off", None), ("active", "off", "on", None)]
        assert db.session.get(Entity, user_id).active is True

"""Concurrent config changes on PostgreSQL leave an audit trail that matches the data (#862).

Each test runs two real requests on threads against one database, so each has
its own session and connection: the second writer's UPDATE waits on the first
one's row lock and then runs against the row as the first one left it.
"""
import base64
import hashlib
import secrets
import threading
import uuid
from datetime import timedelta
from http import HTTPStatus

import pytest
from flask import request
from sqlalchemy import event, select, update

from lumen.blueprints.admin import routes as admin_routes
from lumen.blueprints.oauth import routes as oauth_routes
from lumen.blueprints.projects import routes as projects_routes
from lumen.extensions import db
from lumen.models.api_key import APIKey
from lumen.models.audit_log import AuditLog
from lumen.models.auth_request import AuthRequest
from lumen.models.entity import Entity
from lumen.models.entity_limit import EntityLimit
from lumen.models.entity_manager import EntityManager
from lumen.services.crypto import hash_api_key
from lumen.timeutils import utcnow
from tests.conftest import assert_no_childless_parents, entity_uuid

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


def _client_as(app, user_id, admin=False):
    client = app.test_client()
    with client.session_transaction() as sess:
        sess["entity_uuid"] = entity_uuid(app, user_id)
        if admin:
            sess["admin_mode"] = True
    return client


def _admin(app):
    """Id of the configured admin user, created on first use."""
    with app.app_context():
        admin = db.session.execute(select(Entity).where(Entity.email == "admin@example.com")).scalar_one_or_none()
        if admin is None:
            admin = Entity(entity_type="user", email="admin@example.com", name="Admin", initials="AD", active=True)
            db.session.add(admin)
            db.session.commit()
        return admin.id


def _changes(app, target, ref):
    """``(key, old_value, new_value)`` of every row about one object, oldest first."""
    with app.app_context():
        assert_no_childless_parents()
        return [tuple(row) for row in db.session.execute(
            select(AuditLog.key, AuditLog.old_value, AuditLog.new_value)
            .where(AuditLog.target == target, AuditLog.target_ref == ref).order_by(AuditLog.id)
        )]


def _project_changes(app, project_uuid):
    return _changes(app, "project", project_uuid)


def _run_together(requests, barrier=None):
    """Run each zero-argument callable on its own thread; returns their results in order.

    An exception on a thread is re-raised here with its own traceback, after
    aborting ``barrier`` so the other threads stop waiting for the failed one.
    """
    results = [None] * len(requests)
    errors = []

    def run(i):
        try:
            results[i] = requests[i]()
        except BaseException as exc:  # re-raised on the test's thread below
            errors.append(exc)
            if barrier is not None:
                barrier.abort()

    threads = [threading.Thread(target=run, args=(i,)) for i in range(len(requests))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert not any(thread.is_alive() for thread in threads), "a request never finished"
    if errors:
        raise errors[0]
    return results


def _wait_after_loading_the_project(monkeypatch):
    """Make both requests load the project before either of them writes; returns the barrier."""
    barrier = threading.Barrier(2, timeout=30)
    real_lookup = projects_routes._project_or_404

    def lookup_then_wait(sid):
        project = real_lookup(sid)
        barrier.wait()
        return project

    monkeypatch.setattr(projects_routes, "_project_or_404", lookup_then_wait)
    return barrier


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
    responses = _run_together([lambda c=c: c.post(f"/projects/{project_uuid}/toggle") for c in clients],
                              barrier)

    assert sorted(r.status_code for r in responses) == [HTTPStatus.OK, HTTPStatus.OK]
    assert sorted(r.get_json()["active"] for r in responses) == [False, True]
    assert _project_changes(pg_app, project_uuid) == [("active", "on", "off"), ("active", "off", "on")]
    with pg_app.app_context():
        assert db.session.get(Entity, project_id).active is True


def test_two_concurrent_deactivations_record_one_transition(pg_app, monkeypatch):
    """Both PATCHes read the project as active; only the one that switches it off records it."""
    owner_id, project_id, project_uuid = _owned_project(pg_app)
    barrier = _wait_after_loading_the_project(monkeypatch)
    clients = [_client_as(pg_app, owner_id) for _ in range(2)]

    responses = _run_together([
        lambda c=c: c.patch(f"/projects/{project_uuid}", json={"active": False}) for c in clients
    ], barrier)

    assert [r.status_code for r in responses] == [HTTPStatus.OK, HTTPStatus.OK]
    assert [r.get_json()["active"] for r in responses] == [False, False]
    assert _project_changes(pg_app, project_uuid) == [("active", "on", "off")]
    with pg_app.app_context():
        assert db.session.get(Entity, project_id).active is False


def test_two_concurrent_renames_to_the_same_name_record_one_change(pg_app, monkeypatch):
    owner_id, project_id, project_uuid = _owned_project(pg_app)
    barrier = _wait_after_loading_the_project(monkeypatch)
    clients = [_client_as(pg_app, owner_id) for _ in range(2)]
    new_name = f"renamed-{uuid.uuid4().hex[:10]}"

    responses = _run_together([
        lambda c=c: c.patch(f"/projects/{project_uuid}", json={"name": new_name}) for c in clients
    ], barrier)

    assert [r.status_code for r in responses] == [HTTPStatus.OK, HTTPStatus.OK]
    assert _project_changes(pg_app, project_uuid) == [("name", None, "(changed)")]
    with pg_app.app_context():
        assert db.session.get(Entity, project_id).name == new_name


def test_two_concurrent_identical_pool_saves_record_one_action(pg_app, monkeypatch):
    """Two admin saves of the same pool and active change record one ``updated`` action.

    Each request is held where it records the pool change, after reading the pool.
    Without a lock both read the pool before either commits and both record
    ``refresh_coins 10 → 20``. With the project row locked before the pool is read,
    the second request waits for the first to commit, so the first one's hold times
    out alone; the second then reads the saved pool and records nothing.
    """
    _, project_id, project_uuid = _owned_project(pg_app)
    with pg_app.app_context():
        db.session.add(EntityLimit(entity_id=project_id, max_coins=100, refresh_coins=10, starting_coins=100,
                                   config_managed=False))
        db.session.commit()
    barrier = threading.Barrier(2, timeout=3)
    real_record = admin_routes.record_pool_change

    def wait_then_record(*args, **kwargs):
        try:
            barrier.wait()
        except threading.BrokenBarrierError:
            pass  # the other request is waiting on the lock, not here
        return real_record(*args, **kwargs)

    monkeypatch.setattr(admin_routes, "record_pool_change", wait_then_record)
    admin_id = _admin(pg_app)
    clients = [_client_as(pg_app, admin_id, admin=True) for _ in range(2)]
    payload = {"active": False, "max_coins": "100", "refresh_coins": "20"}

    responses = _run_together([
        lambda c=c: c.patch(f"/projects/{project_uuid}", json=payload) for c in clients
    ], barrier)

    assert [r.status_code for r in responses] == [HTTPStatus.OK, HTTPStatus.OK]
    assert _project_changes(pg_app, project_uuid) == [
        ("updated", None, None), ("refresh_coins", "10", "20"), ("active", "on", "off"),
    ]
    with pg_app.app_context():
        rows = db.session.execute(
            select(AuditLog.id, AuditLog.part_of)
            .where(AuditLog.target == "project", AuditLog.target_ref == project_uuid).order_by(AuditLog.id)
        ).all()
        assert [part_of for _, part_of in rows] == [None, rows[0].id, rows[0].id]
        limit = db.session.execute(select(EntityLimit).filter_by(entity_id=project_id)).scalar_one()
        assert limit.refresh_coins == 20


def test_two_concurrent_deletes_record_one_deletion(pg_app, monkeypatch):
    owner_id, project_id, project_uuid = _owned_project(pg_app)
    admin_id = _admin(pg_app)
    barrier = _wait_after_loading_the_project(monkeypatch)
    clients = [_client_as(pg_app, admin_id, admin=True) for _ in range(2)]

    responses = _run_together([lambda c=c: c.delete(f"/projects/{project_uuid}") for c in clients], barrier)

    assert [r.status_code for r in responses] == [HTTPStatus.NO_CONTENT, HTTPStatus.NO_CONTENT]
    assert _project_changes(pg_app, project_uuid) == [
        ("deleted", None, None),
        ("active", "on", None),
        ("owner", f"[user:{entity_uuid(pg_app, owner_id)}]", None),
    ]
    with pg_app.app_context():
        assert db.session.get(Entity, project_id).active is False


def test_oauth_overwrite_records_an_expiry_set_while_it_was_minting(pg_app, monkeypatch):
    """A TTL edit commits after the mint read the key and before it overwrites it.

    The approved overwrite never expires (TTL 0), the key had no expiry, and the
    edit gives it one. The mint must record removing the expiry the edit set, so
    replaying the key's audit rows gives the expiry the key really has.
    """
    owner_id, _, _ = _owned_project(pg_app)
    name = f"key-{uuid.uuid4().hex[:10]}"
    with pg_app.app_context():
        key = APIKey(entity_id=owner_id, created_by_entity_id=owner_id, name=name,
                     key_hash=hash_api_key("sk_" + uuid.uuid4().hex), expires_at=None)
        db.session.add(key)
        req = AuthRequest(flow="device", client_id="lumen-cli", requested_name=name, status="approved",
                          expires_at=utcnow() + timedelta(minutes=10), entity_id=owner_id,
                          overwrite=True, ttl=0, approved_at=utcnow())
        db.session.add(req)
        db.session.commit()
        key_id, key_uuid, req_id = key.id, str(key.uuid), req.id

    edit = []
    real_expiry = oauth_routes.key_expires_at

    def edit_ttl_first(ttl):
        # Runs after the mint has read the keys it may overwrite, before it writes.
        if not edit:
            client = _client_as(pg_app, owner_id)
            edit.extend(_run_together([lambda: client.post(f"/profile/keys/{key_uuid}/ttl", json={"ttl": 86400})]))
        return real_expiry(ttl)

    monkeypatch.setattr(oauth_routes, "key_expires_at", edit_ttl_first)
    with pg_app.test_request_context():
        response, status = oauth_routes._mint(db.session.get(AuthRequest, req_id))
        assert status == HTTPStatus.OK, response.get_json()

    assert [r.status_code for r in edit] == [HTTPStatus.OK]
    with pg_app.app_context():
        assert db.session.get(APIKey, key_id).expires_at is None
        notes = db.session.execute(
            select(AuditLog.note).where(AuditLog.target == "key", AuditLog.target_ref == key_uuid).order_by(AuditLog.id)
        ).scalars().all()
    changes = _changes(pg_app, "key", key_uuid)
    assert len(changes) == 3, changes
    edited = changes[0][2]
    assert edited is not None
    # The edit, then the mint: a "rotated" parent whose child removes the expiry the edit set.
    assert changes == [("expires_at", None, edited), ("rotated", None, None), ("expires_at", edited, None)]
    assert notes == [None, "via OAuth", None]


def test_delete_names_the_owner_a_concurrent_transfer_installed(pg_app, monkeypatch):
    """An ownership transfer commits after the DELETE loaded the project, before it deactivates it."""
    owner_id, project_id, project_uuid = _owned_project(pg_app)
    admin_id = _admin(pg_app)
    with pg_app.app_context():
        manager = Entity(entity_type="user", email=f"{uuid.uuid4().hex[:10]}@example.invalid", name="Manager",
                         initials="MA", active=True)
        db.session.add(manager)
        db.session.flush()
        db.session.add(EntityManager(user_entity_id=manager.id, project_entity_id=project_id, role="manager"))
        db.session.commit()
        manager_id, manager_uuid = manager.id, str(manager.uuid)

    loaded, resume = threading.Event(), threading.Event()
    real_lookup = projects_routes._project_or_404

    def lookup_then_pause_the_delete(sid):
        project = real_lookup(sid)
        if request.method == "DELETE":
            loaded.set()
            assert resume.wait(timeout=30)
        return project

    monkeypatch.setattr(projects_routes, "_project_or_404", lookup_then_pause_the_delete)
    admin_client = _client_as(pg_app, admin_id, admin=True)
    deletion = []
    delete_thread = threading.Thread(target=lambda: deletion.append(admin_client.delete(f"/projects/{project_uuid}")))
    delete_thread.start()
    try:
        assert loaded.wait(timeout=30), "the delete never loaded the project"
        transfer = _client_as(pg_app, owner_id).post(f"/projects/{project_uuid}/owner", json={"user_id": manager_uuid})
        assert transfer.status_code == HTTPStatus.OK, transfer.get_json()
    finally:
        resume.set()
        delete_thread.join(timeout=60)
    assert not delete_thread.is_alive(), "the delete never finished"

    assert [r.status_code for r in deletion] == [HTTPStatus.NO_CONTENT]
    owner_ref, manager_ref = entity_uuid(pg_app, owner_id), manager_uuid
    assert _project_changes(pg_app, project_uuid) == [
        ("owner", f"[user:{owner_ref}]", f"[user:{manager_ref}]"),
        ("deleted", None, None),
        ("active", "on", None),
        ("owner", f"[user:{manager_ref}]", None),
    ]
    with pg_app.app_context():
        project = db.session.get(Entity, project_id)
        assert (project.active, project.owner_entity_id) == (False, manager_id)


def test_a_replay_keeps_a_revocation_committed_just_before_its_own(pg_app):
    """A manual revoke commits from another session right before the replay's key UPDATE.

    The replay of a redeemed authorization code revokes the key minted from it.
    It must not overwrite a revocation that committed after the replay started:
    the manual revoker and time stand, and the replay writes no audit row.
    """
    owner_id, _, _ = _owned_project(pg_app)
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    code = secrets.token_urlsafe(32)
    with pg_app.app_context():
        key = APIKey(entity_id=owner_id, created_by_entity_id=owner_id, name="leaked",
                     key_hash=hash_api_key("sk_" + secrets.token_urlsafe(32)))
        db.session.add(key)
        db.session.flush()
        now = utcnow()
        db.session.add(AuthRequest(
            flow="code", client_id="web-portal", requested_name="leaked", status="claimed",
            expires_at=now + timedelta(minutes=10), redirect_uri="https://portal.example.invalid/cb",
            code_challenge=challenge, auth_code_hash=hashlib.sha256(code.encode()).hexdigest(),
            auth_code_expires_at=now + timedelta(minutes=1), entity_id=owner_id, api_key_id=key.id,
        ))
        db.session.commit()
        key_id, engine = key.id, db.engine
    revoked_at = utcnow().replace(microsecond=0) - timedelta(minutes=5)
    interleaved = []

    def revoke_first(conn, cursor, statement, parameters, context, executemany):
        # The replay's own write to api_keys: commit the manual revoke from a
        # separate connection first, as a concurrent revoke landing just then would.
        if interleaved or not statement.lstrip().upper().startswith("UPDATE API_KEYS"):
            return
        interleaved.append(statement)
        with engine.begin() as other:
            other.execute(update(APIKey).where(APIKey.id == key_id)
                          .values(revoked_at=revoked_at, revoked_by_entity_id=owner_id))

    event.listen(engine, "before_cursor_execute", revoke_first)
    try:
        resp = pg_app.test_client().post("/oauth/token", data={
            "grant_type": "authorization_code", "code": code, "client_id": "web-portal",
            "redirect_uri": "https://portal.example.invalid/cb", "code_verifier": verifier,
        })
    finally:
        event.remove(engine, "before_cursor_execute", revoke_first)

    assert len(interleaved) == 1, "the replay never wrote to api_keys"
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert resp.get_json()["error"] == "invalid_grant"
    with pg_app.app_context():
        key = db.session.get(APIKey, key_id)
        assert (key.revoked_at, key.revoked_by_entity_id) == (revoked_at, owner_id)
        assert db.session.execute(
            select(AuditLog.id).where(AuditLog.target == "key", AuditLog.target_ref == str(key.uuid))
        ).first() is None

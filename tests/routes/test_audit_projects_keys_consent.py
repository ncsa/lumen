"""Audit rows written for projects, API keys and model consent (#862).

Each audited path writes exactly the rows of the plan's row shapes: one row for a
single change, or a parent (``created``, ``deleted``, ``updated``, ``consent``,
``rotated``) with one child per change. Users appear only as tokens and free text
(project and key names) only as a change marker; a no-op save and a rejected
request write nothing.
"""
import secrets
import sys
import uuid
from datetime import timedelta
from http import HTTPStatus

import pytest
from sqlalchemy import insert as sa_insert
from sqlalchemy import select

from lumen.blueprints.oauth import routes as oauth_routes
from lumen.blueprints.profile import routes as profile_routes
from lumen.commands import erase_entity_cmd
from lumen.extensions import db, limiter
from lumen.models.api_key import KEY_PREFIXES, APIKey
from lumen.models.audit_log import AuditLog
from lumen.models.auth_request import AuthRequest
from lumen.models.entity import Entity
from lumen.models.entity_limit import EntityLimit
from lumen.models.entity_manager import EntityManager
from lumen.models.entity_model_consent import EntityModelConsent
from lumen.models.model_config import ModelConfig
from lumen.services import consent as consent_service
from lumen.services import key_expiry, model_cache
from lumen.services.audit import record_consent
from lumen.services.crypto import hash_api_key
from lumen.timeutils import utcnow
from tests.conftest import assert_audit_free_of, assert_no_childless_parents, audit_rows, audit_tree, make_project
from tests.routes.oauth_project_helpers import consent_form

DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
SECRET = "free-text-secret-ZK4Q"


@pytest.fixture(autouse=True)
def _fresh_limits(app):
    """The /v1 and OAuth limiters share in-memory buckets across tests; start each test clean."""
    with app.app_context():
        limiter.reset()
    yield
    with app.app_context():
        limiter.reset()


def _check(app):
    """Fail if a row holds a user's name or email or the test secret, or an action is malformed."""
    with app.app_context():
        users = db.session.execute(select(Entity).where(Entity.entity_type == "user")).scalars().all()
        assert_audit_free_of(*users, SECRET)
        assert_no_childless_parents()


def _actions(app):
    """Every action as ``(row, [children])`` (see audit_tree), after the checks in _check."""
    _check(app)
    with app.app_context():
        return audit_tree()


def _rows(app):
    """Every row, parents and children, as in audit_rows, after the checks in _check."""
    _check(app)
    with app.app_context():
        return audit_rows()


def _ts(value):
    """A time as audit values store it; None (no expiry) is blank."""
    return None if value is None else f"{value:%Y-%m-%dT%H:%M:%SZ}"


def _created_key(actor, kid, owner, expires="never", key_type="normal", note=None):
    """The ``created`` action of a new key: owner, type and expiry as children."""
    return ((actor, "key", kid, "created", None, None, note), [
        (actor, "key", kid, "owner", None, owner, None),
        (actor, "key", kid, "key_type", None, key_type, None),
        (actor, "key", kid, "expires_at", None, expires, None),
    ])


def _login_as(client, entity_id):
    with client.session_transaction() as sess:
        with client.application.app_context():
            sess["entity_uuid"] = str(db.session.get(Entity, entity_id).uuid)
    return client


@pytest.fixture
def second_user(app):
    with app.app_context():
        e = Entity(entity_type="user", email="bertha.second@example.com", name="Bertha Second",
                   initials="BS", active=True)
        db.session.add(e)
        db.session.commit()
        return {"id": e.id, "uuid": str(e.uuid)}


@pytest.fixture
def project(app, test_user):
    """A project test_user owns; returns ``{"id", "uuid"}``."""
    with app.app_context():
        p = make_project("Alpha", owner_id=test_user["id"])
        return {"id": p.id, "uuid": str(p.uuid)}


def _member(app, project_id, user_id, role="user"):
    with app.app_context():
        db.session.add(EntityManager(user_entity_id=user_id, project_entity_id=project_id, role=role))
        db.session.commit()


def _raw_key():
    return "sk_" + secrets.token_urlsafe(32)


def _key(app, public_id):
    with app.app_context():
        return db.session.execute(select(APIKey).where(APIKey.uuid == uuid.UUID(public_id))).scalar_one()


# ---------------------------------------------------------------------------
# Projects
# ---------------------------------------------------------------------------

def test_create_writes_a_created_action_with_the_initial_fields(app, admin_client, admin_user, test_user):
    resp = admin_client.post("/projects", json={"name": "Alpha", "owner_email": "testuser@example.com"})
    assert resp.status_code == HTTPStatus.CREATED
    row = (admin_user["id"], "project", resp.get_json()["id"])
    assert _actions(app) == [((*row, "created", None, None, None), [
        (*row, "name", None, "(set)", None),
        (*row, "active", None, "on", None),
        (*row, "owner", None, f"[user:{test_user['uuid']}]", None),
    ])]


@pytest.mark.parametrize("payload, status", [
    ({"name": ""}, HTTPStatus.BAD_REQUEST),
    ({"name": "Beta"}, HTTPStatus.BAD_REQUEST),
    ({"name": "Beta", "owner_email": "nobody@example.com"}, HTTPStatus.NOT_FOUND),
    ({"name": "Alpha", "owner_email": "testuser@example.com"}, HTTPStatus.CONFLICT),
])
def test_rejected_create_writes_nothing(app, admin_client, project, payload, status):
    resp = admin_client.post("/projects", json=payload)
    assert resp.status_code == status
    assert _rows(app) == []


def test_non_admin_create_writes_nothing(app, auth_client):
    resp = auth_client.post("/projects", json={"name": "Beta", "owner_email": "testuser@example.com"})
    assert resp.status_code == HTTPStatus.FORBIDDEN
    assert _rows(app) == []


def test_update_of_two_fields_writes_an_updated_action(app, auth_client, test_user, project):
    resp = auth_client.patch(f"/projects/{project['uuid']}", json={"name": "Alpha 2", "active": False})
    assert resp.status_code == HTTPStatus.OK
    row = (test_user["id"], "project", project["uuid"])
    assert _actions(app) == [((*row, "updated", None, None, None), [
        (*row, "name", None, "(changed)", None),
        (*row, "active", "on", "off", None),
    ])]


def test_update_of_one_field_writes_one_row(app, auth_client, test_user, project):
    resp = auth_client.patch(f"/projects/{project['uuid']}", json={"name": "Alpha 2", "active": True})
    assert resp.status_code == HTTPStatus.OK
    assert _actions(app) == [((test_user["id"], "project", project["uuid"], "name", None, "(changed)", None), [])]


def test_noop_update_writes_nothing(app, auth_client, project):
    resp = auth_client.patch(f"/projects/{project['uuid']}", json={"name": "Alpha", "active": True})
    assert resp.status_code == HTTPStatus.OK
    assert _rows(app) == []


def test_admin_pool_edit_with_the_update_records_the_pool_on_the_project(app, admin_client, admin_user, project):
    resp = admin_client.patch(f"/projects/{project['uuid']}", json={"max_coins": 100, "refresh_coins": 10})
    assert resp.status_code == HTTPStatus.OK
    rows = _rows(app)
    assert rows
    assert {row[:3] for row in rows} == {(admin_user["id"], "project", project["uuid"])}


def test_one_save_of_pool_and_project_fields_is_one_updated_action(app, admin_client, admin_user, project):
    """The projects page sends the pool and the project fields in one PATCH: one action, not two."""
    payload = {"name": "Alpha", "active": False, "max_coins": "100", "refresh_coins": "10"}
    resp = admin_client.patch(f"/projects/{project['uuid']}", json=payload)
    assert resp.status_code == HTTPStatus.OK
    actor, ref = admin_user["id"], project["uuid"]
    ((parent, children),) = _actions(app)
    assert parent == (actor, "project", ref, "updated", None, None, None)
    assert children == [
        (actor, "project", ref, "max_coins", None, "100", None),
        (actor, "project", ref, "refresh_coins", None, "10", None),
        (actor, "project", ref, "starting_coins", None, "100", None),
        (actor, "project", ref, "active", "on", "off", None),
    ]
    with app.app_context():
        stamps = db.session.execute(select(AuditLog.actor_entity_id, AuditLog.created_at)).all()
    assert len(stamps) == 5 and len(set(stamps)) == 1

    repeat = admin_client.patch(f"/projects/{project['uuid']}", json=payload)
    assert repeat.status_code == HTTPStatus.OK
    assert len(_rows(app)) == 5


def test_rejected_pool_edit_keeps_the_project_fields_and_writes_nothing(app, admin_client, project):
    resp = admin_client.patch(f"/projects/{project['uuid']}", json={"name": "Alpha 2", "max_coins": "lots"})
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert _rows(app) == []
    with app.app_context():
        assert db.session.execute(select(Entity.name).where(Entity.uuid == uuid.UUID(project["uuid"]))).scalar_one() == "Alpha"


@pytest.mark.parametrize("payload, status", [
    ({"name": ""}, HTTPStatus.BAD_REQUEST),
    ({"name": "Taken"}, HTTPStatus.CONFLICT),
    ({"max_coins": 5}, HTTPStatus.FORBIDDEN),
    ({"name": "Alpha 2", "max_coins": "lots"}, HTTPStatus.FORBIDDEN),
])
def test_rejected_update_writes_nothing(app, auth_client, test_user, project, payload, status):
    with app.app_context():
        make_project("Taken")
    resp = auth_client.patch(f"/projects/{project['uuid']}", json=payload)
    assert resp.status_code == status
    assert _rows(app) == []


def test_update_by_a_plain_member_writes_nothing(app, client, project, second_user):
    _member(app, project["id"], second_user["id"])
    resp = _login_as(client, second_user["id"]).patch(f"/projects/{project['uuid']}", json={"name": "x"})
    assert resp.status_code == HTTPStatus.FORBIDDEN
    assert _rows(app) == []


def test_toggle_writes_one_row(app, auth_client, test_user, project):
    resp = auth_client.post(f"/projects/{project['uuid']}/toggle")
    assert resp.status_code == HTTPStatus.OK
    resp = auth_client.post(f"/projects/{project['uuid']}/toggle")
    assert resp.status_code == HTTPStatus.OK
    row = (test_user["id"], "project", project["uuid"], "active")
    assert _rows(app) == [(*row, "on", "off", None), (*row, "off", "on", None)]


def test_delete_lists_the_last_values_and_a_repeat_writes_nothing(app, admin_client, admin_user, test_user, project):
    resp = admin_client.delete(f"/projects/{project['uuid']}")
    assert resp.status_code == HTTPStatus.NO_CONTENT
    resp = admin_client.delete(f"/projects/{project['uuid']}")
    assert resp.status_code == HTTPStatus.NO_CONTENT
    row = (admin_user["id"], "project", project["uuid"])
    assert _actions(app) == [((*row, "deleted", None, None, None), [
        (*row, "active", "on", None, None),
        (*row, "owner", f"[user:{test_user['uuid']}]", None, None),
    ])]


def test_delete_lists_the_coin_pool_among_the_last_values(app, admin_client, admin_user, test_user, project):
    with app.app_context():
        db.session.add(EntityLimit(entity_id=project["id"], max_coins=100, refresh_coins=10, starting_coins=100,
                                   config_managed=False))
        db.session.commit()
    resp = admin_client.delete(f"/projects/{project['uuid']}")
    assert resp.status_code == HTTPStatus.NO_CONTENT
    row = (admin_user["id"], "project", project["uuid"])
    assert _actions(app) == [((*row, "deleted", None, None, None), [
        (*row, "active", "on", None, None),
        (*row, "owner", f"[user:{test_user['uuid']}]", None, None),
        (*row, "max_coins", "100", None, None),
        (*row, "refresh_coins", "10", None, None),
        (*row, "starting_coins", "100", None, None),
    ])]


def test_project_free_text_never_reaches_the_log(app, admin_client, test_user):
    resp = admin_client.post("/projects", json={"name": f"Contact Test User {SECRET}",
                                                "owner_email": "testuser@example.com"})
    assert resp.status_code == HTTPStatus.CREATED
    resp = admin_client.patch(f"/projects/{resp.get_json()['id']}", json={"name": "Ask bertha.second@example.com"})
    assert resp.status_code == HTTPStatus.OK
    rows = _rows(app)
    with app.app_context():
        assert_audit_free_of("Contact", "Ask", "bertha.second@example.com")
    assert [(r[3], r[5]) for r in rows if r[3] == "name"] == [("name", "(set)"), ("name", "(changed)")]


def test_member_add_role_change_and_remove_target_the_member(app, auth_client, test_user, project, second_user):
    base = f"/projects/{project['uuid']}/users"
    resp = auth_client.post(base, json={"email": "bertha.second@example.com"})
    assert resp.status_code == HTTPStatus.CREATED
    resp = auth_client.patch(f"{base}/{second_user['uuid']}", json={"role": "manager"})
    assert resp.status_code == HTTPStatus.OK
    # Saving the role the member already has changes nothing.
    resp = auth_client.patch(f"{base}/{second_user['uuid']}", json={"role": "manager"})
    assert resp.status_code == HTTPStatus.OK
    resp = auth_client.delete(f"{base}/{second_user['uuid']}")
    assert resp.status_code == HTTPStatus.NO_CONTENT
    row = (test_user["id"], "user", second_user["uuid"], "role")
    p = f"[project:{project['uuid']}]"
    assert _actions(app) == [
        ((*row, None, "user", p), []),
        ((*row, "user", "manager", p), []),
        ((*row, "manager", None, p), []),
    ]


def test_adding_a_manager_records_the_role(app, auth_client, test_user, project, second_user):
    resp = auth_client.post(f"/projects/{project['uuid']}/users",
                            json={"email": "bertha.second@example.com", "role": "manager"})
    assert resp.status_code == HTTPStatus.CREATED
    assert _rows(app) == [
        (test_user["id"], "user", second_user["uuid"], "role", None, "manager", f"[project:{project['uuid']}]"),
    ]


def test_rejected_member_changes_write_nothing(app, client, auth_client, test_user, project, second_user):
    base = f"/projects/{project['uuid']}/users"
    resp = auth_client.post(base, json={"email": ""})
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    resp = auth_client.post(base, json={"email": "x@example.com", "role": "owner"})
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    resp = auth_client.post(base, json={"email": "nobody@example.com"})
    assert resp.status_code == HTTPStatus.NOT_FOUND
    resp = auth_client.post(base, json={"email": "testuser@example.com"})
    assert resp.status_code == HTTPStatus.CONFLICT
    resp = auth_client.delete(f"{base}/{test_user['uuid']}")
    assert resp.status_code == HTTPStatus.CONFLICT
    resp = auth_client.patch(f"{base}/{test_user['uuid']}", json={"role": "user"})
    assert resp.status_code == HTTPStatus.CONFLICT
    resp = auth_client.patch(f"{base}/{second_user['uuid']}", json={"role": "user"})
    assert resp.status_code == HTTPStatus.NOT_FOUND
    resp = auth_client.patch(f"{base}/{second_user['uuid']}", json={"role": "boss"})
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    resp = auth_client.delete(f"{base}/{second_user['uuid']}")
    assert resp.status_code == HTTPStatus.NOT_FOUND
    # A plain member may not add a manager or remove one.
    with app.app_context():
        third = Entity(entity_type="user", email="carl.third@example.com", name="Carl Third", active=True)
        db.session.add(third)
        db.session.commit()
        third_id, third_uuid = third.id, str(third.uuid)
    _member(app, project["id"], second_user["id"], role="manager")
    _member(app, project["id"], third_id, role="manager")
    _login_as(client, second_user["id"])
    resp = client.post(base, json={"email": "admin-x@example.com", "role": "manager"})
    assert resp.status_code == HTTPStatus.FORBIDDEN
    resp = client.delete(f"{base}/{third_uuid}")
    assert resp.status_code == HTTPStatus.FORBIDDEN
    assert _rows(app) == []


def test_owner_transfer_writes_both_tokens(app, auth_client, test_user, project, second_user):
    _member(app, project["id"], second_user["id"], role="manager")
    resp = auth_client.post(f"/projects/{project['uuid']}/owner", json={"user_id": second_user["uuid"]})
    assert resp.status_code == HTTPStatus.OK
    assert _rows(app) == [
        (test_user["id"], "project", project["uuid"], "owner",
         f"[user:{test_user['uuid']}]", f"[user:{second_user['uuid']}]", None),
    ]


def test_rejected_owner_transfers_write_nothing(app, auth_client, test_user, project, second_user):
    url = f"/projects/{project['uuid']}/owner"
    resp = auth_client.post(url, json={})
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    resp = auth_client.post(url, json={"user_id": "nope"})
    assert resp.status_code == HTTPStatus.NOT_FOUND
    resp = auth_client.post(url, json={"user_id": second_user["uuid"]})
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    resp = auth_client.post(url, json={"user_id": test_user["uuid"]})
    assert resp.status_code == HTTPStatus.CONFLICT
    assert _rows(app) == []


# ---------------------------------------------------------------------------
# Keys: profile and project
# ---------------------------------------------------------------------------

def test_profile_key_create_revoke_rotate_and_ttl(app, auth_client, test_user):
    resp = auth_client.post("/profile/keys", json={"name": f"Test User's {SECRET}", "key": _raw_key(), "ttl": 86400})
    assert resp.status_code == HTTPStatus.CREATED
    kid = resp.get_json()["id"]
    created = _key(app, kid).expires_at
    resp = auth_client.post(f"/profile/keys/{kid}/rotate", json={"key": _raw_key()})
    assert resp.status_code == HTTPStatus.OK
    resp = auth_client.post(f"/profile/keys/{kid}/ttl", json={"ttl": 0})
    assert resp.status_code == HTTPStatus.OK
    # Setting "never" again changes nothing.
    resp = auth_client.post(f"/profile/keys/{kid}/ttl", json={"ttl": 0})
    assert resp.status_code == HTTPStatus.OK
    resp = auth_client.post(f"/profile/keys/{kid}/revoke")
    assert resp.status_code == HTTPStatus.NO_CONTENT
    # A repeat revoke changes nothing.
    resp = auth_client.post(f"/profile/keys/{kid}/revoke")
    assert resp.status_code == HTTPStatus.NO_CONTENT
    revoked = _key(app, kid).revoked_at
    me = test_user["id"]
    assert _actions(app) == [
        _created_key(me, kid, f"[user:{test_user['uuid']}]", _ts(created)),
        ((me, "key", kid, "rotated", None, None, None), []),
        ((me, "key", kid, "expires_at", _ts(created), None, None), []),
        ((me, "key", kid, "revoked_at", None, _ts(revoked), None), []),
    ]


def test_two_ttl_resets_in_the_same_second_record_one_change(app, auth_client, test_user, monkeypatch):
    """Expiries are whole seconds, so the second reset finds the expiry it would set and records nothing."""
    resp = auth_client.post("/profile/keys", json={"name": "x", "key": _raw_key(), "ttl": 0})
    assert resp.status_code == HTTPStatus.CREATED
    kid = resp.get_json()["id"]
    start = utcnow().replace(microsecond=100_000)
    clock = {"now": start}
    monkeypatch.setattr(key_expiry, "utcnow", lambda: clock["now"])
    for clock["now"] in (start, start.replace(microsecond=900_000)):
        resp = auth_client.post(f"/profile/keys/{kid}/ttl", json={"ttl": 86400})
        assert resp.status_code == HTTPStatus.OK
    expiry = _key(app, kid).expires_at
    assert expiry == start.replace(microsecond=0) + timedelta(days=1)
    assert _actions(app)[1:] == [((test_user["id"], "key", kid, "expires_at", None, _ts(expiry), None), [])]


def test_a_key_that_never_expires_says_never(app, auth_client, test_user):
    resp = auth_client.post("/profile/keys", json={"name": "b", "key": _raw_key(), "ttl": 0})
    assert resp.status_code == HTTPStatus.CREATED
    assert _actions(app) == [_created_key(test_user["id"], resp.get_json()["id"], f"[user:{test_user['uuid']}]")]


def test_admin_key_records_its_type(app, admin_client, admin_user):
    key = KEY_PREFIXES["admin"] + secrets.token_urlsafe(32)
    resp = admin_client.post("/profile/keys", json={"name": "ops", "key": key, "type": "admin", "ttl": 3600})
    assert resp.status_code == HTTPStatus.CREATED
    kid = resp.get_json()["id"]
    assert _actions(app) == [_created_key(admin_user["id"], kid, f"[user:{admin_user['uuid']}]",
                                          _ts(_key(app, kid).expires_at), key_type="admin")]


def test_rejected_key_changes_write_nothing(app, client, auth_client, test_user, second_user):
    resp = auth_client.post("/profile/keys", json={"name": "x", "key": "weak"})
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    resp = auth_client.post("/profile/keys", json={"name": "x", "key": _raw_key(), "type": "admin"})
    assert resp.status_code == HTTPStatus.FORBIDDEN
    resp = auth_client.post("/profile/keys", json={"name": "x", "key": _raw_key()})
    kid = resp.get_json()["id"]
    resp = auth_client.post(f"/profile/keys/{kid}/rotate", json={"key": "weak"})
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    resp = auth_client.post(f"/profile/keys/{kid}/ttl", json={})
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    _login_as(client, second_user["id"])
    resp = client.post(f"/profile/keys/{kid}/revoke")
    assert resp.status_code == HTTPStatus.FORBIDDEN
    resp = client.post(f"/profile/keys/{kid}/rotate", json={"key": _raw_key()})
    assert resp.status_code == HTTPStatus.FORBIDDEN
    resp = client.post(f"/profile/keys/{kid}/ttl", json={"ttl": 0})
    assert resp.status_code == HTTPStatus.FORBIDDEN
    _login_as(client, test_user["id"])
    resp = client.post(f"/profile/keys/{kid}/revoke")
    assert resp.status_code == HTTPStatus.NO_CONTENT
    resp = client.post(f"/profile/keys/{kid}/rotate", json={"key": _raw_key()})
    assert resp.status_code == HTTPStatus.CONFLICT
    resp = client.post(f"/profile/keys/{kid}/ttl", json={"ttl": 0})
    assert resp.status_code == HTTPStatus.CONFLICT
    assert [row[3] for row, _ in _actions(app)] == ["created", "revoked_at"]


def test_a_rotation_that_loses_to_a_concurrent_revoke_writes_nothing(app, auth_client, test_user, monkeypatch):
    kid = auth_client.post("/profile/keys", json={"name": "x", "key": _raw_key()}).get_json()["id"]
    monkeypatch.setattr(profile_routes, "set_key_secret", lambda *a, **kw: False)
    resp = auth_client.post(f"/profile/keys/{kid}/rotate", json={"key": _raw_key()})
    assert resp.status_code == HTTPStatus.CONFLICT
    assert [row[3] for row, _ in _actions(app)] == ["created"]


def test_an_automatic_expiry_on_rotate_writes_nothing(app, auth_client, test_user):
    kid = auth_client.post("/profile/keys", json={"name": "x", "key": _raw_key()}).get_json()["id"]
    with app.app_context():
        db.session.execute(APIKey.__table__.update().where(APIKey.uuid == uuid.UUID(kid))
                           .values(expires_at=utcnow() - timedelta(minutes=1)))
        db.session.commit()
    resp = auth_client.post(f"/profile/keys/{kid}/rotate", json={"key": _raw_key()})
    assert resp.status_code == HTTPStatus.CONFLICT
    assert [row[3] for row, _ in _actions(app)] == ["created"]


def test_project_key_create_revoke_rotate_and_ttl(app, auth_client, test_user, project):
    base = f"/projects/{project['uuid']}/keys"
    resp = auth_client.post(base, json={"name": f"Key of Test User {SECRET}", "key": _raw_key(), "ttl": 0})
    assert resp.status_code == HTTPStatus.CREATED
    kid = resp.get_json()["id"]
    resp = auth_client.post(f"{base}/{kid}/rotate", json={"key": _raw_key()})
    assert resp.status_code == HTTPStatus.OK
    resp = auth_client.post(f"{base}/{kid}/ttl", json={"ttl": 86400})
    assert resp.status_code == HTTPStatus.OK
    expires = _key(app, kid).expires_at
    resp = auth_client.post(f"{base}/{kid}/revoke")
    assert resp.status_code == HTTPStatus.NO_CONTENT
    resp = auth_client.post(f"{base}/{kid}/revoke")
    assert resp.status_code == HTTPStatus.NO_CONTENT
    revoked = _key(app, kid).revoked_at
    me = test_user["id"]
    assert _actions(app) == [
        _created_key(me, kid, f"[project:{project['uuid']}]"),
        ((me, "key", kid, "rotated", None, None, None), []),
        ((me, "key", kid, "expires_at", None, _ts(expires), None), []),
        ((me, "key", kid, "revoked_at", None, _ts(revoked), None), []),
    ]


def test_rejected_project_key_changes_write_nothing(app, client, auth_client, test_user, project, second_user):
    base = f"/projects/{project['uuid']}/keys"
    resp = auth_client.post(base, json={"name": "x", "key": "weak"})
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    resp = auth_client.post(base, json={"name": "x", "key": _raw_key(), "type": "admin"})
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    kid = auth_client.post(base, json={"name": "x", "key": _raw_key()}).get_json()["id"]
    _member(app, project["id"], second_user["id"])
    _login_as(client, second_user["id"])
    resp = client.post(f"{base}/{kid}/revoke")
    assert resp.status_code == HTTPStatus.NOT_FOUND
    resp = client.post(f"{base}/{kid}/rotate", json={"key": _raw_key()})
    assert resp.status_code == HTTPStatus.FORBIDDEN
    resp = client.post(f"{base}/{kid}/ttl", json={"ttl": 0})
    assert resp.status_code == HTTPStatus.FORBIDDEN
    with app.app_context():
        other = make_project("Other")
        other_uuid = str(other.uuid)
    resp = client.post(f"/projects/{other_uuid}/keys", json={"name": "x", "key": _raw_key()})
    assert resp.status_code == HTTPStatus.FORBIDDEN
    assert [row[3] for row, _ in _actions(app)] == ["created"]


# ---------------------------------------------------------------------------
# Keys: OAuth
# ---------------------------------------------------------------------------

def _device_key(app, client, name="opencode", project=None, ttl=None):
    """Run the device flow as test_user (already logged in on ``client``); returns the token response."""
    data = {"client_id": "lumen-cli", "name": name, "author": "alice"}
    if project:
        data["project"] = project
    if ttl is not None:
        data["ttl"] = str(ttl)
    body = client.post("/oauth/device_authorization", data=data).get_json()
    page = client.get(f"/device?code={body['user_code']}")
    with app.app_context():
        req_uuid = db.session.execute(
            select(AuthRequest.uuid).where(AuthRequest.user_code == body["user_code"])
        ).scalar_one()
    resp = client.post("/oauth/consent", data={
        "request_id": str(req_uuid), **consent_form(page), "action": "approve", "overwrite": "on",
    })
    assert resp.status_code == HTTPStatus.OK
    token = client.post("/oauth/token", data={
        "grant_type": DEVICE_GRANT, "device_code": body["device_code"], "client_id": "lumen-cli",
    })
    assert token.status_code == HTTPStatus.OK, token.get_json()
    return token


def test_oauth_mint_overwrite_and_duplicate_revoke(app, auth_client, test_user):
    _device_key(app, auth_client, name=f"Test-User-{SECRET}", ttl=3600)
    with app.app_context():
        first = db.session.execute(select(APIKey)).scalar_one()
        kid, first_expiry = str(first.uuid), first.expires_at
        # A manual key with the same name, which the next approval revokes as a duplicate.
        older = APIKey(entity_id=test_user["id"], created_by_entity_id=test_user["id"], name=first.name,
                       key_hash=hash_api_key(_raw_key()), created_at=first.created_at - timedelta(days=1))
        db.session.add(older)
        db.session.commit()
        older_id = str(older.uuid)
    _device_key(app, auth_client, name=f"Test-User-{SECRET}", ttl=86400)
    new_expiry = _key(app, kid).expires_at
    revoked = _key(app, older_id).revoked_at
    me, me_uuid = test_user["id"], test_user["uuid"]
    consent = ((me, "user", me_uuid, "oauth_consent", None, "approved", "device, lumen-cli"), [])
    assert _actions(app) == [
        consent,
        _created_key(me, kid, f"[user:{me_uuid}]", _ts(first_expiry), note="via OAuth"),
        consent,
        ((me, "key", kid, "rotated", None, None, "via OAuth"), [
            (me, "key", kid, "expires_at", _ts(first_expiry), _ts(new_expiry), None),
        ]),
        ((me, "key", older_id, "revoked_at", None, _ts(revoked), "via OAuth"), []),
    ]


def test_oauth_overwrite_that_keeps_the_expiry_is_one_rotated_row(app, auth_client, test_user, monkeypatch):
    _device_key(app, auth_client)
    with app.app_context():
        first = db.session.execute(select(APIKey)).scalar_one()
        kid, expiry = str(first.uuid), first.expires_at
    # The approval resolves to the expiry the key already has.
    monkeypatch.setattr(oauth_routes, "key_expires_at", lambda ttl: expiry)
    _device_key(app, auth_client)
    me, me_uuid = test_user["id"], test_user["uuid"]
    assert _actions(app)[2:] == [
        ((me, "user", me_uuid, "oauth_consent", None, "approved", "device, lumen-cli"), []),
        ((me, "key", kid, "rotated", None, None, "via OAuth"), []),
    ]


def test_oauth_project_key_names_the_project(app, auth_client, test_user, project):
    _device_key(app, auth_client, project=project["uuid"])
    with app.app_context():
        key = db.session.execute(select(APIKey)).scalar_one()
        kid, expires = str(key.uuid), key.expires_at
    assert _actions(app) == [
        ((test_user["id"], "project", project["uuid"], "oauth_consent", None, "approved", "device, lumen-cli"), []),
        _created_key(test_user["id"], kid, f"[project:{project['uuid']}]", _ts(expires) or "never", note="via OAuth"),
    ]


def test_oauth_approval_denial_and_access_denial_are_recorded(app, auth_client, test_user):
    # User denial on consent page
    body = auth_client.post("/oauth/device_authorization",
                            data={"client_id": "lumen-cli", "name": f"key-{SECRET}", "author": "a"}).get_json()
    page = auth_client.get(f"/device?code={body['user_code']}")
    with app.app_context():
        req_uuid = db.session.execute(
            select(AuthRequest.uuid).where(AuthRequest.user_code == body["user_code"])
        ).scalar_one()
    resp = auth_client.post("/oauth/consent", data={"request_id": str(req_uuid), **consent_form(page),
                                                    "action": "deny"})
    assert resp.status_code == HTTPStatus.OK
    # Repeat denial writes nothing more.
    assert auth_client.post("/oauth/consent", data={"request_id": str(req_uuid), **consent_form(page),
                                                    "action": "deny"}).status_code == HTTPStatus.OK

    # Unclaimed approval
    body2 = auth_client.post("/oauth/device_authorization",
                             data={"client_id": "lumen-cli", "name": "unclaimed", "author": "a"}).get_json()
    page2 = auth_client.get(f"/device?code={body2['user_code']}")
    with app.app_context():
        req2_uuid = db.session.execute(
            select(AuthRequest.uuid).where(AuthRequest.user_code == body2["user_code"])
        ).scalar_one()
    assert auth_client.post("/oauth/consent", data={
        "request_id": str(req2_uuid), **consent_form(page2), "action": "approve",
    }).status_code == HTTPStatus.OK

    # Access denial on an unknown project
    body3 = auth_client.post("/oauth/device_authorization",
                             data={"client_id": "lumen-cli", "name": "k", "project": "no-such-project"}).get_json()
    assert auth_client.get(f"/device?code={body3['user_code']}").status_code == HTTPStatus.FORBIDDEN

    me, me_uuid = test_user["id"], test_user["uuid"]
    assert _actions(app) == [
        ((me, "user", me_uuid, "oauth_consent", None, "denied", "device, lumen-cli"), []),
        ((me, "user", me_uuid, "oauth_consent", None, "approved", "device, lumen-cli"), []),
        ((me, "user", me_uuid, "oauth_consent", None, "denied", "device, lumen-cli"), []),
    ]
    with app.app_context():
        assert_audit_free_of(SECRET, "no-such-project")


# ---------------------------------------------------------------------------
# Consent: web
# ---------------------------------------------------------------------------

def _needs_ack(app, model_id, early_access=False):
    with app.app_context():
        mc = db.session.get(ModelConfig, model_id)
        mc.needs_ack = True
        mc.early_access = early_access
        db.session.commit()
    model_cache.clear()


def _consent(app, entity_id, model_id):
    with app.app_context():
        row = db.session.execute(
            select(EntityModelConsent).filter_by(entity_id=entity_id, model_config_id=model_id)
        ).scalar_one()
        return row.consented_at, row.early_access_at


def test_user_consent_to_both_writes_a_consent_action_and_a_repeat_writes_nothing(app, auth_client, test_user,
                                                                                  test_model):
    _needs_ack(app, test_model["id"], early_access=True)
    resp = auth_client.post(f"/profile/consent/{test_model['model_name']}")
    assert resp.status_code == HTTPStatus.OK
    resp = auth_client.post(f"/profile/consent/{test_model['model_name']}")
    assert resp.status_code == HTTPStatus.OK
    consented, early = _consent(app, test_user["id"], test_model["id"])
    row = (test_user["id"], "user", test_user["uuid"])
    assert _actions(app) == [((*row, "consent", None, None, "test-model, web"), [
        (*row, "consented_at", None, _ts(consented), None),
        (*row, "early_access_at", None, _ts(early), None),
    ])]


def test_user_consent_to_a_model_without_requirements_writes_nothing(app, auth_client, test_model):
    resp = auth_client.post(f"/profile/consent/{test_model['model_name']}")
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    resp = auth_client.post("/profile/consent/no-such-model")
    assert resp.status_code == HTTPStatus.NOT_FOUND
    assert _rows(app) == []


def test_project_consent_names_the_manager_and_targets_the_project(app, client, project, second_user, test_model):
    _member(app, project["id"], second_user["id"], role="manager")
    _needs_ack(app, test_model["id"])
    _login_as(client, second_user["id"])
    url = f"/projects/{project['uuid']}/consent/{test_model['model_name']}"
    resp = client.post(url)
    assert resp.status_code == HTTPStatus.OK
    resp = client.post(url)
    assert resp.status_code == HTTPStatus.OK
    consented, _ = _consent(app, project["id"], test_model["id"])
    assert _actions(app) == [
        ((second_user["id"], "project", project["uuid"], "consented_at", None, _ts(consented), "test-model, web"), []),
    ]


def test_project_consent_by_a_plain_user_writes_nothing(app, client, project, second_user, test_model):
    _member(app, project["id"], second_user["id"])
    _needs_ack(app, test_model["id"])
    resp = _login_as(client, second_user["id"]).post(f"/projects/{project['uuid']}/consent/{test_model['model_name']}")
    assert resp.status_code == HTTPStatus.FORBIDDEN
    assert _rows(app) == []


def test_a_new_requirement_on_an_old_consent_records_only_the_new_timestamp(app, auth_client, test_user, test_model):
    _needs_ack(app, test_model["id"])
    resp = auth_client.post(f"/profile/consent/{test_model['model_name']}")
    assert resp.status_code == HTTPStatus.OK
    _needs_ack(app, test_model["id"], early_access=True)
    resp = auth_client.post(f"/profile/consent/{test_model['model_name']}")
    assert resp.status_code == HTTPStatus.OK
    _, early = _consent(app, test_user["id"], test_model["id"])
    assert _actions(app)[1] == (
        (test_user["id"], "user", test_user["uuid"], "early_access_at", None, _ts(early), "test-model, web"), [],
    )


# ---------------------------------------------------------------------------
# Consent: API
# ---------------------------------------------------------------------------

def test_consent_with_one_changed_timestamp_is_one_row_even_beside_an_unchanged_one(app, test_user):
    consented = utcnow().replace(microsecond=0)
    early = consented + timedelta(seconds=1)
    with app.app_context():
        user = db.session.get(Entity, test_user["id"])
        record_consent(user, "m1", {"consented_at": (consented, consented), "early_access_at": (None, early)},
                       "web", actor=user)
        db.session.commit()
    assert _actions(app) == [
        ((test_user["id"], "user", test_user["uuid"], "early_access_at", None, _ts(early), "m1, web"), []),
    ]


def _api_key(app, entity_id, creator_id=None):
    token = _raw_key()
    with app.app_context():
        db.session.add(APIKey(entity_id=entity_id, created_by_entity_id=creator_id, name="k",
                              key_hash=hash_api_key(token)))
        db.session.add(EntityLimit(entity_id=entity_id, max_coins=-2, refresh_coins=0, starting_coins=0))
        db.session.commit()
    return token


def _ack(client, token, model_name="test-model"):
    return client.post(f"/v1/models/{model_name}/acknowledge", headers={"Authorization": f"Bearer {token}"})


def test_api_user_key_names_the_user_and_a_repeat_writes_nothing(app, client, test_user, test_model):
    token = _api_key(app, test_user["id"], test_user["id"])
    _needs_ack(app, test_model["id"])
    resp = _ack(client, token)
    assert resp.status_code == HTTPStatus.OK
    resp = _ack(client, token)
    assert resp.status_code == HTTPStatus.OK
    consented, _ = _consent(app, test_user["id"], test_model["id"])
    assert _actions(app) == [
        ((test_user["id"], "user", test_user["uuid"], "consented_at", None, _ts(consented), "test-model, api"), []),
    ]


def test_api_user_key_consent_to_both_writes_a_consent_action(app, client, test_user, test_model):
    token = _api_key(app, test_user["id"], test_user["id"])
    _needs_ack(app, test_model["id"], early_access=True)
    resp = _ack(client, token)
    assert resp.status_code == HTTPStatus.OK
    consented, early = _consent(app, test_user["id"], test_model["id"])
    row = (test_user["id"], "user", test_user["uuid"])
    assert _actions(app) == [((*row, "consent", None, None, "test-model, api"), [
        (*row, "consented_at", None, _ts(consented), None),
        (*row, "early_access_at", None, _ts(early), None),
    ])]


def test_api_project_key_names_the_creator_and_targets_the_project(app, client, project, second_user, test_model):
    _member(app, project["id"], second_user["id"], role="manager")
    token = _api_key(app, project["id"], second_user["id"])
    _needs_ack(app, test_model["id"])
    resp = _ack(client, token)
    assert resp.status_code == HTTPStatus.OK
    resp = _ack(client, token)
    assert resp.status_code == HTTPStatus.OK
    consented, _ = _consent(app, project["id"], test_model["id"])
    assert _actions(app) == [
        ((second_user["id"], "project", project["uuid"], "consented_at", None, _ts(consented), "test-model, api"), []),
    ]


def test_api_refusals_write_nothing(app, client, project, second_user, test_model):
    _member(app, project["id"], second_user["id"])
    token = _api_key(app, project["id"], second_user["id"])
    _needs_ack(app, test_model["id"])
    resp = _ack(client, token)
    assert resp.status_code == HTTPStatus.FORBIDDEN
    resp = _ack(client, token, "no-such-model")
    assert resp.status_code == HTTPStatus.NOT_FOUND
    assert _rows(app) == []


def test_api_ack_of_a_model_without_requirements_writes_nothing(app, client, test_user, test_model):
    token = _api_key(app, test_user["id"], test_user["id"])
    resp = _ack(client, token)
    assert resp.status_code == HTTPStatus.OK
    assert _rows(app) == []


def _race(monkeypatch, winner_fields):
    """Make the handler lose the first-insert race to a row holding ``winner_fields``."""
    orig_init = EntityModelConsent.__init__

    def racing_init(self, **kw):
        db.session.execute(sa_insert(EntityModelConsent).values(**kw, **winner_fields))
        orig_init(self, **kw)

    monkeypatch.setattr(EntityModelConsent, "__init__", racing_init)


def test_api_race_loser_whose_winner_set_everything_writes_nothing(app, client, test_user, test_model, monkeypatch):
    token = _api_key(app, test_user["id"], test_user["id"])
    _needs_ack(app, test_model["id"])
    _race(monkeypatch, {"consented_at": utcnow() - timedelta(hours=1)})
    resp = _ack(client, token)
    assert resp.status_code == HTTPStatus.OK
    # The winner's own request wrote its row; the loser adds none.
    assert _rows(app) == []


def test_api_race_loser_records_what_it_filled_in(app, client, test_user, test_model, monkeypatch):
    token = _api_key(app, test_user["id"], test_user["id"])
    _needs_ack(app, test_model["id"], early_access=True)
    _race(monkeypatch, {"consented_at": utcnow() - timedelta(hours=1)})
    resp = _ack(client, token)
    assert resp.status_code == HTTPStatus.OK
    _, early = _consent(app, test_user["id"], test_model["id"])
    assert _actions(app) == [
        ((test_user["id"], "user", test_user["uuid"], "early_access_at", None, _ts(early), "test-model, api"), []),
    ]


def test_api_race_whose_winner_vanished_writes_nothing(app, client, test_user, test_model, monkeypatch):
    token = _api_key(app, test_user["id"], test_user["id"])
    _needs_ack(app, test_model["id"])
    orig_init = EntityModelConsent.__init__
    orig_execute = db.session.execute
    state = {"raced": False}

    def racing_init(self, **kw):
        orig_execute(sa_insert(EntityModelConsent).values(**kw, consented_at=utcnow()))
        state["raced"] = True
        orig_init(self, **kw)

    def vanishing_execute(stmt, *a, **kw):
        result = orig_execute(stmt, *a, **kw)
        if state["raced"] and getattr(stmt, "is_select", False):
            state["raced"] = False
            orig_execute(EntityModelConsent.__table__.delete())
            return orig_execute(stmt, *a, **kw)
        return result

    monkeypatch.setattr(EntityModelConsent, "__init__", racing_init)
    monkeypatch.setattr(db.session, "execute", vanishing_execute)
    resp = _ack(client, token)
    assert resp.status_code == HTTPStatus.OK
    monkeypatch.undo()
    assert _rows(app) == []


# ---------------------------------------------------------------------------
# Erasure
# ---------------------------------------------------------------------------

def test_erasing_a_user_removes_their_key_and_consent_rows_and_ghosts_their_project_rows(
    app, client, admin_client, admin_user, second_user, test_model,
):
    """Their own key, consent and membership rows go; a project row they acted on keeps the ghost as actor."""
    with app.app_context():
        project = make_project("Alpha", owner_id=admin_user["id"])
        puuid = str(project.uuid)
    resp = admin_client.post(f"/projects/{puuid}/users",
                             json={"email": "bertha.second@example.com", "role": "manager"})
    assert resp.status_code == HTTPStatus.CREATED
    _needs_ack(app, test_model["id"])

    _login_as(client, second_user["id"])
    with client.session_transaction() as sess:
        sess.pop("admin_mode", None)
    own = client.post("/profile/keys", json={"name": "Bertha Second's key", "key": _raw_key()}).get_json()["id"]
    resp = client.post(f"/profile/keys/{own}/revoke")
    assert resp.status_code == HTTPStatus.NO_CONTENT
    resp = client.post(f"/profile/consent/{test_model['model_name']}")
    assert resp.status_code == HTTPStatus.OK
    resp = client.post(f"/projects/{puuid}/toggle")
    assert resp.status_code == HTTPStatus.FORBIDDEN  # managers cannot
    pkey = client.post(f"/projects/{puuid}/keys", json={"name": "Bertha Second", "key": _raw_key(),
                                                         "ttl": 0}).get_json()["id"]
    resp = client.post(f"/projects/{puuid}/consent/{test_model['model_name']}")
    assert resp.status_code == HTTPStatus.OK
    _login_as(client, admin_user["id"])
    with client.session_transaction() as sess:
        sess["admin_mode"] = True
    resp = client.post(f"/projects/{puuid}/owner", json={"user_id": second_user["uuid"]})
    assert resp.status_code == HTTPStatus.OK
    resp = client.post(f"/projects/{puuid}/owner", json={"user_id": admin_user["uuid"]})
    assert resp.status_code == HTTPStatus.OK
    # role, own key created (parent + 3) and revoked, user consent, project key created (parent + 3),
    # project consent, two owner transfers.
    assert len(_rows(app)) == 14
    with app.app_context():
        erased = db.session.get(Entity, second_user["id"])
        traces = (erased.name, erased.email, second_user["uuid"], own)

    result = app.test_cli_runner().invoke(erase_entity_cmd, [second_user["uuid"], "--yes"])

    assert result.exit_code == 0, result.output
    with app.app_context():
        ghost_id = db.session.execute(select(Entity.id).where(Entity.entity_type == "ghost")).scalar_one()
        actions = audit_tree()
        assert_audit_free_of(*traces)
        assert_no_childless_parents()
    consent_row = actions[1][0]
    assert consent_row[:5] == (ghost_id, "project", puuid, "consented_at", None)
    assert actions == [
        _created_key(ghost_id, pkey, f"[project:{puuid}]"),
        (consent_row, []),
        ((admin_user["id"], "project", puuid, "owner", f"[user:{admin_user['uuid']}]", "[user:erased]", None), []),
        ((admin_user["id"], "project", puuid, "owner", "[user:erased]", f"[user:{admin_user['uuid']}]", None), []),
        ((None, "user", None, "erased", None, None, None), []),
    ]
    assert consent_row[6] == "test-model, web"


# ---------------------------------------------------------------------------
# Concurrent requests
#
# A second client's request runs in its own app context, so it has its own
# session and commits on its own. It is started from inside the first request,
# right after that request has read the state it is about to change and before it
# writes anything, which is the interleaving two simultaneous requests can have.
# ---------------------------------------------------------------------------

def _after_first_call(monkeypatch, module, name, competitor):
    """Run ``competitor()`` once, right after the first call of ``module.name`` returns."""
    real = getattr(module, name)
    state = {"done": False}

    def wrapped(*args, **kwargs):
        result = real(*args, **kwargs)
        if not state["done"]:
            state["done"] = True
            competitor()
        return result

    monkeypatch.setattr(module, name, wrapped)


def _client_as(app, entity_id):
    return _login_as(app.test_client(), entity_id)


def test_concurrent_api_acks_record_a_new_requirement_once(app, client, test_user, test_model, monkeypatch):
    """Two acknowledgements of a newly added early access both succeed; one row, no overwrite."""
    token = _api_key(app, test_user["id"], test_user["id"])
    _needs_ack(app, test_model["id"])
    resp = _ack(client, token)
    assert resp.status_code == HTTPStatus.OK
    _needs_ack(app, test_model["id"], early_access=True)
    other = app.test_client()
    responses = []
    _after_first_call(monkeypatch, consent_service, "utcnow", lambda: responses.append(_ack(other, token)))

    resp = _ack(client, token)
    assert resp.status_code == HTTPStatus.OK

    assert [r.status_code for r in responses] == [HTTPStatus.OK]
    _, early = _consent(app, test_user["id"], test_model["id"])
    assert _actions(app)[1:] == [
        ((test_user["id"], "user", test_user["uuid"], "early_access_at", None, _ts(early), "test-model, api"), []),
    ]


def test_concurrent_web_user_consents_record_once(app, auth_client, test_user, test_model, monkeypatch):
    _needs_ack(app, test_model["id"])
    resp = auth_client.post(f"/profile/consent/{test_model['model_name']}")
    assert resp.status_code == HTTPStatus.OK
    _needs_ack(app, test_model["id"], early_access=True)
    other = _client_as(app, test_user["id"])
    url = f"/profile/consent/{test_model['model_name']}"
    _after_first_call(monkeypatch, consent_service, "utcnow", lambda: other.post(url))

    resp = auth_client.post(url)
    assert resp.status_code == HTTPStatus.OK

    _, early = _consent(app, test_user["id"], test_model["id"])
    assert _actions(app)[1:] == [
        ((test_user["id"], "user", test_user["uuid"], "early_access_at", None, _ts(early), "test-model, web"), []),
    ]


def test_concurrent_project_consents_keep_the_first_manager(app, auth_client, test_user, project, second_user,
                                                             test_model, monkeypatch):
    _member(app, project["id"], second_user["id"], role="manager")
    _needs_ack(app, test_model["id"], early_access=True)
    url = f"/projects/{project['uuid']}/consent/{test_model['model_name']}"
    other = _client_as(app, second_user["id"])
    _after_first_call(monkeypatch, consent_service, "utcnow", lambda: other.post(url))

    resp = auth_client.post(url)
    assert resp.status_code == HTTPStatus.OK

    consented, early = _consent(app, project["id"], test_model["id"])
    row = (second_user["id"], "project", project["uuid"])
    assert _actions(app) == [((*row, "consent", None, None, "test-model, web"), [
        (*row, "consented_at", None, _ts(consented), None),
        (*row, "early_access_at", None, _ts(early), None),
    ])]


def test_overlapping_profile_revokes_record_once_and_keep_the_first(app, auth_client, test_user, monkeypatch):
    kid = auth_client.post("/profile/keys", json={"name": "x", "key": _raw_key()}).get_json()["id"]
    other = _client_as(app, test_user["id"])
    responses = []
    _after_first_call(monkeypatch, profile_routes, "utcnow",
                      lambda: responses.append(other.post(f"/profile/keys/{kid}/revoke")))

    resp = auth_client.post(f"/profile/keys/{kid}/revoke")
    assert resp.status_code == HTTPStatus.NO_CONTENT

    assert [r.status_code for r in responses] == [HTTPStatus.NO_CONTENT]
    key = _key(app, kid)
    assert _actions(app)[1:] == [((test_user["id"], "key", kid, "revoked_at", None, _ts(key.revoked_at), None), [])]


def test_overlapping_project_revokes_record_once_and_keep_the_first_revoker(app, client, auth_client, test_user,
                                                                             project, second_user, monkeypatch):
    """The member revokes their key while the owner does too; the owner's revoke, committed first, stands."""
    _member(app, project["id"], second_user["id"])
    member = _login_as(client, second_user["id"])
    base = f"/projects/{project['uuid']}/keys"
    kid = member.post(base, json={"name": "x", "key": _raw_key()}).get_json()["id"]
    owner = _client_as(app, test_user["id"])
    _after_first_call(monkeypatch, profile_routes, "utcnow", lambda: owner.post(f"{base}/{kid}/revoke"))

    resp = member.post(f"{base}/{kid}/revoke")
    assert resp.status_code == HTTPStatus.NO_CONTENT

    key = _key(app, kid)
    assert key.revoked_by_entity_id == test_user["id"]
    assert _actions(app)[1:] == [((test_user["id"], "key", kid, "revoked_at", None, _ts(key.revoked_at), None), [])]


def test_an_oauth_duplicate_revoked_concurrently_keeps_its_revoker(app, auth_client, test_user, second_user,
                                                                   monkeypatch):
    """The duplicate is revoked by someone else while the mint runs; the mint records no second revoke.

    The mint holds the write lock from its claim onwards, so on SQLite the competing
    revoke cannot commit from another session; it is applied in the mint's own
    transaction instead, the state a READ COMMITTED update sees on PostgreSQL.
    """
    _device_key(app, auth_client)
    with app.app_context():
        first = db.session.execute(select(APIKey)).scalar_one()
        older = APIKey(entity_id=test_user["id"], created_by_entity_id=test_user["id"], name=first.name,
                       key_hash=hash_api_key(_raw_key()), created_at=first.created_at - timedelta(days=1))
        db.session.add(older)
        db.session.commit()
        older_id, older_pk = str(older.uuid), older.id
    revoked_at = utcnow() - timedelta(minutes=5)
    real = oauth_routes.utcnow

    def revoking_utcnow():
        if sys._getframe(1).f_code.co_name == "_mint":
            db.session.execute(APIKey.__table__.update().where(APIKey.id == older_pk)
                               .values(revoked_at=revoked_at, revoked_by_entity_id=second_user["id"]))
        return real()

    monkeypatch.setattr(oauth_routes, "utcnow", revoking_utcnow)
    _device_key(app, auth_client)

    key = _key(app, older_id)
    assert (key.revoked_at, key.revoked_by_entity_id) == (revoked_at, second_user["id"])
    assert [r[2] for r in _rows(app)].count(older_id) == 0


def test_concurrent_ttl_resets_record_one_expiry_removal(app, auth_client, test_user, monkeypatch):
    kid = auth_client.post("/profile/keys", json={"name": "x", "key": _raw_key(), "ttl": 86400}).get_json()["id"]
    created = _key(app, kid).expires_at
    other = _client_as(app, test_user["id"])
    responses = []
    _after_first_call(monkeypatch, profile_routes, "_key_expiry_state",
                      lambda: responses.append(other.post(f"/profile/keys/{kid}/ttl", json={"ttl": 0})))

    resp = auth_client.post(f"/profile/keys/{kid}/ttl", json={"ttl": 0})
    assert resp.status_code == HTTPStatus.OK

    assert [r.status_code for r in responses] == [HTTPStatus.OK]
    assert _key(app, kid).expires_at is None
    assert _actions(app)[1:] == [((test_user["id"], "key", kid, "expires_at", _ts(created), None, None), [])]


def test_a_ttl_change_that_lands_first_is_the_old_value_of_the_next(app, auth_client, test_user, monkeypatch):
    kid = auth_client.post("/profile/keys", json={"name": "x", "key": _raw_key(), "ttl": 0}).get_json()["id"]
    other = _client_as(app, test_user["id"])
    _after_first_call(monkeypatch, profile_routes, "_key_expiry_state",
                      lambda: other.post(f"/profile/keys/{kid}/ttl", json={"ttl": 86400}))

    resp = auth_client.post(f"/profile/keys/{kid}/ttl", json={"ttl": 3600})
    assert resp.status_code == HTTPStatus.OK

    changes = [(row[3], row[4], row[5]) for row, _ in _actions(app)[1:]]
    assert len(changes) == 2
    middle = changes[0][2]
    assert middle is not None
    assert changes == [("expires_at", None, middle), ("expires_at", middle, _ts(_key(app, kid).expires_at))]


def test_a_ttl_change_that_loses_to_a_concurrent_revoke_writes_nothing(app, auth_client, test_user, monkeypatch):
    kid = auth_client.post("/profile/keys", json={"name": "x", "key": _raw_key(), "ttl": 0}).get_json()["id"]
    other = _client_as(app, test_user["id"])
    _after_first_call(monkeypatch, profile_routes, "resolve_key_ttl",
                      lambda: other.post(f"/profile/keys/{kid}/revoke"))

    resp = auth_client.post(f"/profile/keys/{kid}/ttl", json={"ttl": 3600})
    assert resp.status_code == HTTPStatus.CONFLICT

    assert [row[3] for row, _ in _actions(app)] == ["created", "revoked_at"]
    assert _key(app, kid).expires_at is None

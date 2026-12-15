"""Audit rows written for projects, API keys and model consent (#862).

Each audited path writes exactly one row per kind of change, naming users only by
token and recording free text (project and key names) only as a change marker; a
no-op save and a rejected request write nothing.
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
from lumen.models.auth_request import AuthRequest
from lumen.models.entity import Entity
from lumen.models.entity_limit import EntityLimit
from lumen.models.entity_manager import EntityManager
from lumen.models.entity_model_consent import EntityModelConsent
from lumen.models.model_config import ModelConfig
from lumen.services import consent as consent_service
from lumen.services import model_cache
from lumen.services.audit import format_changes, join_changes
from lumen.services.crypto import hash_api_key
from lumen.timeutils import utcnow
from tests.conftest import assert_audit_free_of, audit_rows, make_project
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


def _rows(app):
    """Every audit row, after checking that none holds a user's name or email or the test secret."""
    with app.app_context():
        users = db.session.execute(select(Entity).where(Entity.entity_type == "user")).scalars().all()
        assert_audit_free_of(*users, SECRET)
        return audit_rows()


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


def _expiry(expires_at):
    """How a key-created message states an expiry."""
    return f"expires {expires_at:%Y-%m-%dT%H:%M:%SZ}" if expires_at else "never expires"


# ---------------------------------------------------------------------------
# Projects
# ---------------------------------------------------------------------------

def test_create_writes_one_row(app, admin_client, admin_user, test_user):
    resp = admin_client.post("/projects", json={"name": "Alpha", "owner_email": "testuser@example.com"})
    assert resp.status_code == HTTPStatus.CREATED
    assert _rows(app) == [
        ("project", admin_user["id"], "project", resp.get_json()["id"],
         f"created: name: (set); active: — → on; owner: — → [user:{test_user['uuid']}]"),
    ]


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


def test_update_writes_one_row(app, auth_client, test_user, project):
    resp = auth_client.patch(f"/projects/{project['uuid']}", json={"name": "Alpha 2", "active": False})
    assert resp.status_code == HTTPStatus.OK
    assert _rows(app) == [("project", test_user["id"], "project", project["uuid"], "name: (changed); active: on → off")]


def test_noop_update_writes_nothing(app, auth_client, project):
    resp = auth_client.patch(f"/projects/{project['uuid']}", json={"name": "Alpha", "active": True})
    assert resp.status_code == HTTPStatus.OK
    assert _rows(app) == []


def test_admin_pool_edit_with_the_update_writes_its_coins_row(app, admin_client, admin_user, project):
    resp = admin_client.patch(f"/projects/{project['uuid']}", json={"max_coins": 100, "refresh_coins": 10})
    assert resp.status_code == HTTPStatus.OK
    assert [r[:4] for r in _rows(app)] == [("coins", admin_user["id"], "project", project["uuid"])]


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
    row = ("project", test_user["id"], "project", project["uuid"])
    assert _rows(app) == [(*row, "active: on → off"), (*row, "active: off → on")]


def test_delete_keeps_the_owner_and_a_repeat_writes_nothing(app, admin_client, admin_user, test_user, project):
    resp = admin_client.delete(f"/projects/{project['uuid']}")
    assert resp.status_code == HTTPStatus.NO_CONTENT
    resp = admin_client.delete(f"/projects/{project['uuid']}")
    assert resp.status_code == HTTPStatus.NO_CONTENT
    assert _rows(app) == [
        ("project", admin_user["id"], "project", project["uuid"], f"deleted (owner [user:{test_user['uuid']}])"),
    ]


def test_project_free_text_never_reaches_the_log(app, admin_client, test_user):
    resp = admin_client.post("/projects", json={"name": f"Contact Test User {SECRET}",
                                                "owner_email": "testuser@example.com"})
    assert resp.status_code == HTTPStatus.CREATED
    resp = admin_client.patch(f"/projects/{resp.get_json()['id']}", json={"name": "Ask bertha.second@example.com"})
    assert resp.status_code == HTTPStatus.OK
    rows = _rows(app)
    with app.app_context():
        assert_audit_free_of("Contact", "Ask", "bertha.second@example.com")
    assert [r[4].split(";")[0] for r in rows] == ["created: name: (set)", "name: (changed)"]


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
    row = ("project", test_user["id"], "user", second_user["uuid"])
    p = f"[project:{project['uuid']}]"
    assert _rows(app) == [
        (*row, f"{p} role: — → user"),
        (*row, f"{p} role: user → manager"),
        (*row, f"{p} role: manager → —"),
    ]


def test_adding_a_manager_records_the_role(app, auth_client, test_user, project, second_user):
    resp = auth_client.post(f"/projects/{project['uuid']}/users",
                            json={"email": "bertha.second@example.com", "role": "manager"})
    assert resp.status_code == HTTPStatus.CREATED
    assert [r[4] for r in _rows(app)] == [f"[project:{project['uuid']}] role: — → manager"]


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
        ("project", test_user["id"], "project", project["uuid"],
         f"owner: [user:{test_user['uuid']}] → [user:{second_user['uuid']}]"),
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
    row = ("key", test_user["id"], "key", kid)
    assert _rows(app) == [
        (*row, f"created normal key for [user:{test_user['uuid']}], expires {created:%Y-%m-%dT%H:%M:%SZ}"),
        (*row, "rotated"),
        (*row, f"expires_at: {created:%Y-%m-%dT%H:%M:%SZ} → —"),
        (*row, f"revoked_at: — → {revoked:%Y-%m-%dT%H:%M:%SZ}"),
    ]


def test_key_with_an_expiry_and_one_that_never_expires(app, auth_client, test_user):
    resp = auth_client.post("/profile/keys", json={"name": "a", "key": _raw_key(), "ttl": 86400})
    assert resp.status_code == HTTPStatus.CREATED
    expires = _key(app, resp.get_json()["id"]).expires_at
    resp = auth_client.post("/profile/keys", json={"name": "b", "key": _raw_key(), "ttl": 0})
    assert resp.status_code == HTTPStatus.CREATED
    assert [r[4] for r in _rows(app)] == [
        f"created normal key for [user:{test_user['uuid']}], expires {expires:%Y-%m-%dT%H:%M:%SZ}",
        f"created normal key for [user:{test_user['uuid']}], never expires",
    ]


def test_admin_key_records_its_type(app, admin_client, admin_user):
    key = KEY_PREFIXES["admin"] + secrets.token_urlsafe(32)
    resp = admin_client.post("/profile/keys", json={"name": "ops", "key": key, "type": "admin"})
    assert resp.status_code == HTTPStatus.CREATED
    assert _rows(app)[0][4].startswith(f"created admin key for [user:{admin_user['uuid']}]")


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
    assert [r[4].split(" ")[0] for r in _rows(app)] == ["created", "revoked_at:"]


def test_a_rotation_that_loses_to_a_concurrent_revoke_writes_nothing(app, auth_client, test_user, monkeypatch):
    kid = auth_client.post("/profile/keys", json={"name": "x", "key": _raw_key()}).get_json()["id"]
    monkeypatch.setattr(profile_routes, "set_key_secret", lambda *a, **kw: False)
    resp = auth_client.post(f"/profile/keys/{kid}/rotate", json={"key": _raw_key()})
    assert resp.status_code == HTTPStatus.CONFLICT
    assert [r[4].split(" ")[0] for r in _rows(app)] == ["created"]


def test_an_automatic_expiry_on_rotate_writes_nothing(app, auth_client, test_user):
    kid = auth_client.post("/profile/keys", json={"name": "x", "key": _raw_key()}).get_json()["id"]
    with app.app_context():
        db.session.execute(APIKey.__table__.update().where(APIKey.uuid == uuid.UUID(kid))
                           .values(expires_at=utcnow() - timedelta(minutes=1)))
        db.session.commit()
    resp = auth_client.post(f"/profile/keys/{kid}/rotate", json={"key": _raw_key()})
    assert resp.status_code == HTTPStatus.CONFLICT
    assert [r[4].split(" ")[0] for r in _rows(app)] == ["created"]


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
    row = ("key", test_user["id"], "key", kid)
    assert _rows(app) == [
        (*row, f"created normal key for [project:{project['uuid']}], never expires"),
        (*row, "rotated"),
        (*row, f"expires_at: — → {expires:%Y-%m-%dT%H:%M:%SZ}"),
        (*row, f"revoked_at: — → {revoked:%Y-%m-%dT%H:%M:%SZ}"),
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
    assert [r[4].split(" ")[0] for r in _rows(app)] == ["created"]


# ---------------------------------------------------------------------------
# Keys: OAuth
# ---------------------------------------------------------------------------

def _device_key(app, client, name="opencode", project=None):
    """Run the device flow as test_user (already logged in on ``client``); returns the token response."""
    data = {"client_id": "lumen-cli", "name": name, "author": "alice"}
    if project:
        data["project"] = project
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
    _device_key(app, auth_client, name=f"Test-User-{SECRET}")
    with app.app_context():
        first = db.session.execute(select(APIKey)).scalar_one()
        kid, first_expiry = str(first.uuid), first.expires_at
        # A manual key with the same name, which the next approval revokes as a duplicate.
        older = APIKey(entity_id=test_user["id"], created_by_entity_id=test_user["id"], name=first.name,
                       key_hash=hash_api_key(_raw_key()), created_at=first.created_at - timedelta(days=1))
        db.session.add(older)
        db.session.commit()
        older_id = str(older.uuid)
    _device_key(app, auth_client, name=f"Test-User-{SECRET}")
    with app.app_context():
        new_expiry = _key(app, kid).expires_at
        revoked = _key(app, older_id).revoked_at
    assert _rows(app) == [
        ("key", test_user["id"], "key", kid,
         f"created normal key for [user:{test_user['uuid']}] via OAuth, {_expiry(first_expiry)}"),
        ("key", test_user["id"], "key", kid,
         join_changes("rotated via OAuth", format_changes({"expires_at": (first_expiry, new_expiry)}))),
        ("key", test_user["id"], "key", older_id, f"revoked_at: — → {revoked:%Y-%m-%dT%H:%M:%SZ}"),
    ]


def test_oauth_project_key_names_the_project(app, auth_client, test_user, project):
    _device_key(app, auth_client, project=project["uuid"])
    with app.app_context():
        key = db.session.execute(select(APIKey)).scalar_one()
        kid, expires = str(key.uuid), key.expires_at
    assert _rows(app) == [
        ("key", test_user["id"], "key", kid,
         f"created normal key for [project:{project['uuid']}] via OAuth, {_expiry(expires)}"),
    ]


def test_oauth_approval_alone_and_a_denial_write_nothing(app, auth_client):
    body = auth_client.post("/oauth/device_authorization",
                            data={"client_id": "lumen-cli", "name": "x", "author": "a"}).get_json()
    page = auth_client.get(f"/device?code={body['user_code']}")
    with app.app_context():
        req_uuid = db.session.execute(select(AuthRequest.uuid)).scalar_one()
    resp = auth_client.post("/oauth/consent", data={"request_id": str(req_uuid), **consent_form(page),
                                                    "action": "deny"})
    assert resp.status_code == HTTPStatus.OK
    assert _rows(app) == []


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


def test_user_consent_writes_one_row_and_a_repeat_writes_nothing(app, auth_client, test_user, test_model):
    _needs_ack(app, test_model["id"], early_access=True)
    resp = auth_client.post(f"/profile/consent/{test_model['model_name']}")
    assert resp.status_code == HTTPStatus.OK
    resp = auth_client.post(f"/profile/consent/{test_model['model_name']}")
    assert resp.status_code == HTTPStatus.OK
    consented, early = _consent(app, test_user["id"], test_model["id"])
    assert _rows(app) == [
        ("user", test_user["id"], "user", test_user["uuid"],
         f"model test-model consented_at: — → {consented:%Y-%m-%dT%H:%M:%SZ}; "
         f"early_access_at: — → {early:%Y-%m-%dT%H:%M:%SZ} (web)"),
    ]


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
    assert _rows(app) == [
        ("project", second_user["id"], "project", project["uuid"],
         f"model test-model consented_at: — → {consented:%Y-%m-%dT%H:%M:%SZ} (web)"),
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
    assert [r[4] for r in _rows(app)][1] == f"model test-model early_access_at: — → {early:%Y-%m-%dT%H:%M:%SZ} (web)"


# ---------------------------------------------------------------------------
# Consent: API
# ---------------------------------------------------------------------------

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
    assert _ack(client, token).status_code == HTTPStatus.OK
    assert _ack(client, token).status_code == HTTPStatus.OK
    consented, _ = _consent(app, test_user["id"], test_model["id"])
    assert _rows(app) == [
        ("user", test_user["id"], "user", test_user["uuid"],
         f"model test-model consented_at: — → {consented:%Y-%m-%dT%H:%M:%SZ} (api)"),
    ]


def test_api_project_key_names_the_creator_and_targets_the_project(app, client, project, second_user, test_model):
    _member(app, project["id"], second_user["id"], role="manager")
    token = _api_key(app, project["id"], second_user["id"])
    _needs_ack(app, test_model["id"])
    assert _ack(client, token).status_code == HTTPStatus.OK
    assert _ack(client, token).status_code == HTTPStatus.OK
    consented, _ = _consent(app, project["id"], test_model["id"])
    assert _rows(app) == [
        ("project", second_user["id"], "project", project["uuid"],
         f"model test-model consented_at: — → {consented:%Y-%m-%dT%H:%M:%SZ} (api)"),
    ]


def test_api_refusals_write_nothing(app, client, project, second_user, test_model):
    _member(app, project["id"], second_user["id"])
    token = _api_key(app, project["id"], second_user["id"])
    _needs_ack(app, test_model["id"])
    assert _ack(client, token).status_code == HTTPStatus.FORBIDDEN
    assert _ack(client, token, "no-such-model").status_code == HTTPStatus.NOT_FOUND
    assert _rows(app) == []


def test_api_ack_of_a_model_without_requirements_writes_nothing(app, client, test_user, test_model):
    token = _api_key(app, test_user["id"], test_user["id"])
    assert _ack(client, token).status_code == HTTPStatus.OK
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
    assert _ack(client, token).status_code == HTTPStatus.OK
    # The winner's own request wrote its row; the loser adds none.
    assert _rows(app) == []


def test_api_race_loser_records_what_it_filled_in(app, client, test_user, test_model, monkeypatch):
    token = _api_key(app, test_user["id"], test_user["id"])
    _needs_ack(app, test_model["id"], early_access=True)
    _race(monkeypatch, {"consented_at": utcnow() - timedelta(hours=1)})
    assert _ack(client, token).status_code == HTTPStatus.OK
    _, early = _consent(app, test_user["id"], test_model["id"])
    assert _rows(app) == [
        ("user", test_user["id"], "user", test_user["uuid"],
         f"model test-model early_access_at: — → {early:%Y-%m-%dT%H:%M:%SZ} (api)"),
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
    assert _ack(client, token).status_code == HTTPStatus.OK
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
    assert len(_rows(app)) == 8
    with app.app_context():
        erased = db.session.get(Entity, second_user["id"])
        traces = (erased.name, erased.email, second_user["uuid"], own)

    result = app.test_cli_runner().invoke(erase_entity_cmd, [second_user["uuid"], "--yes"])

    assert result.exit_code == 0, result.output
    with app.app_context():
        ghost_id = db.session.execute(select(Entity.id).where(Entity.entity_type == "ghost")).scalar_one()
        rows = audit_rows()
        assert_audit_free_of(*traces)
    consent_msg = rows[1][4]
    assert consent_msg.startswith("model test-model consented_at: — → ") and consent_msg.endswith(" (web)")
    assert rows == [
        ("key", ghost_id, "key", pkey, f"created normal key for [project:{puuid}], never expires"),
        ("project", ghost_id, "project", puuid, consent_msg),
        ("project", admin_user["id"], "project", puuid, f"owner: [user:{admin_user['uuid']}] → [user:erased]"),
        ("project", admin_user["id"], "project", puuid, f"owner: [user:erased] → [user:{admin_user['uuid']}]"),
        ("user", None, "user", None, "a user was erased"),
    ]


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
    assert _ack(client, token).status_code == HTTPStatus.OK
    _needs_ack(app, test_model["id"], early_access=True)
    other = app.test_client()
    responses = []
    _after_first_call(monkeypatch, consent_service, "utcnow", lambda: responses.append(_ack(other, token)))

    assert _ack(client, token).status_code == HTTPStatus.OK

    assert [r.status_code for r in responses] == [HTTPStatus.OK]
    _, early = _consent(app, test_user["id"], test_model["id"])
    assert [r[4] for r in _rows(app)][1:] == [
        f"model test-model early_access_at: — → {early:%Y-%m-%dT%H:%M:%SZ} (api)",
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
    assert [r[4] for r in _rows(app)][1:] == [
        f"model test-model early_access_at: — → {early:%Y-%m-%dT%H:%M:%SZ} (web)",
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
    assert _rows(app) == [
        ("project", second_user["id"], "project", project["uuid"],
         f"model test-model consented_at: — → {consented:%Y-%m-%dT%H:%M:%SZ}; "
         f"early_access_at: — → {early:%Y-%m-%dT%H:%M:%SZ} (web)"),
    ]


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
    assert [r[4] for r in _rows(app)][1:] == [f"revoked_at: — → {key.revoked_at:%Y-%m-%dT%H:%M:%SZ}"]


def test_overlapping_project_revokes_record_once_and_keep_the_first_revoker(app, client, auth_client, test_user,
                                                                             project, second_user, monkeypatch):
    """The member revokes their key while the owner does too; the owner's revoke, committed first, stands."""
    _member(app, project["id"], second_user["id"])
    member = _login_as(client, second_user["id"])
    base = f"/projects/{project['uuid']}/keys"
    kid = member.post(base, json={"name": "x", "key": _raw_key()}).get_json()["id"]
    owner = _client_as(app, test_user["id"])
    _after_first_call(monkeypatch, profile_routes, "utcnow", lambda: owner.post(f"{base}/{kid}/revoke"))

    assert member.post(f"{base}/{kid}/revoke").status_code == HTTPStatus.NO_CONTENT

    key = _key(app, kid)
    assert key.revoked_by_entity_id == test_user["id"]
    assert _rows(app)[1:] == [
        ("key", test_user["id"], "key", kid, f"revoked_at: — → {key.revoked_at:%Y-%m-%dT%H:%M:%SZ}"),
    ]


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
    assert [r[3] for r in _rows(app)].count(older_id) == 0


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
    assert [r[4] for r in _rows(app)][1:] == [f"expires_at: {created:%Y-%m-%dT%H:%M:%SZ} → —"]


def test_a_ttl_change_that_lands_first_is_the_old_value_of_the_next(app, auth_client, test_user, monkeypatch):
    kid = auth_client.post("/profile/keys", json={"name": "x", "key": _raw_key(), "ttl": 0}).get_json()["id"]
    other = _client_as(app, test_user["id"])
    _after_first_call(monkeypatch, profile_routes, "_key_expiry_state",
                      lambda: other.post(f"/profile/keys/{kid}/ttl", json={"ttl": 86400}))

    resp = auth_client.post(f"/profile/keys/{kid}/ttl", json={"ttl": 3600})
    assert resp.status_code == HTTPStatus.OK

    rows = [r[4] for r in _rows(app)][1:]
    assert len(rows) == 2
    middle = rows[0].split(" → ")[1]
    assert rows[0].startswith("expires_at: — → ")
    assert rows[1] == f"expires_at: {middle} → {_key(app, kid).expires_at:%Y-%m-%dT%H:%M:%SZ}"


def test_a_ttl_change_that_loses_to_a_concurrent_revoke_writes_nothing(app, auth_client, test_user, monkeypatch):
    kid = auth_client.post("/profile/keys", json={"name": "x", "key": _raw_key(), "ttl": 0}).get_json()["id"]
    other = _client_as(app, test_user["id"])
    _after_first_call(monkeypatch, profile_routes, "resolve_key_ttl",
                      lambda: other.post(f"/profile/keys/{kid}/revoke"))

    resp = auth_client.post(f"/profile/keys/{kid}/ttl", json={"ttl": 3600})
    assert resp.status_code == HTTPStatus.CONFLICT

    assert [r[4].split(":")[0] for r in _rows(app)] == ["created normal key for [user", "revoked_at"]
    assert _key(app, kid).expires_at is None

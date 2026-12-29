"""Device-flow tests: /oauth/device_authorization, /device, approval, /oauth/token."""
import re
from datetime import timedelta
from http import HTTPStatus
from urllib.parse import urlsplit

import pytest
from sqlalchemy import delete, select
from sqlalchemy import update as sa_update

from lumen.blueprints.oauth import routes as oauth_routes
from lumen.blueprints.oauth.routes import POLL_INTERVAL
from lumen.extensions import db
from lumen.models.api_key import APIKey
from lumen.models.audit_log import AuditLog
from lumen.models.auth_request import AuthRequest
from lumen.models.entity import Entity
from lumen.models.entity_manager import EntityManager
from lumen.services.crypto import hash_api_key
from lumen.timeutils import utcnow
from tests.conftest import entity_uuid, make_project
from tests.routes.oauth_project_helpers import (
    access_reason,
    active_keys,
    add_member,
    consent_form,
    delete_project_during_mint,
    error_message,
    new_user,
    one_key_reason,
    project_key,
    project_with_member,
    remove_member,
)

DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
DEACTIVATED = "the approving account is deactivated"


@pytest.fixture(autouse=True)
def _reset_oauth_state(app):
    from lumen.extensions import limiter

    limiter.reset()
    yield
    limiter.reset()


def _issue(client, name="opencode", client_id="lumen-cli", author="alice"):
    resp = client.post("/oauth/device_authorization", data={
        "client_id": client_id, "name": name, "author": author,
    })
    assert resp.status_code == HTTPStatus.OK, resp.get_json()
    return resp


def _poll(client, body, client_id="lumen-cli"):
    return client.post("/oauth/token", data={
        "grant_type": DEVICE_GRANT, "device_code": body["device_code"], "client_id": client_id,
    })


def _request_row(app, user_code):
    with app.app_context():
        return db.session.execute(
            select(AuthRequest).where(AuthRequest.user_code == user_code)
        ).scalar_one()


def _set_expiry(app, user_code, when):
    with app.app_context():
        req = db.session.execute(
            select(AuthRequest).where(AuthRequest.user_code == user_code)
        ).scalar_one()
        req.expires_at = when
        db.session.commit()


def _set_last_polled(app, user_code, when):
    with app.app_context():
        req = db.session.execute(
            select(AuthRequest).where(AuthRequest.user_code == user_code)
        ).scalar_one()
        req.last_polled_at = when
        db.session.commit()


def _approve(app, auth_client, user_code, action="approve", overwrite=None):
    # Render the consent page first: the approve POST must reference a request
    # id that was actually shown to this session.
    page = auth_client.get(f"/device?code={user_code}")
    # Submit the form's own hidden fields (the project tag for project requests).
    data = {"request_id": str(_request_row(app, user_code).uuid), **consent_form(page), "action": action}
    if overwrite is not None:
        data["overwrite"] = "on" if overwrite else "off"
    return auth_client.post("/oauth/consent", data=data)


@pytest.mark.parametrize("data", [
    {"name": "opencode"},                                   # no client_id
    {"client_id": "lumen cli", "name": "opencode"},         # space
    {"client_id": "lumen-cli", "name": ""},                 # empty name
    {"client_id": "lumen-cli", "name": "bad/name"},         # slash in name
    {"client_id": "x" * 129, "name": "opencode"},           # too long
])
def test_device_authorization_validation(client, data):
    resp = client.post("/oauth/device_authorization", data=data)
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert resp.get_json()["error"] == "invalid_request"


@pytest.mark.parametrize("author", [
    "al\x00ice", "al\nice", "al\tice", "al\x7fice", "a" * 129,
    "\n", "\nalice", "alice\t", "\x00alice\x00",  # control characters strip() would drop
])
def test_device_authorization_rejects_bad_author(client, app, author):
    resp = client.post("/oauth/device_authorization", data={
        "client_id": "lumen-cli", "name": "opencode", "author": author,
    })
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    body = resp.get_json()
    assert body["error"] == "invalid_request"
    assert body["error_description"] == "author must be at most 128 characters, without control characters"
    with app.app_context():
        assert db.session.execute(select(AuthRequest)).scalars().first() is None


def test_device_authorization_author_with_spaces_allowed(client, app):
    resp = client.post("/oauth/device_authorization", data={
        "client_id": "lumen-cli", "name": "opencode", "author": "Alice Smith (laptop)",
    })
    assert resp.status_code == HTTPStatus.OK
    with app.app_context():
        assert db.session.execute(select(AuthRequest)).scalars().one().author == "Alice Smith (laptop)"


def test_device_authorization_response_shape(client, app):
    resp = _issue(client)
    body = resp.get_json()
    assert body["device_code"]
    assert re.fullmatch(r"[A-Z0-9]{4}-[A-Z0-9]{4}", body["user_code"])
    assert body["verification_uri"].endswith("/device")
    assert body["verification_uri_complete"] == f"{body['verification_uri']}?code={body['user_code']}"
    assert body["expires_in"] == 600
    assert body["interval"] == 5
    assert resp.headers["Cache-Control"] == "no-store"
    # Only the hash of the device code is stored.
    stored = str(_request_row(app, body["user_code"]).__dict__)
    assert body["device_code"] not in stored


def test_device_full_round_trip(client, auth_client, app):
    body = _issue(client).get_json()

    page = auth_client.get(f"/device?code={body['user_code']}")
    assert page.status_code == HTTPStatus.OK
    assert body["user_code"].encode() in page.data
    assert b"Unverified application" in page.data
    assert b"alice" in page.data  # author reported from the request

    approve = _approve(app, auth_client, body["user_code"])
    assert approve.status_code == HTTPStatus.OK
    assert b"Key approved" in approve.data

    token = _poll(client, body)
    assert token.status_code == HTTPStatus.OK
    key = token.get_json()["access_token"]
    assert key.startswith("sk_")
    assert token.get_json()["token_type"] == "Bearer"
    assert token.get_json()["approved_by"] == "testuser@example.com"
    assert token.headers["Cache-Control"] == "no-store"

    # The key authenticates against /v1.
    authed = client.get("/v1/models", headers={"Authorization": f"Bearer {key}"})
    assert authed.status_code == HTTPStatus.OK

    with app.app_context():
        api_key = db.session.execute(select(APIKey)).scalars().one()
        # Hash + hint stored, plaintext nowhere; provenance recorded.
        assert key not in (api_key.key_hash + (api_key.key_hint or ""))
        assert api_key.key_hint.startswith("sk_") and api_key.key_hint.endswith(key[-4:])
        assert api_key.client_id == "lumen-cli"
        assert api_key.requested_by == "alice"
        req = db.session.execute(select(AuthRequest)).scalars().one()
        assert req.status == "claimed"
        assert req.api_key_id == api_key.id


def test_poll_pending_then_slow_down(client):
    body = _issue(client).get_json()
    resp = _poll(client, body)
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert resp.get_json()["error"] == "authorization_pending"
    assert _poll(client, body).get_json()["error"] == "slow_down"


def test_poll_inside_interval_is_slow_down(client, app):
    body = _issue(client).get_json()
    assert _poll(client, body).get_json()["error"] == "authorization_pending"
    _set_last_polled(app, body["user_code"], utcnow() - timedelta(seconds=POLL_INTERVAL - 1))
    assert _poll(client, body).get_json()["error"] == "slow_down"


def test_poll_after_interval_proceeds(client, app):
    body = _issue(client).get_json()
    assert _poll(client, body).get_json()["error"] == "authorization_pending"
    last_polled = utcnow() - timedelta(seconds=POLL_INTERVAL)
    _set_last_polled(app, body["user_code"], last_polled)
    assert _poll(client, body).get_json()["error"] == "authorization_pending"
    assert _request_row(app, body["user_code"]).last_polled_at > last_polled


def test_poll_client_id_mismatch(client):
    body = _issue(client).get_json()
    assert _poll(client, body, client_id="other-cli").get_json()["error"] == "invalid_grant"


def test_poll_unknown_device_code(client):
    body = {"device_code": "nope-not-a-real-code"}
    assert _poll(client, body).get_json()["error"] == "invalid_grant"


def test_expired_pending_request(client, app):
    body = _issue(client).get_json()
    _set_expiry(app, body["user_code"], utcnow() - timedelta(seconds=1))
    assert _poll(client, body).get_json()["error"] == "expired_token"


def test_claim_window_expiry_after_approval(client, auth_client, app):
    body = _issue(client).get_json()
    assert _approve(app, auth_client, body["user_code"]).status_code == HTTPStatus.OK
    # Approval extends expiry to at least the claim window…
    assert _request_row(app, body["user_code"]).expires_at > utcnow()
    _set_expiry(app, body["user_code"], utcnow() - timedelta(seconds=1))
    assert _poll(client, body).get_json()["error"] == "expired_token"


def test_second_claim_is_denied(client, auth_client, app):
    body = _issue(client).get_json()
    assert _approve(app, auth_client, body["user_code"]).status_code == HTTPStatus.OK
    assert _poll(client, body).status_code == HTTPStatus.OK
    with app.app_context():
        _request_row(app, body["user_code"])  # ensure it exists in this ctx
        db.session.execute(
            sa_update(AuthRequest).values(last_polled_at=None)
        )
        db.session.commit()
    assert _poll(client, body).get_json()["error"] == "invalid_grant"


def test_denied_request_terminal(client, auth_client, app):
    body = _issue(client).get_json()
    deny = _approve(app, auth_client, body["user_code"], action="deny")
    assert deny.status_code == HTTPStatus.OK
    assert b"denied" in deny.data
    assert _poll(client, body).get_json()["error"] == "access_denied"


def test_device_page_requires_login_stashes_destination(client):
    resp = client.get("/device?code=ABCD-EFGH")
    assert resp.status_code == HTTPStatus.FOUND
    assert not resp.headers["Location"].startswith("http")  # never an open redirect
    with client.session_transaction() as sess:
        assert sess["oauth_return_to"] == "/device?code=ABCD-EFGH"


def test_post_login_redirect_honours_stash(client, test_user):
    with client.session_transaction() as sess:
        sess["entity_uuid"] = test_user["uuid"]
        sess["oauth_return_to"] = "/device?code=ABCD-EFGH"
    resp = client.get("/")
    assert resp.status_code == HTTPStatus.FOUND
    assert resp.headers["Location"] == "/device?code=ABCD-EFGH"


def test_device_page_shows_code_entry_form_when_no_code(auth_client):
    resp = auth_client.get("/device")
    assert resp.status_code == HTTPStatus.OK
    assert b"Enter confirmation code" in resp.data


def test_device_page_keeps_header_but_hides_menu(auth_client):
    resp = auth_client.get("/device")
    assert b"Log Out" in resp.data
    assert b"/groups" not in resp.data


def test_device_page_bad_code_never_locks_others_or_self(auth_client):
    # No lookup budget any more: mistypes are simply unknown codes, and the
    # same user can still see a valid consent page right afterwards.
    for _ in range(5):
        resp = auth_client.get("/device?code=ZZZZ-ZZZZ")
        assert resp.status_code == HTTPStatus.FOUND
        assert "reason=unknown_code" in resp.headers["Location"]
    body = _issue(auth_client).get_json()
    assert auth_client.get(f"/device?code={body['user_code']}").status_code == HTTPStatus.OK


def test_login_page_limits_are_per_user_not_ip(app, auth_client, admin_user):
    """Two users behind one IP (NAT, login node, or the test client) each get
    their own bucket on the login-required OAuth pages."""
    # auth_client wraps the *same* cookie jar as client, so the second user
    # needs its own test client; both still present as one IP to the app.
    user_b = app.test_client()
    with user_b.session_transaction() as sess:
        sess["entity_uuid"] = admin_user["uuid"]
    app.config["YAML_DATA"].setdefault("rate_limiting", {})["limit"] = "3 per minute"
    try:
        for _ in range(3):  # exhaust each user's bucket separately; same IP
            assert auth_client.get("/device?code=ZZZZ-ZZZZ").status_code == HTTPStatus.FOUND
            assert user_b.get("/device?code=YYYY-YYYY").status_code == HTTPStatus.FOUND
        # Both users are over *their own* limit...
        assert auth_client.get("/device?code=ZZZZ-ZZZZ").status_code == HTTPStatus.TOO_MANY_REQUESTS
        assert user_b.get("/device?code=YYYY-YYYY").status_code == HTTPStatus.TOO_MANY_REQUESTS
        # ...and a third user behind the same IP is untouched.
        with app.app_context():
            from lumen.extensions import db
            from lumen.models.entity import Entity
            third = Entity(entity_type="user", email="third@example.com", name="Third",
                           initials="TH", active=True)
            db.session.add(third)
            db.session.commit()
            third_uuid = str(third.uuid)
        user_c = app.test_client()
        with user_c.session_transaction() as sess:
            sess["entity_uuid"] = third_uuid
        assert user_c.get("/device?code=XXXX-XXXX").status_code == HTTPStatus.FOUND
    finally:
        app.config["YAML_DATA"]["rate_limiting"]["limit"] = "30 per minute"


def test_full_flow_two_users_same_ip_no_429(app, auth_client, admin_user):
    """Two different logged-in users on one IP can each complete device
    approval for their own request without being rate-limited."""
    user_b = app.test_client()
    with user_b.session_transaction() as sess:
        sess["entity_uuid"] = admin_user["uuid"]
    app.config["YAML_DATA"].setdefault("rate_limiting", {})["limit"] = "3 per minute"
    try:
        for _ in range(2):
            for c in (auth_client, user_b):
                body = _issue(c).get_json()
                page = c.get(f"/device?code={body['user_code']}")
                assert page.status_code == HTTPStatus.OK, page.status_code
                with c.session_transaction() as sess:
                    req_id = sess.get("oauth_consent_request_id")
                approve = c.post("/oauth/consent", data={"request_id": req_id, "action": "approve"})
                assert approve.status_code == HTTPStatus.OK, approve.status_code
    finally:
        app.config["YAML_DATA"]["rate_limiting"]["limit"] = "30 per minute"


def test_token_polling_many_codes_one_ip_not_limited(client):
    """A handful of CLIs behind one NAT must not starve each other: 20 codes
    polled once each stay inside the coarse IP flood guard."""
    bodies = [_issue(client).get_json() for _ in range(20)]
    for body in bodies:
        resp = _poll(client, body)
        assert resp.status_code == HTTPStatus.BAD_REQUEST
        assert resp.get_json()["error"] == "authorization_pending"


def test_janitor_deletes_only_past_grace(app):
    from lumen.blueprints.oauth.routes import CLEANUP_GRACE, cleanup_expired_auth_requests

    with app.app_context():
        db.session.add_all([
            AuthRequest(
                flow="device", client_id="c", requested_name="n",
                device_code_hash="x" * 64, user_code="AAAA-BBBB",
                expires_at=utcnow() - timedelta(seconds=CLEANUP_GRACE + 300),
            ),
            AuthRequest(
                flow="device", client_id="c", requested_name="n",
                device_code_hash="y" * 64, user_code="CCCC-DDDD",
                expires_at=utcnow() - timedelta(seconds=CLEANUP_GRACE - 60),
            ),
        ])
        db.session.commit()
        assert cleanup_expired_auth_requests() == 1
        codes = {r.user_code for r in db.session.execute(select(AuthRequest)).scalars().all()}
        assert codes == {"CCCC-DDDD"}


# ---------------------------------------------------------------------------
# Key TTL requested with the device flow
# ---------------------------------------------------------------------------

def _approve_with_ttl(app, auth_client, user_code, ttl=None):
    page = auth_client.get(f"/device?code={user_code}")
    data = {"request_id": str(_request_row(app, user_code).uuid), "action": "approve"}
    if ttl is not None:
        data["ttl"] = ttl
    return page, auth_client.post("/oauth/consent", data=data)


def _minted_expires_at(app):
    with app.app_context():
        return db.session.execute(select(APIKey.expires_at)).scalar_one()


def test_device_ttl_passed_through_and_counted_from_mint(client, auth_client, app, restore_config, monkeypatch):
    app.config["KEY_TTL"] = 30 * 86400
    resp = client.post("/oauth/device_authorization", data={
        "client_id": "lumen-cli", "name": "opencode", "ttl": "7200",
    })
    assert resp.status_code == HTTPStatus.OK
    body = resp.get_json()
    assert _request_row(app, body["user_code"]).ttl == 7200

    page, approve = _approve_with_ttl(app, auth_client, body["user_code"], ttl="7200")
    # The requested TTL is offered (even though it is not a preset) and pre-selected.
    assert b'<option value="7200" selected>2 hours</option>' in page.data
    assert approve.status_code == HTTPStatus.OK
    assert b"Key approved" in approve.data

    # Mint later than approval: the expiry counts from mint, not approval.
    minted = utcnow().replace(microsecond=0) + timedelta(seconds=30)
    monkeypatch.setattr("lumen.services.key_expiry.utcnow", lambda: minted)
    token = _poll(client, body)
    assert token.status_code == HTTPStatus.OK
    expires_at = _minted_expires_at(app)
    assert expires_at == minted + timedelta(seconds=7200)
    assert token.get_json()["expires_at"] == expires_at.strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.mark.parametrize("cap", [0, 86400])
def test_device_ttl_defaults_to_cap(client, auth_client, app, restore_config, cap):
    app.config["KEY_TTL"] = cap
    body = _issue(client).get_json()
    assert _request_row(app, body["user_code"]).ttl is None

    page, approve = _approve_with_ttl(app, auth_client, body["user_code"])
    selected = b'<option value="0" selected>Never</option>' if cap == 0 else b'<option value="86400" selected>1 day</option>'
    assert selected in page.data
    assert approve.status_code == HTTPStatus.OK
    assert _request_row(app, body["user_code"]).ttl == cap

    token = _poll(client, body).get_json()
    expires_at = _minted_expires_at(app)
    if cap:
        assert abs(expires_at - (utcnow() + timedelta(seconds=cap))) < timedelta(minutes=1)
        assert token["expires_at"] == expires_at.strftime("%Y-%m-%dT%H:%M:%SZ")
    else:
        assert expires_at is None
        assert "expires_at" in token and token["expires_at"] is None


@pytest.mark.parametrize("cap, default, expected", [(0, 30 * 86400, 30 * 86400), (86400, 30 * 86400, 86400)])
def test_device_ttl_defaults_to_default_ttl(client, auth_client, app, restore_config, cap, default, expected):
    app.config["KEY_TTL"] = cap
    app.config["KEY_DEFAULT_TTL"] = default
    body = _issue(client).get_json()
    assert _request_row(app, body["user_code"]).ttl is None

    page, approve = _approve_with_ttl(app, auth_client, body["user_code"])
    assert f'<option value="{expected}" selected>'.encode() in page.data
    assert approve.status_code == HTTPStatus.OK
    assert _request_row(app, body["user_code"]).ttl == expected

    _poll(client, body)
    assert abs(_minted_expires_at(app) - (utcnow() + timedelta(seconds=expected))) < timedelta(minutes=1)


@pytest.mark.parametrize("ttl", ["86401", "0", "-1", "1.5", "abc", "1d", "99999999999"])
def test_device_ttl_rejected_above_cap_or_malformed(client, app, restore_config, ttl):
    app.config["KEY_TTL"] = 86400
    resp = client.post("/oauth/device_authorization", data={
        "client_id": "lumen-cli", "name": "opencode", "ttl": ttl,
    })
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert resp.get_json()["error"] == "invalid_request"
    with app.app_context():
        assert db.session.execute(select(AuthRequest)).first() is None


@pytest.mark.parametrize("ttl", ["86401", "0", "abc", "-5"])
def test_device_tampered_consent_ttl_rejected(client, auth_client, app, restore_config, ttl):
    app.config["KEY_TTL"] = 86400
    body = _issue(client).get_json()
    _, approve = _approve_with_ttl(app, auth_client, body["user_code"], ttl=ttl)
    assert approve.status_code == HTTPStatus.OK
    assert b"Invalid expiry" in approve.data
    assert b"Key approved" not in approve.data
    assert _request_row(app, body["user_code"]).status == "pending"
    assert _poll(client, body).get_json()["error"] == "authorization_pending"


def test_device_approver_can_shorten_requested_ttl(client, auth_client, app, restore_config):
    app.config["KEY_TTL"] = 30 * 86400
    resp = client.post("/oauth/device_authorization", data={
        "client_id": "lumen-cli", "name": "opencode", "ttl": str(30 * 86400),
    })
    body = resp.get_json()
    _approve_with_ttl(app, auth_client, body["user_code"], ttl="86400")
    _poll(client, body)
    assert abs(_minted_expires_at(app) - (utcnow() + timedelta(days=1))) < timedelta(minutes=1)


def test_device_requested_ttl_over_lowered_cap_needs_new_choice(client, auth_client, app, restore_config):
    """A cap lowered after the request: the page falls back to the cap and a form without a ttl is refused."""
    app.config["KEY_TTL"] = 30 * 86400
    body = client.post("/oauth/device_authorization", data={
        "client_id": "lumen-cli", "name": "opencode", "ttl": str(7 * 86400),
    }).get_json()
    app.config["KEY_TTL"] = 86400
    page, approve = _approve_with_ttl(app, auth_client, body["user_code"])
    assert b'<option value="86400" selected>1 day</option>' in page.data
    assert b"Invalid expiry" in approve.data
    assert _request_row(app, body["user_code"]).status == "pending"


@pytest.mark.parametrize(("raw", "expected"), [
    ("ABCD-EFGH", "ABCD-EFGH"),
    ("abcdefgh", "ABCD-EFGH"),
    ("  ab cd-ef_gh!\n", "ABCD-EFGH"),
])
def test_normalize_user_code_accepts_exactly_eight_alphanumerics(raw, expected):
    from lumen.blueprints.oauth.routes import _normalize_user_code

    assert _normalize_user_code(raw) == expected


@pytest.mark.parametrize("raw", ["ABCD-EFG", "A", "", None, "---- ----", "ABCD-EFGHJ"])
def test_normalize_user_code_rejects_wrong_length(raw):
    from lumen.blueprints.oauth.routes import _normalize_user_code

    assert _normalize_user_code(raw) == ""


# ---------------------------------------------------------------------------
# Project keys
# ---------------------------------------------------------------------------

def _issue_project(client, project, name="opencode"):
    resp = client.post("/oauth/device_authorization", data={
        "client_id": "lumen-cli", "name": name, "author": "alice", "project": project,
    })
    assert resp.status_code == HTTPStatus.OK, resp.get_json()
    return resp.get_json()


@pytest.mark.parametrize("by", ["uuid", "name"])
def test_project_key_minted_for_member(client, auth_client, app, test_user, by):
    project_id, project_uuid = project_with_member(app, "Alpha", test_user["id"], role="user")
    body = _issue_project(client, project_uuid if by == "uuid" else "Alpha")
    assert _request_row(app, body["user_code"]).requested_project == (project_uuid if by == "uuid" else "Alpha")

    assert _approve(app, auth_client, body["user_code"]).status_code == HTTPStatus.OK
    assert _request_row(app, body["user_code"]).project_entity_id == project_id
    token = _poll(client, body)
    assert token.status_code == HTTPStatus.OK
    with app.app_context():
        key = db.session.execute(select(APIKey)).scalars().one()
        assert (key.entity_id, key.created_by_entity_id, key.key_type) == (project_id, test_user["id"], "normal")
        assert key.name == "opencode"


def test_project_too_long_rejected(client):
    resp = client.post("/oauth/device_authorization", data={
        "client_id": "lumen-cli", "name": "opencode", "project": "p" * 257,
    })
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert resp.get_json()["error"] == "invalid_request"


def test_project_not_resolved_before_login(client, app):
    """An anonymous device request for an unknown project looks like any other."""
    body = _issue_project(client, "does-not-exist")
    assert _request_row(app, body["user_code"]).status == "pending"
    assert _poll(client, body).get_json()["error"] == "authorization_pending"


def test_non_member_denied_and_reason_survives_project_changes(client, auth_client, app, test_user):
    project_id, _ = project_with_member(app, "Beta")
    body = _issue_project(client, "Beta")

    page = auth_client.get(f"/device?code={body['user_code']}")
    assert page.status_code == HTTPStatus.FORBIDDEN
    assert error_message(page) == access_reason("Beta")
    row = _request_row(app, body["user_code"])
    assert (row.status, row.denial_reason) == ("denied", access_reason("Beta"))

    # Renaming the project later does not change the stored reason.
    with app.app_context():
        db.session.get(Entity, project_id).name = "Renamed"
        db.session.commit()
    token = _poll(client, body)
    assert token.status_code == HTTPStatus.BAD_REQUEST
    assert token.get_json() == {"error": "access_denied", "error_description": access_reason("Beta")}
    # The denied request cannot be approved afterwards.
    assert not active_keys(app, project_id)


def test_project_deleted_after_denial_keeps_reason(client, auth_client, app):
    project_id, _ = project_with_member(app, "Gamma")
    body = _issue_project(client, "Gamma")
    assert auth_client.get(f"/device?code={body['user_code']}").status_code == HTTPStatus.FORBIDDEN
    with app.app_context():
        db.session.execute(delete(EntityManager).where(EntityManager.project_entity_id == project_id))
        db.session.execute(delete(Entity).where(Entity.id == project_id))
        db.session.commit()
    token = _poll(client, body)
    assert token.get_json()["error_description"] == access_reason("Gamma")


def test_unknown_project_looks_like_non_member(client, auth_client, app):
    unknown = _issue_project(client, "Delta")
    page_unknown = auth_client.get(f"/device?code={unknown['user_code']}")
    project_with_member(app, "Delta")
    member_less = _issue_project(client, "Delta")
    page_non_member = auth_client.get(f"/device?code={member_less['user_code']}")
    assert page_unknown.status_code == page_non_member.status_code == HTTPStatus.FORBIDDEN
    assert error_message(page_unknown) == error_message(page_non_member) == access_reason("Delta")

    missing_uuid = "00000000-0000-4000-8000-000000000000"
    by_uuid = _issue_project(client, missing_uuid)
    page = auth_client.get(f"/device?code={by_uuid['user_code']}")
    assert page.status_code == HTTPStatus.FORBIDDEN
    assert error_message(page) == access_reason(missing_uuid)


def test_uuid_matches_uuid_only(client, auth_client, app, test_user):
    """A UUID-shaped value never matches a project name."""
    name = "11111111-1111-4111-8111-111111111111"
    project_with_member(app, name, test_user["id"])
    body = _issue_project(client, name)
    assert auth_client.get(f"/device?code={body['user_code']}").status_code == HTTPStatus.FORBIDDEN


def test_inactive_project_denied(client, auth_client, app, test_user):
    project_with_member(app, "Epsilon", test_user["id"], active=False)
    body = _issue_project(client, "Epsilon")
    page = auth_client.get(f"/device?code={body['user_code']}")
    assert page.status_code == HTTPStatus.FORBIDDEN
    assert error_message(page) == access_reason("Epsilon")


def test_ambiguous_project_name_denied(client, auth_client, app, test_user):
    project_with_member(app, "Twin", test_user["id"])
    project_with_member(app, "Twin", test_user["id"], owner_id=new_user(app, "twin-owner@example.com"))
    body = _issue_project(client, "Twin")
    page = auth_client.get(f"/device?code={body['user_code']}")
    assert page.status_code == HTTPStatus.FORBIDDEN
    assert error_message(page) == access_reason("Twin") + "; use the project UUID"
    assert _poll(client, body).get_json()["error_description"].endswith("; use the project UUID")


def test_non_member_admin_denied_member_admin_allowed(client, admin_client, app, admin_user):
    project_id, project_uuid = project_with_member(app, "Zeta")
    body = _issue_project(client, project_uuid)
    assert admin_client.get(f"/device?code={body['user_code']}").status_code == HTTPStatus.FORBIDDEN

    add_member(app, project_id, admin_user["id"], role="user")
    body = _issue_project(client, project_uuid)
    assert _approve(app, admin_client, body["user_code"]).status_code == HTTPStatus.OK
    assert _poll(client, body).status_code == HTTPStatus.OK
    assert active_keys(app, project_id) == [("opencode", admin_user["id"])]


def test_plain_deny_of_project_request_keeps_default_text(client, auth_client, app, test_user):
    project_with_member(app, "Eta", test_user["id"])
    body = _issue_project(client, "Eta")
    assert _approve(app, auth_client, body["user_code"], action="deny").status_code == HTTPStatus.OK
    assert _poll(client, body).get_json() == {
        "error": "access_denied", "error_description": "the user denied the request",
    }


def test_user_role_one_key_rule(client, auth_client, app, test_user):
    project_id, _ = project_with_member(app, "Theta", test_user["id"], role="user")
    existing_id = project_key(app, project_id, test_user["id"], "opencode")

    other = _issue_project(client, "Theta", name="other")
    page = auth_client.get(f"/device?code={other['user_code']}")
    assert page.status_code == HTTPStatus.FORBIDDEN
    assert error_message(page) == one_key_reason("Theta")
    assert _poll(client, other).get_json() == {
        "error": "access_denied", "error_description": one_key_reason("Theta"),
    }

    # The same name reaches the overwrite box and replaces the key in place.
    same = _issue_project(client, "Theta", name="opencode")
    page = auth_client.get(f"/device?code={same['user_code']}")
    assert page.status_code == HTTPStatus.OK
    assert b'id="overwrite-key"' in page.data
    assert _approve(app, auth_client, same["user_code"], overwrite=True).status_code == HTTPStatus.OK
    assert _poll(client, same).status_code == HTTPStatus.OK
    with app.app_context():
        keys = db.session.execute(select(APIKey).where(APIKey.entity_id == project_id)).scalars().all()
        assert [k.id for k in keys] == [existing_id]
        assert keys[0].revoked_at is None and keys[0].client_id == "lumen-cli"


@pytest.mark.parametrize("role", ["owner", "manager"])
def test_owner_and_manager_have_no_key_limit(client, app, role):
    member_id = new_user(app, "member@example.com")
    if role == "owner":
        with app.app_context():
            project = make_project("Iota", owner_id=member_id)
            project_id = project.id
    else:
        project_id, _ = project_with_member(app, "Iota", member_id, role="manager")
    project_key(app, project_id, member_id, "first")
    member_client = app.test_client()
    with member_client.session_transaction() as sess:
        sess["entity_uuid"] = entity_uuid(app, member_id)
    body = _issue_project(client, "Iota", name="second")
    assert _approve(app, member_client, body["user_code"]).status_code == HTTPStatus.OK
    assert _poll(client, body).status_code == HTTPStatus.OK
    assert active_keys(app, project_id) == [("first", member_id), ("second", member_id)]


def test_concurrent_claims_mint_at_most_one_key(client, auth_client, app, test_user):
    project_id, _ = project_with_member(app, "Kappa", test_user["id"], role="user")
    first = _issue_project(client, "Kappa", name="one")
    second = _issue_project(client, "Kappa", name="two")
    # Both approved while the member still holds no key.
    assert _approve(app, auth_client, first["user_code"]).status_code == HTTPStatus.OK
    assert _approve(app, auth_client, second["user_code"]).status_code == HTTPStatus.OK

    assert _poll(client, first).status_code == HTTPStatus.OK
    denied = _poll(client, second)
    assert denied.status_code == HTTPStatus.BAD_REQUEST
    assert denied.get_json() == {"error": "access_denied", "error_description": one_key_reason("Kappa")}
    assert _request_row(app, second["user_code"]).status == "denied"
    assert active_keys(app, project_id) == [("one", test_user["id"])]


def test_member_removed_after_render_refused_on_consent(client, auth_client, app, test_user):
    project_id, _ = project_with_member(app, "Lambda", test_user["id"])
    body = _issue_project(client, "Lambda")
    assert auth_client.get(f"/device?code={body['user_code']}").status_code == HTTPStatus.OK
    remove_member(app, project_id, test_user["id"])
    resp = auth_client.post("/oauth/consent", data={
        "request_id": str(_request_row(app, body["user_code"]).uuid), "action": "approve",
    })
    assert resp.status_code == HTTPStatus.FORBIDDEN
    assert _request_row(app, body["user_code"]).denial_reason == access_reason("Lambda")
    assert _poll(client, body).get_json()["error"] == "access_denied"


def test_member_removed_after_approval_gets_access_denied(client, auth_client, app, test_user):
    project_id, _ = project_with_member(app, "Mu", test_user["id"])
    body = _issue_project(client, "Mu")
    assert _approve(app, auth_client, body["user_code"]).status_code == HTTPStatus.OK
    remove_member(app, project_id, test_user["id"])
    token = _poll(client, body)
    assert token.status_code == HTTPStatus.BAD_REQUEST
    assert token.get_json() == {"error": "access_denied", "error_description": access_reason("Mu")}
    assert _request_row(app, body["user_code"]).status == "denied"
    with app.app_context():
        assert db.session.execute(select(APIKey)).scalars().all() == []


def test_mint_denial_after_request_moved_on(client, auth_client, app, test_user, monkeypatch):
    """A denial at mint loses the race to a concurrent claim: invalid_grant, no second key."""
    project_id, _ = project_with_member(app, "Nu", test_user["id"])
    body = _issue_project(client, "Nu")
    assert _approve(app, auth_client, body["user_code"]).status_code == HTTPStatus.OK
    remove_member(app, project_id, test_user["id"])
    real = oauth_routes._project_key_denial

    def claimed_meanwhile(*args, **kwargs):
        db.session.execute(sa_update(AuthRequest).values(status="claimed"))
        return real(*args, **kwargs)

    monkeypatch.setattr(oauth_routes, "_project_key_denial", claimed_meanwhile)
    token = _poll(client, body)
    assert token.get_json()["error"] == "invalid_grant"


def test_overwrite_never_replaces_teammates_key(client, auth_client, app, test_user):
    project_id, _ = project_with_member(app, "Xi", test_user["id"], role="manager")
    teammate = new_user(app, "teammate@example.com")
    add_member(app, project_id, teammate, role="user")
    teammate_key = project_key(app, project_id, teammate, "opencode")

    body = _issue_project(client, "Xi", name="opencode")
    page = auth_client.get(f"/device?code={body['user_code']}")
    assert page.status_code == HTTPStatus.OK
    assert b'id="overwrite-key"' not in page.data  # the teammate's key is not offered
    assert _approve(app, auth_client, body["user_code"]).status_code == HTTPStatus.OK
    assert _poll(client, body).status_code == HTTPStatus.OK
    assert active_keys(app, project_id) == sorted([("opencode", teammate), ("opencode", test_user["id"])])
    with app.app_context():
        assert db.session.get(APIKey, teammate_key).revoked_at is None


def test_project_deactivated_after_approval_gets_access_denied(client, auth_client, app, test_user):
    project_id, _ = project_with_member(app, "Omicron", test_user["id"])
    body = _issue_project(client, "Omicron")
    assert _approve(app, auth_client, body["user_code"]).status_code == HTTPStatus.OK
    with app.app_context():
        db.session.get(Entity, project_id).active = False
        db.session.commit()
    assert _poll(client, body).get_json() == {"error": "access_denied", "error_description": access_reason("Omicron")}
    assert not active_keys(app, project_id)


@pytest.mark.parametrize("value", ["p" * 256, " Alpha ", "Name with spaces"])
def test_project_value_stored_exactly(client, app, value):
    body = _issue_project(client, value)
    assert _request_row(app, body["user_code"]).requested_project == value


@pytest.mark.parametrize("value", ["", "   ", "p" * 257, " " + "p" * 256, "a\x00b"])
def test_project_value_rejected(client, value):
    resp = client.post("/oauth/device_authorization", data={
        "client_id": "lumen-cli", "name": "opencode", "project": value,
    })
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert resp.get_json()["error"] == "invalid_request"


def test_consent_post_approves_only_the_project_its_form_showed(client, auth_client, app, test_user):
    """The name moves to another project: a form that showed the old one never approves the new one,
    even after a later render showed the new project to the same session."""
    first_id, _ = project_with_member(app, "Rebind", test_user["id"])
    body = _issue_project(client, "Rebind")
    stale = consent_form(auth_client.get(f"/device?code={body['user_code']}"))
    with app.app_context():
        db.session.get(Entity, first_id).name = "Rebind (old)"
        db.session.commit()
    second_id, _ = project_with_member(app, "Rebind", test_user["id"],
                                       owner_id=new_user(app, "rebind-owner@example.com"))

    resp = auth_client.post("/oauth/consent", data={**stale, "action": "approve"})
    assert resp.status_code == HTTPStatus.OK
    assert b"The project for this request changed" in resp.data
    fresh = consent_form(resp)
    assert fresh["consent_project"] != stale["consent_project"]

    # The re-render showed the new project to this session; the old form still does not approve it,
    # and neither does a form without the tag.
    for form in (stale, {"request_id": stale["request_id"]}):
        resp = auth_client.post("/oauth/consent", data={**form, "action": "approve"})
        assert resp.status_code == HTTPStatus.OK
        assert b"The project for this request changed" in resp.data
    row = _request_row(app, body["user_code"])
    assert (row.status, row.project_entity_id) == ("pending", None)

    resp = auth_client.post("/oauth/consent", data={**fresh, "action": "approve"})
    assert resp.status_code == HTTPStatus.OK and b"Key approved" in resp.data
    assert _request_row(app, body["user_code"]).project_entity_id == second_id
    assert _poll(client, body).status_code == HTTPStatus.OK
    assert active_keys(app, second_id) == [("opencode", test_user["id"])]
    assert not active_keys(app, first_id)


@pytest.mark.parametrize("tag", ["\u00e9" * 64, "tag-\u2603", "\U0001f511"])
def test_consent_post_with_non_ascii_project_tag_is_a_mismatch(client, auth_client, app, test_user, tag):
    """A malformed (non-ASCII) tag takes the mismatch path: page shown again, request still pending."""
    project_with_member(app, "Sigma", test_user["id"])
    body = _issue_project(client, "Sigma")
    form = consent_form(auth_client.get(f"/device?code={body['user_code']}"))
    resp = auth_client.post("/oauth/consent", data={**form, "consent_project": tag, "action": "approve"})
    assert resp.status_code == HTTPStatus.OK
    assert b"The project for this request changed" in resp.data
    row = _request_row(app, body["user_code"])
    assert (row.status, row.project_entity_id) == ("pending", None)


def test_expired_claim_of_a_deleted_request_is_expired_token(client, auth_client, app, test_user, monkeypatch):
    """The approved request expired and vanished after the poll read it: a 400, not a flush error."""
    project_with_member(app, "Rho", test_user["id"])
    body = _issue_project(client, "Rho")
    assert _approve(app, auth_client, body["user_code"]).status_code == HTTPStatus.OK
    _set_expiry(app, body["user_code"], utcnow() - timedelta(seconds=1))
    real_utcnow = oauth_routes.utcnow

    def deleted_after_read():
        # Called right after _token_device has loaded the request.
        db.session.execute(delete(AuthRequest).where(AuthRequest.user_code == body["user_code"])
                           .execution_options(synchronize_session=False))
        return real_utcnow()

    monkeypatch.setattr(oauth_routes, "utcnow", deleted_after_read)
    resp = _poll(client, body)
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert resp.get_json()["error"] == "expired_token"


def test_project_deleted_during_claim_is_a_grant_error(client, auth_client, app, test_user, monkeypatch):
    project_id, _ = project_with_member(app, "Pi", test_user["id"])
    body = _issue_project(client, "Pi")
    assert _approve(app, auth_client, body["user_code"]).status_code == HTTPStatus.OK
    delete_project_during_mint(monkeypatch, project_id)
    resp = _poll(client, body)
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert resp.get_json()["error"] == "invalid_grant"
    with app.app_context():
        assert db.session.execute(select(APIKey)).scalars().all() == []


# ---------------------------------------------------------------------------
# Deactivated accounts
# ---------------------------------------------------------------------------

def _deactivate(app, entity_id):
    with app.app_context():
        db.session.get(Entity, entity_id).active = False
        db.session.commit()


def _denied_audit_rows(app):
    """(target, target_ref, actor_entity_id, note) of every denied oauth_consent row."""
    with app.app_context():
        return [(r.target, r.target_ref, r.actor_entity_id, r.note) for r in db.session.execute(
            select(AuditLog).where(AuditLog.key == "oauth_consent", AuditLog.new_value == "denied")
        ).scalars()]


@pytest.mark.parametrize("with_code", [False, True])
def test_deactivated_user_device_page_redirects_to_login(client, auth_client, app, test_user, with_code):
    body = _issue(client).get_json()
    _deactivate(app, test_user["id"])
    path = f"/device?code={body['user_code']}" if with_code else "/device"
    resp = auth_client.get(path)
    assert resp.status_code == HTTPStatus.FOUND
    assert urlsplit(resp.headers["Location"]).path == "/"
    with auth_client.session_transaction() as sess:
        assert dict(sess) == {"oauth_return_to": path}
    assert _request_row(app, body["user_code"]).status == "pending"
    with app.app_context():
        assert len(db.session.execute(select(AuthRequest)).scalars().all()) == 1


def test_approver_deactivated_before_claim_gets_access_denied(client, auth_client, app, test_user):
    body = _issue(client).get_json()
    assert _approve(app, auth_client, body["user_code"]).status_code == HTTPStatus.OK
    _deactivate(app, test_user["id"])
    token = _poll(client, body)
    assert token.status_code == HTTPStatus.BAD_REQUEST
    assert token.get_json() == {"error": "access_denied", "error_description": DEACTIVATED}
    req = _request_row(app, body["user_code"])
    assert (req.status, req.denial_reason) == ("denied", DEACTIVATED)
    with app.app_context():
        assert db.session.execute(select(APIKey)).scalars().all() == []
    assert _denied_audit_rows(app) == [("user", test_user["uuid"], None, "device, lumen-cli")]


def test_deactivation_denial_is_never_attributed_to_the_collector(client, auth_client, app, test_user):
    """Approved as A, polled with B's cookie: the denied row targets A, with the system as actor."""
    body = _issue(client).get_json()
    assert _approve(app, auth_client, body["user_code"]).status_code == HTTPStatus.OK
    _deactivate(app, test_user["id"])
    collector_id = new_user(app, "collector@example.com")
    collector = app.test_client()
    with collector.session_transaction() as sess:
        sess["entity_uuid"] = entity_uuid(app, collector_id)
    token = _poll(collector, body)
    assert token.get_json() == {"error": "access_denied", "error_description": DEACTIVATED}
    rows = _denied_audit_rows(app)
    assert rows == [("user", test_user["uuid"], None, "device, lumen-cli")]
    assert entity_uuid(app, collector_id) not in {r[1] for r in rows}


def test_approver_deactivated_before_claim_keeps_existing_key(client, auth_client, app, test_user):
    """The overwrite path: the key the approver chose to replace is not rotated."""
    with app.app_context():
        old = APIKey(entity_id=test_user["id"], name="opencode", key_hash=hash_api_key("sk_old"),
                     key_hint="sk_old...")
        db.session.add(old)
        db.session.commit()
        old_id = old.id
    body = _issue(client).get_json()
    assert _approve(app, auth_client, body["user_code"], overwrite=True).status_code == HTTPStatus.OK
    _deactivate(app, test_user["id"])
    assert _poll(client, body).get_json()["error"] == "access_denied"
    with app.app_context():
        [row] = db.session.execute(select(APIKey)).scalars().all()
        assert (row.id, row.key_hash, row.revoked_at, row.client_id) == (old_id, hash_api_key("sk_old"), None, None)


def test_deactivated_approver_denial_after_request_moved_on(client, auth_client, app, test_user, monkeypatch):
    """The deactivation denial loses the race to a concurrent claim: invalid_grant, no key."""
    body = _issue(client).get_json()
    assert _approve(app, auth_client, body["user_code"]).status_code == HTTPStatus.OK
    _deactivate(app, test_user["id"])
    real = oauth_routes._deny_request

    def claimed_meanwhile(*args, **kwargs):
        db.session.execute(sa_update(AuthRequest).values(status="claimed"))
        return real(*args, **kwargs)

    monkeypatch.setattr(oauth_routes, "_deny_request", claimed_meanwhile)
    assert _poll(client, body).get_json() == {"error": "invalid_grant", "error_description": "not approved (anymore)"}
    with app.app_context():
        assert db.session.execute(select(APIKey)).scalars().all() == []

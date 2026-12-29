"""Authorization-code + PKCE flow tests for /oauth/authorize and /oauth/token."""
import base64
import hashlib
import secrets
from datetime import timedelta
from http import HTTPStatus
from urllib.parse import parse_qs, parse_qsl, quote, urlsplit

import pytest
from sqlalchemy import select, update

from lumen.extensions import db
from lumen.models.api_key import APIKey
from lumen.models.audit_log import AuditLog
from lumen.models.auth_request import AuthRequest
from lumen.models.entity import Entity
from lumen.timeutils import utcnow
from tests.conftest import entity_uuid
from tests.routes.oauth_project_helpers import (
    access_reason,
    consent_form,
    delete_project_during_mint,
    error_message,
    new_user,
    project_with_member,
    remove_member,
)

REDIRECT = "https://portal.example.org/lumen/callback"


@pytest.fixture(autouse=True)
def _reset_oauth_state(app):
    from lumen.extensions import limiter

    limiter.reset()
    yield
    limiter.reset()


def _new_pair():
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()
    ).decode().rstrip("=")
    return verifier, challenge


def _authorize_url(verifier=None, **overrides):
    if verifier is None:
        verifier, challenge = _new_pair()
    else:
        challenge = base64.urlsafe_b64encode(
            hashlib.sha256(verifier.encode()).digest()
        ).decode().rstrip("=")
    params = {
        "response_type": "code",
        "client_id": "web-portal",
        "name": "portal-key",
        "author": "alice",
        "redirect_uri": REDIRECT,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": "xyz789",
    }
    params.update(overrides)
    qs = "&".join(f"{k}={v}" for k, v in params.items())
    return f"/oauth/authorize?{qs}", verifier


def _approve_code_flow(app, auth_client):
    """Run authorize -> consent approve; return (redirected code, verifier)."""
    url, verifier = _authorize_url()
    page = auth_client.get(url)
    assert page.status_code == HTTPStatus.OK
    assert b"portal.example.org" in page.data  # destination origin shown large
    with app.app_context():
        req_id = str(db.session.execute(select(AuthRequest)).scalars().one().uuid)
    resp = auth_client.post("/oauth/consent", data={"request_id": req_id, "action": "approve"})
    assert resp.status_code == HTTPStatus.FOUND
    query = parse_qs(urlsplit(resp.headers["Location"]).query)
    assert query.get("state") == ["xyz789"]
    return query["code"][0], verifier


def test_consent_redirect_preserves_existing_query(app, auth_client):
    """Regression: an existing redirect_uri query must be re-encoded exactly
    once (?next=%2Fa stays %2Fa), a valueless flag must not be dropped, and
    code/state must be appended."""
    redirect = "https://portal.example.org/cb?next=%2Fa&flag&dup=1&dup=2"
    url, _verifier = _authorize_url(redirect_uri=quote(redirect, safe=""))
    assert auth_client.get(url).status_code == HTTPStatus.OK
    with app.app_context():
        req_id = str(db.session.execute(select(AuthRequest)).scalars().one().uuid)
    resp = auth_client.post("/oauth/consent", data={"request_id": req_id, "action": "approve"})
    assert resp.status_code == HTTPStatus.FOUND
    loc = resp.headers["Location"]
    assert loc.startswith("https://portal.example.org/cb?")
    qs = loc.split("?", 1)[1]
    pairs = parse_qsl(qs, keep_blank_values=True)
    assert ("next", "/a") in pairs
    assert ("flag", "") in pairs
    assert pairs.count(("dup", "1")) == 1 and pairs.count(("dup", "2")) == 1
    assert dict(pairs).get("state") == "xyz789"
    assert any(k == "code" for k, _ in pairs)
    assert "%252F" not in qs  # never double-encoded


def _redeem(client, code, verifier, redirect=REDIRECT, client_id="web-portal"):
    return client.post("/oauth/token", data={
        "grant_type": "authorization_code",
        "code": code, "redirect_uri": redirect,
        "client_id": client_id, "code_verifier": verifier,
    })


@pytest.mark.parametrize("mutate", [
    lambda p: p.update({"response_type": "token"}),
    lambda p: p.pop("client_id"),
    lambda p: p.update({"client_id": "bad client"}),
    lambda p: p.pop("name"),
    lambda p: p.update({"redirect_uri": "http://evil.example.com/cb"}),          # non-loopback http
    lambda p: p.update({"redirect_uri": "https://x.example.com/cb#frag"}),        # fragment
    lambda p: p.update({"redirect_uri": "https://user:pw@x.example.com/cb"}),     # userinfo
    lambda p: p.update({"redirect_uri": "not-a-url"}),
    lambda p: p.update({"redirect_uri": "/relative"}),
    lambda p: p.update({"redirect_uri": "https://x.example.com:99999/cb"}),     # port out of range
    lambda p: p.update({"redirect_uri": "https://x.example.com:abc/cb"}),       # non-numeric port
    lambda p: p.update({"redirect_uri": "https://x.example.com/c\x00b"}),       # NUL
    lambda p: p.update({"redirect_uri": "https://evil.com\\trusted.edu/cb"}),   # backslash
    lambda p: p.update({"redirect_uri": "https://x.example.com/a b"}),          # space
    lambda p: p.update({"redirect_uri": "https://x.example.com/a\tb"}),         # tab
    lambda p: p.update({"redirect_uri": "https://x.example.com/a\nb"}),         # newline
    lambda p: p.update({"redirect_uri": "https://x.example.com/a\x7fb"}),       # DEL
    lambda p: p.update({"redirect_uri": "https://x_y.example.com/cb"}),         # underscore in host
    lambda p: p.update({"redirect_uri": "https://-x.example.com/cb"}),          # leading hyphen
    lambda p: p.update({"redirect_uri": "https://x-.example.com/cb"}),          # trailing hyphen
    lambda p: p.update({"redirect_uri": "https://b\u00fccher.example/cb"}),     # raw IDN (punycode required)
    lambda p: p.update({"redirect_uri": f"https://{'a' * 64}.example.com/cb"}),  # label over 63
    lambda p: p.update({"redirect_uri": "https://x..example.com/cb"}),          # empty label
    lambda p: p.update({"redirect_uri": "http://[fe80::1%25eth0]:8080/cb"}),    # IPv6 zone ID
    lambda p: p.update({"author": "al\x00ice"}),                               # NUL in author
    lambda p: p.update({"author": "al\nice"}),                                 # newline in author
    lambda p: p.update({"author": "\n"}),                                      # newline-only author
    lambda p: p.update({"author": "\nalice"}),                                 # leading newline
    lambda p: p.update({"author": "alice\t"}),                                 # trailing tab
    lambda p: p.update({"author": "\x00alice\x00"}),                           # NUL at both ends
    lambda p: p.update({"redirect_uri": "https://[v1.foo]/cb"}),               # IPvFuture literal
    lambda p: p.update({"redirect_uri": "https://\u212a.example/cb"}),         # Kelvin sign lowercases to "k"
    lambda p: p.update({"redirect_uri": "https://[portal.example.org]/cb"}),   # bracketed DNS name
    lambda p: p.update({"author": "a" * 129}),                                 # author too long
    lambda p: p.update({"code_challenge_method": "plain"}),
    lambda p: p.pop("code_challenge"),
    lambda p: p.update({"code_challenge": "short"}),
    lambda p: p.pop("state"),
    lambda p: p.update({"state": "x" * 513}),
])
def test_authorize_invalid_never_redirects(auth_client, app, mutate):
    """No registry => errors render an error page; nothing redirects pre-consent."""
    url = _authorize_url()[0]
    from urllib.parse import parse_qsl, urlencode
    parsed = dict(parse_qsl(urlsplit(url).query))
    mutate(parsed)
    url = "/oauth/authorize?" + urlencode(parsed)
    resp = auth_client.get(url)
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert "Location" not in resp.headers
    assert b"Invalid authorization request" in resp.data
    with app.app_context():
        assert db.session.execute(select(AuthRequest)).scalars().first() is None


def test_authorize_author_error_message(auth_client):
    url, _ = _authorize_url(author=quote("al\x00ice", safe=""))
    resp = auth_client.get(url)
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert b"author must be at most 128 characters, without control characters" in resp.data


@pytest.mark.parametrize("redirect_uri", [
    "https://portal.example.org/cb?x=1",
    "http://localhost:8000/callback",
    "http://127.0.0.1:1/cb",
    "http://[::1]:8080/cb",
    "https://192.0.2.10/cb",
    "https://portal.example.org:443/cb",
    "https://xn--bcher-kva.example/cb",
])
def test_redirect_uri_allowed(auth_client, app, redirect_uri):
    url, _ = _authorize_url(redirect_uri=quote(redirect_uri, safe=""))
    assert auth_client.get(url).status_code == HTTPStatus.OK
    with app.app_context():
        req = db.session.execute(select(AuthRequest)).scalars().one()
        assert req.redirect_uri == redirect_uri


def test_authorize_author_with_spaces_allowed(auth_client, app):
    url, _ = _authorize_url(author=quote("Alice Smith (laptop)", safe=""))
    assert auth_client.get(url).status_code == HTTPStatus.OK
    with app.app_context():
        assert db.session.execute(select(AuthRequest)).scalars().one().author == "Alice Smith (laptop)"


def test_authorize_requires_login_stashes_query(client):
    url, _ = _authorize_url()
    resp = client.get(url)
    assert resp.status_code == HTTPStatus.FOUND
    with client.session_transaction() as sess:
        assert sess["oauth_return_to"].startswith("/oauth/authorize?")


def test_code_full_round_trip(client, auth_client, app, test_user):
    code, verifier = _approve_code_flow(app, auth_client)
    resp = _redeem(client, code, verifier)
    assert resp.status_code == HTTPStatus.OK
    key = resp.get_json()["access_token"]
    assert client.get("/v1/models", headers={"Authorization": f"Bearer {key}"}).status_code == HTTPStatus.OK
    with app.app_context():
        api_key = db.session.execute(select(APIKey)).scalars().one()
        assert api_key.client_id == "web-portal"
        assert api_key.requested_by == "alice"
        assert api_key.created_by_entity_id == test_user["id"]


def test_redeem_wrong_verifier(client, auth_client, app):
    code, _verifier = _approve_code_flow(app, auth_client)
    wrong, _ = _new_pair()
    assert _redeem(client, code, wrong).get_json()["error"] == "invalid_grant"


def test_redeem_wrong_redirect_uri(client, auth_client, app):
    code, verifier = _approve_code_flow(app, auth_client)
    resp = _redeem(client, code, verifier, redirect="https://portal.example.org/other")
    assert resp.get_json()["error"] == "invalid_grant"


def test_redeem_wrong_client_id(client, auth_client, app):
    code, verifier = _approve_code_flow(app, auth_client)
    assert _redeem(client, code, verifier, client_id="impersonator").get_json()["error"] == "invalid_grant"


def test_auth_code_ttl(client, auth_client, app, monkeypatch):
    code, verifier = _approve_code_flow(app, auth_client)
    # Move the token endpoint's clock past the code's TTL rather than rewriting
    # auth_code_expires_at from the test's own app context: the token request
    # can pick up a session whose identity map still holds the row as approved
    # (sessions are keyed by id(app_ctx), and ids get reused), so a DB edit made
    # here is not guaranteed to be seen there.
    from lumen.blueprints.oauth import routes as oauth_routes
    later = utcnow() + timedelta(seconds=oauth_routes.AUTH_CODE_TTL + 1)
    monkeypatch.setattr(oauth_routes, "utcnow", lambda: later)
    assert _redeem(client, code, verifier).get_json()["error"] == "invalid_grant"


def test_replay_revokes_minted_key(client, auth_client, app):
    code, verifier = _approve_code_flow(app, auth_client)
    key = _redeem(client, code, verifier).get_json()["access_token"]
    assert client.get("/v1/models", headers={"Authorization": f"Bearer {key}"}).status_code == HTTPStatus.OK
    replay = _redeem(client, code, verifier)
    assert replay.get_json()["error"] == "invalid_grant"
    # RFC 6749 §4.1.2: the key minted from the leaked code is revoked.
    assert client.get("/v1/models", headers={"Authorization": f"Bearer {key}"}).status_code == HTTPStatus.UNAUTHORIZED
    # Soft delete: the row is kept, only revoked, and the replay revocation is audited.
    with app.app_context():
        [key_row] = db.session.execute(select(APIKey)).scalars().all()
        assert abs(utcnow() - key_row.revoked_at) < timedelta(minutes=1)
        # A system revocation: no user revoked the key.
        assert key_row.revoked_by_entity_id is None
        revoked_rows = db.session.execute(
            select(AuditLog).where(AuditLog.target == "key", AuditLog.target_ref == str(key_row.uuid),
                                   AuditLog.key == "revoked_at")
        ).scalars().all()
        assert len(revoked_rows) == 1
        assert revoked_rows[0].actor_entity_id is None
        assert revoked_rows[0].note == "OAuth code replay"
    # A second replay of the same code writes no duplicate revocation row.
    assert _redeem(client, code, verifier).get_json()["error"] == "invalid_grant"
    with app.app_context():
        assert len(db.session.execute(select(AuditLog).where(AuditLog.key == "revoked_at")).scalars().all()) == 1


def test_replay_keeps_an_earlier_revocation_and_writes_no_audit_row(client, auth_client, app, test_user):
    code, verifier = _approve_code_flow(app, auth_client)
    assert _redeem(client, code, verifier).status_code == HTTPStatus.OK
    revoked_at = utcnow().replace(microsecond=0) - timedelta(minutes=5)
    with app.app_context():
        db.session.execute(update(APIKey).values(revoked_at=revoked_at, revoked_by_entity_id=test_user["id"]))
        db.session.commit()
    assert _redeem(client, code, verifier).get_json()["error"] == "invalid_grant"
    with app.app_context():
        [key] = db.session.execute(select(APIKey)).scalars().all()
        assert (key.revoked_at, key.revoked_by_entity_id) == (revoked_at, test_user["id"])
        # The replay matched no live key, so it writes no audit row.
        assert db.session.execute(select(AuditLog).where(AuditLog.key == "revoked_at")).first() is None


def test_overwrite_refreshes_key_then_replay_revokes_it(client, auth_client, app, test_user):
    from lumen.services.crypto import hash_api_key

    old_raw = "sk_" + secrets.token_urlsafe(32)
    with app.app_context():
        old = APIKey(entity_id=test_user["id"], name="portal-key", key_hash=hash_api_key(old_raw),
                     key_hint=f"{old_raw[:7]}...{old_raw[-4:]}", requests=3, input_tokens=40)
        db.session.add(old)
        db.session.commit()
        old_id = old.id

    url, verifier = _authorize_url()
    assert auth_client.get(url).status_code == HTTPStatus.OK
    with app.app_context():
        req_id = str(db.session.execute(select(AuthRequest)).scalars().one().uuid)
    resp = auth_client.post("/oauth/consent", data={"request_id": req_id, "action": "approve", "overwrite": "on"})
    assert resp.status_code == HTTPStatus.FOUND
    code = parse_qs(urlsplit(resp.headers["Location"]).query)["code"][0]

    key = _redeem(client, code, verifier).get_json()["access_token"]
    assert client.get("/v1/models", headers={"Authorization": f"Bearer {key}"}).status_code == HTTPStatus.OK
    assert client.get("/v1/models", headers={"Authorization": f"Bearer {old_raw}"}).status_code == HTTPStatus.UNAUTHORIZED
    with app.app_context():
        [row] = db.session.execute(select(APIKey)).scalars().all()
        assert row.id == old_id and row.revoked_at is None

    # Replaying the code revokes the refreshed key; its row and counters are kept.
    assert _redeem(client, code, verifier).get_json()["error"] == "invalid_grant"
    assert client.get("/v1/models", headers={"Authorization": f"Bearer {key}"}).status_code == HTTPStatus.UNAUTHORIZED
    with app.app_context():
        [row] = db.session.execute(select(APIKey)).scalars().all()
        assert row.id == old_id and row.revoked_at is not None
        assert (row.requests, row.input_tokens) == (3, 40)


def test_token_cors_and_no_store(client, auth_client, app):
    pre = client.options("/oauth/token")
    assert pre.status_code == HTTPStatus.NO_CONTENT
    assert pre.headers["Access-Control-Allow-Origin"] == "*"
    assert "Access-Control-Allow-Credentials" not in pre.headers

    code, verifier = _approve_code_flow(app, auth_client)
    resp = _redeem(client, code, verifier)
    assert resp.headers["Access-Control-Allow-Origin"] == "*"
    assert "Access-Control-Allow-Credentials" not in resp.headers
    assert resp.headers["Cache-Control"] == "no-store"


def test_unsupported_grant_type(client):
    resp = client.post("/oauth/token", data={"grant_type": "password"})
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert resp.get_json()["error"] == "unsupported_grant_type"


def test_deny_redirects_after_consent_with_error(auth_client, app):
    url, _ = _authorize_url()
    auth_client.get(url)
    with app.app_context():
        req_id = str(db.session.execute(select(AuthRequest)).scalars().one().uuid)
    resp = auth_client.post("/oauth/consent", data={"request_id": req_id, "action": "deny"})
    assert resp.status_code == HTTPStatus.FOUND
    query = parse_qs(urlsplit(resp.headers["Location"]).query)
    assert query.get("error") == ["access_denied"]
    assert query.get("state") == ["xyz789"]
    assert resp.headers["Location"].startswith("https://portal.example.org/")


@pytest.mark.parametrize("action", ["approve", "deny"])
def test_state_never_crosses_concurrent_flows(auth_client, app, action):
    """A second /oauth/authorize in the same browser must not hand its state
    to the first request's redirect."""
    auth_client.get(_authorize_url(state="first")[0])
    auth_client.get(_authorize_url(state="second")[0])
    with app.app_context():
        first_id, _second_id = [str(u) for u in db.session.execute(select(AuthRequest.uuid).order_by(AuthRequest.id)).scalars().all()]
    # Consent page for the first request shown again in this session.
    with auth_client.session_transaction() as sess:
        sess["oauth_consent_request_id"] = first_id
    resp = auth_client.post("/oauth/consent", data={"request_id": first_id, "action": action})
    assert resp.status_code == HTTPStatus.FOUND
    query = parse_qs(urlsplit(resp.headers["Location"]).query)
    assert "state" not in query


# ---------------------------------------------------------------------------
# Key TTL requested with the code flow
# ---------------------------------------------------------------------------

def _authorize_and_consent(app, auth_client, authorize_ttl=None, consent_ttl=None):
    """GET /oauth/authorize (optionally with ttl), then approve; return (page, approve, verifier)."""
    overrides = {"ttl": authorize_ttl} if authorize_ttl is not None else {}
    url, verifier = _authorize_url(**overrides)
    page = auth_client.get(url)
    assert page.status_code == HTTPStatus.OK
    with app.app_context():
        req_id = str(db.session.execute(select(AuthRequest)).scalars().one().uuid)
    data = {"request_id": req_id, "action": "approve"}
    if consent_ttl is not None:
        data["ttl"] = consent_ttl
    return page, auth_client.post("/oauth/consent", data=data), verifier


def _code_from(resp):
    assert resp.status_code == HTTPStatus.FOUND
    return parse_qs(urlsplit(resp.headers["Location"]).query)["code"][0]


def _request_ttl(app):
    with app.app_context():
        return db.session.execute(select(AuthRequest.ttl)).scalar_one()


def test_code_ttl_passed_through_and_counted_from_mint(client, auth_client, app, restore_config, monkeypatch):
    app.config["KEY_TTL"] = 30 * 86400
    page, approve, verifier = _authorize_and_consent(app, auth_client, authorize_ttl="604800",
                                                    consent_ttl="604800")
    assert b'<option value="604800" selected>7 days</option>' in page.data
    assert _request_ttl(app) == 604800

    minted = utcnow().replace(microsecond=0) + timedelta(seconds=20)
    monkeypatch.setattr("lumen.services.key_expiry.utcnow", lambda: minted)
    resp = _redeem(client, _code_from(approve), verifier)
    assert resp.status_code == HTTPStatus.OK
    with app.app_context():
        expires_at = db.session.execute(select(APIKey.expires_at)).scalar_one()
    assert expires_at == minted + timedelta(days=7)
    assert resp.get_json()["expires_at"] == expires_at.strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.mark.parametrize("cap", [0, 86400])
def test_code_ttl_defaults_to_cap(client, auth_client, app, restore_config, cap):
    app.config["KEY_TTL"] = cap
    page, approve, verifier = _authorize_and_consent(app, auth_client)
    selected = b'<option value="0" selected>Never</option>' if cap == 0 else b'<option value="86400" selected>1 day</option>'
    assert selected in page.data
    resp = _redeem(client, _code_from(approve), verifier).get_json()
    with app.app_context():
        expires_at = db.session.execute(select(APIKey.expires_at)).scalar_one()
    if cap:
        assert abs(expires_at - (utcnow() + timedelta(seconds=cap))) < timedelta(minutes=1)
        assert resp["expires_at"] == expires_at.strftime("%Y-%m-%dT%H:%M:%SZ")
    else:
        assert expires_at is None
        assert "expires_at" in resp and resp["expires_at"] is None


@pytest.mark.parametrize("ttl", ["86401", "0", "-1", "abc"])
def test_code_ttl_rejected_above_cap_or_malformed(auth_client, app, restore_config, ttl):
    app.config["KEY_TTL"] = 86400
    url, _ = _authorize_url(ttl=ttl)
    resp = auth_client.get(url)
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert b"Invalid authorization request" in resp.data
    assert b"ttl" in resp.data
    assert "Location" not in resp.headers
    with app.app_context():
        assert db.session.execute(select(AuthRequest)).first() is None


@pytest.mark.parametrize("ttl", ["86401", "0", "abc"])
def test_code_tampered_consent_ttl_rejected(auth_client, app, restore_config, ttl):
    app.config["KEY_TTL"] = 86400
    _, approve, _ = _authorize_and_consent(app, auth_client, consent_ttl=ttl)
    assert approve.status_code == HTTPStatus.OK
    assert b"Invalid expiry" in approve.data
    with app.app_context():
        req = db.session.execute(select(AuthRequest)).scalar_one()
        assert req.status == "pending"
        assert req.auth_code_hash is None


# ---------------------------------------------------------------------------
# Project keys
# ---------------------------------------------------------------------------

def _consent_project(app, auth_client, project):
    """authorize with ``project`` -> approve; returns (code, verifier)."""
    url, verifier = _authorize_url(project=quote(project, safe=""))
    page = auth_client.get(url)
    assert page.status_code == HTTPStatus.OK
    assert b'id="consent-project"' in page.data
    resp = auth_client.post("/oauth/consent", data={**consent_form(page), "action": "approve"})
    assert resp.status_code == HTTPStatus.FOUND
    return parse_qs(urlsplit(resp.headers["Location"]).query)["code"][0], verifier


@pytest.mark.parametrize("by", ["uuid", "name"])
def test_code_project_key_minted(client, auth_client, app, test_user, by):
    project_id, project_uuid = project_with_member(app, "Code Project", test_user["id"], role="user")
    code, verifier = _consent_project(app, auth_client, project_uuid if by == "uuid" else "Code Project")
    assert _redeem(client, code, verifier).status_code == HTTPStatus.OK
    with app.app_context():
        key = db.session.execute(select(APIKey)).scalars().one()
        assert (key.entity_id, key.created_by_entity_id) == (project_id, test_user["id"])


def test_code_non_member_403_without_row_or_redirect(auth_client, app):
    project_with_member(app, "Closed")
    resp = auth_client.get(_authorize_url(project="Closed")[0])
    assert resp.status_code == HTTPStatus.FORBIDDEN
    assert "Location" not in resp.headers
    assert error_message(resp) == access_reason("Closed")
    with app.app_context():
        assert db.session.execute(select(AuthRequest)).scalars().all() == []


def test_code_non_member_admin_403(admin_client, app):
    _, project_uuid = project_with_member(app, "Admin Closed")
    assert admin_client.get(_authorize_url(project=project_uuid)[0]).status_code == HTTPStatus.FORBIDDEN


def test_code_project_too_long_rejected(auth_client):
    resp = auth_client.get(_authorize_url(project="p" * 257)[0])
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert b"project must be at most 256 characters" in resp.data


def test_code_member_removed_after_approval(client, auth_client, app, test_user):
    project_id, _ = project_with_member(app, "Leaving", test_user["id"])
    code, verifier = _consent_project(app, auth_client, "Leaving")
    remove_member(app, project_id, test_user["id"])
    resp = _redeem(client, code, verifier)
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert resp.get_json() == {"error": "access_denied", "error_description": access_reason("Leaving")}
    with app.app_context():
        assert db.session.execute(select(APIKey)).scalars().all() == []
        assert db.session.execute(select(AuthRequest)).scalars().one().status == "denied"


def test_code_member_removed_before_consent_post(auth_client, app, test_user):
    project_id, _ = project_with_member(app, "Leaving Early", test_user["id"])
    assert auth_client.get(_authorize_url(project="Leaving Early")[0]).status_code == HTTPStatus.OK
    remove_member(app, project_id, test_user["id"])
    with app.app_context():
        req_id = str(db.session.execute(select(AuthRequest)).scalars().one().uuid)
    resp = auth_client.post("/oauth/consent", data={"request_id": req_id, "action": "approve"})
    assert resp.status_code == HTTPStatus.FORBIDDEN
    assert "Location" not in resp.headers


@pytest.mark.parametrize("value", ["p" * 256, " Alpha "])
def test_code_project_value_accepted_as_sent(auth_client, value):
    # Valid format, unknown project: refused for access, not as an invalid request.
    resp = auth_client.get(_authorize_url(project=quote(value, safe=""))[0])
    assert resp.status_code == HTTPStatus.FORBIDDEN
    assert error_message(resp) == access_reason(value)


@pytest.mark.parametrize("value", ["", "   ", "p" * 257, " " + "p" * 256, "a\x00b"])
def test_code_project_value_rejected(auth_client, app, value):
    resp = auth_client.get(_authorize_url(project=quote(value, safe=""))[0])
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert b"Invalid authorization request" in resp.data
    with app.app_context():
        assert db.session.execute(select(AuthRequest)).scalars().all() == []


def test_code_consent_post_approves_only_the_project_its_form_showed(client, auth_client, app, test_user):
    first_id, _ = project_with_member(app, "Code Rebind", test_user["id"])
    url, verifier = _authorize_url(project=quote("Code Rebind", safe=""))
    stale = consent_form(auth_client.get(url))
    with app.app_context():
        db.session.get(Entity, first_id).name = "Code Rebind (old)"
        db.session.commit()
    second_id, _ = project_with_member(app, "Code Rebind", test_user["id"],
                                       owner_id=new_user(app, "code-rebind-owner@example.com"))

    resp = auth_client.post("/oauth/consent", data={**stale, "action": "approve"})
    assert resp.status_code == HTTPStatus.OK  # shown again, no redirect
    assert b"The project for this request changed" in resp.data
    fresh = consent_form(resp)

    # A stale form submitted after the re-render still does not approve, and does not redirect.
    resp = auth_client.post("/oauth/consent", data={**stale, "action": "approve"})
    assert resp.status_code == HTTPStatus.OK
    assert "Location" not in resp.headers

    resp = auth_client.post("/oauth/consent", data={**fresh, "action": "approve"})
    assert resp.status_code == HTTPStatus.FOUND
    code = parse_qs(urlsplit(resp.headers["Location"]).query)["code"][0]
    assert _redeem(client, code, verifier).status_code == HTTPStatus.OK
    with app.app_context():
        key = db.session.execute(select(APIKey)).scalars().one()
        assert key.entity_id == second_id


@pytest.mark.parametrize("tag", ["\u00e9" * 64, "tag-\u2603", "\U0001f511"])
def test_code_consent_post_with_non_ascii_project_tag_is_a_mismatch(auth_client, app, test_user, tag):
    """A malformed (non-ASCII) tag takes the mismatch path: page shown again, no redirect, still pending."""
    project_with_member(app, "Code Sigma", test_user["id"])
    url, _ = _authorize_url(project=quote("Code Sigma", safe=""))
    form = consent_form(auth_client.get(url))
    resp = auth_client.post("/oauth/consent", data={**form, "consent_project": tag, "action": "approve"})
    assert resp.status_code == HTTPStatus.OK
    assert "Location" not in resp.headers
    assert b"The project for this request changed" in resp.data
    with app.app_context():
        row = db.session.execute(select(AuthRequest)).scalars().one()
        assert (row.status, row.project_entity_id) == ("pending", None)


def test_code_project_deleted_during_redemption_is_a_grant_error(client, auth_client, app, test_user, monkeypatch):
    project_id, _ = project_with_member(app, "Code Pi", test_user["id"])
    code, verifier = _consent_project(app, auth_client, "Code Pi")
    delete_project_during_mint(monkeypatch, project_id)
    resp = _redeem(client, code, verifier)
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert resp.get_json()["error"] == "invalid_grant"
    with app.app_context():
        assert db.session.execute(select(APIKey)).scalars().all() == []


# ---------------------------------------------------------------------------
# Deactivated accounts
# ---------------------------------------------------------------------------

DEACTIVATED = "the approving account is deactivated"


def _deactivate(app, entity_id):
    with app.app_context():
        db.session.get(Entity, entity_id).active = False
        db.session.commit()


def test_deactivated_user_authorize_redirects_to_login_without_row(auth_client, app, test_user):
    _deactivate(app, test_user["id"])
    url, _ = _authorize_url()
    resp = auth_client.get(url)
    assert resp.status_code == HTTPStatus.FOUND
    assert urlsplit(resp.headers["Location"]).path == "/"
    with auth_client.session_transaction() as sess:
        assert list(sess) == ["oauth_return_to"]
        assert sess["oauth_return_to"].startswith("/oauth/authorize?")
    with app.app_context():
        assert db.session.execute(select(AuthRequest)).scalars().all() == []


def test_code_approver_deactivated_before_redeem_gets_access_denied(client, auth_client, app, test_user):
    code, verifier = _approve_code_flow(app, auth_client)
    _deactivate(app, test_user["id"])
    resp = _redeem(client, code, verifier)
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert resp.get_json() == {"error": "access_denied", "error_description": DEACTIVATED}
    with app.app_context():
        req = db.session.execute(select(AuthRequest)).scalars().one()
        assert (req.status, req.denial_reason) == ("denied", DEACTIVATED)
        assert db.session.execute(select(APIKey)).scalars().all() == []
        denied = db.session.execute(
            select(AuditLog).where(AuditLog.key == "oauth_consent", AuditLog.new_value == "denied")
        ).scalars().all()
        assert [(r.target, r.target_ref, r.actor_entity_id, r.note) for r in denied] == [
            ("user", test_user["uuid"], None, "code, web-portal")]


def test_code_deactivation_denial_is_never_attributed_to_the_collector(auth_client, app, test_user):
    """Approved as A, redeemed with B's cookie: the denied row targets A, with the system as actor."""
    code, verifier = _approve_code_flow(app, auth_client)
    _deactivate(app, test_user["id"])
    collector_id = new_user(app, "collector@example.com")
    collector = app.test_client()
    with collector.session_transaction() as sess:
        sess["entity_uuid"] = entity_uuid(app, collector_id)
    assert _redeem(collector, code, verifier).get_json()["error"] == "access_denied"
    with app.app_context():
        denied = db.session.execute(
            select(AuditLog).where(AuditLog.key == "oauth_consent", AuditLog.new_value == "denied")
        ).scalars().all()
        assert [(r.target, r.target_ref, r.actor_entity_id) for r in denied] == [("user", test_user["uuid"], None)]

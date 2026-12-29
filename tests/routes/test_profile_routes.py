"""Tests for the profile blueprint routes."""
import json
import re
from datetime import datetime, timedelta
from decimal import Decimal
from http import HTTPStatus
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from lumen.blueprints.profile.routes import _endpoint_status
from lumen.timeutils import utcnow
from tests.conftest import entity_uuid, key_by_public_id, key_uuid

# A well-formed uuid that names no row.
UNKNOWN_UUID = "00000000-0000-4000-8000-000000000000"

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_model_endpoint(app, model_id, healthy=True):
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.model_endpoint import ModelEndpoint
        ep = ModelEndpoint(
            model_config_id=model_id,
            url="http://localhost:9999/v1",
            api_key="k",
            healthy=healthy,
        )
        db.session.add(ep)
        db.session.commit()


def _model_row_status(html, model_name):
    """Return the model_status of the MODEL_ROWS entry for model_name."""
    m = re.search(
        r"model_name: " + re.escape(json.dumps(model_name)) + r",.*?model_status: \"([^\"]*)\",",
        html,
        re.DOTALL,
    )
    assert m, f"no MODEL_ROWS entry for {model_name!r}"
    return m.group(1)


# ---------------------------------------------------------------------------
# Profile index page
# ---------------------------------------------------------------------------

def test_profile_page_requires_login(client):
    resp = client.get("/profile", follow_redirects=False)
    assert resp.status_code == HTTPStatus.FOUND


def test_profile_page_with_model(app, auth_client, test_model):
    _make_model_endpoint(app, test_model["id"])
    resp = auth_client.get("/profile")
    assert resp.status_code == HTTPStatus.OK
    assert _model_row_status(resp.get_data(as_text=True), test_model["model_name"]) == "ok"


def test_profile_page_with_two_healthy_endpoints(app, auth_client, test_model):
    """Two endpoints, both healthy → ok status."""
    _make_model_endpoint(app, test_model["id"])
    _make_model_endpoint(app, test_model["id"])
    resp = auth_client.get("/profile")
    assert resp.status_code == HTTPStatus.OK
    assert _model_row_status(resp.get_data(as_text=True), test_model["model_name"]) == "ok"


def test_profile_page_with_degraded_model(app, auth_client, test_model):
    """Two endpoints; one unhealthy → degraded status."""
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.model_endpoint import ModelEndpoint
        db.session.add(ModelEndpoint(model_config_id=test_model["id"], url="http://a/v1", api_key="k", healthy=True))
        db.session.add(ModelEndpoint(model_config_id=test_model["id"], url="http://b/v1", api_key="k", healthy=False))
        db.session.commit()
    resp = auth_client.get("/profile")
    assert resp.status_code == HTTPStatus.OK
    assert _model_row_status(resp.get_data(as_text=True), test_model["model_name"]) == "degraded"


def test_profile_page_with_down_model(app, auth_client, test_model):
    """Endpoint present but unhealthy → down status."""
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.model_endpoint import ModelEndpoint
        db.session.add(ModelEndpoint(model_config_id=test_model["id"], url="http://a/v1", api_key="k", healthy=False))
        db.session.commit()
    resp = auth_client.get("/profile")
    assert resp.status_code == HTTPStatus.OK
    assert _model_row_status(resp.get_data(as_text=True), test_model["model_name"]) == "down"


def test_profile_page_with_no_endpoints(app, auth_client, test_model):
    resp = auth_client.get("/profile")
    assert resp.status_code == HTTPStatus.OK
    assert _model_row_status(resp.get_data(as_text=True), test_model["model_name"]) == "down"


@pytest.mark.parametrize(
    ("healthy", "expected"),
    [
        ([], "down"),
        ([False], "down"),
        ([False, False], "down"),
        ([True, False], "degraded"),
        ([True, True, False], "degraded"),
        ([True], "ok"),
        ([True, True], "ok"),
    ],
)
def test_endpoint_status(healthy, expected):
    """No healthy endpoints → down, some → degraded, all → ok."""
    eps = [SimpleNamespace(healthy=h) for h in healthy]
    assert _endpoint_status(eps) == expected


# ---------------------------------------------------------------------------
# project_profile_page redirect
# ---------------------------------------------------------------------------

def test_project_profile_page_redirects(app, auth_client):
    with app.app_context():
        from tests.conftest import make_project
        sid = make_project("svc", initials="SV").uuid

    resp = auth_client.get(f"/profile/project/{sid}", follow_redirects=False)
    assert resp.status_code == HTTPStatus.MOVED_PERMANENTLY
    assert resp.headers["Location"].endswith(f"/projects/{sid}")


def test_project_profile_page_404_for_integer_id(app, auth_client):
    with app.app_context():
        from tests.conftest import make_project
        sid = make_project("svc", initials="SV").id
    assert auth_client.get(f"/profile/project/{sid}").status_code == HTTPStatus.NOT_FOUND


# ---------------------------------------------------------------------------
# generate_key
# ---------------------------------------------------------------------------

def test_generate_key_returns_key(auth_client):
    resp = auth_client.get("/profile/keys/generate")
    assert resp.status_code == HTTPStatus.OK
    data = resp.get_json()
    assert data["key"].startswith("sk_")


def test_generate_key_requires_login(client):
    resp = client.get("/profile/keys/generate", follow_redirects=False)
    assert resp.status_code == HTTPStatus.FOUND


# ---------------------------------------------------------------------------
# create_key
# ---------------------------------------------------------------------------

def test_create_key_success(auth_client):
    key = "sk_" + "a" * 32
    resp = auth_client.post(
        "/profile/keys",
        data=json.dumps({"name": "my key", "key": key}),
        content_type="application/json",
    )
    assert resp.status_code == HTTPStatus.CREATED
    data = resp.get_json()
    assert data["name"] == "my key"
    assert "id" in data


@pytest.mark.parametrize("cap", [0, 30 * 86400])
def test_create_key_expires_at_from_cap(app, auth_client, restore_config, cap):
    app.config["KEY_TTL"] = cap
    resp = auth_client.post("/profile/keys", json={"name": "ttl", "key": "sk_" + "t" * 32})
    assert resp.status_code == HTTPStatus.CREATED
    with app.app_context():
        expires_at = key_by_public_id(resp.get_json()["id"]).expires_at
    if cap:
        assert abs(expires_at - (utcnow() + timedelta(seconds=cap))) < timedelta(minutes=1)
    else:
        assert expires_at is None


@pytest.mark.parametrize("cap, ttl, expected", [
    (30 * 86400, None, 30 * 86400),       # no ttl: the cap
    (30 * 86400, 7 * 86400, 7 * 86400),   # below the cap
    (30 * 86400, 30 * 86400, 30 * 86400), # at the cap
    (0, None, 0),                         # no cap, no ttl: never
    (0, 0, 0),                            # no cap: never allowed
    (0, 365 * 86400, 365 * 86400),
])
def test_create_key_with_ttl(app, auth_client, restore_config, cap, ttl, expected):
    app.config["KEY_TTL"] = cap
    body = {"name": "ttl", "key": "sk_" + "u" * 32}
    if ttl is not None:
        body["ttl"] = ttl
    resp = auth_client.post("/profile/keys", json=body)
    assert resp.status_code == HTTPStatus.CREATED
    with app.app_context():
        expires_at = key_by_public_id(resp.get_json()["id"]).expires_at
    if expected:
        assert abs(expires_at - (utcnow() + timedelta(seconds=expected))) < timedelta(minutes=1)
        assert resp.get_json()["expires_at"] == expires_at.strftime("%Y-%m-%dT%H:%M:%SZ")
    else:
        assert expires_at is None
        assert resp.get_json()["expires_at"] is None


@pytest.mark.parametrize("cap, default, expected", [
    (0, 30 * 86400, 30 * 86400),             # default_ttl without a maximum
    (90 * 86400, 365 * 86400, 90 * 86400),   # lowered to max_ttl
    (30 * 86400, 0, 30 * 86400),             # never is lowered to a finite max_ttl
    (0, 0, 0),
])
def test_create_key_without_ttl_gets_default_ttl(app, auth_client, restore_config, cap, default, expected):
    app.config["KEY_TTL"] = cap
    app.config["KEY_DEFAULT_TTL"] = default
    resp = auth_client.post("/profile/keys", json={"name": "ttl", "key": "sk_" + "w" * 32})
    assert resp.status_code == HTTPStatus.CREATED
    with app.app_context():
        expires_at = key_by_public_id(resp.get_json()["id"]).expires_at
    if expected:
        assert abs(expires_at - (utcnow() + timedelta(seconds=expected))) < timedelta(minutes=1)
    else:
        assert expires_at is None


@pytest.mark.parametrize("cap, ttl", [
    (30 * 86400, 30 * 86400 + 1),  # above the cap
    (30 * 86400, 0),               # never while the cap is above 0
    (0, 100 * 365 * 86400 + 1),    # above the 100-year bound
    (30 * 86400, -1),
    (30 * 86400, "86400"),
    (30 * 86400, True),
    (30 * 86400, 1.5),
])
def test_create_key_invalid_ttl_returns_400(app, auth_client, restore_config, cap, ttl):
    app.config["KEY_TTL"] = cap
    resp = auth_client.post("/profile/keys", json={"name": "bad-ttl", "key": "sk_" + "v" * 32, "ttl": ttl})
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert "ttl" in resp.get_json()["error"]
    from lumen.extensions import db
    from lumen.models.api_key import APIKey
    with app.app_context():
        assert db.session.execute(select(APIKey).filter_by(name="bad-ttl")).first() is None


def test_create_key_default_name(auth_client):
    key = "sk_" + "b" * 32
    resp = auth_client.post(
        "/profile/keys",
        data=json.dumps({"key": key}),
        content_type="application/json",
    )
    assert resp.status_code == HTTPStatus.CREATED
    assert resp.get_json()["name"] == "Unnamed Key"


def test_create_key_records_creator(app, auth_client, test_user):
    key = "sk_" + "c" * 32
    resp = auth_client.post(
        "/profile/keys",
        data=json.dumps({"key": key}),
        content_type="application/json",
    )
    assert resp.status_code == HTTPStatus.CREATED
    with app.app_context():
        from sqlalchemy import select

        from lumen.extensions import db
        from lumen.models.api_key import APIKey
        from lumen.services.crypto import hash_api_key
        api_key = db.session.execute(select(APIKey).filter_by(key_hash=hash_api_key(key))).scalar_one()
        assert api_key.created_by_entity_id == test_user["id"]


@pytest.mark.parametrize("key", ["badkey", "sk_1", "sk_" + "a" * 31, "sk_" + "a" * 31 + "!"])
def test_create_key_invalid_key(auth_client, key):
    resp = auth_client.post(
        "/profile/keys",
        data=json.dumps({"key": key}),
        content_type="application/json",
    )
    assert resp.status_code == HTTPStatus.BAD_REQUEST


def test_create_key_missing_key(auth_client):
    resp = auth_client.post(
        "/profile/keys",
        data=json.dumps({}),
        content_type="application/json",
    )
    assert resp.status_code == HTTPStatus.BAD_REQUEST


def test_create_key_duplicate(auth_client):
    key = "sk_" + "c" * 32
    auth_client.post("/profile/keys", data=json.dumps({"key": key}), content_type="application/json")
    resp = auth_client.post("/profile/keys", data=json.dumps({"key": key}), content_type="application/json")
    assert resp.status_code == HTTPStatus.CONFLICT


def test_create_key_requires_login(client):
    resp = client.post("/profile/keys", data=json.dumps({"key": "sk_x"}), content_type="application/json", follow_redirects=False)
    assert resp.status_code == HTTPStatus.FOUND


# ---------------------------------------------------------------------------
# revoke_key
# ---------------------------------------------------------------------------

def test_revoke_key_success(app, auth_client, test_user):
    key = "sk_" + "d" * 32
    create_resp = auth_client.post(
        "/profile/keys",
        data=json.dumps({"name": "to revoke", "key": key}),
        content_type="application/json",
    )
    kid = create_resp.get_json()["id"]

    resp = auth_client.post(f"/profile/keys/{kid}/revoke")
    assert resp.status_code == HTTPStatus.NO_CONTENT


def _make_personal_key(app, entity_id, raw, revoked_at=None, revoked_by=None):
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.api_key import APIKey
        from lumen.services.crypto import hash_api_key
        ak = APIKey(
            entity_id=entity_id, created_by_entity_id=entity_id, name="usage key",
            key_hash=hash_api_key(raw), key_hint=f"{raw[:8]}...{raw[-4:]}", revoked_at=revoked_at,
            revoked_by_entity_id=revoked_by,
            requests=9, input_tokens=300, output_tokens=120, audio_seconds=3, cost=Decimal("2.250000"),
        )
        db.session.add(ak)
        db.session.commit()
        return ak.id


def _personal_key_state(app, kid):
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.api_key import APIKey
        k = db.session.get(APIKey, kid)
        assert k is not None
        return k.revoked_at, k.revoked_by_entity_id, k.requests, k.input_tokens, k.output_tokens, k.audio_seconds, k.cost


def test_revoke_key_sets_revoked_at(app, auth_client, test_user):
    kid = _make_personal_key(app, test_user["id"], "sk_" + "s" * 32)
    resp = auth_client.post(f"/profile/keys/{key_uuid(app, kid)}/revoke")
    assert resp.status_code == HTTPStatus.NO_CONTENT
    revoked_at, revoked_by, *counters = _personal_key_state(app, kid)
    assert abs(utcnow() - revoked_at) < timedelta(minutes=1)
    assert revoked_by == test_user["id"]
    assert counters == [9, 300, 120, 3, Decimal("2.250000")]


def test_revoke_revoked_key_is_noop(app, auth_client, test_user):
    kid = _make_personal_key(app, test_user["id"], "sk_" + "i" * 32, revoked_at=datetime(2026, 9, 2, 8, 0))
    before = _personal_key_state(app, kid)
    resp = auth_client.post(f"/profile/keys/{key_uuid(app, kid)}/revoke")
    assert resp.status_code == HTTPStatus.NO_CONTENT
    assert _personal_key_state(app, kid) == before


def test_profile_page_uses_revoke_wording(app, auth_client, test_user):
    _make_personal_key(app, test_user["id"], "sk_" + "w" * 32, revoked_at=datetime(2026, 9, 2, 8, 0))
    html = auth_client.get("/profile").get_data(as_text=True)
    assert "Show revoked keys" in html
    assert 'revoke-key-btn' in html and '>Revoke</button>' in html
    assert ">revoked</span>" in html and 'data-bs-title="Revoked ${' in html
    assert 'revoked_at: "2026-09-02T08:00:00Z"' in html
    assert "Show deleted keys" not in html
    assert "delete-key-btn" not in html and ">Delete</button>" not in html


def test_profile_badge_names_revoker(app, auth_client, test_user):
    kid = _make_personal_key(app, test_user["id"], "sk_" + "n" * 32)
    assert auth_client.post(f"/profile/keys/{key_uuid(app, kid)}/revoke").status_code == HTTPStatus.NO_CONTENT
    html = auth_client.get("/profile").get_data(as_text=True)
    assert re.search(r"id: \"" + key_uuid(app, kid) + r"\",.*?revoked_by: \"Test User\"", html, re.S)
    assert "${k.revoked_by ? ' by ' + escHtml(k.revoked_by) : ''}" in html


def test_profile_badge_without_revoker_has_no_name(app, auth_client, test_user):
    kid = _make_personal_key(app, test_user["id"], "sk_" + "m" * 32, revoked_at=datetime(2026, 9, 2, 8, 0))
    html = auth_client.get("/profile").get_data(as_text=True)
    row = re.search(r"\{\s*id: \"" + key_uuid(app, kid) + r"\",.*?\}", html, re.S)
    assert row is not None and "revoked_by: null" in row.group(0)


def test_repeat_revoke_keeps_first_revoker(app, auth_client, test_user, admin_user):
    kid = _make_personal_key(app, test_user["id"], "sk_" + "r" * 32,
                             revoked_at=datetime(2026, 9, 2, 8, 0), revoked_by=admin_user["id"])
    before = _personal_key_state(app, kid)
    assert auth_client.post(f"/profile/keys/{key_uuid(app, kid)}/revoke").status_code == HTTPStatus.NO_CONTENT
    assert _personal_key_state(app, kid) == before
    assert before[:2] == (datetime(2026, 9, 2, 8, 0), admin_user["id"])


def test_revoked_key_is_rejected(app, client, auth_client, test_user):
    raw = "sk_" + "z" * 32
    kid = _make_personal_key(app, test_user["id"], raw)
    headers = {"Authorization": f"Bearer {raw}"}
    assert client.get("/v1/models", headers=headers).status_code == HTTPStatus.OK
    resp = auth_client.post(f"/profile/keys/{key_uuid(app, kid)}/revoke")
    assert resp.status_code == HTTPStatus.NO_CONTENT
    assert client.get("/v1/models", headers=headers).status_code == HTTPStatus.UNAUTHORIZED


def test_revoke_key_forbidden(app, auth_client, admin_user):
    """Key owned by admin_user cannot be revoked by auth_client (test_user)."""
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.api_key import APIKey
        from lumen.services.crypto import hash_api_key
        raw = "sk_" + "e" * 32
        ak = APIKey(
            entity_id=admin_user["id"],
            name="admin key",
            key_hash=hash_api_key(raw),
            key_hint="sk_eeeee...eeee",
        )
        db.session.add(ak)
        db.session.commit()
        db.session.refresh(ak)
        kid = ak.id

    resp = auth_client.post(f"/profile/keys/{key_uuid(app, kid)}/revoke")
    assert resp.status_code == HTTPStatus.FORBIDDEN


def test_revoke_key_not_found(auth_client):
    resp = auth_client.post(f"/profile/keys/{UNKNOWN_UUID}/revoke")
    assert resp.status_code == HTTPStatus.NOT_FOUND


def test_key_routes_refuse_integer_ids(app, auth_client, test_user):
    """Keys are addressed by uuid only: the integer id of the caller's own key 404s."""
    kid = _make_personal_key(app, test_user["id"], "sk_" + "x" * 32)
    assert auth_client.post(f"/profile/keys/{kid}/revoke").status_code == HTTPStatus.NOT_FOUND
    assert auth_client.post(f"/profile/keys/{kid}/rotate", json={"key": "sk_" + "y" * 32}).status_code == HTTPStatus.NOT_FOUND
    assert auth_client.post(f"/profile/keys/{kid}/ttl", json={"ttl": 86400}).status_code == HTTPStatus.NOT_FOUND
    assert auth_client.delete(f"/profile/keys/{kid}").status_code == HTTPStatus.NOT_FOUND
    assert _personal_key_state(app, kid)[0] is None


def test_profile_page_shows_key_uuids_not_integer_ids(app, auth_client, test_user):
    kid = _make_personal_key(app, test_user["id"], "sk_" + "u" * 32)
    html = auth_client.get("/profile").get_data(as_text=True)
    assert f'id: "{key_uuid(app, kid)}",' in html
    assert not re.search(r"\bid: \d+,", html)


def test_revoke_key_requires_login(client):
    resp = client.post(f"/profile/keys/{UNKNOWN_UUID}/revoke", follow_redirects=False)
    assert resp.status_code == HTTPStatus.FOUND


def test_old_delete_key_url_returns_405(app, auth_client, test_user):
    kid = _make_personal_key(app, test_user["id"], "sk_" + "q" * 32)
    resp = auth_client.delete(f"/profile/keys/{key_uuid(app, kid)}")
    assert resp.status_code == HTTPStatus.METHOD_NOT_ALLOWED
    assert _personal_key_state(app, kid)[0] is None


def test_old_delete_key_url_requires_login(client):
    resp = client.delete(f"/profile/keys/{UNKNOWN_UUID}", follow_redirects=False)
    assert resp.status_code == HTTPStatus.FOUND


# ---------------------------------------------------------------------------
# rotate_key
# ---------------------------------------------------------------------------

def _seed_key_with_usage(app, entity_id, raw, revoked_at=None, expires_at=None):
    """Insert a key with non-zero usage counters; return its id."""
    from lumen.extensions import db
    from lumen.models.api_key import APIKey
    from lumen.services.crypto import hash_api_key
    with app.app_context():
        ak = APIKey(
            entity_id=entity_id, created_by_entity_id=entity_id, name="rotating",
            key_hash=hash_api_key(raw), key_hint=f"{raw[:7]}...{raw[-4:]}", revoked_at=revoked_at,
            requests=5, input_tokens=100, output_tokens=40, audio_seconds=7,
            cost=Decimal("1.500000"), last_used_at=datetime(2026, 9, 1, 12, 0),
            created_at=datetime(2026, 8, 1, 9, 0), expires_at=expires_at,
        )
        db.session.add(ak)
        db.session.commit()
        return ak.id


def _key_snapshot(app, kid):
    from lumen.extensions import db
    from lumen.models.api_key import APIKey
    with app.app_context():
        ak = db.session.get(APIKey, kid)
        return {c: getattr(ak, c) for c in (
            "requests", "input_tokens", "output_tokens", "audio_seconds", "cost",
            "last_used_at", "name", "created_at", "created_by_entity_id", "entity_id", "revoked_at",
            "key_hash", "key_hint", "expires_at", "revoked_by_entity_id",
        )}


def test_rotate_key_swaps_secret_and_keeps_stats(app, client, auth_client, test_user):
    old, new = "sk_" + "r" * 32, "sk_" + "n" * 32
    kid = _seed_key_with_usage(app, test_user["id"], old)
    before = _key_snapshot(app, kid)

    resp = auth_client.post(f"/profile/keys/{key_uuid(app, kid)}/rotate", json={"key": new})
    assert resp.status_code == HTTPStatus.OK
    assert resp.get_json() == {"id": key_uuid(app, kid), "name": "rotating", "key": new}

    after = _key_snapshot(app, kid)
    old_hash, new_hash = before.pop("key_hash"), after.pop("key_hash")
    new_hint = after.pop("key_hint")
    before.pop("key_hint")
    assert new_hash != old_hash
    assert new_hint == f"{new[:7]}...{new[-4:]}"
    assert after == before

    assert client.get("/v1/usage", headers={"Authorization": f"Bearer {old}"}).status_code == HTTPStatus.UNAUTHORIZED
    usage = client.get("/v1/usage", headers={"Authorization": f"Bearer {new}"})
    assert usage.status_code == HTTPStatus.OK
    assert usage.get_json()["requests"] == 5


def test_rotate_key_forbidden_for_other_user(app, auth_client, admin_user):
    kid = _seed_key_with_usage(app, admin_user["id"], "sk_" + "o" * 32)
    resp = auth_client.post(f"/profile/keys/{key_uuid(app, kid)}/rotate", json={"key": "sk_" + "p" * 32})
    assert resp.status_code == HTTPStatus.FORBIDDEN


def test_rotate_keeps_expires_at(app, auth_client, test_user):
    expires_at = utcnow() + timedelta(days=3)
    kid = _seed_key_with_usage(app, test_user["id"], "sk_" + "e" * 32, expires_at=expires_at)
    resp = auth_client.post(f"/profile/keys/{key_uuid(app, kid)}/rotate", json={"key": "sk_" + "f" * 32})
    assert resp.status_code == HTTPStatus.OK
    assert _key_snapshot(app, kid)["expires_at"] == expires_at


def test_rotate_overdue_key_returns_409_and_revokes(app, auth_client, test_user):
    expires_at = utcnow() - timedelta(minutes=1)
    kid = _seed_key_with_usage(app, test_user["id"], "sk_" + "g" * 32, expires_at=expires_at)
    resp = auth_client.post(f"/profile/keys/{key_uuid(app, kid)}/rotate", json={"key": "sk_" + "h" * 32})
    assert resp.status_code == HTTPStatus.CONFLICT
    assert resp.get_json()["error"] == "Key is revoked"
    after = _key_snapshot(app, kid)
    assert (after["revoked_at"], after["revoked_by_entity_id"]) == (expires_at, None)
    assert after["key_hint"] == "sk_gggg...gggg"  # the secret was not swapped


def test_rotate_revoked_key_returns_409(app, auth_client, test_user):
    kid = _seed_key_with_usage(app, test_user["id"], "sk_" + "i" * 32, revoked_at=datetime(2026, 9, 2, 8, 0))
    resp = auth_client.post(f"/profile/keys/{key_uuid(app, kid)}/rotate", json={"key": "sk_" + "j" * 32})
    assert resp.status_code == HTTPStatus.CONFLICT
    assert resp.get_json()["error"] == "Key is revoked"


@pytest.mark.parametrize("payload", [
    {}, {"key": ""}, {"key": "badkey"}, {"key": "sk_1"}, {"key": "sk_" + "w" * 31}, {"key": 123}, {"key": ["sk_" + "v" * 32]}, ["sk_" + "v" * 32],
])
def test_rotate_key_invalid_key_returns_400(app, auth_client, test_user, payload):
    kid = _seed_key_with_usage(app, test_user["id"], "sk_" + "v" * 32)
    resp = auth_client.post(f"/profile/keys/{key_uuid(app, kid)}/rotate", json=payload)
    assert resp.status_code == HTTPStatus.BAD_REQUEST


def test_rotate_key_duplicate_returns_409(app, auth_client, test_user):
    kid = _seed_key_with_usage(app, test_user["id"], "sk_" + "w" * 32)
    taken = "sk_" + "x" * 32
    auth_client.post("/profile/keys", json={"key": taken})
    resp = auth_client.post(f"/profile/keys/{key_uuid(app, kid)}/rotate", json={"key": taken})
    assert resp.status_code == HTTPStatus.CONFLICT
    resp = auth_client.post(f"/profile/keys/{key_uuid(app, kid)}/rotate", json={"key": "sk_" + "w" * 32})
    assert resp.status_code == HTTPStatus.CONFLICT


def test_rotate_key_concurrent_duplicate_returns_409(app, auth_client, test_user, monkeypatch):
    """A secret committed by another request after the duplicate check yields 409, not 500."""
    from lumen.blueprints.profile import routes as profile_routes
    from lumen.services.crypto import hash_api_key
    old, raced = "sk_" + "q" * 32, "sk_" + "k" * 32
    kid = _seed_key_with_usage(app, test_user["id"], old)
    auth_client.post("/profile/keys", json={"key": raced})
    # Skip the pre-check so the unique constraint on key_hash is what catches the duplicate.
    monkeypatch.setattr(profile_routes, "_new_key_fields",
                        lambda key, key_type="normal": ({"key_hash": hash_api_key(key), "key_hint": "sk_kkkk...kkkk"}, None))

    resp = auth_client.post(f"/profile/keys/{key_uuid(app, kid)}/rotate", json={"key": raced})
    assert resp.status_code == HTTPStatus.CONFLICT
    assert _key_snapshot(app, kid)["key_hint"] == f"{old[:7]}...{old[-4:]}"


def test_rotate_key_not_found(auth_client):
    resp = auth_client.post(f"/profile/keys/{UNKNOWN_UUID}/rotate", json={"key": "sk_" + "y" * 32})
    assert resp.status_code == HTTPStatus.NOT_FOUND


def test_rotate_key_requires_login(client):
    resp = client.post(f"/profile/keys/{UNKNOWN_UUID}/rotate", json={"key": "sk_" + "z" * 32}, follow_redirects=False)
    assert resp.status_code == HTTPStatus.FOUND


# ---------------------------------------------------------------------------
# edit_key_ttl
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("cap, ttl", [
    (30 * 86400, 7 * 86400),     # below the cap
    (30 * 86400, 30 * 86400),    # at the cap
    (0, 365 * 86400),            # no cap
    (0, 0),                      # no cap: never allowed
])
def test_edit_key_ttl_counts_from_now(app, auth_client, test_user, restore_config, cap, ttl):
    app.config["KEY_TTL"] = cap
    # An old key close to expiry: the new expiry is counted from the edit, not created_at.
    kid = _seed_key_with_usage(app, test_user["id"], "sk_" + "a" * 32, expires_at=utcnow() + timedelta(hours=1))
    before = _key_snapshot(app, kid)

    resp = auth_client.post(f"/profile/keys/{key_uuid(app, kid)}/ttl", json={"ttl": ttl})
    assert resp.status_code == HTTPStatus.OK

    after = _key_snapshot(app, kid)
    expires_at = after.pop("expires_at")
    before.pop("expires_at")
    assert after == before  # nothing but the expiry changes
    if ttl:
        assert abs(expires_at - (utcnow() + timedelta(seconds=ttl))) < timedelta(minutes=1)
        assert resp.get_json() == {"id": key_uuid(app, kid), "name": "rotating", "expires_at": expires_at.strftime("%Y-%m-%dT%H:%M:%SZ")}
    else:
        assert expires_at is None
        assert resp.get_json() == {"id": key_uuid(app, kid), "name": "rotating", "expires_at": None}


@pytest.mark.parametrize("cap, payload", [
    (30 * 86400, {"ttl": 30 * 86400 + 1}),  # above the cap
    (30 * 86400, {"ttl": 0}),               # never while the cap is above 0
    (30 * 86400, {"ttl": "86400"}),
    (30 * 86400, {"ttl": True}),
    (30 * 86400, {}),
    (30 * 86400, {"ttl": None}),
    (30 * 86400, [86400]),
])
def test_edit_key_ttl_invalid_returns_400(app, auth_client, test_user, restore_config, cap, payload):
    app.config["KEY_TTL"] = cap
    expires_at = utcnow() + timedelta(days=3)
    kid = _seed_key_with_usage(app, test_user["id"], "sk_" + "b" * 32, expires_at=expires_at)
    resp = auth_client.post(f"/profile/keys/{key_uuid(app, kid)}/ttl", json=payload)
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert "ttl" in resp.get_json()["error"]
    assert _key_snapshot(app, kid)["expires_at"] == expires_at


def test_edit_key_ttl_checks_cap_at_edit_time(app, auth_client, test_user, restore_config):
    app.config["KEY_TTL"] = 0
    kid = _seed_key_with_usage(app, test_user["id"], "sk_" + "c" * 32)  # created under no cap: never expires
    app.config["KEY_TTL"] = 7 * 86400
    assert auth_client.post(f"/profile/keys/{key_uuid(app, kid)}/ttl", json={"ttl": 30 * 86400}).status_code == HTTPStatus.BAD_REQUEST
    assert auth_client.post(f"/profile/keys/{key_uuid(app, kid)}/ttl", json={"ttl": 0}).status_code == HTTPStatus.BAD_REQUEST
    assert _key_snapshot(app, kid)["expires_at"] is None


def test_edit_key_ttl_overdue_key_returns_409_and_revokes(app, auth_client, test_user):
    expires_at = utcnow() - timedelta(minutes=1)
    kid = _seed_key_with_usage(app, test_user["id"], "sk_" + "d" * 32, expires_at=expires_at)
    resp = auth_client.post(f"/profile/keys/{key_uuid(app, kid)}/ttl", json={"ttl": 86400})
    assert resp.status_code == HTTPStatus.CONFLICT
    assert resp.get_json()["error"] == "Key is revoked"
    after = _key_snapshot(app, kid)
    assert (after["revoked_at"], after["revoked_by_entity_id"], after["expires_at"]) == (expires_at, None, expires_at)


def test_edit_key_ttl_revoked_key_returns_409(app, auth_client, test_user):
    kid = _seed_key_with_usage(app, test_user["id"], "sk_" + "e" * 32, revoked_at=datetime(2026, 9, 2, 8, 0))
    resp = auth_client.post(f"/profile/keys/{key_uuid(app, kid)}/ttl", json={"ttl": 86400})
    assert resp.status_code == HTTPStatus.CONFLICT
    assert _key_snapshot(app, kid)["expires_at"] is None


def test_edit_key_ttl_concurrent_revoke_returns_409(app, auth_client, test_user, monkeypatch):
    """A revoke that commits after the liveness check wins over the edit."""
    from lumen.blueprints.profile import routes as profile_routes
    from lumen.extensions import db
    from lumen.models.api_key import APIKey
    kid = _seed_key_with_usage(app, test_user["id"], "sk_" + "f" * 32)
    real_resolve = profile_routes.resolve_key_ttl

    def resolve_then_revoke(requested, key_type="normal"):
        db.session.execute(APIKey.__table__.update().where(APIKey.id == kid).values(revoked_at=utcnow()))
        return real_resolve(requested, key_type)

    monkeypatch.setattr(profile_routes, "resolve_key_ttl", resolve_then_revoke)
    resp = auth_client.post(f"/profile/keys/{key_uuid(app, kid)}/ttl", json={"ttl": 86400})
    assert resp.status_code == HTTPStatus.CONFLICT
    assert _key_snapshot(app, kid)["expires_at"] is None


def test_edit_key_ttl_oauth_minted_key(app, auth_client, test_user):
    from lumen.extensions import db
    from lumen.models.api_key import APIKey
    kid = _seed_key_with_usage(app, test_user["id"], "sk_" + "g" * 32)
    with app.app_context():
        db.session.get(APIKey, kid).client_id = "opencode"
        db.session.commit()
    resp = auth_client.post(f"/profile/keys/{key_uuid(app, kid)}/ttl", json={"ttl": 86400})
    assert resp.status_code == HTTPStatus.OK
    assert _key_snapshot(app, kid)["expires_at"] is not None


def test_edit_key_ttl_forbidden_for_other_user(app, auth_client, admin_user):
    kid = _seed_key_with_usage(app, admin_user["id"], "sk_" + "h" * 32)
    resp = auth_client.post(f"/profile/keys/{key_uuid(app, kid)}/ttl", json={"ttl": 86400})
    assert resp.status_code == HTTPStatus.FORBIDDEN
    assert _key_snapshot(app, kid)["expires_at"] is None


def test_edit_key_ttl_not_found(auth_client):
    assert auth_client.post(f"/profile/keys/{UNKNOWN_UUID}/ttl", json={"ttl": 86400}).status_code == HTTPStatus.NOT_FOUND


def test_edit_key_ttl_requires_login(client):
    resp = client.post(f"/profile/keys/{UNKNOWN_UUID}/ttl", json={"ttl": 86400}, follow_redirects=False)
    assert resp.status_code == HTTPStatus.FOUND


# ---------------------------------------------------------------------------
# user_consent
# ---------------------------------------------------------------------------

def _make_needs_ack_model(app, entity_id, model_name="ack-model"):
    """Create a public needs_ack model (visible to the entity)."""
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.model_config import ModelConfig
        mc = ModelConfig(
            model_name=model_name,
            input_cost_per_million=1.0,
            output_cost_per_million=2.0,
            needs_ack=True,
        )
        db.session.add(mc)
        db.session.commit()
        db.session.refresh(mc)
        return {"id": mc.id, "model_name": mc.model_name}


def test_user_consent_requires_login(client):
    resp = client.post("/profile/consent/some-model", follow_redirects=False)
    assert resp.status_code == HTTPStatus.FOUND


def test_user_consent_model_not_found(auth_client):
    resp = auth_client.post("/profile/consent/nonexistent-model-xyz")
    assert resp.status_code == HTTPStatus.NOT_FOUND


def test_user_consent_no_ack_required(app, auth_client, test_model):
    """Posting consent for a model with no acknowledgement requirement returns 400."""
    resp = auth_client.post(f"/profile/consent/{test_model['model_name']}")
    assert resp.status_code == HTTPStatus.BAD_REQUEST


def test_user_consent_blocked_model_matches_not_found(app, auth_client, test_model):
    from tests.conftest import set_model_owner

    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity import Entity

        owner = Entity(
            entity_type="user", email="model-owner@example.com", name="Model Owner", active=True
        )
        db.session.add(owner)
        db.session.commit()
        set_model_owner(test_model["id"], owner.id)

    blocked = auth_client.post(f"/profile/consent/{test_model['model_name']}")
    unknown = auth_client.post("/profile/consent/nonexistent-model-xyz")
    assert blocked.status_code == unknown.status_code == HTTPStatus.NOT_FOUND
    assert blocked.data == unknown.data


def test_user_consent_success(app, auth_client, test_user):
    """Posting consent for a needs_ack model records it and returns 200."""
    gm = _make_needs_ack_model(app, test_user["id"])
    resp = auth_client.post(f"/profile/consent/{gm['model_name']}")
    assert resp.status_code == HTTPStatus.OK
    assert resp.get_json()["ok"] is True

    # Verify consent was persisted
    with app.app_context():
        from lumen.services.llm import has_model_consent
        assert has_model_consent(test_user["id"], gm["id"])


def test_user_consent_idempotent(app, auth_client, test_user):
    """Posting consent twice is idempotent — second call still returns 200."""
    gm = _make_needs_ack_model(app, test_user["id"], model_name="ack-model-2")
    auth_client.post(f"/profile/consent/{gm['model_name']}")
    resp = auth_client.post(f"/profile/consent/{gm['model_name']}")
    assert resp.status_code == HTTPStatus.OK


# ---------------------------------------------------------------------------
# Hidden model metadata
# ---------------------------------------------------------------------------

def test_profile_page_hides_inactive_model(app, auth_client):
    """Inactive model metadata is absent from the profile page."""
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.model_config import ModelConfig
        mc = ModelConfig(
            model_name="inactive-model",
            input_cost_per_million=1.0,
            output_cost_per_million=2.0,
            disabled=True,
        )
        db.session.add(mc)
        db.session.commit()

    resp = auth_client.get("/profile")
    assert resp.status_code == HTTPStatus.OK
    assert b"inactive-model" not in resp.data


# ---------------------------------------------------------------------------
# Coin pool (EntityLimit with positive balance)
# ---------------------------------------------------------------------------

def test_profile_page_with_coin_pool(app, auth_client, test_user):
    """Profile page renders the entity's coin pool limit and balance."""
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity_balance import EntityBalance
        from lumen.models.entity_limit import EntityLimit
        from lumen.timeutils import utcnow
        db.session.add(EntityLimit(
            entity_id=test_user["id"],
            max_coins=100,
            refresh_coins=10,
            starting_coins=50,
        ))
        db.session.add(EntityBalance(
            entity_id=test_user["id"],
            coins_left=45,
            last_refill_at=utcnow(),
        ))
        db.session.commit()

    resp = auth_client.get("/profile")
    assert resp.status_code == HTTPStatus.OK
    html = resp.data.decode()
    assert "45" in html and "100" in html


def _set_coin_pool(entity_id, refresh_coins, last_refill_at):
    from lumen.extensions import db
    from lumen.models.entity_balance import EntityBalance
    from lumen.models.entity_limit import EntityLimit
    db.session.add(EntityLimit(
        entity_id=entity_id,
        max_coins=100,
        refresh_coins=refresh_coins,
        starting_coins=50,
    ))
    db.session.add(EntityBalance(
        entity_id=entity_id,
        coins_left=12.5,
        last_refill_at=last_refill_at,
    ))
    db.session.commit()


def test_build_coin_pool_zero_refresh_has_no_next_refill(app, test_user):
    """A pool with a refresh rate of 0 never refills, so it reports no next refill."""
    from lumen.blueprints.profile.routes import _build_coin_pool
    with app.app_context():
        _set_coin_pool(test_user["id"], refresh_coins=0, last_refill_at=datetime(2024, 11, 22, 17, 0))
        pool = _build_coin_pool(test_user["id"])
    assert pool["coins_per_hour"] == 0
    assert pool["next_refill"] is None


def test_build_coin_pool_next_refill_is_an_hour_after_last_refill(app, test_user):
    """A refilling pool reports its next refill one hour after the last one."""
    from lumen.blueprints.profile.routes import _build_coin_pool
    last_refill_at = datetime(2024, 11, 22, 17, 0)
    with app.app_context():
        _set_coin_pool(test_user["id"], refresh_coins=10, last_refill_at=last_refill_at)
        pool = _build_coin_pool(test_user["id"])
    assert pool["coins_per_hour"] == 10
    assert pool["next_refill"] == last_refill_at + timedelta(hours=1)


# ---------------------------------------------------------------------------
# Hidden models with past usage
# ---------------------------------------------------------------------------

def test_profile_page_hides_inactive_model_with_past_usage(app, auth_client, test_user):
    """Past usage does not expose metadata for a model that is now inactive."""
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.model_config import ModelConfig
        from lumen.models.model_stat import ModelStat
        from lumen.timeutils import utcnow
        mc = ModelConfig(
            model_name="retired-model",
            input_cost_per_million=1.0,
            output_cost_per_million=2.0,
            disabled=True,
        )
        db.session.add(mc)
        db.session.flush()
        db.session.add(ModelStat(
            entity_id=test_user["id"],
            model_config_id=mc.id,
            source="api",
            requests=5,
            input_tokens=100,
            output_tokens=200,
            cost=0.01,
            last_used_at=utcnow(),
        ))
        db.session.commit()

    resp = auth_client.get("/profile")
    assert resp.status_code == HTTPStatus.OK
    assert b"retired-model" not in resp.data


def test_profile_chat_last_used_is_the_most_recent_chat_row(app, auth_client, test_user, test_model):
    """The chat Last Used is the latest chat row's last_used_at, never the earliest or an api row's."""
    from lumen.extensions import db
    from lumen.models.model_config import ModelConfig
    from lumen.models.model_stat import ModelStat
    from tests.routes.test_stats_after_cutover import _rendered

    older = datetime(2026, 9, 1, 12, 0)
    newer = datetime(2026, 10, 1, 12, 0)
    later_api = datetime(2026, 11, 1, 12, 0)
    with app.app_context():
        # A second model, because (entity, model, source) is unique.
        second = ModelConfig(model_name="second-model", input_cost_per_million=1.0, output_cost_per_million=2.0)
        db.session.add(second)
        db.session.flush()
        # The newer row goes in first, so neither insertion order nor the first row gives the answer.
        db.session.add(ModelStat(
            entity_id=test_user["id"], model_config_id=second.id, source="chat",
            requests=3, input_tokens=30, output_tokens=60, cost=0.03, last_used_at=newer,
        ))
        db.session.add(ModelStat(
            entity_id=test_user["id"], model_config_id=test_model["id"], source="chat",
            requests=2, input_tokens=20, output_tokens=40, cost=0.02, last_used_at=older,
        ))
        # An api row used even later stays out of the chat aggregate.
        db.session.add(ModelStat(
            entity_id=test_user["id"], model_config_id=test_model["id"], source="api",
            requests=7, input_tokens=70, output_tokens=140, cost=0.07, last_used_at=later_api,
        ))
        db.session.commit()

    with _rendered(app) as contexts:
        assert auth_client.get("/profile").status_code == HTTPStatus.OK
    chat_agg = contexts[0]["chat_agg"]
    assert chat_agg[0] == 5
    assert chat_agg[4] == newer


def test_profile_model_last_used_is_the_most_recent_row(app, auth_client, test_user, test_model):
    """A model's Last Used is the latest of its rows across sources, never the earliest."""
    from lumen.extensions import db
    from lumen.models.model_stat import ModelStat
    from tests.routes.test_stats_after_cutover import _rendered

    older = datetime(2026, 9, 1, 12, 0)
    newer = datetime(2026, 10, 1, 12, 0)
    with app.app_context():
        # The newer row goes in first, so neither insertion order nor the first row gives the answer.
        db.session.add(ModelStat(
            entity_id=test_user["id"], model_config_id=test_model["id"], source="api",
            requests=4, input_tokens=40, output_tokens=80, cost=0.04, last_used_at=newer,
        ))
        db.session.add(ModelStat(
            entity_id=test_user["id"], model_config_id=test_model["id"], source="chat",
            requests=2, input_tokens=20, output_tokens=40, cost=0.02, last_used_at=older,
        ))
        db.session.commit()

    with _rendered(app) as contexts:
        assert auth_client.get("/profile").status_code == HTTPStatus.OK
    usage = {m["model_name"]: m for m in contexts[0]["model_usage"]}
    row = usage[test_model["model_name"]]
    assert row["requests"] == 6
    assert row["last_used_at"] == newer


def test_profile_page_hides_blocked_model(app, auth_client, test_model):
    from tests.conftest import set_model_owner

    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity import Entity

        owner = Entity(entity_type="user", email="private-owner@example.com", name="Private Owner", active=True)
        db.session.add(owner)
        db.session.commit()
        set_model_owner(test_model["id"], owner.id)

    resp = auth_client.get("/profile")
    assert resp.status_code == HTTPStatus.OK
    assert test_model["model_name"].encode() not in resp.data


def test_profile_page_shows_needs_ack_model(app, auth_client, test_user):
    model = _make_needs_ack_model(app, test_user["id"], model_name="profile-needs-ack")

    resp = auth_client.get("/profile")
    assert resp.status_code == HTTPStatus.OK
    assert model["model_name"].encode() in resp.data


# ---------------------------------------------------------------------------
# Projects (clients) section
# ---------------------------------------------------------------------------

def _make_managed_project(app, user_id, name="managed-svc"):
    """Create an active project entity owned (and so managed) by user_id; return its uuid."""
    with app.app_context():
        from tests.conftest import make_project
        return make_project(name, owner_id=user_id, initials="MS").uuid


def test_profile_projects_section_hidden_when_none(auth_client):
    """No managed projects → the Projects section is not rendered."""
    resp = auth_client.get("/profile")
    assert resp.status_code == HTTPStatus.OK
    body = resp.get_data(as_text=True)
    assert 'id="project-table"' not in body
    assert 'id="project-search"' not in body


def test_profile_projects_section_shows_managed_project(app, auth_client, test_user):
    """A managed project appears in the Projects section of the user's profile."""
    _make_managed_project(app, test_user["id"], name="my-client-svc")
    resp = auth_client.get("/profile")
    assert resp.status_code == HTTPStatus.OK
    body = resp.get_data(as_text=True)
    # Section scaffolding present
    assert 'id="project-table"' in body
    assert 'id="project-search"' in body
    # Project name is emitted into the JS rows
    assert "my-client-svc" in body


def test_profile_projects_section_includes_inactive(app, auth_client, test_user):
    """An inactive managed project is still shown so the manager can reach and re-enable it."""
    with app.app_context():
        from tests.conftest import make_project
        make_project("inactive-client", owner_id=test_user["id"], initials="IC", active=False)

    resp = auth_client.get("/profile")
    assert resp.status_code == HTTPStatus.OK
    body = resp.get_data(as_text=True)
    assert 'id="project-table"' in body
    assert "inactive-client" in body


def test_profile_key_table_has_rotate_button(auth_client):
    html = auth_client.get("/profile").get_data(as_text=True)
    assert 'class="btn btn-sm btn-outline-secondary rotate-key-btn"' in html
    assert 'aria-label="Rotate key ${escHtml(k.name)}"' in html
    assert 'id="rotatedKeyModal"' in html
    assert "js/key-rotate.js" in html


def test_admin_user_profile_has_no_rotate(admin_client, test_user):
    """The admin view of another user's profile stays read-only: no rotate flow is loaded."""
    resp = admin_client.get(f"/admin/users/{test_user['uuid']}/profile")
    assert resp.status_code == HTTPStatus.OK
    html = resp.get_data(as_text=True)
    assert 'id="rotatedKeyModal"' not in html
    assert "js/key-rotate.js" not in html


def test_admin_user_profile_shows_projects_section(app, admin_client, test_user):
    """Admin viewing another user's profile also sees that user's Projects section."""
    _make_managed_project(app, test_user["id"], name="user-client")
    resp = admin_client.get(f"/admin/users/{test_user['uuid']}/profile")
    assert resp.status_code == HTTPStatus.OK
    body = resp.get_data(as_text=True)
    assert 'id="project-table"' in body
    assert "user-client" in body


def test_profile_projects_zero_usage_renders_zero_not_dash(app, auth_client, test_user):
    """A project with no usage shows 0, not — (matches the Keys table behavior)."""
    _make_managed_project(app, test_user["id"], name="zero-usage-svc")
    resp = auth_client.get("/profile")
    assert resp.status_code == HTTPStatus.OK
    body = resp.get_data(as_text=True)
    # The JS row data for a zero-usage project must carry 0, not null/undefined.
    assert "zero-usage-svc" in body
    assert "requests: 0" in body
    assert "tokens: 0" in body
    # The falsy-zero ternary that rendered 0 as — must be absent.
    assert "p.requests ?" not in body
    assert "p.tokens ?" not in body


# ---------------------------------------------------------------------------
# profile tabs
# ---------------------------------------------------------------------------


def test_profile_page_renders_tabs(auth_client):
    """Profile sections are grouped into tabs; Projects tab absent without projects."""
    resp = auth_client.get("/profile")
    assert resp.status_code == HTTPStatus.OK
    body = resp.get_data(as_text=True)
    assert 'id="profile-tabs"' in body
    assert 'id="tab-chat"' in body
    assert 'id="tab-models"' in body
    assert 'id="tab-projects"' not in body
    assert 'id="pane-chat"' in body
    assert 'id="pane-models"' in body


def test_profile_page_projects_tab_with_project(app, auth_client, test_user):
    """A managed project adds the Projects tab and its pane."""
    _make_managed_project(app, test_user["id"], name="tabbed-client")
    resp = auth_client.get("/profile")
    assert resp.status_code == HTTPStatus.OK
    body = resp.get_data(as_text=True)
    assert 'id="tab-projects"' in body
    assert 'id="pane-projects"' in body


def test_admin_user_profile_renders_tabs(admin_client, test_user):
    """Admin read-only profile view uses the same tab layout."""
    resp = admin_client.get(f"/admin/users/{test_user['uuid']}/profile")
    assert resp.status_code == HTTPStatus.OK
    body = resp.get_data(as_text=True)
    assert 'id="profile-tabs"' in body
    assert 'id="tab-chat"' in body
    assert 'id="tab-models"' in body


# ---------------------------------------------------------------------------
# set_admin_mode / admin mode gating
# ---------------------------------------------------------------------------

def test_admin_mode_off_by_default(app, admin_client_no_mode):
    """Eligible admin without admin mode is a normal user: no /admin access, no admin nav."""
    resp = admin_client_no_mode.get("/admin/users")
    assert resp.status_code == HTTPStatus.FORBIDDEN
    page = admin_client_no_mode.get("/profile")
    assert page.status_code == HTTPStatus.OK
    assert "/admin/users" not in page.get_data(as_text=True)


def test_admin_mode_toggle_grants_and_revokes_access(app, admin_client_no_mode):
    # Prime the session _nav cache with is_admin False.
    admin_client_no_mode.get("/profile")

    resp = admin_client_no_mode.post("/profile/settings/admin-mode", json={"enabled": True})
    assert resp.status_code == HTTPStatus.OK
    assert resp.get_json()["admin_mode"] is True

    assert admin_client_no_mode.get("/admin/users").status_code == HTTPStatus.OK
    page = admin_client_no_mode.get("/profile")
    assert "/admin/users" in page.get_data(as_text=True)

    resp = admin_client_no_mode.post("/profile/settings/admin-mode", json={"enabled": False})
    assert resp.status_code == HTTPStatus.OK
    assert admin_client_no_mode.get("/admin/users").status_code == HTTPStatus.FORBIDDEN
    page = admin_client_no_mode.get("/profile")
    assert "/admin/users" not in page.get_data(as_text=True)


def test_admin_mode_forbidden_for_non_admin(auth_client):
    resp = auth_client.post("/profile/settings/admin-mode", json={"enabled": True})
    assert resp.status_code == HTTPStatus.FORBIDDEN
    assert auth_client.get("/admin/users").status_code == HTTPStatus.FORBIDDEN


@pytest.mark.parametrize("payload", [{}, {"enabled": "yes"}, {"enabled": 1}])
def test_admin_mode_bad_payload(admin_client_no_mode, payload):
    resp = admin_client_no_mode.post("/profile/settings/admin-mode", json=payload)
    assert resp.status_code == HTTPStatus.BAD_REQUEST


def test_admin_mode_requires_login(client):
    resp = client.post("/profile/settings/admin-mode", json={"enabled": True}, follow_redirects=False)
    assert resp.status_code == HTTPStatus.FOUND


def test_admin_mode_toggle_shown_for_eligible_admin(admin_client_no_mode):
    body = admin_client_no_mode.get("/profile").get_data(as_text=True)
    assert 'id="admin-mode-toggle"' in body


def test_admin_mode_toggle_hidden_for_regular_user(auth_client):
    body = auth_client.get("/profile").get_data(as_text=True)
    assert 'id="admin-mode-toggle"' not in body


def test_admin_mode_toggle_absent_on_admin_view_of_other_user(admin_client, test_user):
    body = admin_client.get(f"/admin/users/{test_user['uuid']}/profile").get_data(as_text=True)
    assert 'id="admin-mode-toggle"' not in body


def _user_memberships(body):
    """Return the USER_MEMBERSHIPS value the Edit User dialog's script is rendered with."""
    m = re.search(r"const USER_MEMBERSHIPS = (.*?);", body)
    assert m, "no USER_MEMBERSHIPS in the page"
    return json.loads(m.group(1))


def test_profile_admin_without_groups_renders_empty_memberships(admin_client):
    resp = admin_client.get("/profile")
    assert resp.status_code == HTTPStatus.OK
    body = resp.get_data(as_text=True)
    assert 'id="editUserModal"' in body
    assert _user_memberships(body) == []


def test_profile_admin_with_group_renders_memberships(app, admin_client, admin_user):
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.group import Group
        from lumen.models.group_member import GroupMember
        group = Group(name="admin-group")
        db.session.add(group)
        db.session.flush()
        db.session.add(GroupMember(group_id=group.id, entity_id=admin_user["id"]))
        db.session.commit()
        group_uuid = str(group.uuid)
    resp = admin_client.get("/profile")
    assert resp.status_code == HTTPStatus.OK
    assert _user_memberships(resp.get_data(as_text=True)) == [
        {"id": group_uuid, "name": "admin-group", "auto_join": False, "is_owner": False}
    ]


def test_admin_view_of_user_without_groups_renders_empty_memberships(admin_client, test_user):
    resp = admin_client.get(f"/admin/users/{test_user['uuid']}/profile")
    assert resp.status_code == HTTPStatus.OK
    body = resp.get_data(as_text=True)
    assert 'id="editUserModal"' in body
    assert _user_memberships(body) == []


def test_admin_view_of_user_with_group_renders_memberships(app, admin_client, test_user):
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.group import Group
        from lumen.models.group_member import GroupMember
        group = Group(name="user-group")
        db.session.add(group)
        db.session.flush()
        db.session.add(GroupMember(group_id=group.id, entity_id=test_user["id"]))
        db.session.commit()
        group_uuid = str(group.uuid)
    resp = admin_client.get(f"/admin/users/{test_user['uuid']}/profile")
    assert resp.status_code == HTTPStatus.OK
    assert _user_memberships(resp.get_data(as_text=True)) == [
        {"id": group_uuid, "name": "user-group", "auto_join": False, "is_owner": False}
    ]


# ---------------------------------------------------------------------------
# purge_conversations / set_store_conversations
# ---------------------------------------------------------------------------

def _make_conversation(app, entity_id, title="Chat"):
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.conversation import Conversation
        from lumen.models.message import Message
        conv = Conversation(entity_id=entity_id, title=title, model="test-model")
        db.session.add(conv)
        db.session.flush()
        db.session.add(Message(conversation_id=conv.id, role="user", content="hello"))
        db.session.commit()
        return conv.id


def _conversation_and_message_counts(app, entity_id):
    with app.app_context():
        from sqlalchemy import func, select

        from lumen.extensions import db
        from lumen.models.conversation import Conversation
        from lumen.models.message import Message
        convs = db.session.scalar(
            select(func.count(Conversation.id)).where(Conversation.entity_id == entity_id)
        )
        msgs = db.session.scalar(
            select(func.count(Message.id))
            .join(Conversation, Message.conversation_id == Conversation.id)
            .where(Conversation.entity_id == entity_id)
        )
        return convs, msgs


def test_purge_conversations_requires_login(client):
    resp = client.delete("/profile/conversations", follow_redirects=False)
    assert resp.status_code == HTTPStatus.FOUND


def test_purge_conversations_deletes_all_own(app, auth_client, test_user):
    _make_conversation(app, test_user["id"], title="One")
    _make_conversation(app, test_user["id"], title="Two")
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity_stat import EntityStat
        db.session.add(EntityStat(entity_id=test_user["id"], requests=0, input_tokens=0,
                                  output_tokens=0, cost=0, conversations=2))
        db.session.commit()

    resp = auth_client.delete("/profile/conversations")
    assert resp.status_code == HTTPStatus.OK
    assert resp.get_json()["deleted"] == 2
    assert _conversation_and_message_counts(app, test_user["id"]) == (0, 0)

    # The lifetime conversation counter is a usage stat and survives the purge.
    with app.app_context():
        from sqlalchemy import select

        from lumen.extensions import db
        from lumen.models.entity_stat import EntityStat
        assert db.session.scalar(
            select(EntityStat.conversations).filter_by(entity_id=test_user["id"])
        ) == 2


def test_purge_conversations_does_not_touch_other_users(app, auth_client, test_user, admin_user):
    _make_conversation(app, test_user["id"])
    other_conv = _make_conversation(app, admin_user["id"], title="Admin Chat")

    resp = auth_client.delete("/profile/conversations")
    assert resp.status_code == HTTPStatus.OK
    assert resp.get_json()["deleted"] == 1
    assert _conversation_and_message_counts(app, admin_user["id"]) == (1, 1)
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.conversation import Conversation
        assert db.session.get(Conversation, other_conv) is not None


def test_disable_store_conversations_sets_flag_and_purges(app, auth_client, test_user):
    _make_conversation(app, test_user["id"])

    resp = auth_client.post("/profile/settings/store-conversations", json={"enabled": False})
    assert resp.status_code == HTTPStatus.OK
    data = resp.get_json()
    assert data["store_conversations"] is False
    assert data["deleted"] == 1
    assert _conversation_and_message_counts(app, test_user["id"]) == (0, 0)
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity import Entity
        assert db.session.get(Entity, test_user["id"]).store_conversations is False


def test_enable_store_conversations_no_purge(app, auth_client, test_user):
    _make_conversation(app, test_user["id"])
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity import Entity
        db.session.get(Entity, test_user["id"]).store_conversations = False
        db.session.commit()

    resp = auth_client.post("/profile/settings/store-conversations", json={"enabled": True})
    assert resp.status_code == HTTPStatus.OK
    data = resp.get_json()
    assert data["store_conversations"] is True
    assert data["deleted"] == 0
    assert _conversation_and_message_counts(app, test_user["id"]) == (1, 1)
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity import Entity
        assert db.session.get(Entity, test_user["id"]).store_conversations is True


@pytest.mark.parametrize("payload", [{}, {"enabled": "yes"}, {"enabled": 1}])
def test_set_store_conversations_bad_payload(auth_client, payload):
    resp = auth_client.post("/profile/settings/store-conversations", json=payload)
    assert resp.status_code == HTTPStatus.BAD_REQUEST


def test_set_store_conversations_requires_login(client):
    resp = client.post("/profile/settings/store-conversations", json={"enabled": True}, follow_redirects=False)
    assert resp.status_code == HTTPStatus.FOUND


def test_project_detail_page_does_not_render_projects_section(app, auth_client, test_user):
    """A project's own detail page (which reuses _get_profile_data) must not
    waste a query building a project list for a project entity, and must not
    render the Projects section."""
    pid = _make_managed_project(app, test_user["id"], name="detail-svc")
    resp = auth_client.get(f"/projects/{pid}")
    assert resp.status_code == HTTPStatus.OK
    body = resp.get_data(as_text=True)
    assert 'id="project-table"' not in body



# ---------------------------------------------------------------------------
# user_consent — early access / per-requirement acknowledgement
# ---------------------------------------------------------------------------

def _make_ack_model(app, entity_id, model_name, needs_ack=False, early_access=False, end_date=None):
    """Create a public model with the given acknowledgement requirements."""
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.model_config import ModelConfig
        mc = ModelConfig(
            model_name=model_name,
            input_cost_per_million=1.0,
            output_cost_per_million=2.0,
            needs_ack=needs_ack,
            early_access=early_access,
            end_date=end_date,
        )
        db.session.add(mc)
        db.session.commit()
        db.session.refresh(mc)
        return {"id": mc.id, "model_name": mc.model_name}


def _consent_row(app, entity_id, model_id):
    with app.app_context():
        from sqlalchemy import select

        from lumen.extensions import db
        from lumen.models.entity_model_consent import EntityModelConsent
        row = db.session.execute(
            select(EntityModelConsent).filter_by(entity_id=entity_id, model_config_id=model_id)
        ).scalar_one_or_none()
        return None if row is None else {"consented_at": row.consented_at, "early_access_at": row.early_access_at}


def test_user_consent_needs_ack_only_sets_consented_at(app, auth_client, test_user):
    m = _make_ack_model(app, test_user["id"], "ack-only-model", needs_ack=True)
    assert auth_client.post(f"/profile/consent/{m['model_name']}").status_code == HTTPStatus.OK
    row = _consent_row(app, test_user["id"], m["id"])
    assert row["consented_at"] is not None
    assert row["early_access_at"] is None


def test_user_consent_early_only_sets_early_access_at(app, auth_client, test_user):
    m = _make_ack_model(app, test_user["id"], "early-only-model", early_access=True)
    assert auth_client.post(f"/profile/consent/{m['model_name']}").status_code == HTTPStatus.OK
    row = _consent_row(app, test_user["id"], m["id"])
    assert row["consented_at"] is None
    assert row["early_access_at"] is not None


def test_user_consent_both_sets_both(app, auth_client, test_user):
    m = _make_ack_model(app, test_user["id"], "both-ack-model", needs_ack=True, early_access=True)
    assert auth_client.post(f"/profile/consent/{m['model_name']}").status_code == HTTPStatus.OK
    row = _consent_row(app, test_user["id"], m["id"])
    assert row["consented_at"] is not None
    assert row["early_access_at"] is not None


def test_user_consent_fills_only_missing_requirement(app, auth_client, test_user):
    """A model gaining early_access after consent re-prompts; the second POST
    fills only early_access_at and preserves the original consented_at."""
    m = _make_ack_model(app, test_user["id"], "gains-early-model", needs_ack=True)
    auth_client.post(f"/profile/consent/{m['model_name']}")
    first = _consent_row(app, test_user["id"], m["id"])
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.model_config import ModelConfig
        db.session.get(ModelConfig, m["id"]).early_access = True
        db.session.commit()
    assert auth_client.post(f"/profile/consent/{m['model_name']}").status_code == HTTPStatus.OK
    row = _consent_row(app, test_user["id"], m["id"])
    assert row["consented_at"] == first["consented_at"]
    assert row["early_access_at"] is not None


def test_user_consent_expired_model_404(app, auth_client, test_user):
    from datetime import timedelta

    from lumen.timeutils import utcnow
    m = _make_ack_model(app, test_user["id"], "expired-ack-model", needs_ack=True,
                        end_date=utcnow() - timedelta(days=1))
    resp = auth_client.post(f"/profile/consent/{m['model_name']}")
    assert resp.status_code == HTTPStatus.NOT_FOUND


# ---------------------------------------------------------------------------
# /usage entity filter: ?entity=<uuid>, with ?entity_id=<int> still accepted
# ---------------------------------------------------------------------------

def _usage_filter(app, caller_id, query, admin_mode=True):
    """What _usage_entity_id returns for caller_id with this query string."""
    from flask import session

    from lumen.blueprints.profile.routes import _usage_entity_id
    from lumen.decorators import load_logged_in_entity
    with app.test_request_context(f"/api/usage/summary?{query}"):
        session["entity_uuid"] = entity_uuid(app, caller_id)
        session["admin_mode"] = admin_mode
        load_logged_in_entity()  # the before_request hook, not run by test_request_context
        return _usage_entity_id()


def test_usage_filter_by_project_uuid(app, admin_user, test_user):
    with app.app_context():
        from tests.conftest import make_project
        project = make_project("usage-svc", owner_id=test_user["id"], initials="US")
        pid, puuid = project.id, project.uuid
    assert _usage_filter(app, admin_user["id"], f"entity={puuid}") == pid
    assert _usage_filter(app, admin_user["id"], f"entity={test_user['uuid']}") == test_user["id"]


def test_usage_filter_ignores_integer_entity_id(app, admin_user, test_user):
    """The old ?entity_id=<int> is ignored: an admin gets everyone's usage, not that user's."""
    assert _usage_filter(app, admin_user["id"], f"entity_id={test_user['id']}") is None
    assert _usage_filter(app, admin_user["id"], f"entity_id={test_user['id']}&mine=1") == admin_user["id"]


def test_usage_filter_integer_entity_id_ignored_for_non_admin(app, admin_user, test_user):
    assert _usage_filter(app, test_user["id"], f"entity_id={admin_user['id']}") == test_user["id"]


@pytest.mark.parametrize("value", ["not-a-uuid", "12", "00000000-0000-4000-8000-000000000000"])
def test_usage_filter_unknown_or_malformed_uuid_is_404(app, admin_user, value):
    from werkzeug.exceptions import NotFound
    with pytest.raises(NotFound):
        _usage_filter(app, admin_user["id"], f"entity={value}")


def test_usage_filter_ignored_for_non_admin(app, admin_user, test_user):
    """A non-admin always gets their own usage, whatever the query says."""
    assert _usage_filter(app, test_user["id"], f"entity={admin_user['uuid']}") == test_user["id"]


USER_GROWTH_PATHS = ["/api/usage/users/new", "/api/usage/users/cumulative"]
JSON = {"Accept": "application/json"}


@pytest.mark.parametrize("path", USER_GROWTH_PATHS)
def test_user_growth_is_forbidden_for_non_admin(auth_client, path):
    """The org-wide sign-up counts are admin-only, like the unfiltered /usage view."""
    resp = auth_client.get(path, headers=JSON)
    assert resp.status_code == HTTPStatus.FORBIDDEN
    assert resp.get_json() == {"error": "Forbidden"}


@pytest.mark.parametrize("path", USER_GROWTH_PATHS)
def test_user_growth_is_forbidden_without_admin_mode(admin_client_no_mode, path):
    resp = admin_client_no_mode.get(path, headers=JSON)
    assert resp.status_code == HTTPStatus.FORBIDDEN
    assert resp.get_json() == {"error": "Forbidden"}


@pytest.mark.parametrize("path", USER_GROWTH_PATHS)
def test_user_growth_allowed_in_admin_mode(admin_client, path):
    # SQLite short-circuits before the PostgreSQL-only query; the data itself is
    # covered by tests/integration/test_usage_user_growth_postgres.py.
    resp = admin_client.get(path, headers=JSON)
    assert resp.status_code == HTTPStatus.OK
    assert resp.get_json() == []


def test_profile_projects_tab_uses_uuids(app, auth_client, test_user):
    """The Projects tab links by uuid and the payload carries no integer id."""
    from lumen.blueprints.profile.routes import _build_project_list
    with app.app_context():
        from tests.conftest import make_project
        project = make_project("tab-svc", owner_id=test_user["id"], initials="TS")
        pid, puuid = project.id, str(project.uuid)
    with app.test_request_context():
        rows = _build_project_list(test_user["id"])
    assert [(r["id"], r["detail_url"]) for r in rows] == [(puuid, f"/projects/{puuid}")]
    assert auth_client.get(rows[0]["detail_url"]).status_code == HTTPStatus.OK
    body = auth_client.get("/profile").get_data(as_text=True)
    assert f'"/projects/{puuid}"' in body
    assert f"/projects/{pid}\"" not in body

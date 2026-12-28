"""Tests for the /v1 API key authentication decorator (api_key_required)."""
import logging
from datetime import timedelta
from http import HTTPStatus
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from lumen.services import model_cache
from lumen.timeutils import utcnow


@pytest.fixture
def api_key(app, test_user):
    """Create an active API key for test_user. Returns (token, key_id)."""
    token = "lk_test_token_abc123"
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.api_key import APIKey
        from lumen.services.crypto import hash_api_key
        ak = APIKey(
            entity_id=test_user["id"],
            name="test-key",
            key_hash=hash_api_key(token),
        )
        db.session.add(ak)
        db.session.commit()
        return token, ak.id


@pytest.fixture
def inactive_api_key(app, test_user):
    token = "lk_test_inactive"
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.api_key import APIKey
        from lumen.services.crypto import hash_api_key
        ak = APIKey(
            entity_id=test_user["id"],
            name="inactive-key",
            key_hash=hash_api_key(token),
            revoked_at=utcnow(),
        )
        db.session.add(ak)
        db.session.commit()
        return token


# ---------------------------------------------------------------------------
# Header validation
# ---------------------------------------------------------------------------

def test_missing_authorization_header_400(client, test_model):
    resp = client.get(f"/v1/models/{test_model['model_name']}")
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    body = resp.get_json()
    assert body["error"]["type"] == "invalid_request_error"


def test_non_bearer_scheme_400(client, test_model):
    resp = client.get(
        f"/v1/models/{test_model['model_name']}",
        headers={"Authorization": "Basic dXNlcjpwYXNz"},
    )
    assert resp.status_code == HTTPStatus.BAD_REQUEST


def test_empty_bearer_token_400(client, test_model):
    resp = client.get(
        f"/v1/models/{test_model['model_name']}",
        headers={"Authorization": "Bearer "},
    )
    assert resp.status_code == HTTPStatus.BAD_REQUEST


# ---------------------------------------------------------------------------
# Token validation
# ---------------------------------------------------------------------------

def test_unknown_token_401(client, test_model):
    resp = client.get(
        f"/v1/models/{test_model['model_name']}",
        headers={"Authorization": "Bearer not-a-real-token"},
    )
    assert resp.status_code == HTTPStatus.UNAUTHORIZED
    assert resp.get_json()["error"]["type"] == "authentication_error"


def test_inactive_api_key_401(client, test_model, inactive_api_key):
    resp = client.get(
        f"/v1/models/{test_model['model_name']}",
        headers={"Authorization": f"Bearer {inactive_api_key}"},
    )
    assert resp.status_code == HTTPStatus.UNAUTHORIZED
    assert resp.get_json()["error"]["type"] == "authentication_error"
    assert resp.get_json()["error"]["message"] == "Invalid or revoked API key"


def _set_expires_at(app, key_id, expires_at):
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.api_key import APIKey
        db.session.get(APIKey, key_id).expires_at = expires_at
        db.session.commit()


def test_overdue_api_key_401_and_revoked_before_expirer_runs(app, client, api_key):
    token, key_id = api_key
    expires_at = utcnow() - timedelta(seconds=1)
    _set_expires_at(app, key_id, expires_at)

    resp = client.get("/v1/models", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == HTTPStatus.UNAUTHORIZED
    assert resp.get_json()["error"]["type"] == "authentication_error"
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.api_key import APIKey
        key = db.session.get(APIKey, key_id)
        assert (key.revoked_at, key.revoked_by_entity_id) == (expires_at, None)


def test_api_key_before_expiry_is_accepted(app, client, api_key):
    token, key_id = api_key
    _set_expires_at(app, key_id, utcnow() + timedelta(hours=1))
    assert client.get("/v1/models", headers={"Authorization": f"Bearer {token}"}).status_code == HTTPStatus.OK


def test_inactive_entity_403(app, client, test_user, api_key):
    token, _ = api_key
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity import Entity
        entity = db.session.get(Entity, test_user["id"])
        entity.active = False
        db.session.commit()

    resp = client.get(
        "/v1/models/test-model",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == HTTPStatus.FORBIDDEN


# ---------------------------------------------------------------------------
# Valid key happy path
# ---------------------------------------------------------------------------

def _grant_unlimited_pool(app, entity_id):
    from lumen.extensions import db
    from lumen.models.entity_limit import EntityLimit
    db.session.add(EntityLimit(
        entity_id=entity_id, max_coins=-2, refresh_coins=0, starting_coins=0,
    ))
    db.session.commit()


def test_valid_key_lists_accessible_model(
    app, client, test_user, test_model, test_model_endpoint, api_key,
):
    token, _ = api_key
    with app.app_context():
        _grant_unlimited_pool(app, test_user["id"])

    resp = client.get(
        "/v1/models",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == HTTPStatus.OK
    body = resp.get_json()
    assert body["object"] == "list"
    ids = [m["id"] for m in body["data"]]
    assert test_model["model_name"] in ids


def test_valid_key_filters_owned_model(
    app, client, test_user, test_model, test_model_endpoint, api_key,
):
    token, _ = api_key
    with app.app_context():
        _grant_unlimited_pool(app, test_user["id"])
        from lumen.extensions import db
        from lumen.models.entity import Entity
        from tests.conftest import set_model_owner
        owner = Entity(entity_type="user", email="owner@example.com", name="Owner", active=True)
        db.session.add(owner)
        db.session.commit()
        set_model_owner(test_model["id"], owner.id)

    resp = client.get(
        "/v1/models",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == HTTPStatus.OK
    ids = [m["id"] for m in resp.get_json()["data"]]
    assert test_model["model_name"] not in ids


def test_get_model_owned_returns_404(
    app, client, test_user, test_model, api_key,
):
    token, _ = api_key
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity import Entity
        from tests.conftest import set_model_owner
        owner = Entity(entity_type="user", email="owner@example.com", name="Owner", active=True)
        db.session.add(owner)
        db.session.commit()
        set_model_owner(test_model["id"], owner.id)

    resp = client.get(
        f"/v1/models/{test_model['model_name']}",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == HTTPStatus.NOT_FOUND


def test_get_model_unknown_returns_404(client, api_key):
    token, _ = api_key
    resp = client.get(
        "/v1/models/does-not-exist",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == HTTPStatus.NOT_FOUND


# ---------------------------------------------------------------------------
# Monitor token
# ---------------------------------------------------------------------------

def test_monitor_token_can_list_models(app, client, test_model):
    monitor = "monitor-secret-token"
    app.config["YAML_DATA"] = {**app.config.get("YAML_DATA", {}),
                                "api": {"monitoring": {"token": monitor}}}
    try:
        resp = client.get("/v1/models", headers={"Authorization": f"Bearer {monitor}"})
        assert resp.status_code == HTTPStatus.OK
        # Monitor sees all models, not filtered by entity access
        ids = [m["id"] for m in resp.get_json()["data"]]
        assert test_model["model_name"] in ids
    finally:
        app.config["YAML_DATA"].pop("api", None)


def test_monitor_token_can_get_model(app, client, test_model):
    monitor = "monitor-secret-token-2"
    app.config["YAML_DATA"] = {**app.config.get("YAML_DATA", {}),
                                "api": {"monitoring": {"token": monitor}}}
    try:
        resp = client.get(
            f"/v1/models/{test_model['model_name']}",
            headers={"Authorization": f"Bearer {monitor}"},
        )
        assert resp.status_code == HTTPStatus.OK
        assert resp.get_json()["id"] == test_model["model_name"]
    finally:
        app.config["YAML_DATA"].pop("api", None)


def test_monitor_token_blocked_from_chat_completions(app, client):
    monitor = "monitor-secret-token-3"
    app.config["YAML_DATA"] = {**app.config.get("YAML_DATA", {}),
                                "api": {"monitoring": {"token": monitor}}}
    try:
        resp = client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {monitor}"},
            json={"model": "test-model", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert resp.status_code == HTTPStatus.FORBIDDEN
        assert resp.get_json()["error"]["type"] == "authentication_error"
    finally:
        app.config["YAML_DATA"].pop("api", None)


@pytest.mark.parametrize("call", [
    pytest.param(lambda c, h: c.get("/v1/models", headers=h), id="models"),
    pytest.param(lambda c, h: c.post("/v1/chat/completions", headers=h,
                                     json={"model": "test-model", "messages": [{"role": "user", "content": "hi"}]}),
                 id="chat-completions"),
])
def test_non_ascii_token_401_with_monitor_token(app, client, monkeypatch, call):
    """compare_digest raised TypeError on a non-ASCII str, so this was a 500."""
    monkeypatch.setitem(app.config, "YAML_DATA", {**app.config.get("YAML_DATA", {}),
                                                  "api": {"monitoring": {"token": "monitor-secret"}}})
    resp = call(client, {"Authorization": "Bearer \xffabc"})
    assert resp.status_code == HTTPStatus.UNAUTHORIZED
    error = resp.get_json()["error"]
    assert (error["type"], error["message"]) == ("authentication_error", "Invalid or revoked API key")


def test_non_ascii_monitor_token_in_config_does_not_break_keys(
    app, client, test_user, test_model, test_model_endpoint, api_key, monkeypatch, caplog,
):
    from lumen.services.config_watcher import apply_hot_config

    token, _ = api_key
    with app.app_context():
        _grant_unlimited_pool(app, test_user["id"])
    yaml_data = {**app.config.get("YAML_DATA", {}), "api": {"monitoring": {"token": "mönitor-secret"}}}
    monkeypatch.setitem(app.config, "YAML_DATA", yaml_data)
    with caplog.at_level(logging.WARNING, logger="lumen.services.config_watcher"):
        apply_hot_config(app, yaml_data)
    warnings = [r.getMessage() for r in caplog.records if "api.monitoring.token" in r.getMessage()]
    non_ascii = [m for m in warnings if "non-ASCII" in m]
    assert len(non_ascii) == 1
    assert len([m for m in warnings if "deprecated and removed in 2.7" in m]) == 1
    assert all("mönitor-secret" not in m for m in warnings)

    resp = client.get("/v1/models", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == HTTPStatus.OK
    assert test_model["model_name"] in [m["id"] for m in resp.get_json()["data"]]


def test_ascii_monitor_token_logs_deprecation_warning(app, caplog):
    from lumen.services.config_watcher import apply_hot_config

    yaml_data = {**app.config.get("YAML_DATA", {}), "api": {"monitoring": {"token": "monitor-secret"}}}
    with caplog.at_level(logging.WARNING, logger="lumen.services.config_watcher"):
        apply_hot_config(app, yaml_data)
    warnings = [r.getMessage() for r in caplog.records if "api.monitoring.token" in r.getMessage()]
    assert len(warnings) == 1
    assert "api.monitoring.token is deprecated and removed in 2.7" in warnings[0]
    assert not [m for m in warnings if "non-ASCII" in m]
    assert "monitor-secret" not in caplog.text


@pytest.mark.parametrize("monitoring", [{}, {"token": None}, {"token": ""}], ids=["unset", "null", "empty"])
def test_inactive_monitor_token_has_no_warning(app, caplog, monitoring):
    from lumen.services.config_watcher import apply_hot_config

    yaml_data = {**app.config.get("YAML_DATA", {}), "api": {"monitoring": monitoring}}
    with caplog.at_level(logging.WARNING, logger="lumen.services.config_watcher"):
        apply_hot_config(app, yaml_data)
    assert not [r for r in caplog.records if "api.monitoring.token" in r.getMessage()]


# ---------------------------------------------------------------------------
# Chat completions request validation (cheap, no upstream call)
# ---------------------------------------------------------------------------

def test_chat_completions_missing_body_400(client, api_key):
    token, _ = api_key
    resp = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        data="",
    )
    assert resp.status_code == HTTPStatus.BAD_REQUEST


def test_chat_completions_wrong_content_type_json_error(client, api_key):
    """A body sent with a non-JSON Content-Type returns the JSON error, not a 415 HTML page."""
    token, _ = api_key
    resp = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "text/plain"},
        data="model=test-model",
    )
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert resp.get_json()["error"]["type"] == "invalid_request_error"


def test_chat_completions_malformed_json_error(client, api_key):
    """Malformed JSON returns the JSON error, not a 400 HTML page from Werkzeug."""
    token, _ = api_key
    resp = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        data="{not valid json",
    )
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert resp.get_json()["error"]["type"] == "invalid_request_error"


def test_chat_completions_missing_model_400(client, api_key):
    token, _ = api_key
    resp = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {token}"},
        json={"messages": [{"role": "user", "content": "hi"}]},
    )
    assert resp.status_code == HTTPStatus.BAD_REQUEST


def test_chat_completions_unknown_model_404(client, api_key):
    token, _ = api_key
    resp = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {token}"},
        json={"model": "nope", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert resp.status_code == HTTPStatus.NOT_FOUND


def test_chat_completions_no_healthy_endpoint_503(
    app, client, test_user, test_model, api_key,
):
    """Model exists and user has access, but no healthy endpoint → 503."""
    token, _ = api_key
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity_limit import EntityLimit
        db.session.add(EntityLimit(
            entity_id=test_user["id"], max_coins=-2, refresh_coins=0, starting_coins=0,
        ))
        db.session.commit()

    resp = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {token}"},
        json={"model": test_model["model_name"],
              "messages": [{"role": "user", "content": "hi"}]},
    )
    assert resp.status_code == HTTPStatus.SERVICE_UNAVAILABLE
    assert resp.get_json()["error"]["type"] == "server_error"


def test_chat_completions_no_access_403(
    app, client, test_user, test_model, test_model_endpoint, api_key,
):
    token, _ = api_key
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity import Entity
        from tests.conftest import set_model_owner
        owner = Entity(entity_type="user", email="owner@example.com", name="Owner", active=True)
        db.session.add(owner)
        db.session.commit()
        set_model_owner(test_model["id"], owner.id)

    resp = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {token}"},
        json={"model": test_model["model_name"],
              "messages": [{"role": "user", "content": "hi"}]},
    )
    assert resp.status_code == HTTPStatus.FORBIDDEN


def test_chat_completions_ack_no_consent_403(
    app, client, test_user, test_model, api_key,
):
    token, _ = api_key
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.model_config import ModelConfig
        _grant_unlimited_pool(app, test_user["id"])
        db.session.get(ModelConfig, test_model["id"]).needs_ack = True
        db.session.commit()

    resp = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {token}"},
        json={"model": test_model["model_name"],
              "messages": [{"role": "user", "content": "hi"}]},
    )
    assert resp.status_code == HTTPStatus.FORBIDDEN


def test_chat_completions_ack_with_consent_passes_access(
    app, client, test_user, test_model, api_key,
):
    """needs_ack + consent clears the access gate (fails later at endpoint, not at 403)."""
    token, _ = api_key
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity_model_consent import EntityModelConsent
        from lumen.models.model_config import ModelConfig
        from lumen.timeutils import utcnow
        _grant_unlimited_pool(app, test_user["id"])
        db.session.get(ModelConfig, test_model["id"]).needs_ack = True
        db.session.add(EntityModelConsent(
            entity_id=test_user["id"],
            model_config_id=test_model["id"],
            consented_at=utcnow(),
        ))
        db.session.commit()

    resp = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {token}"},
        json={"model": test_model["model_name"],
              "messages": [{"role": "user", "content": "hi"}]},
    )
    assert resp.status_code == HTTPStatus.SERVICE_UNAVAILABLE


def test_chat_completions_missing_messages_400(client, api_key):
    """model provided but messages omitted → 400."""
    token, _ = api_key
    resp = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {token}"},
        json={"model": "test-model"},
    )
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert resp.get_json()["error"]["type"] == "invalid_request_error"


# ---------------------------------------------------------------------------
# Model acknowledgment is always enforced for API keys
# ---------------------------------------------------------------------------

_REQUIREMENTS = {
    "needs_ack": {"needs_ack": True, "early_access": False},
    "early_access": {"needs_ack": False, "early_access": True},
    "both": {"needs_ack": True, "early_access": True},
}


def _set_requirements(model_id, needs_ack=False, early_access=False):
    from lumen.extensions import db
    from lumen.models.model_config import ModelConfig
    mc = db.session.get(ModelConfig, model_id)
    mc.needs_ack = needs_ack
    mc.early_access = early_access
    db.session.commit()


def _record_consent(entity_id, model_id):
    """Acknowledge every current requirement on the model, as the UI does."""
    from lumen.extensions import db
    from lumen.models.entity_model_consent import EntityModelConsent
    from lumen.models.model_config import ModelConfig
    from lumen.timeutils import utcnow
    mc = db.session.get(ModelConfig, model_id)
    now = utcnow()
    db.session.add(EntityModelConsent(
        entity_id=entity_id, model_config_id=model_id,
        consented_at=now if mc.needs_ack else None,
        early_access_at=now if mc.early_access else None,
    ))
    db.session.commit()


def _add_api_key(entity_id, token):
    from lumen.extensions import db
    from lumen.models.api_key import APIKey
    from lumen.services.crypto import hash_api_key
    db.session.add(APIKey(entity_id=entity_id, name="consent-key", key_hash=hash_api_key(token)))
    db.session.commit()


@pytest.fixture(params=["user", "project"])
def key_entity(request, app, test_user):
    """An API key held by a user or by a project, with an unlimited pool. Returns (entity_id, token)."""
    with app.app_context():
        if request.param == "user":
            entity_id = test_user["id"]
        else:
            from tests.conftest import make_project
            entity_id = make_project("Consent Project", owner_id=test_user["id"]).id
        token = f"lk_consent_{request.param}"
        _add_api_key(entity_id, token)
        _grant_unlimited_pool(app, entity_id)
    return entity_id, token


class _CompletionResponse:
    """Serves every upstream call the generation endpoints make."""

    id = "cmpl-1"
    created = 0
    model = "dummy"

    class usage:  # noqa: N801 - stands in for the OpenAI usage object
        prompt_tokens = 1
        completion_tokens = 1
        total_tokens = 2

    class _Choice:
        finish_reason = "stop"

        class message:  # noqa: N801 - stands in for the OpenAI message object
            content = "hi"

    choices = [_Choice()]

    def model_dump(self, **_):
        return {"choices": [{"message": {"role": "assistant", "content": "hi"}}],
                "text": "hi", "usage": {"type": "duration", "seconds": 1}}


def _call_list(client, token, model_name):
    return client.get("/v1/models", headers={"Authorization": f"Bearer {token}"})


def _list(client, token, include_unacknowledged=False):
    """Return the ``data`` of GET /v1/models, optionally with unacknowledged models."""
    query = "?include_unacknowledged=true" if include_unacknowledged else ""
    resp = client.get(f"/v1/models{query}", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == HTTPStatus.OK, resp.get_data(as_text=True)
    return resp.get_json()["data"]


def _find(data, model_name):
    return next((m for m in data if m["id"] == model_name), None)


def _call_detail(client, token, model_name):
    return client.get(f"/v1/models/{model_name}", headers={"Authorization": f"Bearer {token}"})


def _call_chat(client, token, model_name):
    return client.post(
        "/v1/chat/completions", headers={"Authorization": f"Bearer {token}"},
        json={"model": model_name, "messages": [{"role": "user", "content": "hi"}]},
    )


def _call_completions(client, token, model_name):
    return client.post(
        "/v1/completions", headers={"Authorization": f"Bearer {token}"},
        json={"model": model_name, "prompt": "hi"},
    )


def _call_transcriptions(client, token, model_name):
    from io import BytesIO
    return client.post(
        "/v1/audio/transcriptions", headers={"Authorization": f"Bearer {token}"},
        data={"model": model_name, "file": (BytesIO(b"fake-audio-bytes"), "sample.flac")},
        content_type="multipart/form-data",
    )


_ENDPOINTS = {
    "list": _call_list,
    "detail": _call_detail,
    "chat": _call_chat,
    "completions": _call_completions,
    "transcriptions": _call_transcriptions,
}
_GENERATION = ("chat", "completions", "transcriptions")


def _api_allows(client, token, model_name, endpoint):
    """True if the endpoint lets the key use the model, False if it refuses it.

    The default listing hides a model awaiting acknowledgement; the opt-in
    listing and detail SHOW it — that is how a client discovers the requirement
    and its notice — so there the consent state is read from ``tags`` (no open
    requirement == usable). Generation answers 403. Any other answer is a test
    failure rather than a quiet False.
    """
    resp = _ENDPOINTS[endpoint](client, token, model_name)
    if endpoint in ("list", "detail"):
        assert resp.status_code == HTTPStatus.OK, resp.get_data(as_text=True)
        if endpoint == "list":
            listed = _find(resp.get_json()["data"], model_name)
            opt_in = _find(_list(client, token, include_unacknowledged=True), model_name)
            assert opt_in is not None, f"{model_name} missing from /v1/models?include_unacknowledged=true"
            if listed is None:
                assert opt_in["tags"], f"{model_name} hidden from /v1/models without open tags"
                return False
            assert listed == opt_in
            entry = listed
        else:
            entry = resp.get_json()
        return not entry["tags"]
    assert resp.status_code in (HTTPStatus.OK, HTTPStatus.FORBIDDEN), resp.get_data(as_text=True)
    return resp.status_code == HTTPStatus.OK


@pytest.fixture
def upstream_ok(monkeypatch):
    from lumen.blueprints.api import routes
    _capturing_openai(monkeypatch, routes, lambda **kw: _CompletionResponse())


@pytest.mark.parametrize("endpoint", list(_ENDPOINTS))
@pytest.mark.parametrize("requirement", list(_REQUIREMENTS))
def test_api_requires_acknowledgment(
    app, client, test_model, audio_model, test_model_endpoint, key_entity, upstream_ok, fresh_rate_limit,
    requirement, endpoint,
):
    """Without consent every surface refuses it (open tag, or 403); with consent the call succeeds."""
    entity_id, token = key_entity
    with app.app_context():
        _set_requirements(test_model["id"], **_REQUIREMENTS[requirement])

    assert _api_allows(client, token, test_model["model_name"], endpoint) is False

    with app.app_context():
        _record_consent(entity_id, test_model["id"])

    assert _api_allows(client, token, test_model["model_name"], endpoint) is True


@pytest.mark.parametrize("requirement", list(_REQUIREMENTS))
def test_profile_acknowledgment_enables_api(
    app, auth_client, test_user, test_model, test_model_endpoint, api_key, upstream_ok,
    fresh_rate_limit, requirement,
):
    token, _ = api_key
    with app.app_context():
        _grant_unlimited_pool(app, test_user["id"])
        _set_requirements(test_model["id"], **_REQUIREMENTS[requirement])

    assert _api_allows(auth_client, token, test_model["model_name"], "chat") is False
    resp = auth_client.post(f"/profile/consent/{test_model['model_name']}")
    assert resp.status_code == HTTPStatus.OK
    assert _api_allows(auth_client, token, test_model["model_name"], "chat") is True


@pytest.mark.parametrize("requirement", list(_REQUIREMENTS))
def test_project_manager_acknowledgment_enables_api(
    app, auth_client, test_user, test_model, test_model_endpoint, upstream_ok,
    fresh_rate_limit, requirement,
):
    token = "lk_project_manager_grant"
    with app.app_context():
        from tests.conftest import make_project
        project = make_project("Granted Project", owner_id=test_user["id"])
        project_id, project_uuid = project.id, project.uuid
        _add_api_key(project_id, token)
        _grant_unlimited_pool(app, project_id)
        _set_requirements(test_model["id"], **_REQUIREMENTS[requirement])

    assert _api_allows(auth_client, token, test_model["model_name"], "chat") is False
    resp = auth_client.post(f"/projects/{project_uuid}/consent/{test_model['model_name']}")
    assert resp.status_code == HTTPStatus.OK
    assert _api_allows(auth_client, token, test_model["model_name"], "chat") is True


@pytest.mark.parametrize("endpoint", list(_ENDPOINTS))
def test_new_requirement_reblocks_api_until_acknowledged(
    app, auth_client, test_user, test_model, audio_model, test_model_endpoint, api_key, upstream_ok,
    fresh_rate_limit, endpoint,
):
    """Adding early_access after a needs_ack consent blocks the API until it is re-acknowledged."""
    token, _ = api_key
    with app.app_context():
        _grant_unlimited_pool(app, test_user["id"])
        _set_requirements(test_model["id"], needs_ack=True)
        _record_consent(test_user["id"], test_model["id"])

    assert _api_allows(auth_client, token, test_model["model_name"], endpoint) is True

    with app.app_context():
        _set_requirements(test_model["id"], needs_ack=True, early_access=True)
    # Written behind the app's back: refresh the snapshot as a config sync would.
    model_cache.refresh(app)

    assert _api_allows(auth_client, token, test_model["model_name"], endpoint) is False
    assert auth_client.post(f"/profile/consent/{test_model['model_name']}").status_code == HTTPStatus.OK
    assert _api_allows(auth_client, token, test_model["model_name"], endpoint) is True


def test_consent_on_owned_model_still_blocked(
    app, client, test_user, test_model, api_key,
):
    """Acknowledgment never grants access to a model the key's entity cannot see."""
    token, _ = api_key
    with app.app_context():
        _grant_unlimited_pool(app, test_user["id"])
        from lumen.extensions import db
        from lumen.models.entity import Entity
        from tests.conftest import set_model_owner
        owner = Entity(entity_type="user", email="owner@example.com", name="Owner", active=True)
        db.session.add(owner)
        db.session.commit()
        set_model_owner(test_model["id"], owner.id)
        _set_requirements(test_model["id"], needs_ack=True)
        _record_consent(test_user["id"], test_model["id"])

    resp = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {token}"},
        json={"model": test_model["model_name"],
              "messages": [{"role": "user", "content": "hi"}]},
    )
    assert resp.status_code == HTTPStatus.FORBIDDEN


@pytest.mark.parametrize("endpoint", _GENERATION)
def test_api_denial_counted_as_needs_consent(
    app, client, monkeypatch, test_user, test_model, test_model_endpoint, api_key,
    fresh_rate_limit, endpoint,
):
    token, _ = api_key
    with app.app_context():
        _grant_unlimited_pool(app, test_user["id"])
        _set_requirements(test_model["id"], needs_ack=True)
    recorded = []
    monkeypatch.setattr(
        "lumen.blueprints.metrics.middleware.observe_rejection",
        lambda reason, source, model="": recorded.append((reason, source, model)),
    )

    assert _ENDPOINTS[endpoint](client, token, test_model["model_name"]).status_code == HTTPStatus.FORBIDDEN
    assert recorded == [("needs_consent", "api", test_model["model_name"])]


def test_monitor_token_lists_unacknowledged_model(app, client, test_model, monkeypatch):
    """The monitor token is outside the acknowledgment gate for discovery only."""
    monitor = "monitor-secret-token-ack"
    monkeypatch.setitem(app.config, "YAML_DATA", {**app.config.get("YAML_DATA", {}),
                                                  "api": {"monitoring": {"token": monitor}}})
    with app.app_context():
        _set_requirements(test_model["id"], needs_ack=True, early_access=True)

    resp = client.get("/v1/models", headers={"Authorization": f"Bearer {monitor}"})
    assert resp.status_code == HTTPStatus.OK
    assert test_model["model_name"] in [m["id"] for m in resp.get_json()["data"]]

    resp = client.get(f"/v1/models/{test_model['model_name']}", headers={"Authorization": f"Bearer {monitor}"})
    assert resp.status_code == HTTPStatus.OK

    for call in (_call_chat, _call_completions, _call_transcriptions):
        resp = call(client, monitor, test_model["model_name"])
        assert resp.status_code == HTTPStatus.FORBIDDEN
        assert resp.get_json()["error"]["type"] == "authentication_error"


# ---------------------------------------------------------------------------
# Acknowledge endpoint + consent-state fields (/v1/models{,/<id>} and
# POST /v1/models/<id>/acknowledge)
# ---------------------------------------------------------------------------

def _set_model_flag(app, test_model, **flags):
    from lumen.extensions import db
    from lumen.models.model_config import ModelConfig
    mc = db.session.get(ModelConfig, test_model["id"])
    for k, v in flags.items():
        setattr(mc, k, v)
    db.session.commit()
    return mc


def _make_model_blocked(model_id):
    """Transfer model ownership to a stranger so the caller is blocked from it."""
    from lumen.extensions import db
    from lumen.models.entity import Entity
    from tests.conftest import set_model_owner
    owner = Entity(entity_type="user", email="block-owner@example.com", name="Block Owner", active=True)
    db.session.add(owner)
    db.session.commit()
    set_model_owner(model_id, owner.id)


def test_acknowledge_unacked_model_creates_consent(
    app, client, test_user, test_model, test_model_endpoint, api_key,
):
    """Acking an un-acknowledged needs-ack model records entity-level consent
    and the model then shows fully-acked, with no notice left to read."""
    token, _ = api_key
    with app.app_context():
        _grant_unlimited_pool(app, test_user["id"])
        _set_model_flag(app, test_model, needs_ack=True, ack_message="Be good.")
        from lumen.extensions import db
        from lumen.models.entity_model_consent import EntityModelConsent

    resp = client.post(
        f"/v1/models/{test_model['model_name']}/acknowledge",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == HTTPStatus.OK
    body = resp.get_json()
    assert body["id"] == test_model["model_name"]
    assert body["tags"] == []
    assert body["acknowledged_at"].endswith("Z")
    assert "notice" not in body

    with app.app_context():
        row = db.session.execute(
            select(EntityModelConsent).filter_by(
                entity_id=test_user["id"], model_config_id=test_model["id"],
            )
        ).scalar_one_or_none()
        assert row is not None
        assert row.consented_at is not None
        assert row.early_access_at is None

    # The list now reports the model as fully acknowledged under the caller.
    listed = client.get("/v1/models", headers={"Authorization": f"Bearer {token}"}).get_json()["data"]
    entry = next(m for m in listed if m["id"] == test_model["model_name"])
    assert entry["tags"] == []
    assert entry["acknowledged_at"].endswith("Z")
    assert "notice" not in entry


def test_acknowledge_is_idempotent(app, client, test_user, test_model, api_key):
    token, _ = api_key
    with app.app_context():
        _grant_unlimited_pool(app, test_user["id"])
        _set_model_flag(app, test_model, needs_ack=True, ack_message="Read me.")

    headers = {"Authorization": f"Bearer {token}"}
    url = f"/v1/models/{test_model['model_name']}/acknowledge"
    first = client.post(url, headers=headers)
    second = client.post(url, headers=headers)
    assert first.status_code == second.status_code == HTTPStatus.OK
    assert first.get_json()["tags"] == []
    assert "notice" not in first.get_json()
    assert second.get_json() == first.get_json()


def test_acknowledge_via_alias_consents_canonical_model(
    app, client, test_user, test_model, api_key,
):
    """Acking by alias stores consent on the canonical model and echoes the alias."""
    alias = "test-model-alias"
    token, _ = api_key
    with app.app_context():
        from lumen.extensions import db
        _grant_unlimited_pool(app, test_user["id"])
        _set_model_flag(app, test_model, needs_ack=True)
        from lumen.models.model_alias import ModelAlias
        db.session.add(ModelAlias(alias=alias, model_config_id=test_model["id"]))
        db.session.commit()

    resp = client.post(
        f"/v1/models/{alias}/acknowledge",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == HTTPStatus.OK
    assert resp.get_json()["id"] == alias
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity_model_consent import EntityModelConsent
        row = db.session.execute(
            select(EntityModelConsent).filter_by(
                entity_id=test_user["id"], model_config_id=test_model["id"],
            )
        ).scalar_one_or_none()
        assert row is not None and row.consented_at is not None


def test_acknowledge_early_access_only(app, client, test_user, test_model, api_key):
    token, _ = api_key
    with app.app_context():
        _grant_unlimited_pool(app, test_user["id"])
        _set_model_flag(app, test_model, early_access=True)
        from lumen.extensions import db
        from lumen.models.entity_model_consent import EntityModelConsent

    resp = client.post(
        f"/v1/models/{test_model['model_name']}/acknowledge",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == HTTPStatus.OK
    body = resp.get_json()
    assert body["tags"] == []
    assert "notice" not in body
    with app.app_context():
        row = db.session.execute(
            select(EntityModelConsent).filter_by(
                entity_id=test_user["id"], model_config_id=test_model["id"],
            )
        ).scalar_one_or_none()
        assert row.early_access_at is not None
        assert row.consented_at is None


def test_acknowledge_one_call_covers_both_requirements(
    app, client, test_user, test_model, api_key,
):
    token, _ = api_key
    with app.app_context():
        _grant_unlimited_pool(app, test_user["id"])
        _set_model_flag(app, test_model, needs_ack=True, early_access=True)

    resp = client.post(
        f"/v1/models/{test_model['model_name']}/acknowledge",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == HTTPStatus.OK
    assert resp.get_json()["tags"] == []
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity_model_consent import EntityModelConsent
        row = db.session.execute(
            select(EntityModelConsent).filter_by(
                entity_id=test_user["id"], model_config_id=test_model["id"],
            )
        ).scalar_one_or_none()
        assert row.consented_at is not None and row.early_access_at is not None


def test_gained_requirement_needs_second_ack(
    app, client, test_user, test_model, api_key,
):
    """A model that gains early_access after consent requires a second ack."""
    token, _ = api_key
    with app.app_context():
        _grant_unlimited_pool(app, test_user["id"])
        _set_model_flag(app, test_model, needs_ack=True)
        from lumen.extensions import db
        from lumen.models.entity_model_consent import EntityModelConsent

    url = f"/v1/models/{test_model['model_name']}/acknowledge"
    headers = {"Authorization": f"Bearer {token}"}
    assert client.post(url, headers=headers).get_json()["tags"] == []

    with app.app_context():
        _set_model_flag(app, test_model, needs_ack=True, early_access=True)

    # Consent no longer covers all requirements: the open one is early_access,
    # and consented_at from the first ack is untouched.
    assert _find(_list(client, token), test_model["model_name"]) is None
    listed = _list(client, token, include_unacknowledged=True)
    entry = next(m for m in listed if m["id"] == test_model["model_name"])
    assert entry["tags"] == ["early_access"]
    assert entry["acknowledged_at"] is None

    with app.app_context():
        row = db.session.execute(
            select(EntityModelConsent).filter_by(
                entity_id=test_user["id"], model_config_id=test_model["id"],
            )
        ).scalar_one_or_none()
        first_consent = row.consented_at

    body = client.post(url, headers=headers).get_json()
    assert body["tags"] == []
    with app.app_context():
        row = db.session.execute(
            select(EntityModelConsent).filter_by(
                entity_id=test_user["id"], model_config_id=test_model["id"],
            )
        ).scalar_one_or_none()
        assert row.consented_at == first_consent
        assert row.early_access_at is not None


def test_acknowledge_blocked_model_404(app, client, test_user, test_model, api_key):
    token, _ = api_key
    with app.app_context():
        _make_model_blocked(test_model["id"])
    resp = client.post(
        f"/v1/models/{test_model['model_name']}/acknowledge",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == HTTPStatus.NOT_FOUND


def test_acknowledge_unknown_model_404(client, api_key):
    token, _ = api_key
    resp = client.post(
        "/v1/models/does-not-exist/acknowledge",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == HTTPStatus.NOT_FOUND


def test_acknowledge_disabled_model_404(app, client, test_user, test_model, api_key):
    token, _ = api_key
    with app.app_context():
        _set_model_flag(app, test_model, disabled=True)
    resp = client.post(
        f"/v1/models/{test_model['model_name']}/acknowledge",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == HTTPStatus.NOT_FOUND


def test_acknowledge_no_requirements_is_noop(
    app, client, test_user, test_model, api_key,
):
    """A plain allowed model acks as a 200 no-op reporting the current state."""
    token, _ = api_key
    with app.app_context():
        _grant_unlimited_pool(app, test_user["id"])
    resp = client.post(
        f"/v1/models/{test_model['model_name']}/acknowledge",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == HTTPStatus.OK
    body = resp.get_json()
    assert body["tags"] == []
    assert body["acknowledged_at"] is None
    assert "notice" not in body

    # Regression guard: the no-op must not create a consent row.
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity_model_consent import EntityModelConsent
        count = db.session.execute(
            select(func.count())
            .select_from(EntityModelConsent)
            .filter_by(entity_id=test_user["id"], model_config_id=test_model["id"])
        ).scalar()
        assert count == 0


def test_monitor_token_cannot_acknowledge(app, client, test_model):
    monitor = "monitor-ack-token"
    with app.app_context():
        yaml = dict(app.config.get("YAML_DATA") or {})
        yaml["api"] = {**yaml.get("api", {}), "monitoring": {"token": monitor}}
        app.config["YAML_DATA"] = yaml
    resp = client.post(
        f"/v1/models/{test_model['model_name']}/acknowledge",
        headers={"Authorization": f"Bearer {monitor}"},
    )
    assert resp.status_code == HTTPStatus.FORBIDDEN
    assert resp.get_json()["error"]["type"] == "authentication_error"


def test_acknowledge_slashed_model_and_alias(app, client, test_user, test_model, api_key):
    """Model ids containing slashes reach the routes; the default converter
    used to 404 org/model-style names before the handler could run."""
    token, _ = api_key
    canonical = "acme/gpt-mini"
    alias = "team/gpt-mini-beta"
    with app.app_context():
        from lumen.extensions import db
        _grant_unlimited_pool(app, test_user["id"])
        _set_model_flag(app, test_model, needs_ack=True, ack_message="Be good.",
                        model_name=canonical)
        from lumen.models.model_alias import ModelAlias
        db.session.add(ModelAlias(alias=alias, model_config_id=test_model["id"]))
        db.session.commit()

    headers = {"Authorization": f"Bearer {token}"}
    detail = client.get(f"/v1/models/{canonical}", headers=headers)
    assert detail.status_code == HTTPStatus.OK
    assert detail.get_json()["tags"] == ["needs_ack"]

    resp = client.post(f"/v1/models/{canonical}/acknowledge", headers=headers)
    assert resp.status_code == HTTPStatus.OK
    assert resp.get_json()["tags"] == []

    resp = client.post(f"/v1/models/{alias}/acknowledge", headers=headers)
    assert resp.status_code == HTTPStatus.OK
    body = resp.get_json()
    assert body["id"] == alias
    assert body["tags"] == []


@pytest.mark.parametrize("model_id", ["plain", "org/m"])
def test_get_acknowledge_path_returns_405(app, client, test_user, test_model, api_key, model_id):
    """GET on the acknowledge endpoint is 405, not a 404 for model '<id>/acknowledge'."""
    token, _ = api_key
    with app.app_context():
        _grant_unlimited_pool(app, test_user["id"])
        _set_model_flag(app, test_model, needs_ack=True, model_name=model_id)

    resp = client.get(f"/v1/models/{model_id}/acknowledge",
                      headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == HTTPStatus.METHOD_NOT_ALLOWED
    assert resp.headers["Allow"] == "POST"
    assert resp.get_json()["error"]["type"] == "invalid_request_error"


def test_acknowledge_concurrent_first_ack_returns_persisted_state(
    app, client, test_user, test_model, api_key, monkeypatch,
):
    """Losing the first-ack insert race returns the winner's row, not a 500.

    Two requests for one entity/model (overlapping retries, or two keys of one
    account) both read no consent row; the loser must stay idempotent.
    """
    token, _ = api_key
    with app.app_context():
        _grant_unlimited_pool(app, test_user["id"])
        _set_model_flag(app, test_model, needs_ack=True)

    from datetime import timedelta

    from sqlalchemy import insert as sa_insert

    from lumen.extensions import db
    from lumen.models.entity_model_consent import EntityModelConsent

    winner_at = utcnow() - timedelta(hours=1)
    orig_init = EntityModelConsent.__init__

    def racing_init(self, **kw):
        # Stand in for the concurrent winner: its row lands between this
        # handler's SELECT and its own savepoint commit.
        db.session.execute(sa_insert(EntityModelConsent).values(
            **kw, consented_at=winner_at,
        ))
        orig_init(self, **kw)

    monkeypatch.setattr(EntityModelConsent, "__init__", racing_init)
    resp = client.post(
        f"/v1/models/{test_model['model_name']}/acknowledge",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == HTTPStatus.OK
    body = resp.get_json()
    assert body["tags"] == []
    # The winner's timestamp, not the loser's: the persisted state is reported.
    assert body["acknowledged_at"] == winner_at.isoformat() + "Z"


def test_acknowledge_race_fills_requirements_missing_from_winner(
    app, client, test_user, test_model, test_model_endpoint, api_key, upstream_ok,
    fresh_rate_limit, monkeypatch,
):
    """Losing the insert race to a row that has only consented_at still
    satisfies early_access: the call fills what the winner's row lacks, so
    the next consume call is not refused with consent_required."""
    token, _ = api_key
    with app.app_context():
        _grant_unlimited_pool(app, test_user["id"])
        _set_model_flag(app, test_model, needs_ack=True, early_access=True)

    from datetime import timedelta

    from sqlalchemy import insert as sa_insert

    from lumen.extensions import db
    from lumen.models.entity_model_consent import EntityModelConsent

    winner_at = utcnow() - timedelta(hours=1)
    orig_init = EntityModelConsent.__init__

    def racing_init(self, **kw):
        db.session.execute(sa_insert(EntityModelConsent).values(
            **kw, consented_at=winner_at,
        ))
        orig_init(self, **kw)

    monkeypatch.setattr(EntityModelConsent, "__init__", racing_init)
    resp = client.post(
        f"/v1/models/{test_model['model_name']}/acknowledge",
        headers={"Authorization": f"Bearer {token}"},
    )
    monkeypatch.setattr(EntityModelConsent, "__init__", orig_init)
    assert resp.status_code == HTTPStatus.OK
    body = resp.get_json()
    assert body["tags"] == []
    assert "notice" not in body

    with app.app_context():
        row = db.session.execute(
            select(EntityModelConsent).filter_by(
                entity_id=test_user["id"], model_config_id=test_model["id"],
            )
        ).scalar_one()
        assert row.consented_at == winner_at
        assert row.early_access_at is not None

    assert _api_allows(client, token, test_model["model_name"], "chat") is True


def test_list_models_include_unacknowledged_lists_needs_ack_with_fields(
    app, client, test_user, test_model, test_model_endpoint, api_key,
):
    """With include_unacknowledged=true an un-acknowledged needs-ack model
    appears in /v1/models, tagged, with its notice readable."""
    token, _ = api_key
    with app.app_context():
        _grant_unlimited_pool(app, test_user["id"])
        _set_model_flag(app, test_model, needs_ack=True, ack_message="Be good.")

    data = _list(client, token, include_unacknowledged=True)
    entry = _find(data, test_model["model_name"])
    assert entry["tags"] == ["needs_ack"]
    assert entry["acknowledged_at"] is None
    assert entry["notice"] == "Be good."


def test_list_models_early_access_tag(app, client, test_user, test_model, api_key):
    token, _ = api_key
    with app.app_context():
        _grant_unlimited_pool(app, test_user["id"])
        _set_model_flag(app, test_model, early_access=True)

    data = _list(client, token, include_unacknowledged=True)
    entry = _find(data, test_model["model_name"])
    assert entry["tags"] == ["early_access"]
    assert entry["notice"]


def test_list_models_allowed_model_has_empty_tags(
    app, client, test_user, test_model, api_key,
):
    token, _ = api_key
    with app.app_context():
        _grant_unlimited_pool(app, test_user["id"])
    data = client.get("/v1/models", headers={"Authorization": f"Bearer {token}"}).get_json()["data"]
    entry = next(m for m in data if m["id"] == test_model["model_name"])
    assert entry["tags"] == []
    assert entry["acknowledged_at"] is None
    assert "notice" not in entry


def _add_model(name, **flags):
    """Create an active model with the given requirement flags; returns its name."""
    from lumen.extensions import db
    from lumen.models.model_config import ModelConfig
    db.session.add(ModelConfig(model_name=name, input_cost_per_million=1.0, output_cost_per_million=2.0, **flags))
    db.session.commit()
    return name


@pytest.fixture
def ack_models(app, test_user):
    """Unacknowledged needs_ack and early_access models plus a fully acknowledged
    needs_ack + early_access one, for a caller with a pool."""
    from lumen.extensions import db
    from lumen.models.model_config import ModelConfig
    with app.app_context():
        _grant_unlimited_pool(app, test_user["id"])
        needs_ack = _add_model("ack-open", needs_ack=True, ack_message="Be good.")
        early = _add_model("early-open", early_access=True)
        acked = _add_model("ack-done", needs_ack=True, early_access=True)
        mc = db.session.execute(select(ModelConfig).filter_by(model_name=acked)).scalar_one()
        _record_consent(test_user["id"], mc.id)
    return needs_ack, early, acked


def test_list_models_hides_unacknowledged_by_default(client, api_key, ack_models):
    token, _ = api_key
    needs_ack, early, acked = ack_models
    data = _list(client, token)
    assert _find(data, needs_ack) is None
    assert _find(data, early) is None
    entry = _find(data, acked)
    assert entry["tags"] == []
    assert entry["acknowledged_at"].endswith("Z")
    assert "notice" not in entry


@pytest.mark.parametrize("value", ["true", "True", "1", "yes"])
def test_list_models_include_unacknowledged_lists_all(client, api_key, ack_models, value):
    token, _ = api_key
    needs_ack, early, acked = ack_models
    resp = client.get(f"/v1/models?include_unacknowledged={value}", headers={"Authorization": f"Bearer {token}"})
    data = resp.get_json()["data"]
    assert _find(data, needs_ack)["tags"] == ["needs_ack"]
    assert _find(data, needs_ack)["notice"] == "Be good."
    assert _find(data, early)["tags"] == ["early_access"]
    assert _find(data, early)["notice"]
    entry = _find(data, acked)
    assert entry["tags"] == []
    assert "notice" not in entry


@pytest.mark.parametrize("value", ["false", "0", ""])
def test_list_models_include_unacknowledged_false_hides(client, api_key, ack_models, value):
    token, _ = api_key
    needs_ack, early, acked = ack_models
    resp = client.get(f"/v1/models?include_unacknowledged={value}", headers={"Authorization": f"Bearer {token}"})
    ids = [m["id"] for m in resp.get_json()["data"]]
    assert needs_ack not in ids
    assert early not in ids
    assert acked in ids


def test_include_unacknowledged_keeps_blocked_model_hidden(app, client, api_key, ack_models):
    """The opt-in only reveals models awaiting acknowledgement, never blocked ones."""
    from lumen.extensions import db
    from lumen.models.model_config import ModelConfig
    token, _ = api_key
    needs_ack, _, _ = ack_models
    with app.app_context():
        mc = db.session.execute(select(ModelConfig).filter_by(model_name=needs_ack)).scalar_one()
        _make_model_blocked(mc.id)
    assert _find(_list(client, token, include_unacknowledged=True), needs_ack) is None


def test_include_unacknowledged_without_pool_lists_nothing(app, client, test_user, api_key):
    """A caller with no pool sees no models, with or without the opt-in."""
    token, _ = api_key
    with app.app_context():
        _add_model("ack-open", needs_ack=True)
        _add_model("plain")
    assert _list(client, token, include_unacknowledged=True) == []


def test_list_models_hides_aliases_of_unacknowledged_model(app, client, api_key, ack_models):
    from lumen.extensions import db
    from lumen.models.model_alias import ModelAlias
    from lumen.models.model_config import ModelConfig
    token, _ = api_key
    needs_ack, _, _ = ack_models
    with app.app_context():
        mc = db.session.execute(select(ModelConfig).filter_by(model_name=needs_ack)).scalar_one()
        db.session.add(ModelAlias(alias="ack-open-alias", model_config_id=mc.id))
        db.session.commit()
    assert _find(_list(client, token), "ack-open-alias") is None
    alias = _find(_list(client, token, include_unacknowledged=True), "ack-open-alias")
    assert alias["parent"] == needs_ack
    assert alias["tags"] == ["needs_ack"]


def test_get_model_returns_unacknowledged_models(client, api_key, ack_models):
    token, _ = api_key
    needs_ack, early, _ = ack_models
    for name, tag in ((needs_ack, "needs_ack"), (early, "early_access")):
        resp = client.get(f"/v1/models/{name}", headers={"Authorization": f"Bearer {token}"})
        assert resp.status_code == HTTPStatus.OK
        assert resp.get_json()["tags"] == [tag]
        assert resp.get_json()["notice"]


def test_monitor_token_list_ignores_include_unacknowledged(app, client, ack_models, monkeypatch):
    """The monitor token has no consent state: it sees every model either way, untagged."""
    monitor = "monitor-secret-token-include"
    monkeypatch.setitem(app.config, "YAML_DATA", {**app.config.get("YAML_DATA", {}),
                                                  "api": {"monitoring": {"token": monitor}}})
    for query in ("", "?include_unacknowledged=true"):
        data = client.get(f"/v1/models{query}", headers={"Authorization": f"Bearer {monitor}"}).get_json()["data"]
        for name in ack_models:
            entry = _find(data, name)
            assert entry is not None
            assert "tags" not in entry
            assert "notice" not in entry


def _consent_queries_during_list(app, client, token):
    """Return the SQL statements that read consent rows during GET /v1/models."""
    from sqlalchemy import event

    from lumen.extensions import db
    statements = []

    def _record(conn, cursor, statement, parameters, context, executemany):
        if "entity_model_consents" in statement:
            statements.append(statement)

    with app.app_context():
        engine = db.engine
    event.listen(engine, "before_cursor_execute", _record)
    try:
        resp = client.get("/v1/models", headers={"Authorization": f"Bearer {token}"})
        assert resp.status_code == HTTPStatus.OK
    finally:
        event.remove(engine, "before_cursor_execute", _record)
    return statements


def test_list_models_reads_consent_rows_once(app, client, test_user, test_model, api_key):
    token, _ = api_key
    with app.app_context():
        _grant_unlimited_pool(app, test_user["id"])
        _set_model_flag(app, test_model, needs_ack=True)
    assert len(_consent_queries_during_list(app, client, token)) == 1


def test_list_models_skips_consent_rows_when_nothing_permitted(app, client, test_user, test_model, api_key):
    """No pool means nothing is listed, so consent rows are never read."""
    token, _ = api_key
    with app.app_context():
        _set_model_flag(app, test_model, needs_ack=True)
    assert _consent_queries_during_list(app, client, token) == []


def test_get_model_unacked_needs_ack_returns_metadata_and_notice(
    app, client, test_user, test_model, test_model_endpoint, api_key,
):
    """GET /v1/models/<id> stops 404ing an un-acknowledged needs-ack model."""
    token, _ = api_key
    with app.app_context():
        _grant_unlimited_pool(app, test_user["id"])
        _set_model_flag(app, test_model, needs_ack=True, ack_message="Read me.")

    resp = client.get(
        f"/v1/models/{test_model['model_name']}",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == HTTPStatus.OK
    body = resp.get_json()
    assert body["id"] == test_model["model_name"]
    assert body["tags"] == ["needs_ack"]
    assert body["acknowledged_at"] is None
    assert body["notice"] == "Read me."


def test_get_model_blocked_still_404(app, client, test_user, test_model, api_key):
    token, _ = api_key
    with app.app_context():
        _make_model_blocked(test_model["id"])
    resp = client.get(
        f"/v1/models/{test_model['model_name']}",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == HTTPStatus.NOT_FOUND


def test_chat_completions_unacked_returns_consent_required_code(
    app, client, test_user, test_model, api_key,
):
    """An un-acknowledged consume call returns 403 with code: consent_required
    and a message pointing at the ack endpoint; blocked stays generic."""
    token, _ = api_key
    with app.app_context():
        _grant_unlimited_pool(app, test_user["id"])
        _set_model_flag(app, test_model, needs_ack=True)

    resp = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {token}"},
        json={"model": test_model["model_name"],
              "messages": [{"role": "user", "content": "hi"}]},
    )
    assert resp.status_code == HTTPStatus.FORBIDDEN
    err = resp.get_json()["error"]
    assert err["code"] == "consent_required"
    assert f"/v1/models/{test_model['model_name']}/acknowledge" in err["message"]

    # A genuinely blocked model keeps the generic 403 with no code.
    with app.app_context():
        _make_model_blocked(test_model["id"])
    # Written behind the app's back: refresh the snapshot as the Access dialog would.
    model_cache.refresh(app)
    resp = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {token}"},
        json={"model": test_model["model_name"],
              "messages": [{"role": "user", "content": "hi"}]},
    )
    assert resp.status_code == HTTPStatus.FORBIDDEN
    err = resp.get_json()["error"]
    assert "code" not in err
    assert err["message"] == "No access to this model"


def test_consent_required_hint_percent_encodes_model_name(
    app, client, test_user, test_model, api_key,
):
    """A model name with URL-reserved characters yields a working hint path."""
    token, _ = api_key
    with app.app_context():
        _grant_unlimited_pool(app, test_user["id"])
        _set_model_flag(app, test_model, needs_ack=True, model_name="my model?#%")

    resp = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {token}"},
        json={"model": "my model?#%",
              "messages": [{"role": "user", "content": "hi"}]},
    )
    assert resp.status_code == HTTPStatus.FORBIDDEN
    err = resp.get_json()["error"]
    assert err["code"] == "consent_required"
    assert "/v1/models/my%20model%3F%23%25/acknowledge" in err["message"]


def test_zero_pool_unacked_returns_generic_403(
    app, client, test_user, test_model, api_key, fresh_rate_limit,
):
    """A 0-coin entity on an un-acked model gets the generic 403, not
    consent_required: the acknowledge endpoint 404s this entity no matter what
    it acks, so pointing it there would be a dead end."""
    token, _ = api_key
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity_limit import EntityLimit
        db.session.add(EntityLimit(
            entity_id=test_user["id"], max_coins=0, refresh_coins=0, starting_coins=0,
        ))
        _set_model_flag(app, test_model, needs_ack=True)

    headers = {"Authorization": f"Bearer {token}"}
    resp = client.post(
        "/v1/chat/completions", headers=headers,
        json={"model": test_model["model_name"],
              "messages": [{"role": "user", "content": "hi"}]},
    )
    assert resp.status_code == HTTPStatus.FORBIDDEN
    assert "code" not in resp.get_json()["error"]

    ack = client.post(f"/v1/models/{test_model['model_name']}/acknowledge", headers=headers)
    assert ack.status_code == HTTPStatus.NOT_FOUND


def test_list_models_response_includes_required_openai_fields(
    app, client, test_user, test_model, test_model_endpoint, api_key,
):
    """Each model in /v1/models must carry the OpenAI-spec required fields:
    id, object='model', created (int), owned_by (str).
    See: https://platform.openai.com/docs/api-reference/models/object
    """
    token, _ = api_key
    with app.app_context():
        _grant_unlimited_pool(app, test_user["id"])

    resp = client.get("/v1/models", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == HTTPStatus.OK
    data = resp.get_json()["data"]
    assert data, "Expected at least one model in the list"
    for m in data:
        assert "id" in m
        assert m.get("object") == "model"
        assert isinstance(m.get("created"), int)
        assert isinstance(m.get("owned_by"), str)


# ---------------------------------------------------------------------------
# Upstream error pass-through
# ---------------------------------------------------------------------------
def _make_openai_error(error_cls, status, body):
    import httpx2
    req = httpx2.Request("POST", "http://upstream/v1/chat/completions")
    return error_cls(body.get("message", "error"),
                     response=httpx2.Response(status, request=req), body=body)


@pytest.mark.parametrize("body, expected_msg, expected_type", [
    # vLLM flat shape (the prod context-length error).
    ({"object": "error",
      "message": "Input length (48874 tokens) exceeds the maximum allowed length (48712 tokens).",
      "type": "BadRequestError", "code": 400},
     "Input length (48874 tokens) exceeds the maximum allowed length (48712 tokens).",
     "BadRequestError"),
    # OpenAI nested shape.
    ({"error": {"message": "too long", "type": "invalid_request_error"}},
     "too long", "invalid_request_error"),
])
def test_chat_completions_upstream_4xx_passes_through(
    app, client, monkeypatch, test_user, test_model, test_model_endpoint, api_key,
    body, expected_msg, expected_type,
):
    """A 4xx from the upstream (e.g. context-length exceeded) is the caller's
    mistake: surface the real status and message, not a generic 500 retry."""
    import openai

    from lumen.blueprints.api import routes
    token, _ = api_key
    with app.app_context():
        _grant_unlimited_pool(app, test_user["id"])

    exc = _make_openai_error(openai.BadRequestError, 400, body)

    class _FakeClient:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        @property
        def chat(self):
            def _create(**kwargs):
                raise exc
            return type("C", (), {"completions": type("X", (), {"create": staticmethod(_create)})()})()

    monkeypatch.setattr(routes.openai, "OpenAI", lambda *a, **k: _FakeClient())

    resp = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {token}"},
        json={"model": test_model["model_name"],
              "messages": [{"role": "user", "content": "hi"}]},
    )
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    err = resp.get_json()["error"]
    assert err["message"] == expected_msg
    assert err["type"] == expected_type


def test_chat_completions_upstream_5xx_is_generic_500(
    app, client, monkeypatch, test_user, test_model, test_model_endpoint, api_key,
):
    """A genuine upstream/transport failure stays a generic 500 retry message."""
    import openai

    from lumen.blueprints.api import routes
    token, _ = api_key
    with app.app_context():
        _grant_unlimited_pool(app, test_user["id"])

    exc = _make_openai_error(
        openai.InternalServerError, 500, {"message": "backend exploded"})

    class _FakeClient:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        @property
        def chat(self):
            def _create(**kwargs):
                raise exc
            return type("C", (), {"completions": type("X", (), {"create": staticmethod(_create)})()})()

    monkeypatch.setattr(routes.openai, "OpenAI", lambda *a, **k: _FakeClient())

    resp = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {token}"},
        json={"model": test_model["model_name"],
              "messages": [{"role": "user", "content": "hi"}]},
    )
    assert resp.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
    err = resp.get_json()["error"]
    assert err["message"] == "Upstream error. Please try again."
    assert "backend exploded" not in err["message"]


@pytest.mark.parametrize("status, passes_through", [
    (HTTPStatus.FOUND, False),
    (HTTPStatus.BAD_REQUEST, True),
    (HTTPStatus.NOT_FOUND, True),
])
def test_classify_upstream_error_only_4xx_passes_through(status, passes_through):
    """Only a 4xx is the caller's mistake. An APIStatusError carrying a status
    below 400 is not, and must become the generic 500 rather than leak through."""
    import openai

    from lumen.blueprints.api.routes import _classify_upstream_error
    exc = _make_openai_error(openai.APIStatusError, status,
                             {"error": {"message": "odd upstream reply", "type": "weird"}})
    msg, err_type, http_status = _classify_upstream_error(exc, "test")
    if passes_through:
        assert (msg, err_type, http_status) == ("odd upstream reply", "weird", status)
    else:
        assert (msg, err_type, http_status) == (
            "Upstream error. Please try again.", "api_error", HTTPStatus.INTERNAL_SERVER_ERROR)


def _connection_error(cause):
    """APIConnectionError chained from ``cause``, the way the openai client raises it."""
    import httpx2
    import openai
    req = httpx2.Request("POST", "http://unresolvable.invalid/v1/chat/completions")
    try:
        try:
            raise cause
        except Exception as inner:
            raise openai.APIConnectionError(request=req) from inner
    except openai.APIConnectionError as exc:
        return exc


def test_classify_upstream_error_connection_error_logs_one_short_warning(caplog):
    """An unreachable endpoint logs one WARNING with the root cause and no
    traceback, and the /v1 response stays the generic 500. The full chain is
    logged at DEBUG."""
    import httpx2
    import openai

    from lumen.blueprints.api.routes import _classify_upstream_error
    exc = _connection_error(httpx2.ConnectError("[Errno -2] Name or service not known"))
    # Call the classifier inside an except block, as every production caller
    # does: outside one, exc_info=True records an empty (None, None, None).
    with caplog.at_level(logging.DEBUG, logger="lumen.blueprints.api.routes"):
        try:
            raise exc
        except openai.APIConnectionError as raised:
            result = _classify_upstream_error(raised, "upstream LLM error (endpoint=7 http://h/v1 model=m)")

    assert result == ("Upstream error. Please try again.", "api_error", HTTPStatus.INTERNAL_SERVER_ERROR)
    loud = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(loud) == 1
    record = loud[0]
    assert record.levelno == logging.WARNING
    assert record.getMessage() == (
        "upstream LLM error (endpoint=7 http://h/v1 model=m): endpoint unreachable: "
        "[Errno -2] Name or service not known")
    assert record.exc_info is None

    debug = [r for r in caplog.records if r.levelno == logging.DEBUG]
    assert len(debug) == 1
    exc_type, exc_value, exc_tb = debug[0].exc_info
    assert exc_value is exc
    assert exc_type is type(exc)
    assert exc_tb is not None
    assert isinstance(exc_value.__cause__, httpx2.ConnectError)
    assert str(exc_value.__cause__) == "[Errno -2] Name or service not known"


def test_classify_upstream_error_timeout_is_endpoint_unreachable(caplog):
    """APITimeoutError is an APIConnectionError: same short warning, 'timed out'."""
    import httpx2
    import openai

    from lumen.blueprints.api.routes import _classify_upstream_error
    exc = openai.APITimeoutError(request=httpx2.Request("POST", "http://h/v1/chat/completions"))
    with caplog.at_level(logging.WARNING, logger="lumen.blueprints.api.routes"):
        result = _classify_upstream_error(exc, "ctx")

    assert result == ("Upstream error. Please try again.", "api_error", HTTPStatus.INTERNAL_SERVER_ERROR)
    assert [(r.levelno, r.getMessage(), r.exc_info) for r in caplog.records] == [
        (logging.WARNING, "ctx: endpoint unreachable: timed out", None)]


def test_classify_upstream_error_connection_error_never_logs_credential_chain(caplog):
    """A chain that quotes the request headers (an illegal API key) is never
    logged, not even as a DEBUG traceback."""
    from lumen.blueprints.api.routes import _classify_upstream_error

    class LocalProtocolError(Exception):
        pass

    exc = _connection_error(LocalProtocolError("Illegal header value b'Bearer sk-secret '"))
    with caplog.at_level(logging.DEBUG, logger="lumen.blueprints.api.routes"):
        _classify_upstream_error(exc, "ctx")

    assert all(r.exc_info is None for r in caplog.records)
    assert "sk-secret" not in caplog.text


def _upstream_503():
    import openai
    return _make_openai_error(openai.InternalServerError, 503,
                              {"error": {"message": "overloaded", "type": "server_error"}})


@pytest.mark.parametrize("exc_factory", [
    _upstream_503,
    lambda: RuntimeError("backend exploded"),
])
def test_classify_upstream_error_other_failures_keep_traceback(caplog, exc_factory):
    """A 5xx or any other exception still logs at ERROR with the traceback."""
    from lumen.blueprints.api.routes import _classify_upstream_error
    exc = exc_factory()
    try:
        raise exc
    except Exception as raised:
        with caplog.at_level(logging.WARNING, logger="lumen.blueprints.api.routes"):
            result = _classify_upstream_error(raised, "ctx")

    assert result == ("Upstream error. Please try again.", "api_error", HTTPStatus.INTERNAL_SERVER_ERROR)
    assert len(caplog.records) == 1
    assert caplog.records[0].levelno == logging.ERROR
    assert caplog.records[0].exc_info is not None


def test_chat_completions_streaming_error_emits_done(
    app, client, monkeypatch, test_user, test_model, test_model_endpoint, api_key,
):
    """A mid-stream upstream error still terminates the SSE stream with [DONE]."""
    from lumen.blueprints.api import routes
    token, _ = api_key
    with app.app_context():
        _grant_unlimited_pool(app, test_user["id"])

    class _Chunk:
        usage = None
        def model_dump(self, **_):
            return {"choices": [{"delta": {"content": "hi"}}]}

    def _stream():
        yield _Chunk()
        raise RuntimeError("upstream blew up mid-stream")

    class _FakeClient:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        @property
        def chat(self):
            def _create(**kwargs):
                return _stream()
            return type("C", (), {"completions": type("X", (), {"create": staticmethod(_create)})()})()

    monkeypatch.setattr(routes.openai, "OpenAI", lambda *a, **k: _FakeClient())

    resp = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {token}"},
        json={"model": test_model["model_name"],
              "messages": [{"role": "user", "content": "hi"}], "stream": True},
    )
    body = resp.get_data(as_text=True)
    assert '"error"' in body
    assert "data: [DONE]" in body


def test_chat_completions_streaming_records_duration(
    app, client, monkeypatch, test_user, test_model, test_model_endpoint, api_key,
):
    """A successful streaming /v1/chat/completions request records a non-zero
    duration in request_logs, consistent with the chat streaming path
    (send_message_stream in llm.py) which has always recorded duration."""
    from lumen.blueprints.api import routes
    token, _ = api_key
    with app.app_context():
        _grant_unlimited_pool(app, test_user["id"])

    class _Usage:
        prompt_tokens = 5
        completion_tokens = 7

    class _Chunk:
        def __init__(self, usage):
            self.usage = usage

        def model_dump(self, **_):
            return {"choices": [{"delta": {"content": "hi"}}]}

    def _stream():
        yield _Chunk(None)
        yield _Chunk(_Usage())

    class _FakeClient:
        def __enter__(self): return self
        def __exit__(self, *a): return False

        @property
        def chat(self):
            def _create(**kwargs):
                return _stream()
            return type("C", (), {"completions": type("X", (), {"create": staticmethod(_create)})()})()

    monkeypatch.setattr(routes.openai, "OpenAI", lambda *a, **k: _FakeClient())

    resp = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {token}"},
        json={"model": test_model["model_name"],
              "messages": [{"role": "user", "content": "hi"}], "stream": True},
    )
    body = resp.get_data(as_text=True)
    assert "data: [DONE]" in body

    with app.app_context():
        from sqlalchemy import select

        from lumen.extensions import db
        from lumen.models.request_log import RequestLog
        log = db.session.execute(select(RequestLog)).scalar_one()
        assert log.source == "api"
        assert log.input_tokens == 5
        assert log.output_tokens == 7
        assert log.duration > 0
        assert log.aborted is False  # a completed stream is not an abort


def _allow_model(app, test_user, test_model):
    """Grant the test user unlimited access to the test model."""
    with app.app_context():
        _grant_unlimited_pool(app, test_user["id"])


class _UsageChunk:
    """A final chunk carrying usage, so the generator reaches its billing block."""

    class usage:  # noqa: N801 - stands in for the OpenAI usage object
        prompt_tokens = 1
        completion_tokens = 1

    def model_dump(self, **_):
        return {"choices": [{"delta": {"content": "hi"}}]}


def _fake_openai(monkeypatch, routes, chunks):
    def _stream():
        yield from chunks

    class _FakeClient:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        @property
        def chat(self):
            def _create(**kwargs):
                return _stream()
            return type("C", (), {"completions": type("X", (), {"create": staticmethod(_create)})()})()

    monkeypatch.setattr(routes.openai, "OpenAI", lambda *a, **k: _FakeClient())


def test_streaming_error_after_billing_holds_no_connection(
    app, client, monkeypatch, test_user, test_model, test_model_endpoint, api_key,
):
    """The error-path yields must not run while a connection is checked out.

    Billing checks a connection back out mid-generator, so an error raised after it
    left the connection held across the two error events. A client that has gone
    away never lets those yields finish, so the connection stayed checked out for
    the life of the process.
    """
    from lumen.blueprints.api import routes
    from lumen.services import llm as llm_service
    token, _ = api_key
    _allow_model(app, test_user, test_model)
    with app.app_context():
        from lumen.extensions import db
        pool = db.engine.pool

    def boom(*a, **k):
        raise RuntimeError("billing blew up")

    _fake_openai(monkeypatch, routes, [_UsageChunk()])
    monkeypatch.setattr(llm_service, "_record_api_key_usage", boom)

    resp = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {token}"},
        json={"model": test_model["model_name"],
              "messages": [{"role": "user", "content": "hi"}], "stream": True},
    )
    assert resp.status_code == HTTPStatus.OK
    # Laziness is required: a buffered response would already have run teardown
    # and hidden any leak.
    assert resp.is_streamed

    saw_error = False
    try:
        for raw in resp.response:
            if b'"error"' in raw:
                saw_error = True
                assert pool.checkedout() == 0, (
                    "DB connection checked out while the error event is in flight"
                )
        assert saw_error
    finally:
        resp.close()


def test_streaming_billing_error_is_not_reported_as_an_upstream_error(
    app, client, monkeypatch, test_user, test_model, test_model_endpoint, api_key,
):
    """A failed commit is not the endpoint's fault, and must not be blamed on it.

    The stream ran to completion and the client already holds every chunk; only
    the accounting failed. The abort metric keeps the two apart via ``phase``,
    but the error event and the log line went through the upstream classifier,
    so both named an endpoint and a model that had done nothing wrong -- an
    operator following either goes hunting a backend problem that does not
    exist.
    """
    from lumen.blueprints.api import routes
    from lumen.services import llm as llm_service
    token, _ = api_key
    _allow_model(app, test_user, test_model)

    def boom(*a, **k):
        raise RuntimeError("billing blew up")

    _fake_openai(monkeypatch, routes, [_UsageChunk()])
    monkeypatch.setattr(llm_service, "_record_api_key_usage", boom)

    resp = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {token}"},
        json={"model": test_model["model_name"],
              "messages": [{"role": "user", "content": "hi"}], "stream": True},
    )
    assert resp.status_code == HTTPStatus.OK
    try:
        body = b"".join(resp.response)
    finally:
        resp.close()

    assert b'"error"' in body, "the billing failure was not reported to the client at all"
    assert b"Upstream error" not in body, (
        "a billing failure was reported to the client as an upstream failure"
    )


def test_streaming_abandoned_by_client_releases_connection(
    app, client, monkeypatch, test_user, test_model, test_model_endpoint, api_key,
):
    """Closing the stream early must not leave a connection checked out.

    The GeneratorExit path logs an aborted request, which checks a connection back
    out after the session was released before the LLM call. Note this passes with or
    without the generator's own ``finally``: Werkzeug always closes the iterable, so
    the app-context teardown covers this case. The ``finally`` is there for the case
    that cannot be reproduced in-process — an iterable abandoned without close, which
    is what leaves the context unpopped and the connection held for good.
    """
    from lumen.blueprints.api import routes
    token, _ = api_key
    _allow_model(app, test_user, test_model)
    with app.app_context():
        from lumen.extensions import db
        pool = db.engine.pool

    _fake_openai(monkeypatch, routes, [_UsageChunk(), _UsageChunk()])

    resp = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {token}"},
        json={"model": test_model["model_name"],
              "messages": [{"role": "user", "content": "hi"}], "stream": True},
    )
    assert resp.is_streamed
    next(iter(resp.response))  # one event, then walk away mid-stream
    resp.close()

    assert pool.checkedout() == 0


def test_streaming_abort_closes_upstream_before_logging(
    app, client, monkeypatch, test_user, test_model, test_model_endpoint, api_key,
):
    """The upstream client closes — aborting the backend — before the abort log.

    Exiting ``with openai.OpenAI(...)`` aborts the upstream generation promptly.
    While that ``with`` sat outside the ``try``, the ``except GeneratorExit``
    handler's DB round-trip ran first and the backend kept generating for its
    whole duration.
    """
    from lumen.blueprints.api import routes
    from lumen.services import llm as llm_service
    token, _ = api_key
    _allow_model(app, test_user, test_model)

    events = []

    def _stream():
        yield _UsageChunk()
        yield _UsageChunk()

    class _ClosingClient:
        def __enter__(self): return self

        def __exit__(self, *a):
            events.append("upstream closed")
            return False

        @property
        def chat(self):
            def _create(**kwargs):
                return _stream()
            return type("C", (), {"completions": type("X", (), {"create": staticmethod(_create)})()})()

    monkeypatch.setattr(routes.openai, "OpenAI", lambda *a, **k: _ClosingClient())

    real_record = llm_service.record_aborted_request

    def _spy(*a, **k):
        events.append("abort logged")
        return real_record(*a, **k)

    monkeypatch.setattr(llm_service, "record_aborted_request", _spy)

    resp = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {token}"},
        json={"model": test_model["model_name"],
              "messages": [{"role": "user", "content": "hi"}], "stream": True},
    )
    assert resp.is_streamed
    next(iter(resp.response))  # one event, then walk away mid-stream
    resp.close()

    assert events == ["upstream closed", "abort logged"]

    with app.app_context():
        from sqlalchemy import select

        from lumen.extensions import db
        from lumen.models.request_log import RequestLog
        logs = db.session.execute(
            select(RequestLog).filter_by(entity_id=test_user["id"])
        ).scalars().all()
    assert len(logs) == 1
    # The first chunk already carried usage, so the abort is billed exactly —
    # 1 input @ $1/M + 1 output @ $2/M — rather than estimated.
    assert logs[0].aborted is True
    assert (logs[0].input_tokens, logs[0].output_tokens) == (1, 1)
    assert float(logs[0].cost) == pytest.approx(0.000003)


class _ContentChunk:
    """A content-delta chunk with no usage — the shape an abort must estimate from."""

    usage = None

    def __init__(self, text="hi"):
        self.text = text
        self.choices = [type("Choice", (), {"delta": type("Delta", (), {"content": text})()})()]

    def model_dump(self, **_):
        return {"choices": [{"delta": {"content": self.text}}]}


def test_streaming_disconnect_bills_estimated_usage(
    app, client, monkeypatch, test_user, test_model, test_model_endpoint, api_key,
):
    """A client that hangs up mid-stream is billed for what the backend produced.

    No usage chunk arrived, so the counts are estimates: the prompt from its
    character count, the output as one token per content delta delivered. A
    zero-cost row here (the old behaviour) meant anyone could stream, disconnect
    before the terminal chunk, and pay nothing — repeatably.
    """
    import threading

    from sqlalchemy import select

    from lumen.blueprints.api import routes
    from lumen.extensions import db
    from lumen.models.api_key import APIKey
    from lumen.models.entity_balance import EntityBalance
    from lumen.models.entity_limit import EntityLimit
    from lumen.models.request_log import RequestLog

    token, key_id = api_key
    with app.app_context():
        db.session.add(EntityLimit(
            entity_id=test_user["id"], max_coins=10, refresh_coins=0, starting_coins=10,
        ))
        db.session.add(EntityBalance(entity_id=test_user["id"], coins_left=10))
        db.session.commit()

    disconnected = threading.Event()
    monkeypatch.setattr(routes, "client_disconnect_event", lambda: disconnected)
    _fake_openai(monkeypatch, routes, [_ContentChunk(), _ContentChunk(), _ContentChunk()])

    resp = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {token}"},
        json={"model": test_model["model_name"],
              "messages": [{"role": "user", "content": "x" * 400}], "stream": True},
    )
    assert resp.is_streamed
    events = iter(resp.response)
    next(events)  # one content delta delivered
    disconnected.set()
    assert list(events) == []  # the stream stops itself — no [DONE]
    resp.close()

    with app.app_context():
        log = db.session.execute(
            select(RequestLog).filter_by(entity_id=test_user["id"])
        ).scalar_one()
        assert log.aborted is True
        assert log.input_tokens == 100  # 400 prompt characters / 4
        assert log.output_tokens == 1   # one content delta made it out
        # 100 input @ $1/M + 1 output @ $2/M
        assert float(log.cost) == pytest.approx(0.000102)
        balance = db.session.execute(
            select(EntityBalance).filter_by(entity_id=test_user["id"])
        ).scalar_one()
        assert float(balance.coins_left) == pytest.approx(10 - 0.000102)
        # the per-key totals move too, exactly as on the completed path
        key = db.session.get(APIKey, key_id)
        assert (key.input_tokens, key.output_tokens) == (100, 1)
        assert float(key.cost) == pytest.approx(0.000102)


def test_streaming_disconnect_bills_cache_usage_exactly(
    app, client, monkeypatch, test_user, test_model, test_model_endpoint, api_key,
):
    """A stream aborted after its usage chunk bills the cached split at its own rates.

    The content delta goes out, the client hangs up, then the usage chunk lands:
    the abort bills the exact usage, so the cached read and write rates and
    counts must reach ``estimate_abort_usage`` and ``record_stream_abort``.
    Rates and usage match ``test_api_chat_bills_cache_write``.
    """
    import threading

    from lumen.blueprints.api import routes
    from lumen.extensions import db
    from lumen.models.api_key import APIKey
    from lumen.models.entity_balance import EntityBalance
    from lumen.models.entity_limit import EntityLimit
    from lumen.models.model_config import ModelConfig
    from lumen.models.request_log import RequestLog

    token, key_id = api_key
    with app.app_context():
        model = db.session.get(ModelConfig, test_model["id"])
        model.input_cost_per_million = 2
        model.output_cost_per_million = 4
        model.cached_input_cost_per_million = 0.5
        model.cache_write_cost_per_million = 0.25
        db.session.add(EntityLimit(
            entity_id=test_user["id"], max_coins=10, refresh_coins=0, starting_coins=10,
        ))
        db.session.add(EntityBalance(entity_id=test_user["id"], coins_left=10))
        db.session.commit()
        model_cache.refresh(app)

    disconnected = threading.Event()
    monkeypatch.setattr(routes, "client_disconnect_event", lambda: disconnected)
    usage_chunk = _UsageChunk()
    usage_chunk.usage = SimpleNamespace(
        prompt_tokens=1_000_000, completion_tokens=100_000,
        prompt_tokens_details=SimpleNamespace(cached_tokens=250_000,
                                              cache_creation_input_tokens=125_000))

    def _stream():
        yield _ContentChunk()
        disconnected.set()  # client goes away just as the usage chunk arrives
        yield usage_chunk

    _fake_openai(monkeypatch, routes, _stream())

    resp = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {token}"},
        json={"model": test_model["model_name"],
              "messages": [{"role": "user", "content": "hi"}], "stream": True},
    )
    assert resp.is_streamed
    events = iter(resp.response)
    next(events)  # the content delta
    assert list(events) == []  # the stream stops itself — no [DONE]
    resp.close()

    with app.app_context():
        log = db.session.execute(
            select(RequestLog).filter_by(entity_id=test_user["id"])
        ).scalar_one()
        assert log.aborted is True
        # 625k ordinary @ $2/M + 250k read @ $0.5/M + 125k write @ $0.25/M + 100k output @ $4/M
        assert float(log.cost) == pytest.approx(1.80625)
        assert log.input_tokens == 1_000_000
        assert log.cached_input_tokens == 250_000
        assert log.cache_write_tokens == 125_000
        key = db.session.get(APIKey, key_id)
        assert (key.cached_input_tokens, key.cache_write_tokens) == (250_000, 125_000)


# ---------------------------------------------------------------------------
# Upstream call bounds — every proxy client the API path builds must carry a
# timeout, and the streaming one must never auto-retry. Unbounded, the SDK's
# own defaults (600 s, two retries) let one stalled backend pin a WSGI worker
# thread for ~30 minutes on a single client request.
#
# The audio case is exercised here rather than in test_api_audio.py so all four
# proxy clients are covered in one place alongside the chat ones.
# ---------------------------------------------------------------------------

@pytest.fixture
def fresh_rate_limit(app):
    """Give this test the full per-key rate-limit budget, and leave it clean.

    The /v1 limiter is keyed on the API key's id over in-memory storage, and
    ``clean_db`` lets SQLite hand out id 1 again for every test's key — so the
    whole suite shares one 30-per-minute bucket. Tests that add API calls tip
    unrelated later tests into 429 unless they reset it; that is exactly how
    adding the tests below first surfaced.
    """
    from lumen.extensions import limiter
    with app.app_context():
        limiter.reset()
    yield
    with app.app_context():
        limiter.reset()


@pytest.fixture(autouse=True)
def _own_rate_limit_budget(fresh_rate_limit):
    """Every test here starts with a full budget: chat, completions, messages and
    audio share one per-key bucket (#601), so this module's calls would otherwise
    add up with the neighbouring modules' into 429s."""


def _capturing_openai(monkeypatch, routes, create):
    """Patch openai.OpenAI and return the list of kwargs each construction got."""
    calls = []

    class _FakeClient:
        def __enter__(self): return self

        def __exit__(self, *a): return False

        @property
        def chat(self):
            return type("C", (), {
                "completions": type("X", (), {"create": staticmethod(create)})(),
            })()

        @property
        def audio(self):
            return type("A", (), {
                "transcriptions": type("T", (), {"create": staticmethod(create)})(),
                "translations": type("R", (), {"create": staticmethod(create)})(),
            })()

        @property
        def embeddings(self):
            return type("E", (), {"create": staticmethod(create)})()

        def post(self, path, *, cast_to, body=None):
            return create(path=path, body=body)

    def _factory(*a, **kw):
        calls.append(kw)
        return _FakeClient()

    monkeypatch.setattr(routes.openai, "OpenAI", _factory)
    return calls


class _NonStreamResponse:
    """The shape _complete_and_bill expects back from a non-streaming call."""

    class usage:  # noqa: N801 - stands in for the OpenAI usage object
        prompt_tokens = 1
        completion_tokens = 1

    def model_dump(self, **_):
        return {"choices": [{"message": {"role": "assistant", "content": "hi"}}]}


def _chat_post(client, token, model_name, stream):
    return client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {token}"},
        json={"model": model_name,
              "messages": [{"role": "user", "content": "hi"}], "stream": stream},
    )


@pytest.mark.parametrize("stream", [False, True])
def test_api_chat_bills_cached_input(app, client, monkeypatch, test_user, test_model,
                                     test_model_endpoint, api_key, fresh_rate_limit, stream):
    from lumen.blueprints.api import routes
    from lumen.extensions import db
    from lumen.models.model_config import ModelConfig
    from lumen.models.request_log import RequestLog

    token, _ = api_key
    _allow_model(app, test_user, test_model)
    with app.app_context():
        model = db.session.get(ModelConfig, test_model["id"])
        model.input_cost_per_million = 2
        model.output_cost_per_million = 4
        model.cached_input_cost_per_million = 0.5
        db.session.commit()
        model_cache.refresh(app)

    usage = SimpleNamespace(prompt_tokens=1_000_000, completion_tokens=100_000,
                            prompt_tokens_details=SimpleNamespace(cached_tokens=250_000))
    if stream:
        chunk = _UsageChunk()
        chunk.usage = usage
        _capturing_openai(monkeypatch, routes, lambda **kw: iter([chunk]))
    else:
        response = _NonStreamResponse()
        response.usage = usage
        _capturing_openai(monkeypatch, routes, lambda **kw: response)

    result = _chat_post(client, token, test_model["model_name"], stream)
    assert result.status_code == HTTPStatus.OK
    if stream:
        assert "data: [DONE]" in result.get_data(as_text=True)
    with app.app_context():
        log = db.session.execute(select(RequestLog).filter_by(entity_id=test_user["id"])).scalar_one()
        assert float(log.cost) == pytest.approx(2.025)
        assert log.input_tokens == 1_000_000
        # The split the cost came from is recorded too, so the stored cost can be
        # checked against the tokens later.
        assert log.cached_input_tokens == 250_000


@pytest.mark.parametrize("stream", [False, True])
def test_api_chat_bills_cache_write(app, client, monkeypatch, test_user, test_model,
                                    test_model_endpoint, api_key, fresh_rate_limit, stream):
    from lumen.blueprints.api import routes
    from lumen.extensions import db
    from lumen.models.model_config import ModelConfig
    from lumen.models.request_log import RequestLog

    token, _ = api_key
    _allow_model(app, test_user, test_model)
    with app.app_context():
        model = db.session.get(ModelConfig, test_model["id"])
        model.input_cost_per_million = 2
        model.output_cost_per_million = 4
        model.cached_input_cost_per_million = 0.5
        model.cache_write_cost_per_million = 0.25
        db.session.commit()
        model_cache.refresh(app)

    usage = SimpleNamespace(prompt_tokens=1_000_000, completion_tokens=100_000,
                            prompt_tokens_details=SimpleNamespace(cached_tokens=250_000,
                                                                  cache_creation_input_tokens=125_000))
    if stream:
        chunk = _UsageChunk()
        chunk.usage = usage
        _capturing_openai(monkeypatch, routes, lambda **kw: iter([chunk]))
    else:
        response = _NonStreamResponse()
        response.usage = usage
        _capturing_openai(monkeypatch, routes, lambda **kw: response)

    result = _chat_post(client, token, test_model["model_name"], stream)
    assert result.status_code == HTTPStatus.OK
    if stream:
        assert "data: [DONE]" in result.get_data(as_text=True)
    with app.app_context():
        log = db.session.execute(select(RequestLog).filter_by(entity_id=test_user["id"])).scalar_one()
        assert float(log.cost) == pytest.approx(1.80625)
        assert log.input_tokens == 1_000_000
        assert log.cached_input_tokens == 250_000
        assert log.cache_write_tokens == 125_000


@pytest.mark.parametrize("stream", [False, True])
def test_api_chat_records_anthropic_style_usage_at_the_same_totals(
    app, client, monkeypatch, test_user, test_model, test_model_endpoint, api_key, fresh_rate_limit, stream,
):
    """An Anthropic-style usage object leaves the cached parts out of
    ``input_tokens``. Normalized, it records the same prompt total and the same
    split an OpenAI-style object would, so the stored metrics (and the stats
    built from them) mean one thing whatever backend answered."""
    from lumen.blueprints.api import routes
    from lumen.extensions import db
    from lumen.models.model_config import ModelConfig
    from lumen.models.request_log import RequestLog

    token, _ = api_key
    _allow_model(app, test_user, test_model)
    with app.app_context():
        model = db.session.get(ModelConfig, test_model["id"])
        model.input_cost_per_million = 2
        model.output_cost_per_million = 4
        model.cached_input_cost_per_million = 0.5
        model.cache_write_cost_per_million = 0.25
        db.session.commit()
        model_cache.refresh(app)

    # 625k ordinary + 250k read + 125k written = the 1M prompt the OpenAI-style
    # object in test_api_chat_bills_cache_write reports as prompt_tokens.
    usage = SimpleNamespace(input_tokens=625_000, output_tokens=100_000,
                            cache_read_input_tokens=250_000,
                            cache_creation_input_tokens=125_000)
    if stream:
        chunk = _UsageChunk()
        chunk.usage = usage
        _capturing_openai(monkeypatch, routes, lambda **kw: iter([chunk]))
    else:
        response = _NonStreamResponse()
        response.usage = usage
        _capturing_openai(monkeypatch, routes, lambda **kw: response)

    result = _chat_post(client, token, test_model["model_name"], stream)
    assert result.status_code == HTTPStatus.OK
    if stream:
        assert "data: [DONE]" in result.get_data(as_text=True)
    with app.app_context():
        log = db.session.execute(select(RequestLog).filter_by(entity_id=test_user["id"])).scalar_one()
        assert float(log.cost) == pytest.approx(1.80625)
        assert log.input_tokens == 1_000_000
        assert log.cached_input_tokens == 250_000
        assert log.cache_write_tokens == 125_000


@pytest.mark.parametrize("stream", [False, True])
def test_api_chat_bills_cache_write_without_a_cached_rate(app, client, monkeypatch, test_user, test_model,
                                                          test_model_endpoint, api_key, fresh_rate_limit, stream):
    """A model may price writes only. The unset read rate must bill those tokens
    at the input price instead of raising after the upstream already served the
    request, which would leave it unlogged and free."""
    from lumen.blueprints.api import routes
    from lumen.extensions import db
    from lumen.models.model_config import ModelConfig
    from lumen.models.request_log import RequestLog

    token, _ = api_key
    _allow_model(app, test_user, test_model)
    with app.app_context():
        model = db.session.get(ModelConfig, test_model["id"])
        model.input_cost_per_million = 2
        model.output_cost_per_million = 4
        model.cached_input_cost_per_million = None
        model.cache_write_cost_per_million = 0.25
        db.session.commit()
        model_cache.refresh(app)

    usage = SimpleNamespace(prompt_tokens=1_000_000, completion_tokens=100_000,
                            prompt_tokens_details=SimpleNamespace(cached_tokens=250_000,
                                                                  cache_creation_input_tokens=125_000))
    if stream:
        chunk = _UsageChunk()
        chunk.usage = usage
        _capturing_openai(monkeypatch, routes, lambda **kw: iter([chunk]))
    else:
        response = _NonStreamResponse()
        response.usage = usage
        _capturing_openai(monkeypatch, routes, lambda **kw: response)

    result = _chat_post(client, token, test_model["model_name"], stream)
    assert result.status_code == HTTPStatus.OK
    if stream:
        # Draining the stream is what runs the billing path for a streamed reply.
        assert "data: [DONE]" in result.get_data(as_text=True)
    with app.app_context():
        log = db.session.execute(select(RequestLog).filter_by(entity_id=test_user["id"])).scalar_one()
        assert float(log.cost) == pytest.approx(2.18125)
        assert log.cached_input_tokens == 250_000
        assert log.cache_write_tokens == 125_000


def test_api_completions_reports_and_bills_cached_input(
    app, client, monkeypatch, test_user, test_model, test_model_endpoint, api_key, fresh_rate_limit,
):
    """The legacy endpoint rebuilds its ``usage`` object instead of forwarding
    the upstream's, so it must restate the cached-prompt breakdown: a
    cache-aware client prices whatever it is told, and without the breakdown it
    would charge the whole prompt at the input rate and disagree with the bill."""
    from lumen.blueprints.api import routes
    from lumen.extensions import db
    from lumen.models.model_config import ModelConfig
    from lumen.models.request_log import RequestLog

    token, _ = api_key
    _allow_model(app, test_user, test_model)
    with app.app_context():
        model = db.session.get(ModelConfig, test_model["id"])
        model.input_cost_per_million = 2
        model.output_cost_per_million = 4
        model.cached_input_cost_per_million = 0.5
        db.session.commit()
        model_cache.refresh(app)

    class _CompletionResponse:
        id = "cmpl-cached"
        created = 0
        model = "upstream-name"
        usage = SimpleNamespace(prompt_tokens=1_000_000, completion_tokens=100_000,
                                total_tokens=1_100_000,
                                prompt_tokens_details=SimpleNamespace(cached_tokens=250_000))
        choices = [SimpleNamespace(message=SimpleNamespace(content="hi"), finish_reason="stop")]

    _capturing_openai(monkeypatch, routes, lambda **kw: _CompletionResponse())

    result = client.post(
        "/v1/completions", headers={"Authorization": f"Bearer {token}"},
        json={"model": test_model["model_name"], "prompt": "hi"},
    )
    assert result.status_code == HTTPStatus.OK
    assert result.get_json()["usage"] == {
        "prompt_tokens": 1_000_000,
        "completion_tokens": 100_000,
        "total_tokens": 1_100_000,
        "prompt_tokens_details": {
            "cached_tokens": 250_000,
        },
    }
    with app.app_context():
        log = db.session.execute(select(RequestLog).filter_by(entity_id=test_user["id"])).scalar_one()
        assert float(log.cost) == pytest.approx(2.025)
        # Nothing reported a cache write, and the remainder of the prompt is
        # not one: it bills as ordinary input and stays unrecorded.
        assert log.cache_write_tokens is None


def test_api_completions_reports_and_bills_cache_write(
    app, client, monkeypatch, test_user, test_model, test_model_endpoint, api_key, fresh_rate_limit,
):
    """The legacy endpoint restates the creation count too, priced with the rate."""
    from lumen.blueprints.api import routes
    from lumen.extensions import db
    from lumen.models.model_config import ModelConfig
    from lumen.models.request_log import RequestLog

    token, _ = api_key
    _allow_model(app, test_user, test_model)
    with app.app_context():
        model = db.session.get(ModelConfig, test_model["id"])
        model.input_cost_per_million = 2
        model.output_cost_per_million = 4
        model.cached_input_cost_per_million = 0.5
        model.cache_write_cost_per_million = 0.25
        db.session.commit()
        model_cache.refresh(app)

    class _CompletionResponse:
        id = "cmpl-cachewrite"
        created = 0
        model = "upstream-name"
        usage = SimpleNamespace(
            prompt_tokens=1_000_000, completion_tokens=100_000, total_tokens=1_100_000,
            prompt_tokens_details=SimpleNamespace(cached_tokens=250_000,
                                                  cache_creation_input_tokens=125_000))
        choices = [SimpleNamespace(message=SimpleNamespace(content="hi"), finish_reason="stop")]

    _capturing_openai(monkeypatch, routes, lambda **kw: _CompletionResponse())

    result = client.post(
        "/v1/completions", headers={"Authorization": f"Bearer {token}"},
        json={"model": test_model["model_name"], "prompt": "hi"},
    )
    assert result.status_code == HTTPStatus.OK
    assert result.get_json()["usage"] == {
        "prompt_tokens": 1_000_000,
        "completion_tokens": 100_000,
        "total_tokens": 1_100_000,
        "prompt_tokens_details": {
            "cached_tokens": 250_000,
            "cache_creation_input_tokens": 125_000,
        },
    }
    with app.app_context():
        log = db.session.execute(select(RequestLog).filter_by(entity_id=test_user["id"])).scalar_one()
        assert float(log.cost) == pytest.approx(1.80625)
        assert log.cache_write_tokens == 125_000


def test_api_completions_omits_the_breakdown_without_cache_fields(
    app, client, monkeypatch, test_user, test_model, test_model_endpoint, api_key, fresh_rate_limit,
):
    """No cache count reported: the rebuilt usage carries no breakdown, because
    the endpoint only restates what the upstream sent."""
    from lumen.blueprints.api import routes

    token, _ = api_key
    _allow_model(app, test_user, test_model)

    class _CompletionResponse:
        id = "cmpl-plain"
        created = 0
        model = "upstream-name"
        usage = SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15)
        choices = [SimpleNamespace(message=SimpleNamespace(content="hi"), finish_reason="stop")]

    _capturing_openai(monkeypatch, routes, lambda **kw: _CompletionResponse())

    result = client.post(
        "/v1/completions", headers={"Authorization": f"Bearer {token}"},
        json={"model": test_model["model_name"], "prompt": "hi"},
    )
    assert result.status_code == HTTPStatus.OK
    assert result.get_json()["usage"] == {
        "prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15,
    }


def test_non_streaming_chat_client_is_bounded(
    app, client, monkeypatch, test_user, test_model, test_model_endpoint, api_key,
    fresh_rate_limit,
):
    """connect and read bounded separately; retries allowed — this attempt is
    finished and nothing has been sent to the client yet."""
    import openai

    from lumen.blueprints.api import routes
    token, _ = api_key
    _allow_model(app, test_user, test_model)
    calls = _capturing_openai(monkeypatch, routes, lambda **kw: _NonStreamResponse())

    assert _chat_post(client, token, test_model["model_name"], False).status_code == HTTPStatus.OK
    assert len(calls) == 1
    timeout = calls[0]["timeout"]
    assert isinstance(timeout, openai.Timeout)  # openai.Timeout IS httpx.Timeout
    # read/write use LLM_REQUEST_TIMEOUT here, not the streaming inter-chunk
    # bound: with no chunks to pace it, this caps the whole generation.
    assert (timeout.connect, timeout.read, timeout.write, timeout.pool) == (5.0, 600.0, 600.0, 5.0)
    assert calls[0]["max_retries"] == 1


def test_non_streaming_chat_bounds_come_from_config(
    app, client, monkeypatch, test_user, test_model, test_model_endpoint, api_key,
    fresh_rate_limit,
):
    from lumen.blueprints.api import routes
    token, _ = api_key
    _allow_model(app, test_user, test_model)
    monkeypatch.setitem(app.config, "LLM_CONNECT_TIMEOUT", 2.5)
    monkeypatch.setitem(app.config, "LLM_REQUEST_TIMEOUT", 33.0)
    monkeypatch.setitem(app.config, "LLM_MAX_RETRIES", 3)
    calls = _capturing_openai(monkeypatch, routes, lambda **kw: _NonStreamResponse())

    _chat_post(client, token, test_model["model_name"], False)
    assert (calls[0]["timeout"].connect, calls[0]["timeout"].read) == (2.5, 33.0)
    assert calls[0]["max_retries"] == 3


def test_streaming_chat_client_is_bounded_and_never_retries(
    app, client, monkeypatch, test_user, test_model, test_model_endpoint, api_key,
    fresh_rate_limit,
):
    """A retried stream restarts the whole generation while the first attempt may
    still be draining upstream — two backend generations for one client request,
    with chunks already sent that cannot be un-sent."""
    import openai

    from lumen.blueprints.api import routes
    token, _ = api_key
    _allow_model(app, test_user, test_model)
    # Even with retries configured, the streaming client must ask for none.
    monkeypatch.setitem(app.config, "LLM_MAX_RETRIES", 4)
    calls = _capturing_openai(monkeypatch, routes, lambda **kw: iter([_UsageChunk()]))

    body = _chat_post(client, token, test_model["model_name"], True).get_data(as_text=True)
    assert "data: [DONE]" in body
    assert len(calls) == 1
    assert isinstance(calls[0]["timeout"], openai.Timeout)
    assert calls[0]["timeout"].read == 300.0
    assert calls[0]["max_retries"] == 0


def test_streaming_bounds_are_captured_into_the_generator_closure():
    """The bounds must be read in the view and closed over, not read inside
    ``generate()``.

    The response generator runs after the request's contexts are gone, on
    whatever worker thread iterates the body: no ``current_app``, so a lazy
    ``upstream_call_bounds()`` there is a 500 on every stream in production.
    Nothing in this suite can catch that at runtime — the session-scoped ``app``
    fixture holds an app context for the whole run, and Flask's test client
    preserves the request context across the body iteration too, so a misplaced
    read still finds both. So assert the structure instead, the same way
    ``test_no_stream_with_context.py`` does: ``timeout`` must be a free variable
    of ``generate`` (bound in the enclosing view) and not one of its locals.
    """
    from lumen.blueprints.api import routes

    generate = next(
        c for c in routes._do_chat.__code__.co_consts
        if getattr(c, "co_name", None) == "generate"
    )
    assert "timeout" in generate.co_freevars, (
        "the streaming client's timeout is not captured from the view — if it is "
        "read inside generate(), there is no current_app there in production"
    )
    assert "timeout" not in generate.co_varnames


def test_audio_client_is_bounded(
    app, client, monkeypatch, test_user, test_model, audio_model, test_model_endpoint, api_key,
    fresh_rate_limit,
):
    from io import BytesIO

    import openai

    from lumen.blueprints.api import routes
    token, _ = api_key
    _allow_model(app, test_user, test_model)
    calls = _capturing_openai(
        monkeypatch, routes,
        lambda **kw: type("R", (), {"model_dump": lambda self, **_: {"text": "hi"}})(),
    )

    resp = client.post(
        "/v1/audio/transcriptions",
        headers={"Authorization": f"Bearer {token}"},
        data={"model": test_model["model_name"], "file": (BytesIO(b"audio"), "a.flac")},
        content_type="multipart/form-data",
    )
    assert resp.status_code == HTTPStatus.OK
    assert len(calls) == 1
    timeout = calls[0]["timeout"]
    assert isinstance(timeout, openai.Timeout)
    # write bounds the upload of the audio file, read the transcription itself.
    # Both use LLM_REQUEST_TIMEOUT: transcribing a large file has no chunks to
    # pace it and legitimately takes minutes.
    assert (timeout.connect, timeout.read, timeout.write) == (5.0, 600.0, 600.0)
    assert calls[0]["max_retries"] == 1


# ---------------------------------------------------------------------------
# lumen_stream_aborts_total, API side. F1's lesson was that a monitoring hook
# nobody proves fires is worse than none, so these assert the increment.
# ---------------------------------------------------------------------------

def _abort_count(source, reason):
    from prometheus_client import REGISTRY
    return REGISTRY.get_sample_value(
        "lumen_stream_aborts_total", {"source": source, "reason": reason}) or 0.0


def test_api_stream_disconnect_increments_the_abort_counter(
    app, client, monkeypatch, test_user, test_model, test_model_endpoint, api_key,
    fresh_rate_limit,
):
    import threading

    from lumen.blueprints.api import routes
    token, _ = api_key
    _allow_model(app, test_user, test_model)
    disconnected = threading.Event()
    monkeypatch.setattr(routes, "client_disconnect_event", lambda: disconnected)
    _fake_openai(monkeypatch, routes, [_ContentChunk(), _ContentChunk(), _UsageChunk()])
    before = _abort_count("api", "disconnect")
    before_err = _abort_count("api", "upstream_error")

    resp = _chat_post(client, token, test_model["model_name"], True)
    assert resp.is_streamed
    events = iter(resp.response)
    next(events)
    disconnected.set()
    assert list(events) == []
    resp.close()

    assert _abort_count("api", "disconnect") == before + 1
    # the other reason is untouched — the label really discriminates
    assert _abort_count("api", "upstream_error") == before_err


def test_api_stream_upstream_error_increments_its_own_reason(
    app, client, monkeypatch, test_user, test_model, test_model_endpoint, api_key,
    fresh_rate_limit,
):
    """A broken backend must not look like clients hanging up."""
    from lumen.blueprints.api import routes
    token, _ = api_key
    _allow_model(app, test_user, test_model)

    def _boom():
        yield _ContentChunk()
        raise RuntimeError("upstream blew up mid-stream")

    _capturing_openai(monkeypatch, routes, lambda **kw: _boom())
    before_err = _abort_count("api", "upstream_error")
    before_disc = _abort_count("api", "disconnect")

    body = _chat_post(client, token, test_model["model_name"], True).get_data(as_text=True)
    assert '"error"' in body

    assert _abort_count("api", "upstream_error") == before_err + 1
    assert _abort_count("api", "disconnect") == before_disc


def test_completed_api_stream_is_not_counted_as_an_abort(
    app, client, monkeypatch, test_user, test_model, test_model_endpoint, api_key,
    fresh_rate_limit,
):
    from lumen.blueprints.api import routes
    token, _ = api_key
    _allow_model(app, test_user, test_model)
    _fake_openai(monkeypatch, routes, [_UsageChunk()])
    before = _abort_count("api", "disconnect")

    body = _chat_post(client, token, test_model["model_name"], True).get_data(as_text=True)
    assert "data: [DONE]" in body
    assert _abort_count("api", "disconnect") == before



class _StopChunk(_ContentChunk):
    """The final content delta of a backend that never sends a usage chunk."""

    def model_dump(self, **_):
        return {"choices": [{"delta": {"content": self.text}, "finish_reason": "stop"}]}


def test_completed_api_stream_without_usage_bills_an_estimate(
    app, client, monkeypatch, test_user, test_model, test_model_endpoint, api_key,
    fresh_rate_limit,
):
    """A backend that ignores include_usage must not make a finished stream free.

    The stream completes normally, so it is billed and logged as ``ok`` (not an
    abort) with the same estimate an abort would get: the prompt from its
    character count, the output as one token per content delta.
    """
    from sqlalchemy import select

    from lumen.blueprints.api import routes
    from lumen.extensions import db
    from lumen.models.api_key import APIKey
    from lumen.models.entity_balance import EntityBalance
    from lumen.models.entity_limit import EntityLimit
    from lumen.models.request_log import RequestLog

    token, key_id = api_key
    with app.app_context():
        db.session.add(EntityLimit(
            entity_id=test_user["id"], max_coins=10, refresh_coins=0, starting_coins=10,
        ))
        db.session.add(EntityBalance(entity_id=test_user["id"], coins_left=10))
        db.session.commit()

    _fake_openai(monkeypatch, routes, [_ContentChunk(), _ContentChunk(), _StopChunk()])
    before = _abort_count("api", "disconnect")
    before_err = _abort_count("api", "upstream_error")

    resp = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {token}"},
        json={"model": test_model["model_name"],
              "messages": [{"role": "user", "content": "x" * 400}], "stream": True},
    )
    body = resp.get_data(as_text=True)
    assert resp.status_code == HTTPStatus.OK
    assert body.endswith("data: [DONE]\n\n")

    with app.app_context():
        log = db.session.execute(
            select(RequestLog).filter_by(entity_id=test_user["id"])
        ).scalar_one()
        assert log.outcome == "ok"
        assert log.aborted is False
        assert log.input_tokens == 100  # 400 prompt characters / 4
        assert log.output_tokens == 3   # three content deltas
        assert log.cached_input_tokens is None  # an estimate cannot know the cache
        # 100 input @ $1/M + 3 output @ $2/M
        assert float(log.cost) == pytest.approx(0.000106)
        balance = db.session.execute(
            select(EntityBalance).filter_by(entity_id=test_user["id"])
        ).scalar_one()
        assert float(balance.coins_left) == pytest.approx(10 - 0.000106)
        key = db.session.get(APIKey, key_id)
        assert (key.input_tokens, key.output_tokens) == (100, 3)
        assert float(key.cost) == pytest.approx(0.000106)

    assert _abort_count("api", "disconnect") == before
    assert _abort_count("api", "upstream_error") == before_err

# ---------------------------------------------------------------------------
# Request timing columns
#
# started_at and queue_wait come from marks the ASGI bridge publishes in the
# WSGI environ, and the Flask test client never goes through the bridge — so it
# is supplied here. What the test client *does* exercise for real is the
# before_request hook that derives queue_wait, and the whole path from the view
# (where the environ is readable) into the context-free response generator
# (where it is not).
# ---------------------------------------------------------------------------

_MAX_PLAUSIBLE_SPAN = 60 * 60  # seconds; a test request takes milliseconds
_QUEUE_WAIT = 0.05             # seconds of admission wait to stamp T0 behind
_SEND_BLOCKED = 0.25           # seconds the responder reports blocked in send


def _bridge_environ():
    """The environ keys ``asgi.py`` publishes for a request off the bridge.

    ``lumen.queue_wait`` is deliberately absent: the real before_request hook
    derives it from the arrival mark, so leaving it out exercises that wiring.
    """
    import time
    from datetime import datetime, timezone

    from lumen.services.wsgi_disconnect import SendBlocked
    return {
        "lumen.t0_monotonic": time.monotonic() - _QUEUE_WAIT,
        "lumen.started_at": datetime.now(timezone.utc),
        "lumen.send_blocked": SendBlocked(),
    }


def _only_log(app):
    with app.app_context():
        from sqlalchemy import select

        from lumen.extensions import db
        from lumen.models.request_log import RequestLog
        return db.session.execute(select(RequestLog)).scalar_one()


def test_non_streaming_request_records_timing_columns(
    app, client, monkeypatch, test_user, test_model, test_model_endpoint, api_key,
    fresh_rate_limit,
):
    """The non-streaming /v1 path bills in the view, where the environ is live."""
    from lumen.blueprints.api import routes
    token, _ = api_key
    _allow_model(app, test_user, test_model)
    _capturing_openai(monkeypatch, routes, lambda **kw: _NonStreamResponse())

    resp = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {token}"},
        json={"model": test_model["model_name"],
              "messages": [{"role": "user", "content": "hi"}], "stream": False},
        environ_base=_bridge_environ(),
    )
    assert resp.status_code == HTTPStatus.OK

    log = _only_log(app)
    assert log.started_at is not None
    assert _QUEUE_WAIT <= log.queue_wait < _MAX_PLAUSIBLE_SPAN
    assert 0 <= log.preflight < _MAX_PLAUSIBLE_SPAN
    # Nothing streams, so the first chunk is the whole response.
    assert log.ttft == log.ttft_visible == log.duration
    assert log.send_blocked == 0.0  # a holder is present; the view never blocks
    assert log.outcome == "ok"


def test_streaming_request_records_timing_columns(
    app, client, monkeypatch, test_user, test_model, test_model_endpoint, api_key,
    fresh_rate_limit,
):
    """The streaming path bills inside a context-free generator.

    send_blocked is mutated *after* the first event is out, which is what tells
    a live holder read at billing time apart from a float captured in the view:
    at view time nothing has been sent, so a captured float would be 0.0 for
    ever.
    """
    from lumen.blueprints.api import routes
    token, _ = api_key
    _allow_model(app, test_user, test_model)
    _fake_openai(monkeypatch, routes, [_ContentChunk(), _UsageChunk()])

    environ = _bridge_environ()
    resp = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {token}"},
        json={"model": test_model["model_name"],
              "messages": [{"role": "user", "content": "hi"}], "stream": True},
        environ_base=environ,
    )
    assert resp.is_streamed
    events = iter(resp.response)
    try:
        next(events)  # one event out; the generator is suspended mid-stream
        environ["lumen.send_blocked"].seconds = _SEND_BLOCKED
        for _ in events:
            pass
    finally:
        resp.close()

    log = _only_log(app)
    assert log.started_at is not None
    assert _QUEUE_WAIT <= log.queue_wait < _MAX_PLAUSIBLE_SPAN
    assert 0 <= log.preflight < _MAX_PLAUSIBLE_SPAN
    assert 0 < log.ttft <= log.ttft_visible < _MAX_PLAUSIBLE_SPAN
    assert log.send_blocked == pytest.approx(_SEND_BLOCKED)
    assert log.outcome == "ok"
    assert log.aborted is False


def test_request_without_the_bridge_records_nulls_not_zeros(
    app, client, monkeypatch, test_user, test_model, test_model_endpoint, api_key,
    fresh_rate_limit,
):
    """No bridge, no marks: NULL means "not measured" and must not read as zero.

    This is every request under the Werkzeug dev server and the test client.
    """
    from lumen.blueprints.api import routes
    token, _ = api_key
    _allow_model(app, test_user, test_model)
    _capturing_openai(monkeypatch, routes, lambda **kw: _NonStreamResponse())

    assert _chat_post(client, token, test_model["model_name"], False).status_code == HTTPStatus.OK

    log = _only_log(app)
    assert log.started_at is None
    assert log.queue_wait is None
    assert log.preflight is None
    assert log.send_blocked is None
    assert log.ttft is not None  # measured without the bridge's help
    assert log.outcome == "ok"


def test_aborted_stream_records_disconnect_outcome(
    app, client, monkeypatch, test_user, test_model, test_model_endpoint, api_key,
    fresh_rate_limit,
):
    """A client walking away mid-stream is billed through the abort call site.

    That call site is a different function from the streaming one; a row written
    there with NULL timings loses exactly the requests this instrumentation
    exists to explain.
    """
    from lumen.blueprints.api import routes
    token, _ = api_key
    _allow_model(app, test_user, test_model)
    _fake_openai(monkeypatch, routes, [_ContentChunk(), _ContentChunk(), _UsageChunk()])

    resp = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {token}"},
        json={"model": test_model["model_name"],
              "messages": [{"role": "user", "content": "hi"}], "stream": True},
        environ_base=_bridge_environ(),
    )
    assert resp.is_streamed
    next(iter(resp.response))  # one event, then walk away mid-stream
    resp.close()

    log = _only_log(app)
    assert log.outcome == "disconnect"
    assert log.aborted is True
    assert log.started_at is not None
    assert _QUEUE_WAIT <= log.queue_wait < _MAX_PLAUSIBLE_SPAN
    assert 0 <= log.preflight < _MAX_PLAUSIBLE_SPAN
    assert 0 < log.ttft < _MAX_PLAUSIBLE_SPAN


# ---------------------------------------------------------------------------
# end_date — expired models are hidden and rejected on the API
# ---------------------------------------------------------------------------

def _expire_model(app, model_id):
    from datetime import timedelta
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.model_config import ModelConfig
        from lumen.timeutils import utcnow
        db.session.get(ModelConfig, model_id).end_date = utcnow() - timedelta(days=1)
        db.session.commit()


def test_expired_model_absent_from_list(
    app, client, test_user, test_model, test_model_endpoint, api_key,
):
    token, _ = api_key
    with app.app_context():
        _grant_unlimited_pool(app, test_user["id"])
    _expire_model(app, test_model["id"])
    resp = client.get("/v1/models", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == HTTPStatus.OK
    ids = [m["id"] for m in resp.get_json()["data"]]
    assert test_model["model_name"] not in ids


def test_expired_model_get_404(
    app, client, test_user, test_model, test_model_endpoint, api_key,
):
    token, _ = api_key
    with app.app_context():
        _grant_unlimited_pool(app, test_user["id"])
    _expire_model(app, test_model["id"])
    resp = client.get(
        f"/v1/models/{test_model['model_name']}",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == HTTPStatus.NOT_FOUND


def test_list_models_is_not_rate_limited(app, client, test_user, test_model, api_key, fresh_rate_limit):
    """/v1/models is a read-only lookup that clients call before every
    completion; it must not consume the per-key completion budget."""
    with app.app_context():
        _grant_unlimited_pool(app, test_user["id"])
    token, _ = api_key
    headers = {"Authorization": f"Bearer {token}"}
    for _ in range(40):
        assert client.get("/v1/models", headers=headers).status_code == HTTPStatus.OK
        assert client.get(f"/v1/models/{test_model['model_name']}", headers=headers).status_code == HTTPStatus.OK


# ---------------------------------------------------------------------------
# Project keys: every key uses only approved models and sees the same listing;
# only keys created by an owner or manager can acknowledge (#760).
# ---------------------------------------------------------------------------

_ROLE_MODELS = ("free-model", "acked-model", "unacked-model")


def _call_messages(client, token, model_name):
    return client.post(
        "/v1/messages",
        headers={"x-api-key": token, "anthropic-version": "2023-06-01"},
        json={"model": model_name, "max_tokens": 16, "messages": [{"role": "user", "content": "hi"}]},
    )


_ROLE_ENDPOINTS = {**_ENDPOINTS, "messages": _call_messages}


def _add_member(user_id, project_id, role):
    from lumen.extensions import db
    from lumen.models.entity_manager import EntityManager
    db.session.add(EntityManager(user_entity_id=user_id, project_entity_id=project_id, role=role))
    db.session.commit()


def _set_member_role(user_id, project_id, role):
    from lumen.extensions import db
    from lumen.models.entity_manager import EntityManager
    db.session.execute(select(EntityManager).filter_by(
        user_entity_id=user_id, project_entity_id=project_id)).scalar_one().role = role
    db.session.commit()


def _project_consents(project_id, model_id):
    from lumen.extensions import db
    from lumen.models.entity_model_consent import EntityModelConsent
    return db.session.scalar(select(func.count()).select_from(EntityModelConsent).filter_by(
        entity_id=project_id, model_config_id=model_id))


@pytest.fixture
def role_project(app, test_user, upstream_ok):
    """A project with three models and one key each from its owner, a manager and a user-role member.

    free-model needs no acknowledgement, acked-model needs one the project has
    given, unacked-model needs one it has not.
    """
    from lumen.extensions import db
    from lumen.models.api_key import APIKey
    from lumen.models.entity import Entity
    from lumen.models.model_config import ModelConfig
    from lumen.models.model_endpoint import ModelEndpoint
    from lumen.services.crypto import hash_api_key
    from tests.conftest import make_project
    with app.app_context():
        project = make_project("Role Project", owner_id=test_user["id"])
        manager = Entity(entity_type="user", email="manager@example.com", name="Manager", active=True)
        member = Entity(entity_type="user", email="member@example.com", name="Member", active=True)
        db.session.add_all([manager, member])
        db.session.commit()
        _add_member(manager.id, project.id, "manager")
        _add_member(member.id, project.id, "user")
        _grant_unlimited_pool(app, project.id)

        models = {}
        for name in _ROLE_MODELS:
            mc = ModelConfig(model_name=name, input_cost_per_million=1.0, output_cost_per_million=2.0,
                             input_modalities=["audio"], needs_ack=name != "free-model", ack_message="Be good.")
            db.session.add(mc)
            db.session.flush()
            db.session.add(ModelEndpoint(model_config_id=mc.id, url="http://localhost:9999/v1",
                                         api_key="k", model_name="dummy", healthy=True))
            models[name] = mc.id
        db.session.commit()
        _record_consent(project.id, models["acked-model"])

        users = {"owner": test_user["id"], "manager": manager.id, "user": member.id}
        tokens = {}
        for role, user_id in users.items():
            tokens[role] = f"lk_role_{role}"
            db.session.add(APIKey(entity_id=project.id, name=f"{role}-key", key_hash=hash_api_key(tokens[role]),
                                  created_by_entity_id=user_id))
        db.session.commit()
        project_id = project.id
    model_cache.clear()
    return SimpleNamespace(id=project_id, models=models, users=users, tokens=tokens)


def _ack(client, token, model_name):
    return client.post(f"/v1/models/{model_name}/acknowledge", headers={"Authorization": f"Bearer {token}"})


@pytest.mark.parametrize("endpoint", [e for e in _ROLE_ENDPOINTS if e not in ("list", "detail")])
@pytest.mark.parametrize("role", ["owner", "manager", "user"])
def test_project_keys_use_only_approved_models(client, role_project, fresh_rate_limit, role, endpoint):
    token = role_project.tokens[role]
    call = _ROLE_ENDPOINTS[endpoint]
    for name in ("free-model", "acked-model"):
        resp = call(client, token, name)
        assert resp.status_code == HTTPStatus.OK, (name, resp.get_data(as_text=True))
    resp = call(client, token, "unacked-model")
    assert resp.status_code == HTTPStatus.FORBIDDEN
    error = resp.get_json()["error"]
    if endpoint == "messages":
        # The Anthropic envelope has no code; the message carries the remedy.
        assert error["type"] == "permission_error"
        assert "/acknowledge" in error["message"]
    else:
        assert error["code"] == "consent_required"


def test_project_key_listing_is_the_same_for_every_role(client, role_project, fresh_rate_limit):
    def view(token):
        default = sorted(m["id"] for m in _list(client, token) if m["id"] in _ROLE_MODELS)
        opt_in = {m["id"]: m for m in _list(client, token, include_unacknowledged=True) if m["id"] in _ROLE_MODELS}
        detail = _call_detail(client, token, "unacked-model")
        assert detail.status_code == HTTPStatus.OK
        return default, opt_in, detail.get_json()

    default, opt_in, detail = view(role_project.tokens["owner"])
    assert default == ["acked-model", "free-model"]
    assert set(opt_in) == set(_ROLE_MODELS)
    assert opt_in["unacked-model"]["tags"] and "Be good." in opt_in["unacked-model"]["notice"]
    assert detail["tags"] and "Be good." in detail["notice"]
    for role in ("manager", "user"):
        assert view(role_project.tokens[role]) == (default, opt_in, detail)


def test_user_role_project_key_cannot_acknowledge(app, client, role_project, fresh_rate_limit):
    resp = _ack(client, role_project.tokens["user"], "unacked-model")
    assert resp.status_code == HTTPStatus.FORBIDDEN
    assert resp.get_json()["error"] == {
        "message": "models for this project are acknowledged by a project owner or manager",
        "type": "permission_error",
    }
    with app.app_context():
        assert _project_consents(role_project.id, role_project.models["unacked-model"]) == 0


@pytest.mark.parametrize("role", ["owner", "manager"])
def test_owner_or_manager_project_key_acknowledges_for_the_project(
    app, client, role_project, fresh_rate_limit, role,
):
    resp = _ack(client, role_project.tokens[role], "unacked-model")
    assert resp.status_code == HTTPStatus.OK
    assert resp.get_json()["tags"] == []
    with app.app_context():
        assert _project_consents(role_project.id, role_project.models["unacked-model"]) == 1
    for token in role_project.tokens.values():
        assert _call_chat(client, token, "unacked-model").status_code == HTTPStatus.OK


def test_acknowledge_follows_the_creators_current_role(app, client, role_project, fresh_rate_limit):
    with app.app_context():
        _set_member_role(role_project.users["manager"], role_project.id, "user")
        _set_member_role(role_project.users["user"], role_project.id, "manager")

    assert _ack(client, role_project.tokens["manager"], "unacked-model").status_code == HTTPStatus.FORBIDDEN
    with app.app_context():
        assert _project_consents(role_project.id, role_project.models["unacked-model"]) == 0
    assert _ack(client, role_project.tokens["user"], "unacked-model").status_code == HTTPStatus.OK
    with app.app_context():
        assert _project_consents(role_project.id, role_project.models["unacked-model"]) == 1


def test_acknowledge_refused_for_removed_creator(app, client, role_project, fresh_rate_limit):
    from lumen.extensions import db
    from lumen.models.entity_manager import EntityManager
    with app.app_context():
        db.session.delete(db.session.execute(select(EntityManager).filter_by(
            user_entity_id=role_project.users["manager"], project_entity_id=role_project.id)).scalar_one())
        db.session.commit()

    assert _ack(client, role_project.tokens["manager"], "unacked-model").status_code == HTTPStatus.FORBIDDEN
    with app.app_context():
        assert _project_consents(role_project.id, role_project.models["unacked-model"]) == 0


def test_acknowledge_refused_for_project_key_without_creator(app, client, role_project, fresh_rate_limit):
    token = "lk_role_legacy"
    with app.app_context():
        _add_api_key(role_project.id, token)

    assert _ack(client, token, "unacked-model").status_code == HTTPStatus.FORBIDDEN
    with app.app_context():
        assert _project_consents(role_project.id, role_project.models["unacked-model"]) == 0

"""Tests for the /v1/tokenize and /v1/detokenize endpoints."""
from http import HTTPStatus
from unittest.mock import MagicMock

import pytest

from tests.routes.test_api_auth import (  # noqa: E402 - shared fixtures and helpers
    _grant_unlimited_pool,
    _set_model_flag,
    _set_requirements,
    fresh_rate_limit,
)

# Re-exported so pytest resolves the fixture by name in this module's tests.
__all__ = ["fresh_rate_limit"]


@pytest.fixture
def api_key(app, test_user):
    """Create an active API key for test_user. Returns (token, key_id)."""
    token = "lk_test_tokenize_token"
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.api_key import APIKey
        from lumen.services.crypto import hash_api_key
        ak = APIKey(
            entity_id=test_user["id"],
            name="tokenize-key",
            key_hash=hash_api_key(token),
        )
        db.session.add(ak)
        db.session.commit()
        return token, ak.id


def _mock_openai(monkeypatch, routes, *, payload=None, error=None, calls=None):
    """Patch openai.OpenAI so client.post returns payload (or raises error)."""
    def _post(url, *, cast_to=None, body=None, **kwargs):
        if calls is not None:
            calls.append((url, body))
        if error is not None:
            raise error
        return payload

    mock_client = MagicMock()
    mock_client.post = MagicMock(side_effect=_post)
    mock_client.__enter__ = MagicMock(return_value=mock_client)
    mock_client.__exit__ = MagicMock(return_value=False)
    monkeypatch.setattr(routes.openai, "OpenAI", MagicMock(return_value=mock_client))


def _allowed(app, test_user):
    with app.app_context():
        _grant_unlimited_pool(app, test_user["id"])


def test_tokenize_forwards_allowlisted_fields_to_server_root(
    app, client, monkeypatch, test_user, test_model, test_model_endpoint, api_key, fresh_rate_limit,
):
    """Only allowlisted fields go upstream, with the endpoint's own model name."""
    from lumen.blueprints.api import routes
    token, _ = api_key
    _allowed(app, test_user)
    calls = []
    _mock_openai(monkeypatch, routes, payload={"count": 2, "tokens": [1, 2]}, calls=calls)

    resp = client.post("/v1/tokenize", headers={"Authorization": f"Bearer {token}"}, json={
        "model": test_model["model_name"], "prompt": "hi",
        "max_tokens": 5, "cache_salt": "s", "return_token_strs": True,
    })
    assert resp.status_code == HTTPStatus.OK
    assert resp.get_json() == {"count": 2, "tokens": [1, 2]}
    # vLLM serves this at the server root, and the model is the endpoint's own.
    assert calls[0] == ("/tokenize", {"prompt": "hi", "return_token_strs": True, "model": "dummy"})


def test_detokenize_forwards_tokens(
    app, client, monkeypatch, test_user, test_model, test_model_endpoint, api_key, fresh_rate_limit,
):
    from lumen.blueprints.api import routes
    token, _ = api_key
    _allowed(app, test_user)
    calls = []
    _mock_openai(monkeypatch, routes, payload={"prompt": "hello"}, calls=calls)

    resp = client.post("/v1/detokenize", headers={"Authorization": f"Bearer {token}"},
                       json={"model": test_model["model_name"], "tokens": [1, 2]})
    assert resp.status_code == HTTPStatus.OK
    assert resp.get_json() == {"prompt": "hello"}
    assert calls[0] == ("/detokenize", {"tokens": [1, 2], "model": "dummy"})


def test_tokenize_unsupported_backend_clean_error(
    app, client, monkeypatch, test_user, test_model, test_model_endpoint, api_key, fresh_rate_limit,
):
    """A backend without the route answers a clean Lumen error, same status."""
    import httpx2
    import openai

    from lumen.blueprints.api import routes
    token, _ = api_key
    _allowed(app, test_user)
    req = httpx2.Request("POST", "http://upstream/tokenize")
    _mock_openai(monkeypatch, routes, error=openai.APIStatusError(
        "nope", response=httpx2.Response(int(HTTPStatus.NOT_FOUND), request=req), body={"message": "nope"}))

    resp = client.post("/v1/tokenize", headers={"Authorization": f"Bearer {token}"},
                       json={"model": test_model["model_name"], "prompt": "hi"})
    assert resp.status_code == HTTPStatus.NOT_FOUND
    assert "does not support tokenization" in resp.get_json()["error"]["message"]


def test_tokenize_missing_model_400(client, api_key, fresh_rate_limit):
    token, _ = api_key
    resp = client.post("/v1/tokenize", headers={"Authorization": f"Bearer {token}"}, json={"prompt": "hi"})
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert resp.get_json()["error"]["message"] == "model is required"


def test_tokenize_unacknowledged_model_returns_consent_required(
    app, client, test_user, test_model, test_model_endpoint, api_key, fresh_rate_limit,
):
    """A model awaiting acknowledgment is 403 with the same code chat returns."""
    token, _ = api_key
    _allowed(app, test_user)
    with app.app_context():
        _set_requirements(test_model["id"], needs_ack=True)

    resp = client.post("/v1/tokenize", headers={"Authorization": f"Bearer {token}"},
                       json={"model": test_model["model_name"], "prompt": "hi"})
    assert resp.status_code == HTTPStatus.FORBIDDEN
    assert resp.get_json()["error"]["code"] == "consent_required"


def test_tokenize_accepts_an_embedding_model(
    app, client, monkeypatch, test_user, test_model, test_model_endpoint, api_key, fresh_rate_limit,
):
    """Counting tokens before /v1/embeddings is a fair use, so the marker is not checked."""
    from lumen.blueprints.api import routes
    from lumen.services import model_cache
    token, _ = api_key
    _allowed(app, test_user)
    with app.app_context():
        _set_model_flag(app, test_model, output_modalities=["embedding"])
    model_cache.refresh(app)
    _mock_openai(monkeypatch, routes, payload={"count": 1, "tokens": [1]})

    resp = client.post("/v1/tokenize", headers={"Authorization": f"Bearer {token}"},
                       json={"model": test_model["model_name"], "prompt": "hi"})
    assert resp.status_code == HTTPStatus.OK

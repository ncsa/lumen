"""Tests for the /v1/systemone and /v1/decisions structured decisions endpoints."""
from http import HTTPStatus
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import select


@pytest.fixture
def api_key(app, test_user):
    """An active API key for test_user, with a finite coin pool. Returns (token, key_id)."""
    token = "lk_test_decisions_token"
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.api_key import APIKey
        from lumen.models.entity_limit import EntityLimit
        from lumen.services.crypto import hash_api_key
        db.session.add(EntityLimit(
            entity_id=test_user["id"], max_coins=100, refresh_coins=0, starting_coins=100,
        ))
        ak = APIKey(entity_id=test_user["id"], name="decisions-key",
                    key_hash=hash_api_key(token))
        db.session.add(ak)
        db.session.commit()
        return token, ak.id


def _mock_openai(payload):
    """Patch the routes' openai.OpenAI so client.post() returns ``payload``."""
    mock_client = MagicMock()
    mock_client.post = MagicMock(return_value=payload)
    mock_client.__enter__ = MagicMock(return_value=mock_client)
    mock_client.__exit__ = MagicMock(return_value=False)
    return MagicMock(return_value=mock_client), mock_client


def _upstream_error(status):
    """An openai.APIStatusError with the vLLM/OpenAI error body shape."""
    import openai
    exc = openai.APIStatusError.__new__(openai.APIStatusError)
    exc.status_code = status
    exc.body = {"message": "error", "type": "error"}
    return exc


_SYSTEMONE = {"model": "test-model", "state": "We are hiring a nurse.",
              "questions": {"urgent": {"type": "noul", "instructions": "Is this healthcare?"}}}
_PAYLOAD = {"answers": {"urgent": {"noul": 0.8}}, "usage": {"input_tokens": 315, "output_tokens": 0}}


def _post(client, token, path, body):
    return client.post(path, json=body, headers={"Authorization": f"Bearer {token}"})


def test_systemone_happy_path_bills_and_sets_cache_salt(app, client, test_user, test_model,
                                                        test_model_endpoint, api_key):
    token, _ = api_key
    cls, mock_client = _mock_openai(_PAYLOAD)
    # stream, temperature and extra_body are not systemone fields and are dropped.
    body = {**_SYSTEMONE, "cache_salt": "shared-team-salt",
            "stream": True, "temperature": 0.9, "extra_body": {"nope": 1}}

    with patch("lumen.blueprints.api.routes.openai.OpenAI", cls):
        resp = _post(client, token, "/v1/systemone", body)

    assert resp.status_code == HTTPStatus.OK
    assert resp.get_json()["usage"]["input_tokens"] == 315
    kwargs = mock_client.post.call_args
    assert kwargs.args[0] == "/systemone"
    # Only the allowlist, the endpoint's model name and the client's cache salt.
    assert set(kwargs.kwargs["body"]) == {"model", "state", "questions", "cache_salt"}
    assert kwargs.kwargs["body"]["model"] == "dummy"
    assert kwargs.kwargs["body"]["cache_salt"] == "shared-team-salt"

    # 315 input tokens at the test model's 1.0 per million, from the usage.
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity_balance import EntityBalance
        from lumen.models.request_log import RequestLog
        balance = db.session.execute(select(EntityBalance)).scalar_one()
        assert float(balance.coins_left) == pytest.approx(100 - 315 / 1_000_000)
        log = db.session.execute(select(RequestLog)).scalar_one()
        assert log.source == "api"
        assert log.input_tokens == 315
        assert log.output_tokens == 0


def test_derived_cache_salt_is_per_entity(app, client, test_user, test_model,
                                          test_model_endpoint, api_key):
    from lumen.services.crypto import cache_salt_for_entity
    token, _ = api_key
    with app.app_context():
        expected = cache_salt_for_entity(test_user["id"])
    cls, mock_client = _mock_openai(_PAYLOAD)

    with patch("lumen.blueprints.api.routes.openai.OpenAI", cls):
        resp = _post(client, token, "/v1/systemone", _SYSTEMONE)
    assert resp.status_code == HTTPStatus.OK
    assert mock_client.post.call_args.kwargs["body"]["cache_salt"] == expected


def test_decisions_forwards_input_and_safety_identifier(app, client, test_model,
                                                        test_model_endpoint, api_key):
    token, _ = api_key
    cls, mock_client = _mock_openai({"answers": [{"type": "predicate", "answer": True}]})

    with patch("lumen.blueprints.api.routes.openai.OpenAI", cls):
        resp = _post(client, token, "/v1/decisions",
                     {"model": "test-model", "input": "A ticket.", "safety_identifier": "user-1",
                      "questions": [{"type": "predicate", "instructions": "Urgent?"}],
                      "state": "dropped"})
    assert resp.status_code == HTTPStatus.OK
    kwargs = mock_client.post.call_args
    assert kwargs.args[0] == "/decisions"
    assert kwargs.kwargs["body"]["input"] == "A ticket."
    assert kwargs.kwargs["body"]["safety_identifier"] == "user-1"
    assert "state" not in kwargs.kwargs["body"]


def test_unsupported_backend_gives_a_clean_error(app, client, test_model,
                                                 test_model_endpoint, api_key):
    token, _ = api_key
    cls, _ = _mock_openai(_PAYLOAD)
    cls.return_value.post.side_effect = _upstream_error(HTTPStatus.NOT_IMPLEMENTED)

    with patch("lumen.blueprints.api.routes.openai.OpenAI", cls):
        resp = _post(client, token, "/v1/systemone", _SYSTEMONE)

    assert resp.status_code == HTTPStatus.NOT_IMPLEMENTED
    assert "does not support structured decisions" in resp.get_json()["error"]["message"]


def test_missing_model_400(client, api_key):
    token, _ = api_key
    resp = _post(client, token, "/v1/systemone", {"state": "x"})
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert "model" in resp.get_json()["error"]["message"]


def test_consent_required_403(app, client, test_user, test_model, test_model_endpoint, api_key):
    token, _ = api_key
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.model_config import ModelConfig
        db.session.get(ModelConfig, test_model["id"]).needs_ack = True
        db.session.commit()

    resp = _post(client, token, "/v1/systemone", _SYSTEMONE)
    assert resp.status_code == HTTPStatus.FORBIDDEN
    assert resp.get_json()["error"]["code"] == "consent_required"


def test_decision_model_is_served(app, client, test_model, test_model_endpoint, api_key):
    """A model marked as a decision model, refused on the chat routes, is served here."""
    from lumen.extensions import db
    from lumen.models.model_config import ModelConfig
    from lumen.services import model_cache
    token, _ = api_key
    with app.app_context():
        db.session.get(ModelConfig, test_model["id"]).output_modalities = ["decision"]
        db.session.commit()
    model_cache.refresh(app)
    cls, _ = _mock_openai({"answers": {}, "usage": {"input_tokens": 1, "output_tokens": 1}})

    with patch("lumen.blueprints.api.routes.openai.OpenAI", cls):
        resp = _post(client, token, "/v1/systemone", _SYSTEMONE)
    assert resp.status_code == HTTPStatus.OK

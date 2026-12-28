"""Tests for the /v1/systemone endpoint."""
import logging
from http import HTTPStatus

import openai
import pytest
from sqlalchemy import func, select

from lumen.blueprints.api import routes
from lumen.extensions import db
from lumen.models.entity_balance import EntityBalance
from lumen.models.model_alias import ModelAlias
from lumen.models.model_endpoint import ModelEndpoint
from lumen.models.request_log import RequestLog
from lumen.services import model_cache
from lumen.services.crypto import cache_salt_for_entity
from tests.routes.test_api_audio import _exhaust_budget, _grant_finite_pool, _live_state
from tests.routes.test_api_auth import (
    _capturing_openai,
    _make_model_blocked,
    _make_openai_error,
    _set_model_flag,
    fresh_rate_limit,
)

# Re-exported so pytest resolves the fixture by name in this module's tests.
__all__ = ["fresh_rate_limit"]

QUESTIONS = {
    "urgent": {"type": "noul", "instructions": "Does this message express urgency?"},
    "team": {"type": "choice", "instructions": "Which team?",
             "criteria": {"billing": "Charges", "technical": "Errors"}},
}
BODY = {"model": "test-model", "state": "Checkout is down, please help.", "questions": QUESTIONS}


@pytest.fixture(autouse=True)
def _own_rate_limit_budget(fresh_rate_limit):
    """Decisions share the per-key generation bucket with the other upstream
    routes (#601); start every test here with a full budget."""


@pytest.fixture
def api_key(app, test_user):
    """Create an active API key for test_user. Returns (token, key_id)."""
    from lumen.models.api_key import APIKey
    from lumen.services.crypto import hash_api_key
    token = "lk_test_systemone_token"
    with app.app_context():
        ak = APIKey(entity_id=test_user["id"], name="systemone-key", key_hash=hash_api_key(token))
        db.session.add(ak)
        db.session.commit()
        return token, ak.id


@pytest.fixture
def decision_model(app, test_user, test_model, test_model_endpoint):
    """test_model marked as a decision model (output price 0, as the config sync
    stores it), with a coin pool to spend."""
    with app.app_context():
        _grant_finite_pool(app, test_user["id"], coins=100)
        _set_model_flag(app, test_model, output_modalities=["decision"], output_cost_per_million=0)
    model_cache.refresh(app)
    return test_model


def _response(input_tokens=400, output_tokens=0, usage=True):
    body = {
        "model": "upstream-name",
        "answers": {
            "urgent": {"type": "noul", "noul": 0.95},
            "team": {"type": "choice", "choice": "technical", "confidence": 0.8,
                     "probabilities": {"billing": 0.1, "technical": 0.9}},
        },
    }
    if usage:
        body["usage"] = {"input_tokens": input_tokens, "output_tokens": output_tokens}
    return body


def _upstream(monkeypatch, result):
    """Patch the upstream client; returns (calls to post, OpenAI() kwargs)."""
    calls = []

    def post(**kwargs):
        calls.append(kwargs)
        if isinstance(result, Exception):
            raise result
        return result

    clients = _capturing_openai(monkeypatch, routes, post)
    return calls, clients


def _post(client, token, body):
    return client.post("/v1/systemone", headers={"Authorization": f"Bearer {token}"}, json=body)


def _usage_rows():
    return db.session.execute(select(func.count()).select_from(RequestLog)).scalar_one()


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("body, message", [
    (None, "Invalid request body"),
    ([1, 2], "Invalid request body"),
    ({"state": "hi"}, "model is required"),
    ({"model": 5, "state": "hi"}, "model is required"),
    ({"model": "test-model", "state": "hi"}, "questions must be a non-empty object"),
    ({"model": "test-model", "questions": {}}, "questions must be a non-empty object"),
    ({"model": "test-model", "questions": ["q"]}, "questions must be a non-empty object"),
    # A backend may read a bare path from its own disk: only URL schemes it fetches pass.
    ({**BODY, "images": ["/etc/passwd"]}, "images must be a list of http://, https:// or data: URLs"),
    ({**BODY, "images": [{"url": "file:///etc/passwd"}]}, "images must be a list of"),
    ({**BODY, "audio": "https://example.com/a.wav"}, "audio must be a list of"),
    ({**BODY, "videos": [{"detail": "low"}]}, "videos must be a list of"),
    ({**BODY, "images": [7]}, "images must be a list of"),
])
def test_invalid_request_400(client, api_key, monkeypatch, body, message):
    token, _ = api_key
    calls, _ = _upstream(monkeypatch, _response())
    if body is None:
        resp = client.post("/v1/systemone", headers={"Authorization": f"Bearer {token}"},
                           data="not json", content_type="application/json")
    else:
        resp = _post(client, token, body)
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert resp.get_json()["error"]["message"].startswith(message)
    assert calls == []


# ---------------------------------------------------------------------------
# Happy path and billing
# ---------------------------------------------------------------------------

def test_decides_and_bills_input_tokens(app, client, monkeypatch, test_user, decision_model, api_key):
    token, ak_id = api_key
    with app.app_context():
        _set_model_flag(app, decision_model, input_cost_per_million=3.0)
    model_cache.refresh(app)
    calls, clients = _upstream(monkeypatch, _response(input_tokens=2000))

    resp = _post(client, token, BODY)

    assert resp.status_code == HTTPStatus.OK
    body = resp.get_json()
    assert body["model"] == "test-model"
    assert body["answers"] == _response()["answers"]
    assert calls == [{"path": "/systemone", "body": {
        "model": "dummy", "state": BODY["state"], "questions": QUESTIONS,
        "cache_salt": cache_salt_for_entity(test_user["id"]),
    }}]
    assert clients[0]["base_url"] == "http://localhost:9999/v1"

    expected = round(2000 * 3.0 / 1_000_000, 6)
    with app.app_context():
        log = db.session.execute(select(RequestLog)).scalar_one()
        assert (log.input_tokens, log.output_tokens) == (2000, 0)
        assert float(log.cost) == expected
        assert log.api_key_id == ak_id
        assert (log.source, log.outcome) == ("api", "ok")
        bal = db.session.execute(select(EntityBalance)).scalar_one()
        assert float(bal.coins_left) == pytest.approx(100 - expected)


@pytest.mark.parametrize("modalities", [["text"], None], ids=["text", "unset"])
def test_generation_model_bills_at_its_rates(app, client, monkeypatch, test_user, test_model,
                                             test_model_endpoint, api_key, modalities):
    """A model without the decision marker can answer decisions too; its reported
    output tokens are billed at its output price, like any other request."""
    token, _ = api_key
    with app.app_context():
        _grant_finite_pool(app, test_user["id"], coins=100)
        _set_model_flag(app, test_model, output_modalities=modalities,
                        input_cost_per_million=1.0, output_cost_per_million=2.0)
    model_cache.refresh(app)
    _upstream(monkeypatch, _response(input_tokens=142, output_tokens=3))

    assert _post(client, token, BODY).status_code == HTTPStatus.OK
    with app.app_context():
        log = db.session.execute(select(RequestLog)).scalar_one()
        assert (log.input_tokens, log.output_tokens) == (142, 3)
        assert float(log.cost) == round((142 * 1.0 + 3 * 2.0) / 1_000_000, 6)


def test_forwards_only_allowlisted_fields(client, monkeypatch, decision_model, api_key):
    token, _ = api_key
    calls, _ = _upstream(monkeypatch, _response())
    allowed = {
        "instructions": "Context.", "chat_template_kwargs": {"enable_thinking": False}, "joint": False,
        "images": ["data:image/png;base64,AAAA", {"url": "HTTPS://example.com/i.png", "detail": "low"}],
        "audio": ["https://example.com/a.wav"],
        "videos": ["https://example.com/v.mp4"], "cache_salt": "client-salt",
    }

    resp = _post(client, token, {
        **BODY, **allowed, "extra_body": {"model": "other"}, "temperature": 2, "priority": 9,
    })

    assert resp.status_code == HTTPStatus.OK
    assert calls[0]["body"] == {"model": "dummy", "state": BODY["state"], "questions": QUESTIONS, **allowed}


def test_cache_rates_apply(app, client, monkeypatch, decision_model, api_key):
    """Reported cached tokens are billed at the cache-read rate, as on chat:
    1000 prompt tokens with 500 cached at rates 3 and 1 per million cost 0.002."""
    token, _ = api_key
    with app.app_context():
        _set_model_flag(app, decision_model, input_cost_per_million=3.0, cached_input_cost_per_million=1.0)
    model_cache.refresh(app)
    response = _response()
    response["usage"] = {"prompt_tokens": 1000, "completion_tokens": 0,
                         "prompt_tokens_details": {"cached_tokens": 500}}
    _upstream(monkeypatch, response)

    assert _post(client, token, BODY).status_code == HTTPStatus.OK
    with app.app_context():
        log = db.session.execute(select(RequestLog)).scalar_one()
        assert (log.input_tokens, log.cached_input_tokens) == (1000, 500)
        assert float(log.cost) == 0.002


def test_decision_model_is_listed(client, decision_model, api_key):
    """Hidden from chat, but /v1/models still lists a decision model with its marker."""
    token, _ = api_key
    listed = client.get("/v1/models", headers={"Authorization": f"Bearer {token}"}).get_json()["data"]
    assert next(m for m in listed if m["id"] == "test-model")["output_modalities"] == ["decision"]


def test_alias_is_reported_and_canonical_name_forwarded(
    app, client, monkeypatch, decision_model, test_model_endpoint, api_key,
):
    """With no endpoint override, the upstream gets the canonical name, never the alias."""
    token, _ = api_key
    with app.app_context():
        db.session.get(ModelEndpoint, test_model_endpoint["id"]).model_name = None
        db.session.add(ModelAlias(alias="judge", model_config_id=decision_model["id"]))
        db.session.commit()
    model_cache.refresh(app)
    calls, _ = _upstream(monkeypatch, _response())

    resp = _post(client, token, {**BODY, "model": "judge"})

    assert resp.status_code == HTTPStatus.OK
    assert resp.get_json()["model"] == "judge"
    assert calls[0]["body"]["model"] == "test-model"


def test_no_usage_bills_zero_and_warns(app, client, monkeypatch, caplog, decision_model, api_key):
    token, _ = api_key
    _upstream(monkeypatch, _response(usage=False))

    with caplog.at_level(logging.WARNING, logger="lumen.blueprints.api.routes"):
        resp = _post(client, token, BODY)

    assert resp.status_code == HTTPStatus.OK
    assert "Upstream did not return usage data" in caplog.text
    with app.app_context():
        log = db.session.execute(select(RequestLog)).scalar_one()
        assert (log.input_tokens, float(log.cost)) == (0, 0.0)


def test_admits_once_and_releases_once(client, monkeypatch, decision_model, api_key):
    token, _ = api_key
    state = _live_state(monkeypatch)
    observed = []

    def post(**kwargs):
        observed.append(state.inflight)
        return _response()

    _capturing_openai(monkeypatch, routes, post)

    assert _post(client, token, BODY).status_code == HTTPStatus.OK
    assert observed == [1], "the request was not in flight during the upstream call"
    assert (state.admits, state.releases) == (1, 1)


# ---------------------------------------------------------------------------
# Rejections and upstream failures
# ---------------------------------------------------------------------------

def test_embedding_model_refused(app, client, monkeypatch, test_user, test_model, test_model_endpoint, api_key):
    token, _ = api_key
    with app.app_context():
        _grant_finite_pool(app, test_user["id"])
        _set_model_flag(app, test_model, output_modalities=["embedding"])
    model_cache.refresh(app)
    state = _live_state(monkeypatch)
    calls, _ = _upstream(monkeypatch, _response())

    resp = _post(client, token, BODY)

    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert resp.get_json()["error"] == {
        "message": "Model 'test-model' is an embedding model; call it through /v1/embeddings",
        "type": "invalid_request_error", "code": "model_not_supported",
    }
    assert calls == []
    assert state.admits == 0


@pytest.mark.parametrize("status, exc_class", [
    (HTTPStatus.NOT_FOUND, openai.NotFoundError),
    (HTTPStatus.METHOD_NOT_ALLOWED, openai.APIStatusError),
    (HTTPStatus.NOT_IMPLEMENTED, openai.InternalServerError),
])
def test_backend_without_decisions_is_400(app, client, monkeypatch, decision_model, api_key, status, exc_class):
    token, _ = api_key
    _upstream(monkeypatch, _make_openai_error(exc_class, status, {"error": {"message": "Not Found"}}))

    resp = _post(client, token, BODY)

    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert resp.get_json()["error"] == {"message": "Model 'test-model' does not support decisions",
                                        "type": "invalid_request_error", "code": "model_not_supported"}
    with app.app_context():
        assert _usage_rows() == 0


def test_unknown_model_404(client, monkeypatch, decision_model, api_key):
    token, _ = api_key
    calls, _ = _upstream(monkeypatch, _response())
    assert _post(client, token, {**BODY, "model": "no-such-model"}).status_code == HTTPStatus.NOT_FOUND
    assert calls == []


def test_blocked_model_is_403_not_400(app, client, monkeypatch, test_user, test_model, test_model_endpoint,
                                      api_key):
    """Without access, the caller gets the generic 403 and never learns the type."""
    token, _ = api_key
    with app.app_context():
        _grant_finite_pool(app, test_user["id"])
        _make_model_blocked(test_model["id"])
    model_cache.refresh(app)
    calls, _ = _upstream(monkeypatch, _response())

    resp = _post(client, token, BODY)

    assert resp.status_code == HTTPStatus.FORBIDDEN
    assert "decision" not in resp.get_json()["error"]["message"]
    assert calls == []


def test_unacknowledged_model_403_consent_required(app, client, monkeypatch, decision_model, api_key):
    token, _ = api_key
    with app.app_context():
        _set_model_flag(app, decision_model, needs_ack=True)
    model_cache.refresh(app)
    calls, _ = _upstream(monkeypatch, _response())

    resp = _post(client, token, BODY)
    assert resp.status_code == HTTPStatus.FORBIDDEN
    assert resp.get_json()["error"]["code"] == "consent_required"
    assert calls == []


def test_exhausted_budget_429(app, client, monkeypatch, test_user, test_model, test_model_endpoint, api_key):
    token, _ = api_key
    with app.app_context():
        _exhaust_budget(app, test_user["id"], refresh_coins=10)
        _set_model_flag(app, test_model, output_modalities=["decision"])
    model_cache.refresh(app)
    calls, _ = _upstream(monkeypatch, _response())

    resp = _post(client, token, BODY)
    assert resp.status_code == HTTPStatus.TOO_MANY_REQUESTS
    assert resp.get_json()["error"]["code"] == "insufficient_quota"
    assert calls == []


def test_upstream_4xx_is_passed_through(app, client, monkeypatch, decision_model, api_key):
    """The backend's validation error (FastAPI's detail list, as SGLang sends it)
    reaches the caller with its status and a readable message."""
    token, _ = api_key
    exc = _make_openai_error(openai.UnprocessableEntityError, HTTPStatus.UNPROCESSABLE_ENTITY, {"detail": [
        {"type": "union_tag_invalid", "loc": ["body", "questions", "q"],
         "msg": "Input tag 'bogus' found using 'type' does not match any of the expected tags"},
        {"type": "missing", "loc": ["body", "state"], "msg": "Field required"},
    ]})
    _upstream(monkeypatch, exc)

    resp = _post(client, token, BODY)
    assert resp.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert resp.get_json()["error"] == {
        "message": "body.questions.q: Input tag 'bogus' found using 'type' does not match any of the "
                   "expected tags; body.state: Field required",
        "type": "invalid_request_error",
    }
    with app.app_context():
        assert _usage_rows() == 0


@pytest.mark.parametrize("body, message", [
    ({"detail": "Unsupported media"}, "Unsupported media"),
    ({"detail": [{"loc": [], "msg": "Bad schema"}]}, "Bad schema"),
    ({"detail": [{"loc": "body", "msg": "Bad schema"}]}, "Bad schema"),
    ({"detail": [{"loc": 7, "msg": "Bad schema"}, {"loc": ["body"]}]}, "Bad schema"),
], ids=["string-detail", "empty-loc", "string-loc", "int-loc"])
def test_upstream_error_detail_shapes(client, monkeypatch, decision_model, api_key, body, message):
    """Any FastAPI detail shape still yields a readable message, never a 500."""
    token, _ = api_key
    _upstream(monkeypatch, _make_openai_error(openai.BadRequestError, HTTPStatus.BAD_REQUEST, body))

    resp = _post(client, token, BODY)
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert resp.get_json()["error"]["message"] == message


@pytest.mark.parametrize("result", [
    RuntimeError("upstream is down"),
    "<html>bad gateway</html>",
    _make_openai_error(openai.AuthenticationError, HTTPStatus.UNAUTHORIZED, {"error": {"message": "bad key"}}),
], ids=["exception", "non-json", "upstream-401"])
def test_upstream_failure_is_500_and_released(app, client, monkeypatch, decision_model, api_key, result):
    token, _ = api_key
    state = _live_state(monkeypatch)
    _upstream(monkeypatch, result)

    resp = _post(client, token, BODY)
    assert resp.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
    assert resp.get_json()["error"]["type"] == "api_error"
    assert (state.admits, state.releases) == (1, 1)
    with app.app_context():
        assert _usage_rows() == 0


# ---------------------------------------------------------------------------
# /v1/decisions (OpenAI Decisions API)
# ---------------------------------------------------------------------------

DECISIONS_BODY = {
    "model": "test-model",
    "input": "The package arrived with a broken screen.",
    "questions": [{"type": "predicate", "instructions": "Is the item damaged?"}],
}


def _post_decisions(client, token, body):
    return client.post("/v1/decisions", headers={"Authorization": f"Bearer {token}"}, json=body)


@pytest.mark.parametrize("body, message", [
    (None, "Invalid request body"),
    ([1, 2], "Invalid request body"),
    ({"input": "hi"}, "model is required"),
    ({"model": 5, "input": "hi"}, "model is required"),
    ({"model": "test-model", "input": "hi"}, "questions must be a non-empty list"),
    ({"model": "test-model", "input": "hi", "questions": []}, "questions must be a non-empty list"),
    ({"model": "test-model", "input": "hi", "questions": {"q": {}}}, "questions must be a non-empty list"),
], ids=["empty", "non-dict", "no-model", "non-str-model", "no-questions", "empty-questions", "dict-questions"])
def test_decisions_validation(client, monkeypatch, decision_model, api_key, body, message):
    token, _ = api_key
    calls, _ = _upstream(monkeypatch, _response())

    resp = _post_decisions(client, token, body)
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert message in resp.get_json()["error"]["message"]
    assert calls == []


def test_decisions_forwards_allowlist_bills_and_rewrites_model(
    app, client, monkeypatch, test_user, decision_model, api_key,
):
    token, _ = api_key
    calls, _ = _upstream(monkeypatch, {
        "model": "upstream-name",
        "answers": [{"type": "predicate", "answer": True}],
        "usage": {"input_tokens": 250, "output_tokens": 0},
    })

    resp = _post_decisions(client, token, {
        **DECISIONS_BODY,
        "safety_identifier": "user-1",
        "joint": True,
        "state": "dropped",
        "stream": True,
        "extra_body": {"nope": 1},
    })

    assert resp.status_code == HTTPStatus.OK
    data = resp.get_json()
    assert data["model"] == "test-model"
    assert data["answers"] == [{"type": "predicate", "answer": True}]

    assert len(calls) == 1
    assert calls[0]["path"] == "/decisions"
    sent = calls[0]["body"]
    assert set(sent) == {"model", "input", "questions", "safety_identifier", "joint", "cache_salt"}
    assert sent["model"] == "dummy"
    assert sent["input"] == DECISIONS_BODY["input"]
    assert sent["safety_identifier"] == "user-1"
    assert sent["joint"] is True
    with app.app_context():
        assert sent["cache_salt"] == cache_salt_for_entity(test_user["id"])
        balance = db.session.execute(select(EntityBalance)).scalar_one()
        assert float(balance.coins_left) == pytest.approx(100 - 250 / 1_000_000)
        log = db.session.execute(select(RequestLog)).scalar_one()
        assert log.source == "api"
        assert log.input_tokens == 250
        assert log.output_tokens == 0


def test_decisions_refuses_embedding_model_and_maps_unsupported_backend(
    app, client, monkeypatch, test_user, test_model, test_model_endpoint, api_key,
):
    token, _ = api_key
    with app.app_context():
        _grant_finite_pool(app, test_user["id"])
        _set_model_flag(app, test_model, output_modalities=["embedding"])
    model_cache.refresh(app)
    calls, _ = _upstream(monkeypatch, _response())

    resp = _post_decisions(client, token, DECISIONS_BODY)
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert resp.get_json()["error"]["code"] == "model_not_supported"
    assert calls == []

    with app.app_context():
        _set_model_flag(app, test_model, output_modalities=["decision"])
    model_cache.refresh(app)
    _upstream(monkeypatch, _make_openai_error(openai.APIStatusError, HTTPStatus.NOT_IMPLEMENTED, {"message": "nope"}))

    resp = _post_decisions(client, token, DECISIONS_BODY)
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert resp.get_json()["error"] == {
        "message": "Model 'test-model' does not support decisions",
        "type": "invalid_request_error",
        "code": "model_not_supported",
    }


def test_decisions_bills_input_tokens_details_cache_rate(
    app, client, monkeypatch, decision_model, api_key,
):
    """OpenAI Decisions API reports cached reads under input_tokens_details."""
    token, _ = api_key
    with app.app_context():
        _set_model_flag(app, decision_model, input_cost_per_million=2.0,
                        cached_input_cost_per_million=0.5, output_cost_per_million=0)
    model_cache.refresh(app)
    _upstream(monkeypatch, {
        "model": "upstream-name",
        "answers": [{"type": "predicate", "answer": True}],
        "usage": {"input_tokens": 1_000_000, "output_tokens": 0,
                  "input_tokens_details": {"cached_tokens": 600_000}},
    })

    resp = _post_decisions(client, token, DECISIONS_BODY)
    assert resp.status_code == HTTPStatus.OK
    # 400K ordinary at $2 + 600K cached at $0.50 = $1.10
    with app.app_context():
        balance = db.session.execute(select(EntityBalance)).scalar_one()
        assert float(balance.coins_left) == pytest.approx(100 - 1.10)
        log = db.session.execute(select(RequestLog)).scalar_one()
        assert log.input_tokens == 1_000_000
        assert log.cached_input_tokens == 600_000

import hmac
import json
import logging
import math
import time as _time
from dataclasses import dataclass
from functools import cache, wraps
from http import HTTPStatus
from urllib.parse import quote

import openai
from flask import Blueprint, Response, current_app, g, jsonify, request
from sqlalchemy import select

from lumen.blueprints.help.routes import DOCS_DIR, _substitute_actual_host
from lumen.blueprints.metrics.middleware import observe_stream_abort
from lumen.commands import RESERVED_MODEL_ID_SUFFIX
from lumen.extensions import (
    _rate_limiting_cfg,
    _warn_rate_limit_once,
    db,
    is_valid_rate_limit,
    limiter,
    resolve_chat_limit,
)
from lumen.models.api_key import KEY_TYPE_NORMAL, APIKey
from lumen.models.entity import Entity
from lumen.models.entity_balance import EntityBalance
from lumen.models.entity_manager import get_project_role
from lumen.models.entity_model_consent import EntityModelConsent
from lumen.models.model_config import accepts_audio_input, is_decision_model, is_embedding_model
from lumen.services import model_cache, request_rates
from lumen.services.api_auth import ACCOUNT_DISABLED, INVALID_KEY, KeyRejected, resolve_api_key
from lumen.services.audit import record_consent
from lumen.services.consent import fill_consent
from lumen.services.cost import calculate_audio_cost, calculate_cost, usage_tokens
from lumen.services.crypto import cache_salt_for_entity
from lumen.services.live_state import get_live_state
from lumen.services.llm import (
    _access_statuses,
    ack_notice_text,
    bill_request,
    capture_request_timing,
    check_coin_budget,
    connection_error_may_hold_credentials,
    consent_rows,
    consent_state,
    describe_connection_error,
    estimate_abort_usage,
    get_model_access_status,
    get_pool_limit,
    observe_rejection_quietly,
    record_stream_abort,
    upstream_call_bounds,
)
from lumen.services.model_resolver import resolve_model_config
from lumen.services.wsgi_disconnect import client_disconnect_event

logger = logging.getLogger(__name__)

api_bp = Blueprint("api", __name__, url_prefix="/v1")

# CORS for every /v1 response, so browser apps on any origin can call the API.
# A wildcard origin is safe because the only credential is a header the page
# attaches itself (the Bearer token, or x-api-key on /v1/messages), which a
# browser never sends on its own; no cookies, so never Allow-Credentials.
# Beyond Authorization/Content-Type, the request headers are the ones the
# official OpenAI JS SDK and Anthropic TypeScript SDK send.
_CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
    "Access-Control-Allow-Headers": ", ".join([
        "Authorization", "Content-Type",
        "OpenAI-Organization", "OpenAI-Project", "OpenAI-Beta",
        "X-Stainless-Lang", "X-Stainless-Package-Version", "X-Stainless-OS",
        "X-Stainless-Arch", "X-Stainless-Runtime", "X-Stainless-Runtime-Version",
        "X-Stainless-Retry-Count", "X-Stainless-Timeout", "X-Stainless-Helper-Method",
        "x-api-key", "anthropic-version", "anthropic-beta",
        "anthropic-dangerous-direct-browser-access",
    ]),
    "Access-Control-Expose-Headers": "Retry-After",
    "Access-Control-Max-Age": "600",
}


@api_bp.before_request
def _cors_preflight():
    """Answer a CORS preflight before auth, the DB or the per-key rate limit."""
    if request.method == "OPTIONS" and "Access-Control-Request-Method" in request.headers:
        return Response(status=HTTPStatus.NO_CONTENT)
    return None


@api_bp.after_app_request
def _cors(resp):
    """Add the CORS headers to every /v1 response, errors and streams included.

    App-wide and keyed on the path rather than a blueprint hook, so routing
    errors under /v1 (unknown path 404, wrong method 405) carry them too.
    """
    if request.path.startswith("/v1/"):
        resp.headers.update(_CORS_HEADERS)
    return resp

# Client request params forwarded to the upstream chat completion, by transport.
# This is an allowlist: anything a client sends that is not named here is dropped
# — including OpenAI-SDK control params (`extra_body`/`extra_headers`) and backend
# passthrough/smuggling fields (vLLM `vllm_xargs`, SGLang `custom_logit_processor`,
# `lora_path`, `priority`, `input_ids`, …). Default-deny means new risky fields a
# backend adds are dropped without Lumen having to track them.
#
# `model`, `messages`, `prompt`, `stream` are handled explicitly by the views;
# `stream_options` is set server-side (Lumen forces include_usage for billing);
# `cache_salt` is handled specially in _forward_params.
_FORWARD_NATIVE = frozenset({
    "temperature", "top_p", "max_tokens", "max_completion_tokens", "n", "stop",
    "presence_penalty", "frequency_penalty", "logit_bias", "logprobs", "top_logprobs",
    "seed", "response_format", "tools", "tool_choice", "parallel_tool_calls",
    "reasoning_effort",
})
# Non-OpenAI extensions that vLLM/SGLang read from the raw JSON body. The OpenAI
# SDK does not type these, so they must ride in a *server-built* extra_body — never
# a client-supplied one.
_FORWARD_EXTRA_BODY = frozenset({
    "top_k", "min_p", "repetition_penalty", "min_tokens", "stop_token_ids",
    "ignore_eos", "skip_special_tokens", "chat_template_kwargs", "structural_tag",
})


def _forward_params(data: dict, entity_id: int) -> dict:
    """Sanitize a client request into the kwargs forwarded upstream.

    Forwards only allowlisted sampling params; drops everything else. Non-OpenAI
    extensions plus a per-request ``cache_salt`` ride in a server-controlled
    ``extra_body`` — a client can never inject its own ``extra_body`` (which the
    OpenAI SDK deep-merges over the typed params, the vector for suppressing the
    usage chunk to dodge billing, or swapping the routed model).

    ``cache_salt`` is honored if the client sends a non-empty string; otherwise a
    stable per-entity salt is derived so prefix-cache reuse is isolated per user
    (ncsa/lumen#36).
    """
    kwargs = {k: data[k] for k in _FORWARD_NATIVE if k in data}
    extra_body = {k: data[k] for k in _FORWARD_EXTRA_BODY if k in data}
    extra_body["cache_salt"] = _cache_salt(data, entity_id)
    kwargs["extra_body"] = extra_body
    return kwargs


def _cache_salt(data: dict, entity_id: int) -> str:
    """The client's non-empty ``cache_salt``, else the entity's stable salt."""
    client_salt = data.get("cache_salt")
    return client_salt if isinstance(client_salt, str) and client_salt else cache_salt_for_entity(entity_id)


# Request fields forwarded to /v1/systemone and /v1/decisions, allowlists like
# _FORWARD_NATIVE. `model` and `cache_salt` are set by the view.
_FORWARD_SYSTEMONE = (
    "state", "questions", "instructions", "chat_template_kwargs", "joint",
    "images", "audio", "videos",
)
_FORWARD_DECISIONS = ("input", "questions", "safety_identifier", "joint")
# Upstream statuses that mean the backend cannot answer decisions for the model.
_NO_DECISIONS = (HTTPStatus.NOT_FOUND, HTTPStatus.METHOD_NOT_ALLOWED, HTTPStatus.NOT_IMPLEMENTED)
# The backend fetches media URLs itself, and may read a bare path from its own
# disk, so only these schemes are forwarded. Private hosts are the backend's to restrict.
_MEDIA_URL_SCHEMES = ("http://", "https://", "data:")


def _valid_media(items) -> bool:
    """A list of URLs, each a string or an ``{"url": ...}`` object, with an allowed scheme."""
    if not isinstance(items, list):
        return False
    urls = [item.get("url") if isinstance(item, dict) else item for item in items]
    return all(isinstance(url, str) and url.lower().startswith(_MEDIA_URL_SCHEMES) for url in urls)


def _api_key_id():
    api_key = getattr(g, "api_key", None)
    return str(api_key.id) if api_key else (request.remote_addr or "unknown")


def _api_limit():
    return resolve_chat_limit()


def _category_limit(category: str) -> str:
    """The rate limit for ``category``: its own key, else the chat limit.

    An unset key gives the category its own bucket of the chat size, not a share
    of the chat bucket. An unparseable value warns once per value and falls back
    to the chat limit too. The chat limit is itself always enforceable (an
    unparseable one resolves to the default), so the category is always bounded.
    """
    value = _rate_limiting_cfg().get(category)
    if value is None:
        return resolve_chat_limit()
    if not is_valid_rate_limit(value):
        _warn_rate_limit_once(
            ("invalid", category, repr(value)),
            "rate_limiting.%s value %r is not a valid rate limit; using the chat limit.",
            category, value,
        )
        return resolve_chat_limit()
    return value


def _category_scope(endpoint: str, category: str) -> str:
    """Bucket scope for ``category``: one per category, never per endpoint.

    flask-limiter passes the endpoint name to a callable scope; ignoring it keeps
    every route of the category (both audio routes) in one shared bucket.
    """
    return f"api-{category}"


# One per-key budget shared by every /v1 route that generates (chat, completions
# and Anthropic messages) and by decisions, so a key gets the chat limit once in
# total rather than once per route. Embeddings and audio each get a separate
# per-key bucket, so indexing a large document cannot starve chat and vice versa
# (#756).
api_generation_limit = limiter.shared_limit(_api_limit, scope="api", key_func=_api_key_id)
api_embedding_limit = limiter.shared_limit(
    lambda: _category_limit("embedding"),
    scope=lambda endpoint: _category_scope(endpoint, "embedding"),
    key_func=_api_key_id,
)
api_audio_limit = limiter.shared_limit(
    lambda: _category_limit("audio"),
    scope=lambda endpoint: _category_scope(endpoint, "audio"),
    key_func=_api_key_id,
)


def _monitor_metrics() -> dict | None:
    """Usage metrics for a monitor-path ``?tokens=true`` request, else None.

    Returns ``{"tokens": ..., "cache": ...}`` — the token windows and the
    per-model cache-reporting flags — for a monitor-path caller (the monitor
    token, an admin key or a monitoring key) asking for ``tokens=true``; a
    normal key, or a monitor-path caller without the parameter, gets None and
    so the normal response without per-model usage.
    """
    if not g.monitor or request.args.get("tokens", "").lower() not in ("1", "true", "yes"):
        return None
    return {"tokens": model_cache.token_counts(), "cache": model_cache.cache_counts()}


def _ack_fields(config, row):
    """Describe a model's open acknowledgement requirements for an entity.

    Returns (tags, acknowledged_at, notice). ``tags`` lists the requirements the
    entity has still not satisfied (``"needs_ack"`` and/or ``"early_access"``);
    ``acknowledged_at`` is the most recent acknowledgement timestamp, or None
    while a requirement is still open (same "when complete, else null" rule the
    web UI's "acknowledged on" display uses); ``notice`` is the combined
    acknowledgement + early-access text the model carries — the text the web ack
    dialog shows — or None for a model with no requirements.
    """
    tags, acknowledged_at = consent_state(config, row)
    return tags, acknowledged_at, ack_notice_text(config)


def _model_dict(c, rates: dict, eps, ack_fields=None, metrics=None) -> dict:
    """Serialize a ModelSnapshot and its active EndpointSnapshots to an
    OpenAI/vLLM-compatible response dict.

    ``ack_fields`` ((tags, acknowledged_at, notice)) is None for the monitor
    token, which has no entity and sees no consent state.

    ``metrics`` (``{"tokens": ..., "cache": ...}``, from
    ``_monitor_metrics``) adds the ``input_tokens`` / ``output_tokens``
    windows and ``cache_metrics``; it is None except for the monitor token
    asking for ``?tokens=true``.
    """
    zero = {"last_minute": 0, "last_hour": 0, "last_day": 0}
    healthy_count = sum(1 for e in eps if e.healthy)
    if not eps or healthy_count == 0:
        status = "down"
    elif healthy_count < len(eps):
        status = "degraded"
    else:
        status = "ok"

    # root is the upstream model identifier (e.g. "Qwen/Qwen3-Coder-Next-FP8")
    root = eps[0].model_name if eps and eps[0].model_name else c.model_name

    d = {
        "id": c.model_name,
        "object": "model",
        "created": int(c.created_at.timestamp()) if c.created_at else 0,
        "owned_by": "lumen",
        "root": root,
        "parent": None,
        # vLLM-compatible context window field
        "max_model_len": c.context_window,
        # Lumen status / cost fields
        "status": status,
        "input_cost_per_million": float(c.input_cost_per_million),
        # Nullable for the same reason as the config field: null means cached
        # input is billed at input_cost_per_million, so a client that also sees
        # cached tokens in a usage payload can price them the way Lumen did.
        "cached_input_cost_per_million": (
            float(c.cached_input_cost_per_million)
            if c.cached_input_cost_per_million is not None else None
        ),
        # Nullable too, but null means written cache tokens are free (0), so
        # a client that also sees cache-creation tokens in a usage payload
        # can price them the way Lumen did.
        "cache_write_cost_per_million": (
            float(c.cache_write_cost_per_million)
            if c.cache_write_cost_per_million is not None else None
        ),
        "output_cost_per_million": float(c.output_cost_per_million),
        "instances": {
            "configured": len(eps),
            "healthy": healthy_count,
        },
        "requests": rates.get(c.id, zero),
    }

    # Capability fields — omitted when null so clients can detect "unknown" vs "false"
    for field in (
        "description",
        "max_output_tokens",
        "supports_function_calling",
        "supports_reasoning",
        "knowledge_cutoff",
        "input_modalities",
        "output_modalities",
    ):
        val = getattr(c, field, None)
        if val is not None:
            d[field] = val

    # Consent state for the calling entity; omitted for the monitor token.
    if ack_fields is not None:
        tags, acknowledged_at, notice = ack_fields
        d["tags"] = tags
        d["acknowledged_at"] = acknowledged_at.isoformat() + "Z" if acknowledged_at else None
        # The notice is shown only while a requirement is still open (the thing
        # the caller has not yet acknowledged); once acked it need not be echoed.
        if tags and notice:
            d["notice"] = notice

    if metrics is not None:
        no_tokens = dict.fromkeys(request_rates.TOKEN_WINDOWS, 0)
        counts = metrics["tokens"].get(c.id, {})
        d["input_tokens"] = counts.get("input_tokens", no_tokens)
        d["output_tokens"] = counts.get("output_tokens", no_tokens)
        # Whether this backend reported each cache count on any request in the
        # last day. A model with no traffic is all False too, so the monitor
        # looks at "requests" before treating the flags as a backend verdict.
        d["cache_metrics"] = metrics["cache"].get(
            c.id, {"requests": 0, "reads": False, "writes": False}
        )

    return d


def _err(msg: str, err_type: str = "invalid_request_error", status: HTTPStatus = HTTPStatus.BAD_REQUEST,
         err_code: str = None, headers: dict = None):
    body = {"message": msg, "type": err_type}
    if err_code:
        body["code"] = err_code
    return jsonify({"error": body}), status, (headers or {})


def _upstream_error_detail(exc):
    """Pull (message, type) from an upstream error body.

    Handles the OpenAI shape ``{"error": {"message", "type"}}``, the flat
    vLLM shape ``{"message", "type"}`` and FastAPI's validation shape
    ``{"detail": [{"loc", "msg"}]}``.
    """
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict):
            return err.get("message") or str(exc), err.get("type")
        if body.get("message"):
            return body["message"], body.get("type")
        detail = body.get("detail")
        if isinstance(detail, str) and detail:
            return detail, None
        if isinstance(detail, list):
            msgs = [_validation_message(d) for d in detail if isinstance(d, dict) and d.get("msg")]
            if msgs:
                return "; ".join(msgs), None
    return str(exc), None


def _validation_message(item: dict) -> str:
    """One FastAPI validation error as ``loc.path: msg``, or the bare msg without a loc."""
    loc = item.get("loc")
    path = ".".join(map(str, loc)) if isinstance(loc, (list, tuple)) else ""
    return f"{path}: {item['msg']}" if path else str(item["msg"])


def _classify_upstream_error(exc, context: str):
    """Log an upstream exception and map it to (message, type, HTTPStatus).

    A 4xx from the upstream is the caller's mistake (e.g. context length
    exceeded): pass the real status and message through so the caller can fix
    the request, and log it as a warning rather than an error. The exception is
    401/403: those answer Lumen's own backend credential, which the caller has
    already got past with their key and cannot fix. They, and everything else,
    are upstream failures and become a generic 500.

    An unreachable endpoint (``APIConnectionError``, including
    ``APITimeoutError``) is an operational state, not a bug: it logs one
    WARNING line with the root cause instead of the chained httpcore -> httpx
    -> openai traceback, which stays available at DEBUG unless it may quote
    the request headers (the API key).
    """
    if (isinstance(exc, openai.APIStatusError) and HTTPStatus.BAD_REQUEST <= exc.status_code < HTTPStatus.INTERNAL_SERVER_ERROR
            and exc.status_code not in (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN)):
        msg, err_type = _upstream_error_detail(exc)
        logger.warning("%s (upstream %s): %s", context, exc.status_code, msg)
        return msg, err_type or "invalid_request_error", HTTPStatus(exc.status_code)
    if isinstance(exc, openai.APIConnectionError):
        logger.warning("%s: endpoint unreachable: %s", context, describe_connection_error(exc))
        if connection_error_may_hold_credentials(exc):
            logger.debug("%s: endpoint unreachable, traceback withheld: it may contain the API key", context)
        else:
            logger.debug("%s: endpoint unreachable, full chain", context, exc_info=True)
        return "Upstream error. Please try again.", "api_error", HTTPStatus.INTERNAL_SERVER_ERROR
    logger.exception(context)
    return "Upstream error. Please try again.", "api_error", HTTPStatus.INTERNAL_SERVER_ERROR


# The only routes the monitor token and admin/monitoring keys may call.
MONITOR_ENDPOINTS = ("api.list_models", "api.get_model")


@dataclass(frozen=True)
class APIKeyAuthFailure:
    """Why an ``Authorization: Bearer`` credential did not resolve to a key.

    ``kind`` is one of ``"malformed"`` (missing, non-Bearer or empty header),
    ``"monitor"`` (the monitoring token, which has no key or entity),
    ``"invalid"`` (unknown, revoked or expired key, or a key ``resolve_api_key``
    refuses with 401) or ``"disabled"`` (a normal key whose owner is inactive).
    ``err_type``, ``status`` and ``message`` are what ``api_key_required``
    answers with; a caller may answer differently.
    """

    kind: str
    status: HTTPStatus
    message: str
    err_type: str = "authentication_error"


def lookup_api_key() -> tuple[APIKey, Entity] | APIKeyAuthFailure:
    """Resolve the request's ``Authorization: Bearer <key>`` header.

    Returns the key and its owner from ``resolve_api_key``, or an
    ``APIKeyAuthFailure``. The key may be of any ``key_type``: the caller
    decides whether that type may use its route. Sets nothing on ``g``. A
    normal key's usage counters are left alone; an admin or monitoring key
    that ``resolve_api_key`` accepts has its use counted (``requests`` and
    ``last_used_at``) there, even if the caller then refuses it.
    """
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        return APIKeyAuthFailure("malformed", HTTPStatus.BAD_REQUEST,
                                 "Missing or malformed Authorization header", "invalid_request_error")

    token = auth_header[7:].strip()
    if not token:
        return APIKeyAuthFailure("malformed", HTTPStatus.BAD_REQUEST, "Empty token", "invalid_request_error")
    # Lumen keys are ASCII; anything else cannot match one.
    if not token.isascii():
        return APIKeyAuthFailure("invalid", INVALID_KEY.status, INVALID_KEY.message)

    yaml_data = current_app.config.get("YAML_DATA", {})
    monitor_token = yaml_data.get("api", {}).get("monitoring", {}).get("token", "")
    # Compare bytes: compare_digest raises TypeError on a non-ASCII str, and
    # the configured token is not checked to be ASCII.
    if monitor_token and hmac.compare_digest(token.encode(), str(monitor_token).encode()):
        return APIKeyAuthFailure("monitor", HTTPStatus.FORBIDDEN, "Monitor token can only access /v1/models")

    resolved = resolve_api_key(token)
    if isinstance(resolved, KeyRejected):
        kind = "disabled" if resolved == ACCOUNT_DISABLED else "invalid"
        return APIKeyAuthFailure(kind, resolved.status, resolved.message)
    return resolved


def api_key_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        result = lookup_api_key()
        if isinstance(result, APIKeyAuthFailure):
            if result.kind == "monitor" and request.endpoint in MONITOR_ENDPOINTS:
                g.api_key = None
                g.entity = None
                g.monitor = True
                return f(*args, **kwargs)
            return _err(result.message, result.err_type, result.status)

        api_key, entity = result
        if api_key.key_type != KEY_TYPE_NORMAL:
            # Admin and monitoring keys reach the models endpoints only, on the
            # monitor path (every active model, ?tokens=true, never billed).
            if request.endpoint not in MONITOR_ENDPOINTS:
                return _err(f"{api_key.key_type.capitalize()} keys can only access /v1/models",
                            "permission_error", HTTPStatus.FORBIDDEN)
            g.api_key = None
            g.entity = None
            g.monitor = True
            return f(*args, **kwargs)

        g.monitor = False
        g.api_key = api_key
        g.entity = entity
        return f(*args, **kwargs)

    return decorated


@cache
def _openapi_spec_text() -> str:
    """``docs/swagger.yaml`` as shipped, read from disk once per process."""
    return (DOCS_DIR / "swagger.yaml").read_text(encoding="utf-8")


@api_bp.route("/openapi.yaml", methods=["GET"])
def openapi_spec():
    """The OpenAPI spec of the /v1 API, public: no key, no DB.

    The spec's placeholder server URL becomes this instance's own URL, so a
    client generated from it points here. A request whose host is not a bare
    origin gets the spec with the placeholder left in. The host comes from the
    request, so the response must never be cached and replayed to another
    client: ``no-store``.
    """
    text = _substitute_actual_host(_openapi_spec_text())
    resp = Response(text, mimetype="application/yaml")
    resp.headers["Cache-Control"] = "no-store"
    resp.vary.add("Host")
    return resp


@api_bp.route("/usage", methods=["GET"])
@api_key_required
def get_usage():
    key = g.api_key
    pool = get_pool_limit(g.entity.id)
    if pool is None:
        coins_available = None
    elif pool.max_coins == -2:
        coins_available = -2
    else:
        balance = db.session.execute(
            select(EntityBalance).filter_by(entity_id=g.entity.id)
        ).scalar_one_or_none()
        coins_available = float(balance.coins_left) if balance else float(pool[2])
    return jsonify({
        "requests": key.requests,
        "input_tokens": key.input_tokens,
        "cached_input_tokens": key.cached_input_tokens,
        "cache_write_tokens": key.cache_write_tokens,
        "output_tokens": key.output_tokens,
        "total_tokens": key.input_tokens + key.output_tokens,
        "audio_seconds": key.audio_seconds,
        "cost": float(key.cost),
        "coins_available": coins_available,
        "last_used_at": key.last_used_at.isoformat() + "Z" if key.last_used_at else None,
    })


@api_bp.route("/models", methods=["GET"])
@api_key_required
def list_models():
    # Configs, aliases, endpoints and counts come from the per-process snapshot
    # (model_cache); only the caller's pool and consent rows are read here.
    try:
        configs = model_cache.models()
        rates = model_cache.request_counts()
        metrics = _monitor_metrics()
    except model_cache.SnapshotUnavailable:
        return _snapshot_unavailable()
    if g.monitor:
        # The monitor token has no entity: it sees every active model, with no
        # consent state attached.
        permitted = configs
        entity_id = None
    else:
        entity_id = g.entity.id
        access_statuses = _access_statuses(entity_id, {c.id: c for c in configs})
        pool = get_pool_limit(entity_id)
        permitted = [
            c for c in configs
            if pool is not None
            and access_statuses.get(c.id, "allowed") != "blocked"
        ]
        rows = consent_rows(entity_id, [c.id for c in permitted])
    # Models with an open acknowledgement requirement can't be used yet, so they
    # are hidden unless the caller opts in to see them (tagged, with notice).
    include_unacked = request.args.get("include_unacknowledged", "").lower() in ("1", "true", "yes")
    data = []
    for c in permitted:
        ack = _ack_fields(c, rows.get(c.id)) if entity_id is not None else None
        open_tags = ack[0] if ack is not None else []
        if open_tags and not include_unacked:
            continue
        entry = _model_dict(c, rates, model_cache.listed_endpoints(c.id), ack, metrics)
        data.append(entry)
        # Expose each alias as a discoverable ID so clients that validate their
        # configured model against discovery keep working. Aliases inherit the
        # canonical model's visibility and consent, never adding their own grants.
        for alias in c.aliases:
            alias_entry = dict(entry)
            alias_entry["id"] = alias
            # Advertise the canonical model so clients can tell an alias apart
            # from a standalone model.
            alias_entry["parent"] = c.model_name
            data.append(alias_entry)
    return jsonify({"object": "list", "data": data})


@api_bp.route("/models/<path:model_id>", methods=["GET"])
@api_key_required
def get_model(model_id):
    # <path:model_id> also swallows ".../acknowledge"; config validation
    # reserves that suffix, so it is always the POST-only acknowledge endpoint.
    if model_id.endswith(RESERVED_MODEL_ID_SUFFIX):
        return _err("Method not allowed. Use POST to acknowledge a model.", status=HTTPStatus.METHOD_NOT_ALLOWED, headers={"Allow": "POST"})
    try:
        config = model_cache.resolve(model_id)
    except model_cache.SnapshotUnavailable:
        return _snapshot_unavailable()
    if not config:
        return _err(f"Model '{model_id}' not found", status=HTTPStatus.NOT_FOUND)
    if not g.monitor:
        entity_id = g.entity.id
        # Blocked, disabled, expired, deleted, and unknown models stay hidden.
        # A model that merely awaits acknowledgement is visible so the caller can
        # read its notice.
        if _access_statuses(entity_id, {config.id: config})[config.id] == "blocked" or get_pool_limit(entity_id) is None:
            return _err(f"Model '{model_id}' not found", status=HTTPStatus.NOT_FOUND)
    try:
        eps = model_cache.listed_endpoints(config.id)
        rates = model_cache.request_counts()
        metrics = _monitor_metrics()
    except model_cache.SnapshotUnavailable:
        return _snapshot_unavailable()
    ack = None
    if not g.monitor:
        row = db.session.execute(select(EntityModelConsent).filter_by(entity_id=entity_id, model_config_id=config.id)).scalar_one_or_none()
        ack = _ack_fields(config, row)
    d = _model_dict(config, rates, eps, ack, metrics)
    # Requested via an alias? Return metadata under the requested ID so clients
    # that validate their configured model against discovery keep working.
    if model_id != config.model_name:
        d["id"] = model_id
        d["parent"] = config.model_name
    return jsonify(d)


@api_bp.route("/models/<path:model_id>/acknowledge", methods=["POST"])
@api_key_required
@limiter.limit(_api_limit, key_func=_api_key_id)
def acknowledge_model(model_id):
    """Record entity-level consent for a model that requires acknowledgement.

    Mirrors the web UI's single-click acknowledge (profile/routes.py user_consent)
    for API-key consumers. Consent is per-entity, shared across all of the
    entity's keys, and one call satisfies every currently-open requirement
    (``needs_ack`` and/or ``early_access``). Idempotent: a repeated call on an
    already-acknowledged model returns the same 200 shape. The monitor token
    cannot reach this endpoint (api_key_required's endpoint allowlist).
    """
    config = resolve_model_config(model_id)
    if not config:
        return _err(f"Model '{model_id}' not found", status=HTTPStatus.NOT_FOUND)
    entity_id = g.entity.id
    # Blocked, disabled, expired, deleted, and unknown models are ineligible,
    # the same hiding semantics as GET /v1/models/<id>. Only models the entity
    # is otherwise permitted to use can be acknowledged.
    if get_model_access_status(entity_id, config.id) == "blocked" or get_pool_limit(entity_id) is None:
        return _err(f"Model '{model_id}' not found", status=HTTPStatus.NOT_FOUND)
    # An acknowledgement made with a project key binds the whole project, so,
    # as on the project page, only owners and managers may make it. The key
    # creator's current role decides, read on every call; a creator who left
    # the project or a key with no recorded creator cannot acknowledge.
    if g.entity.entity_type == "project":
        creator_id = g.api_key.created_by_entity_id
        if creator_id is None or get_project_role(creator_id, entity_id) not in ("owner", "manager"):
            return _err("models for this project are acknowledged by a project owner or manager",
                        "permission_error", HTTPStatus.FORBIDDEN)

    # Each missing timestamp is set by one transaction only (see fill_consent), so a
    # repeat or a concurrent call that loses the race reports, and records, nothing.
    row, changes = fill_consent(entity_id, config)
    if changes:
        _audit_consent(config, changes)
    db.session.commit()

    tags, acknowledged_at, notice = _ack_fields(config, row)
    resp = {
        "id": model_id,
        "tags": tags,
        "acknowledged_at": acknowledged_at.isoformat() + "Z" if acknowledged_at else None,
    }
    # Same shape as _model_dict: the notice is only shown while a requirement
    # is still open.
    if tags and notice:
        resp["notice"] = notice
    return jsonify(resp)


def _audit_consent(config, changes):
    """Record an API acknowledgement, targeting the consenting entity (the key's user or project).

    The actor is the person behind the key: the user for a user key, the key's creator
    for a project key (acknowledge_model has already checked that one exists).
    """
    entity = g.entity
    actor = entity if entity.entity_type != "project" else db.session.get(Entity, g.api_key.created_by_entity_id)
    record_consent(entity, config.model_name, changes, "api", actor=actor)


def _snapshot_unavailable():
    """503 for a request that arrived while the model snapshot cannot be loaded.

    Never served from an over-age snapshot: that would let a disabled model or
    a revoked owner change keep authorizing requests for as long as the
    database stays unreachable.
    """
    logger.exception("model snapshot unavailable")
    return _err("Models are temporarily unavailable, try again shortly", "server_error",
                HTTPStatus.SERVICE_UNAVAILABLE)


def _purpose_refusal(model_name: str, model_config, purpose: str):
    """400 when the model cannot serve ``purpose``, else None.

    A decision model is refused everywhere but ``"decision"`` (systemone and
    decisions), and an embedding model everywhere but ``"embeddings"``.
    ``"audio"`` (transcriptions, translations) also refuses a model whose
    ``input_modalities`` does not include ``"audio"``, unset included; the
    embedding message wins for an embedding model. Any other model may ask
    for decisions: the backend refuses one it cannot serve.
    """
    if is_decision_model(model_config):
        if purpose == "decision":
            return None
        return _err(
            f"Model '{model_name}' is a decision model; call it through /v1/systemone or /v1/decisions",
            status=HTTPStatus.BAD_REQUEST, err_code="model_not_supported",
        )
    if purpose != "embeddings" and is_embedding_model(model_config):
        return _err(
            f"Model '{model_name}' is an embedding model; call it through /v1/embeddings",
            status=HTTPStatus.BAD_REQUEST, err_code="model_not_supported",
        )
    if purpose == "audio" and not accepts_audio_input(model_config):
        return _err(
            f"Model '{model_name}' does not accept audio input",
            status=HTTPStatus.BAD_REQUEST, err_code="model_not_supported",
        )
    return None


def _preflight(model_name: str, purpose: str = "generate"):
    """Look up model, check coin budget, check the model fits the route, select endpoint.

    The model and endpoint come from the per-process snapshot (model_cache),
    so neither is read from the database here.

    ``purpose`` names the route family: ``"generate"`` (chat, completions,
    messages), ``"audio"`` (transcriptions, translations), ``"embeddings"`` or
    ``"decision"`` (systemone, decisions). A model that cannot serve it (an embedding
    model anywhere but embeddings, a decision model anywhere but decision routes, a
    model without the ``"audio"`` input marker on an audio route) gets a 400
    (see _purpose_refusal). That check
    runs only after the access and budget check, so an entity without access
    gets the 404/403 and never learns the model's type, and before an endpoint
    is picked, so nothing goes upstream.

    Returns (model_config, endpoint, effective, None) or (None, None, None, error_response).
    ``effective`` is the resolved coin pool limit, threaded to subtract_coins so the
    billing path does not re-resolve model access and the pool limit.
    """
    try:
        model_config = model_cache.resolve(model_name)
    except model_cache.SnapshotUnavailable:
        return None, None, None, _snapshot_unavailable()
    if not model_config:
        return None, None, None, _err(f"Model '{model_name}' not found", status=HTTPStatus.NOT_FOUND)
    ok, code, msg, effective, reason, retry_after = check_coin_budget(
        g.entity.id, model_config.id, source="api", model_name=model_name, model_config=model_config,
    )
    if not ok:
        if code == HTTPStatus.TOO_MANY_REQUESTS:
            # Two different conditions answer 429 on this surface and they need
            # opposite reactions from the caller: the limiter means "retry
            # shortly", an exhausted coin budget means "stop until it refills".
            # A bare 429 cannot say which, so use the taxonomy the rest of /v1
            # already follows — the OpenAI SDK branches on `code`.
            headers = {"Retry-After": str(retry_after)} if retry_after is not None else None
            return None, None, None, _err(
                msg, "insufficient_quota", code,
                err_code="insufficient_quota", headers=headers,
            )
        if reason == "needs_consent":
            # A 403 here means one of two things with opposite fixes: the entity
            # is blocked from the model (nothing they can do), or it simply
            # hasn't acknowledged the model's notice yet (a single call fixes
            # it). Disambiguate with a `code`, mirroring the 429 taxonomy above.
            # The requested name works on the ack endpoint whether it is a
            # canonical name or an alias.
            return None, None, None, _err(
                f"This model requires acknowledgment before use. Acknowledge it via POST /v1/models/{quote(model_name, safe='/')}/acknowledge.",
                status=code,
                err_code="consent_required",
            )
        return None, None, None, _err(msg, status=code)
    refusal = _purpose_refusal(model_name, model_config, purpose)
    if refusal is not None:
        return None, None, None, refusal
    try:
        endpoint = model_cache.next_endpoint(model_config.id)
    except model_cache.SnapshotUnavailable:
        return None, None, None, _snapshot_unavailable()
    if endpoint is None:
        observe_rejection_quietly("no_healthy_endpoint", "api", model_name)
        return None, None, None, _err(f"No healthy endpoints for model '{model_name}'", "server_error", HTTPStatus.SERVICE_UNAVAILABLE)
    return model_config, endpoint, effective, None


def _complete_and_bill(model_name: str, messages: list, **kwargs):
    """Run a non-streaming upstream chat call and bill it.

    Shared by /v1/chat/completions (non-streaming) and /v1/completions. Returns
    (response, None) with the raw OpenAI response on success, or (None, error_response)
    on a preflight or upstream failure; the caller shapes the client-facing payload.
    """
    model_config, endpoint, effective, err = _preflight(model_name)
    if err:
        return None, err

    entity_id = g.entity.id
    ak_id = g.api_key.id
    # Forward the endpoint's override name, else the CANONICAL model name — never
    # the alias a client may have requested.
    remote_model = endpoint.model_name or model_config.model_name
    ep_api_key   = endpoint.api_key
    ep_url       = endpoint.url
    ep_id        = endpoint.id
    mc_id        = model_config.id
    mc_in_cost   = float(model_config.input_cost_per_million)
    mc_out_cost  = float(model_config.output_cost_per_million)
    mc_cached_cost = (float(model_config.cached_input_cost_per_million)
                      if model_config.cached_input_cost_per_million is not None else None)
    mc_write_cost = (float(model_config.cache_write_cost_per_million)
                      if model_config.cache_write_cost_per_million is not None else None)
    timeout, max_retries = upstream_call_bounds(streaming=False)
    # The arrival marks live in the WSGI environ; read them while the request
    # context is current.
    timing = capture_request_timing()
    db.session.remove()  # return connection to pool before the LLM call
    # Admitted only now: _preflight owns every rejection (unknown model, coin
    # budget, access, no healthy endpoint) and a refused request must never
    # appear in flight. There is no generator on this path, so the request
    # finishes when this function returns — hence the finally around all of
    # it, billing included, and not around the upstream call alone.
    live_state = get_live_state()
    ticket = live_state.admit(model_config.model_name, entity_id)

    try:
        try:
            t0 = _time.monotonic()
            # Non-streaming, so the read timeout bounds the wait for the *entire*
            # response body rather than the gap between chunks — a generation that
            # legitimately runs longer than LLM_READ_TIMEOUT is cut off here.
            # Retries are allowed (unlike the streaming path): this attempt is
            # finished and nothing has been sent to the client yet.
            with openai.OpenAI(api_key=ep_api_key, base_url=ep_url,
                               timeout=timeout, max_retries=max_retries) as client:
                response = client.chat.completions.create(model=remote_model, messages=messages, **kwargs)
            duration = _time.monotonic() - t0
        except Exception as exc:
            return None, _err(*_classify_upstream_error(
                exc, f"upstream LLM error (endpoint={ep_id} {ep_url} model={remote_model})"))

        usage = response.usage
        if usage is None:
            logger.warning("Upstream did not return usage data (model=%s, entity_id=%s)", model_name, entity_id)
        usage_prompt, cached_prompt, usage_completion, write_prompt = usage_tokens(usage)

        cost = calculate_cost(
            usage_prompt, usage_completion, mc_in_cost, mc_out_cost,
            cached_input_tokens=cached_prompt,
            cached_input_cost_per_million=mc_cached_cost,
            cache_write_tokens=write_prompt,
            cache_write_cost_per_million=mc_write_cost,
        )
        bill_request(entity_id, mc_id, "api", usage_prompt, usage_completion, cost,
                     effective=effective, api_key_id=ak_id,
                     cached_input_tokens=cached_prompt,
                     cache_write_tokens=write_prompt,
                     endpoint_id=ep_id, duration=duration,
                     timing=timing, upstream_t0=t0,
                     # Non-streaming: the whole body arrives in one piece, so the
                     # first chunk is the response and both marks are the duration.
                     ttft=duration, ttft_visible=duration, outcome="ok")
        # Report the requested name (which may be an alias), not the backend's.
        response.model = model_name
        return response, None
    finally:
        live_state.release(ticket)


def _merge_leading_system_messages(messages):
    """Collapse consecutive leading system messages into one.

    Some upstreams reject or ignore requests with more than one system message, so
    join any run of system messages at the start of the list into a single message.
    """
    if not messages or messages[0]["role"] != "system":
        return messages
    i = 0
    merged = []
    while i < len(messages) and messages[i]["role"] == "system":
        merged.append(messages[i]["content"])
        i += 1
    return [{"role": "system", "content": "\n\n".join(merged)}] + messages[i:]


def _do_chat(model_name: str, messages: list, stream: bool, **kwargs):
    """Shared logic for chat completions (used by both endpoints)."""
    messages = _merge_leading_system_messages(messages)
    if not stream:
        response, err = _complete_and_bill(model_name, messages, **kwargs)
        if err:
            return err
        # Backends return values that don't match the SDK types; pass them through as is.
        return jsonify(response.model_dump(warnings=False))

    model_config, endpoint, effective, err = _preflight(model_name)
    if err:
        return err

    entity_id = g.entity.id
    ak_id = g.api_key.id

    # Extract all scalars from ORM objects before releasing the DB connection.
    # The streaming LLM call can take minutes — holding a pool connection for that
    # entire duration exhausts the pool under load.
    # Capitalize on the canonical model name for the backend call (never the alias).
    remote_model = endpoint.model_name or model_config.model_name
    ep_api_key   = endpoint.api_key
    ep_url       = endpoint.url
    ep_id        = endpoint.id
    mc_id        = model_config.id
    mc_in_cost   = float(model_config.input_cost_per_million)
    mc_out_cost  = float(model_config.output_cost_per_million)
    mc_cached_cost = (float(model_config.cached_input_cost_per_million)
                      if model_config.cached_input_cost_per_million is not None else None)
    mc_write_cost = (float(model_config.cache_write_cost_per_million)
                      if model_config.cache_write_cost_per_million is not None else None)
    db.session.remove()  # return connection to pool before the LLM call

    # The generator body runs after this request's contexts are gone, on
    # whatever worker thread iterates the response body. It must not depend on
    # ambient request/app context (stream_with_context re-pushes the request's
    # context onto that thread and poisons it if the generator is abandoned),
    # so push short-lived app contexts around the DB work — never across a yield.
    app = current_app._get_current_object()
    # Captured while the request context is still current; polled in the loop
    # below. GeneratorExit alone never fires under uvicorn + a2wsgi.
    disconnected = client_disconnect_event()
    # Likewise captured here and not in generate(): the arrival marks are in the
    # WSGI environ, which only the view can reach.
    timing = capture_request_timing()
    # Likewise read here, not in generate(): the client is constructed inside
    # the generator, which runs context-free with no current_app to read from.
    timeout, max_retries = upstream_call_bounds(streaming=True)
    # Admitted last, once _preflight has passed: a refused request must never
    # appear in flight. The ticket rides in the closure like the disconnect
    # Event, and generate()'s finally releases it. Nothing between here and the
    # Response below can raise, so an admitted request always reaches the
    # generator. The backend is resolved here too — picking one reads config,
    # which the context-free generator cannot do.
    live_state = get_live_state()
    ticket = live_state.admit(model_config.model_name, entity_id)

    def generate():
        billed = False
        aborted = False
        # Which stage a failure came from, for the abort metric's reason label.
        phase = "upstream"
        usage = None
        content_deltas = 0
        t0 = _time.monotonic()
        # First chunk of any kind (reasoning included) and first visible content
        # delta: on a reasoning model they differ by the whole thinking phase.
        t_first_any = None
        t_first_visible = None

        def _abort():
            """Bill and log what this stream consumed before the client went away.

            Reads ``usage``/``content_deltas`` at call time, so it reflects however
            far the stream got. Shared by the break-on-disconnect path and
            GeneratorExit so the two cannot bill differently.
            """
            input_tokens, output_tokens, cost, cached_tokens, write_tokens = estimate_abort_usage(
                usage, messages, content_deltas, mc_in_cost, mc_out_cost,
                cached_in_cost_per_million=mc_cached_cost,
                cache_write_cost_per_million=mc_write_cost)
            record_stream_abort(
                app, billed=billed, entity_id=entity_id, model_config_id=mc_id,
                source="api", endpoint_id=ep_id, stream_t0=t0,
                input_tokens=input_tokens, output_tokens=output_tokens, cost=cost,
                cached_input_tokens=cached_tokens,
                cache_write_tokens=write_tokens,
                effective=effective, api_key_id=ak_id,
                timing=timing, ttft=t_first_any, ttft_visible=t_first_visible,
            )

        # The ``with`` is nested inside the ``try`` (matching llm.py) so that an
        # exit through it — a GeneratorExit from a client disconnect above all —
        # closes the client, aborting the upstream generation, *before* the
        # handlers below run. With the ``with`` outside, the abort accounting's
        # DB round-trip happened while the backend was still generating.
        try:
            # max_retries=0: a streaming call is never auto-retried — a retry
            # restarts the whole generation while the first attempt may still be
            # draining upstream, i.e. two backend generations for one client
            # request, with chunks already sent that cannot be un-sent.
            # LLM_MAX_RETRIES applies to the non-streaming paths only.
            #
            # The read timeout is the maximum gap *between* chunks, so a long
            # generation is unaffected. It is also what bounds F10: the
            # disconnect flag below is only polled between chunks, so while
            # blocked awaiting the next upstream chunk a disconnect cannot be
            # seen at all — the read timeout caps that blind window.
            with openai.OpenAI(api_key=ep_api_key, base_url=ep_url,
                               timeout=timeout, max_retries=max_retries) as client:
                stream_options = {**kwargs.pop("stream_options", {}), "include_usage": True}
                resp_stream = client.chat.completions.create(
                    model=remote_model, messages=messages, stream=True,
                    stream_options=stream_options,
                    **kwargs,
                )
                for chunk in resp_stream:
                    if t_first_any is None:
                        t_first_any = _time.monotonic() - t0
                    # Capture usage before testing the flag — see llm.py: the
                    # totals ride on the terminal chunk, and a disconnect in that
                    # window must not discard figures already in hand.
                    if chunk.usage is not None:
                        usage = chunk.usage
                    if disconnected.is_set():
                        aborted = True
                        break
                    # Counted for the abort estimate: without the terminal usage
                    # chunk, one content delta is the stand-in for one token.
                    choices = getattr(chunk, "choices", None)
                    delta = getattr(choices[0], "delta", None) if choices else None
                    if getattr(delta, "content", None):
                        content_deltas += 1
                        if t_first_visible is None:
                            t_first_visible = _time.monotonic() - t0
                    # Report the requested name (which may be an alias), not the backend's.
                    chunk.model = model_name
                    yield f"data: {json.dumps(chunk.model_dump(warnings=False))}\n\n"
                if not aborted:
                    duration = _time.monotonic() - t0
                    if usage is None:
                        logger.warning(
                            "Upstream did not return usage data for streaming request "
                            "(model=%s, entity_id=%s) — billed an estimate instead.",
                            model_name, entity_id,
                        )
                    # Without a usage chunk the counts are estimated exactly as an
                    # abort's are; otherwise a backend that ignores include_usage
                    # made finishing the stream free while hanging up was billed.
                    input_tokens, output_tokens, cost, cached_tokens, write_tokens = estimate_abort_usage(
                        usage, messages, content_deltas, mc_in_cost, mc_out_cost,
                        cached_in_cost_per_million=mc_cached_cost,
                        cache_write_cost_per_million=mc_write_cost)
                    phase = "billing"
                    with app.app_context():
                        bill_request(entity_id, mc_id, "api", input_tokens, output_tokens,
                                     cost, effective=effective, api_key_id=ak_id,
                                     cached_input_tokens=cached_tokens,
                                     cache_write_tokens=write_tokens,
                                     endpoint_id=ep_id, duration=duration,
                                     timing=timing, upstream_t0=t0,
                                     ttft=t_first_any, ttft_visible=t_first_visible,
                                     outcome="ok")
                    billed = True
                    # [DONE] goes last, after billing, matching llm.py. With the
                    # yield first, a client vanishing on this final event left
                    # billed=False, so the GeneratorExit handler wrote a
                    # completed stream up as an abort: a false aborted=True row
                    # and a false disconnect on the metric. Billing first makes
                    # _abort() a no-op here.
                    yield "data: [DONE]\n\n"
            if aborted:
                # Outside the `with`: the client is closed and the upstream
                # aborted before this DB round-trip runs (same ordering the
                # GeneratorExit path relies on). Keyed off the break, not the
                # flag — a client that vanishes after a complete stream still
                # has usage and is billed normally above.
                _abort()
                return
        except GeneratorExit:
            # Client disconnected mid-stream before billing — bill what was
            # consumed and log it as an abort, then re-raise.
            _abort()
            raise
        except Exception as exc:
            # An upstream failure (including the read timeout above) ends the
            # stream early too; counted on the same metric as disconnects, with
            # a reason that tells them apart. `phase` keeps a failed DB commit
            # from being reported as an upstream failure — the stream succeeded
            # and only the accounting broke, and conflating the two would send
            # an operator hunting a backend problem that does not exist.
            observe_stream_abort("api", f"{phase}_error")
            if phase == "billing":
                # Same separation the metric already makes, carried into the log
                # and the client's error event. _classify_upstream_error names
                # the endpoint and the model and reports "Upstream error", which
                # for a failed commit is a false lead: the backend generated the
                # whole reply and the client has every chunk of it. An operator
                # reading either would go looking at an endpoint that was fine.
                logger.exception(
                    "Billing failed after a completed streaming request "
                    "(model=%s, entity_id=%s)", remote_model, entity_id,
                )
                msg, err_type = "Internal error. Please try again.", "api_error"
            else:
                msg, err_type, _ = _classify_upstream_error(
                    exc,
                    f"Error during streaming request "
                    f"(endpoint={ep_id} {ep_url} model={remote_model}, entity_id={entity_id})",
                )
            # Any half-finished billing was already rolled back when its app
            # context exited; nothing is held while the error events below
            # are in flight — a client that has gone away can leave those
            # yields pending forever.
            yield f"data: {json.dumps({'error': {'message': msg, 'type': err_type}})}\n\n"
            yield "data: [DONE]\n\n"
        finally:
            # Best effort, not the correctness argument: an abandoned generator
            # is never closed, so this may never run. The ticket's deadline is
            # what bounds the count. Context-free — no db.session, no
            # current_app.
            live_state.release(ticket)

    return Response(generate(), content_type="text/event-stream")


def _do_audio(kind: str):
    """Shared logic for /audio/transcriptions and /audio/translations.

    These endpoints are multipart/form-data (an audio file upload), not JSON.
    Billing branches on the upstream ``usage`` object: ASR backends report
    ``{type: "duration", seconds: N}`` and are billed per hour of audio, while
    gpt-4o-transcribe-style models report token usage and are billed per token.
    """
    model_name = request.form.get("model")
    upload = request.files.get("file")
    if not upload:
        return _err("file is required")
    if not model_name:
        return _err("model is required")

    # Read the upload into memory now, before we release the DB connection and
    # call upstream — the request stream is not available after db.session.remove().
    file_name = upload.filename or "audio"
    file_data = upload.read()
    file_type = upload.content_type or "application/octet-stream"

    # Optional pass-through params (multipart form values are strings).
    extra: dict = {}
    if kind == "transcriptions" and request.form.get("language"):
        extra["language"] = request.form["language"]
    if request.form.get("prompt"):
        extra["prompt"] = request.form["prompt"]
    if request.form.get("response_format"):
        extra["response_format"] = request.form["response_format"]
    if request.form.get("temperature"):
        try:
            extra["temperature"] = float(request.form["temperature"])
        except ValueError:
            return _err("temperature must be a number")

    model_config, endpoint, effective, err = _preflight(model_name, purpose="audio")
    if err:
        return err

    entity_id = g.entity.id
    ak_id = g.api_key.id

    # Forward the endpoint's override name, else the CANONICAL model name.
    remote_model     = endpoint.model_name or model_config.model_name
    ep_api_key       = endpoint.api_key
    ep_url           = endpoint.url
    ep_id            = endpoint.id
    mc_id            = model_config.id
    mc_in_cost       = float(model_config.input_cost_per_million)
    mc_out_cost      = float(model_config.output_cost_per_million)
    mc_cached_cost   = (float(model_config.cached_input_cost_per_million)
                        if model_config.cached_input_cost_per_million is not None else None)
    mc_write_cost = (float(model_config.cache_write_cost_per_million)
                        if model_config.cache_write_cost_per_million is not None else None)
    mc_audio_per_hour = float(model_config.audio_cost_per_hour or 0)
    timeout, max_retries = upstream_call_bounds(streaming=False)
    # Read while the request context is current, like the paths above.
    timing = capture_request_timing()
    db.session.remove()
    # Admitted only now, for the same reason as the completions path above:
    # _preflight owns every rejection. Not a generator either, so the finally
    # runs when the request itself finishes.
    live_state = get_live_state()
    ticket = live_state.admit(model_config.model_name, entity_id)

    try:
        try:
            t0 = _time.monotonic()
            # Non-streaming: the read timeout bounds the whole transcription, and
            # the write timeout the upload of the audio file. A long recording can
            # legitimately exceed LLM_READ_TIMEOUT — raise it if that bites.
            with openai.OpenAI(api_key=ep_api_key, base_url=ep_url,
                               timeout=timeout, max_retries=max_retries) as client:
                create = getattr(client.audio, kind).create
                response = create(model=remote_model, file=(file_name, file_data, file_type), **extra)
            duration = _time.monotonic() - t0
        except Exception as exc:
            return _err(*_classify_upstream_error(
                exc, f"upstream audio error (endpoint={ep_id} {ep_url} model={remote_model})"))

        # response is a pydantic model for json/verbose_json, or a plain string for
        # text/srt/vtt response formats (which carry no usage object).
        payload = response.model_dump(warnings=False) if hasattr(response, "model_dump") else {"text": str(response)}
        usage = payload.get("usage") if isinstance(payload, dict) else None

        # cached_tok stays None unless the upstream reports a token usage object
        # with a cache breakdown; None is stored as SQL NULL ("unknown"), which
        # is not the same claim as a reported zero.
        in_tok, out_tok, seconds, cost, cached_tok, write_tok = 0, 0, 0, 0.0, None, None
        if isinstance(usage, dict) and usage.get("type") == "duration":
            seconds = int(usage.get("seconds") or 0)
            cost = calculate_audio_cost(seconds, mc_audio_per_hour)
            if mc_audio_per_hour == 0:
                logger.warning(
                    "Audio model has no audio_cost_per_hour set (model=%s, entity_id=%s) — billed as zero cost.",
                    model_name, entity_id,
                )
        elif isinstance(usage, dict) and (usage.get("type") == "tokens" or "prompt_tokens" in usage):
            in_tok, cached_tok, out_tok, write_tok = usage_tokens(usage)
            cost = calculate_cost(
                in_tok, out_tok, mc_in_cost, mc_out_cost,
                cached_input_tokens=cached_tok,
                cached_input_cost_per_million=mc_cached_cost,
                cache_write_tokens=write_tok,
                cache_write_cost_per_million=mc_write_cost,
            )
        else:
            logger.warning("Upstream did not return usage data (model=%s, entity_id=%s)", model_name, entity_id)

        bill_request(entity_id, mc_id, "api", in_tok, out_tok, cost,
                     effective=effective, api_key_id=ak_id, audio_seconds=seconds,
                     endpoint_id=ep_id, duration=duration,
                     cached_input_tokens=cached_tok,
                     cache_write_tokens=write_tok,
                     timing=timing, upstream_t0=t0,
                     # Non-streaming: the transcription arrives in one piece, so the
                     # first chunk is the response and both marks are the duration.
                     ttft=duration, ttft_visible=duration, outcome="ok")

        return jsonify(payload)
    finally:
        live_state.release(ticket)


@api_bp.route("/audio/transcriptions", methods=["POST"])
@api_key_required
@api_audio_limit
def audio_transcriptions():
    return _do_audio("transcriptions")


@api_bp.route("/audio/translations", methods=["POST"])
@api_key_required
@api_audio_limit
def audio_translations():
    return _do_audio("translations")


def _valid_embedding_input(value) -> bool:
    """True for a non-empty string, or a non-empty list of strings, of token ids
    or of token-id lists — the input shapes the OpenAI embeddings API accepts."""
    def is_token(v):
        return isinstance(v, int) and not isinstance(v, bool)

    if isinstance(value, str):
        return bool(value)
    if not isinstance(value, list) or not value:
        return False
    return (all(isinstance(v, str) and v for v in value)
            or all(is_token(v) for v in value)
            or all(isinstance(v, list) and v and all(is_token(t) for t in v) for v in value))


@api_bp.route("/embeddings", methods=["POST"])
@api_key_required
@api_embedding_limit
def embeddings():
    """OpenAI-compatible embeddings, billed per input token at the input price.

    Same shape as the other non-streaming paths: preflight, admit, upstream
    call, bill_request. Embeddings produce no output tokens: the model's output
    price is passed to ``calculate_cost`` like on the other paths, but it
    multiplies zero output tokens, so the request is priced by
    ``input_cost_per_million`` alone.
    """
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not data:
        return _err("Invalid request body")

    model_name = data.get("model")
    if not model_name or not isinstance(model_name, str):
        return _err("model is required")
    if "input" not in data:
        return _err("input is required")
    if not _valid_embedding_input(data["input"]):
        return _err("input must be a non-empty string, or a non-empty list of strings, "
                    "token ids or token id lists")

    # An allowlist, like _forward_params: anything else — a client extra_body
    # included — is dropped. encoding_format is always sent so the response
    # format does not depend on the backend's own default.
    forward = {"encoding_format": data.get("encoding_format") or "float"}
    for key in ("dimensions", "user"):
        if key in data:
            forward[key] = data[key]

    model_config, endpoint, effective, err = _preflight(model_name, purpose="embeddings")
    if err:
        return err

    entity_id = g.entity.id
    ak_id = g.api_key.id
    # Forward the endpoint's override name, else the CANONICAL model name.
    remote_model   = endpoint.model_name or model_config.model_name
    ep_api_key     = endpoint.api_key
    ep_url         = endpoint.url
    ep_id          = endpoint.id
    mc_id          = model_config.id
    mc_in_cost     = float(model_config.input_cost_per_million)
    mc_out_cost    = float(model_config.output_cost_per_million)
    if not math.isfinite(mc_out_cost):
        # A legacy NaN/Infinity output price would turn 0 output tokens into a
        # NaN cost; embeddings never bill output, so price it at 0 instead.
        mc_out_cost = 0.0
    timeout, max_retries = upstream_call_bounds(streaming=False)
    # Read while the request context is current, like the paths above.
    timing = capture_request_timing()
    db.session.remove()
    # Admitted only now, for the same reason as the completions path above:
    # _preflight owns every rejection. Not a generator either, so the finally
    # runs when the request itself finishes.
    live_state = get_live_state()
    ticket = live_state.admit(model_config.model_name, entity_id)

    try:
        try:
            t0 = _time.monotonic()
            with openai.OpenAI(api_key=ep_api_key, base_url=ep_url,
                               timeout=timeout, max_retries=max_retries) as client:
                response = client.embeddings.create(model=remote_model, input=data["input"], **forward)
            duration = _time.monotonic() - t0
        except Exception as exc:
            return _err(*_classify_upstream_error(
                exc, f"upstream embeddings error (endpoint={ep_id} {ep_url} model={remote_model})"))

        usage = response.usage
        if usage is None:
            logger.warning("Upstream did not return usage data (model=%s, entity_id=%s)", model_name, entity_id)
        # Every prompt token is billed at the input price, cache hits included:
        # embedding models have no cache price, so a reported cache breakdown is
        # neither priced nor recorded. Embeddings have no output tokens: any
        # completion_tokens the upstream reports are ignored, and the model's
        # output price is passed but multiplies zero.
        in_tok, _, _, _ = usage_tokens(usage)
        cost = calculate_cost(in_tok, 0, mc_in_cost, mc_out_cost)
        bill_request(entity_id, mc_id, "api", in_tok, 0, cost,
                     effective=effective, api_key_id=ak_id,
                     endpoint_id=ep_id, duration=duration,
                     timing=timing, upstream_t0=t0,
                     # Non-streaming: the vectors arrive in one piece, so the
                     # first chunk is the response and both marks are the duration.
                     ttft=duration, ttft_visible=duration, outcome="ok")

        # warnings=False: with encoding_format "base64" each embedding is a
        # string where the SDK's type says list[float]; it is passed through as is.
        payload = response.model_dump(warnings=False)
        # Report the requested name (which may be an alias), not the backend's.
        payload["model"] = model_name
        return jsonify(payload)
    finally:
        live_state.release(ticket)


def _do_decision(path: str, fields: tuple[str, ...], *, data: dict, model_name: str):
    """Proxy a non-streaming decision request at ``path`` and bill it.

    Shared by /v1/systemone and /v1/decisions. Same shape as the other
    non-streaming paths: preflight, admit, upstream call, bill_request. A
    decision model's output price is always 0, so it is billed for input only.
    The backend validates the questions and its 4xx is passed through.
    """
    model_config, endpoint, effective, err = _preflight(model_name, purpose="decision")
    if err:
        return err

    entity_id = g.entity.id
    ak_id = g.api_key.id
    forward = {k: data[k] for k in fields if k in data}
    forward["cache_salt"] = _cache_salt(data, entity_id)
    # Forward the endpoint's override name, else the CANONICAL model name.
    remote_model   = endpoint.model_name or model_config.model_name
    ep_api_key     = endpoint.api_key
    ep_url         = endpoint.url
    ep_id          = endpoint.id
    mc_id          = model_config.id
    mc_in_cost     = float(model_config.input_cost_per_million)
    mc_out_cost    = float(model_config.output_cost_per_million)
    mc_cached_cost = (float(model_config.cached_input_cost_per_million)
                      if model_config.cached_input_cost_per_million is not None else None)
    mc_write_cost  = (float(model_config.cache_write_cost_per_million)
                      if model_config.cache_write_cost_per_million is not None else None)
    timeout, max_retries = upstream_call_bounds(streaming=False)
    # Read while the request context is current, like the paths above.
    timing = capture_request_timing()
    db.session.remove()
    # Admitted only now, as on the embeddings path: _preflight owns every
    # rejection, and the finally runs when the request itself finishes.
    live_state = get_live_state()
    ticket = live_state.admit(model_config.model_name, entity_id)
    route_label = path.lstrip("/")

    try:
        try:
            t0 = _time.monotonic()
            with openai.OpenAI(api_key=ep_api_key, base_url=ep_url,
                               timeout=timeout, max_retries=max_retries) as client:
                # Generic POST keeps the SDK's timeout, retries and error types.
                # cast_to=object returns the parsed JSON.
                payload = client.post(path, cast_to=object,
                                      body={"model": remote_model, **forward})
            duration = _time.monotonic() - t0
            if not isinstance(payload, dict):
                raise ValueError(f"non-JSON-object response: {str(payload)[:200]!r}")
        except openai.APIStatusError as exc:
            if exc.status_code not in _NO_DECISIONS:
                return _err(*_classify_upstream_error(
                    exc, f"upstream {route_label} error (endpoint={ep_id} {ep_url} model={remote_model})"))
            logger.warning("upstream %s unsupported (endpoint=%s %s model=%s, upstream %s)",
                           route_label, ep_id, ep_url, remote_model, exc.status_code)
            return _err(f"Model '{model_name}' does not support decisions",
                        status=HTTPStatus.BAD_REQUEST, err_code="model_not_supported")
        except Exception as exc:
            return _err(*_classify_upstream_error(
                exc, f"upstream {route_label} error (endpoint={ep_id} {ep_url} model={remote_model})"))

        usage = payload.get("usage")
        if usage is None:
            logger.warning("Upstream did not return usage data (model=%s, entity_id=%s)", model_name, entity_id)
        usage_prompt, cached_prompt, usage_completion, write_prompt = usage_tokens(usage)
        cost = calculate_cost(
            usage_prompt, usage_completion, mc_in_cost, mc_out_cost,
            cached_input_tokens=cached_prompt,
            cached_input_cost_per_million=mc_cached_cost,
            cache_write_tokens=write_prompt,
            cache_write_cost_per_million=mc_write_cost,
        )
        bill_request(entity_id, mc_id, "api", usage_prompt, usage_completion, cost,
                     effective=effective, api_key_id=ak_id,
                     cached_input_tokens=cached_prompt,
                     cache_write_tokens=write_prompt,
                     endpoint_id=ep_id, duration=duration,
                     timing=timing, upstream_t0=t0,
                     ttft=duration, ttft_visible=duration, outcome="ok")

        # Report the requested name (which may be an alias), not the backend's.
        payload["model"] = model_name
        return jsonify(payload)
    finally:
        live_state.release(ticket)


@api_bp.route("/systemone", methods=["POST"])
@api_key_required
@api_generation_limit
def systemone():
    """System One decisions, billed from the reported usage at the model's rates."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not data:
        return _err("Invalid request body")

    model_name = data.get("model")
    if not model_name or not isinstance(model_name, str):
        return _err("model is required")
    if not isinstance(data.get("questions"), dict) or not data["questions"]:
        return _err("questions must be a non-empty object")
    for key in ("images", "audio", "videos"):
        if key in data and not _valid_media(data[key]):
            return _err(f"{key} must be a list of http://, https:// or data: URLs")

    return _do_decision("/systemone", _FORWARD_SYSTEMONE, data=data, model_name=model_name)


@api_bp.route("/decisions", methods=["POST"])
@api_key_required
@api_generation_limit
def decisions():
    """OpenAI Decisions API, billed from the reported usage at the model's rates."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not data:
        return _err("Invalid request body")

    model_name = data.get("model")
    if not model_name or not isinstance(model_name, str):
        return _err("model is required")
    if not isinstance(data.get("questions"), list) or not data["questions"]:
        return _err("questions must be a non-empty list")

    return _do_decision("/decisions", _FORWARD_DECISIONS, data=data, model_name=model_name)


@api_bp.route("/chat/completions", methods=["POST"])
@api_key_required
@api_generation_limit
def chat_completions():
    data = request.get_json(silent=True)
    if not data:
        return _err("Invalid request body")

    model_name = data.get("model")
    messages = data.get("messages", [])
    stream = data.get("stream", False)

    if not model_name or not messages:
        return _err("model and messages are required")

    forward = _forward_params(data, g.entity.id)
    return _do_chat(model_name, messages, stream, **forward)


@api_bp.route("/completions", methods=["POST"])
@api_key_required
@api_generation_limit
def completions():
    data = request.get_json(silent=True)
    if not data:
        return _err("Invalid request body")

    model_name = data.get("model")
    prompt = data.get("prompt", "")

    if not model_name or not prompt:
        return _err("model and prompt are required")

    if data.get("stream", False):
        return _err("Streaming is not supported on /v1/completions; use /v1/chat/completions")

    forward = _forward_params(data, g.entity.id)
    response, err = _complete_and_bill(model_name, [{"role": "user", "content": prompt}], **forward)
    if err:
        return err
    if not response.choices:
        return _err("No response from model", "api_error", HTTPStatus.INTERNAL_SERVER_ERROR)

    usage = response.usage
    prompt_tokens, cached_tokens, completion_tokens, write_tokens = usage_tokens(usage)
    usage_payload = {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        # Summed from the two counts above, not copied from the upstream: the
        # object is rebuilt here, and a total disagreeing with its parts is the
        # inconsistency the cached breakdown exists to prevent.
        "total_tokens": prompt_tokens + completion_tokens,
    }
    # A cache-aware client prices the cached tokens a response reports, so the
    # rebuilt object restates the breakdown the chat endpoint forwards whole.
    if cached_tokens or write_tokens:
        details = {}
        if cached_tokens:
            details["cached_tokens"] = cached_tokens
        if write_tokens:
            details["cache_creation_input_tokens"] = write_tokens
        usage_payload["prompt_tokens_details"] = details
    return jsonify(
        {
            "id": response.id,
            "object": "text_completion",
            "created": response.created,
            "model": response.model,
            "choices": [
                {
                    "text": response.choices[0].message.content,
                    "index": 0,
                    "finish_reason": response.choices[0].finish_reason,
                }
            ],
            "usage": usage_payload,
        }
    )

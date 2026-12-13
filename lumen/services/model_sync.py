"""
Fetch model metadata from vLLM/SGLang endpoints and models.dev.
Backs the admin config editor's Update (and Update All) buttons.
models.dev is cached in-process for _TTL seconds so repeated calls during
a config-editor session only hit the remote API once; a failed fetch is
cached for _FAILED_TTL seconds only.
"""

import ipaddress
import re
import socket
import time
from urllib.parse import urlparse

import certifi
import requests
import urllib3

MODELSDEV_URL = "https://models.dev/api.json"
ENDPOINT_TIMEOUT = 10
MODELSDEV_TIMEOUT = 15
OBSOLETE_FIELDS = ["supports_vision"]

_TTL = 600  # 10 minutes
# A failed fetch (empty result) is cached only this long, so a later Update
# retries soon while Update All still pays at most one timeout per minute.
_FAILED_TTL = 60
_CGNAT_NETWORK = ipaddress.ip_network("100.64.0.0/10")

_cache: dict = {"data": None, "ts": 0.0, "index": {}}


def _normalize_knowledge(value):
    """Clamp a models.dev knowledge cutoff to YYYY-MM (the DB column is String(7)).

    models.dev sometimes reports YYYY-MM-DD; keep just the year-month. Values
    that are not YYYY-MM or YYYY-MM-DD are dropped."""
    if not value:
        return None
    value = str(value)
    if re.fullmatch(r"\d{4}-(?:0[1-9]|1[0-2])(?:-\d{2})?", value):
        return value[:7]
    return None


# ---------------------------------------------------------------------------
# models.dev fetch + cache
# ---------------------------------------------------------------------------

def get_modelsdev() -> tuple[list[dict], dict[str, list[dict]]]:
    """Return a (models, price_index) snapshot from the TTL cache.

    Both come from the same fetch so callers can't see a torn view if a
    concurrent request refreshes the cache between two separate reads.

    A non-empty result is kept for ``_TTL`` seconds; an empty one (the fetch
    failed) only for ``_FAILED_TTL`` seconds.
    """
    now = time.monotonic()
    ttl = _TTL if _cache["data"] else _FAILED_TTL
    if _cache["data"] is None or now - _cache["ts"] > ttl:
        _cache["data"] = _fetch_modelsdev()
        _cache["ts"] = now
        _cache["index"] = _build_price_index(_cache["data"])
    return _cache["data"] or [], _cache["index"]


def _fetch_modelsdev() -> list[dict]:
    try:
        r = requests.get(MODELSDEV_URL, timeout=MODELSDEV_TIMEOUT)
        result = []
        for provider in r.json().values():
            if isinstance(provider, dict):
                for model in provider.get("models", {}).values():
                    if isinstance(model, dict):
                        result.append(model)
        return result
    except Exception:
        return []


# ---------------------------------------------------------------------------
# Endpoint probe
# ---------------------------------------------------------------------------

def _sglang_root(base: str) -> str:
    """SGLang's management endpoints (/get_server_info, /get_model_info) live at
    the server root, not under the /v1 OpenAI API prefix that operators
    configure as the endpoint URL. Strip a trailing /v1 so the probe reaches
    the real management path; /v1/models is still probed at `base`."""
    return base[:-3] if base.lower().endswith("/v1") else base


def _validate_endpoint_url(url: str) -> str:
    """Validate an endpoint URL is safe to fetch (blocks SSRF) and pin its IP.

    Only http/https schemes are allowed. The hostname is resolved and every
    resolved IP is checked against private, loopback, link-local, multicast,
    reserved, unspecified, and carrier-grade NAT ranges. Returns the first
    validated IP; the probes connect to that exact IP (see :func:`_pinned_get`)
    rather than resolving again, so a DNS-rebinding flip between validation and
    fetch cannot redirect the request to an internal address.
    """
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"Blocked: unsupported scheme '{parsed.scheme}'")
    if not parsed.hostname:
        raise ValueError("Blocked: no hostname in URL")
    try:
        infos = socket.getaddrinfo(parsed.hostname, parsed.port, proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        raise ValueError(f"Blocked: hostname '{parsed.hostname}' does not resolve")
    for _, _, _, _, sockaddr in infos:
        ip = ipaddress.ip_address(sockaddr[0])
        policy_ip = getattr(ip, "ipv4_mapped", None) or ip
        # On CPython 3.14 is_loopback and is_link_local are redundant with is_private
        # (loopback and link-local ranges are in its private table); both are kept as
        # defence in depth.
        if (policy_ip.is_private or policy_ip.is_loopback or policy_ip.is_link_local
                or policy_ip.is_multicast or policy_ip.is_reserved or policy_ip.is_unspecified
                or policy_ip in _CGNAT_NETWORK):
            raise ValueError(f"Blocked: hostname resolves to private/reserved IP {ip}")
    return infos[0][4][0]


def _pinned_get(url: str, ip: str, headers: dict):
    """GET ``url`` connecting to the pre-validated ``ip`` instead of resolving DNS again.

    TLS still verifies against the URL's hostname (SNI and certificate check via
    server_hostname/assert_hostname), and the Host header carries the original
    hostname, so the upstream sees a normal request. Redirects are not followed —
    a redirect target would be an unvalidated URL.
    """
    parsed = urlparse(url)
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    path = parsed.path or "/"
    if parsed.query:
        path += "?" + parsed.query
    host_header = parsed.hostname + (f":{parsed.port}" if parsed.port else "")
    if parsed.scheme == "https":
        pool = urllib3.HTTPSConnectionPool(
            ip, port,
            server_hostname=parsed.hostname,
            assert_hostname=parsed.hostname,
            ca_certs=certifi.where(),
            timeout=ENDPOINT_TIMEOUT,
            retries=False,
        )
    else:
        pool = urllib3.HTTPConnectionPool(ip, port, timeout=ENDPOINT_TIMEOUT, retries=False)
    try:
        return pool.request("GET", path, headers={**headers, "Host": host_header}, redirect=False)
    finally:
        pool.close()


def _server_info_flags(info) -> dict:
    """Return the capability flags from a /server_info or /get_server_info body.

    SGLang (the body has one of the SGLang keys we consume) gives
    backend="sglang", is_embedding and enable_multimodal. vLLM (the body has a
    ``vllm_config`` object, only in JSON format) gives backend="vllm".
    ``reasoning`` is added only when the backend reports its reasoning parser,
    so older servers fall through to models.dev. Returns {} for any other body,
    including vLLM's text format where ``vllm_config`` is a string.
    """
    if not isinstance(info, dict):
        return {}
    if any(k in info for k in ("max_req_input_len", "is_embedding", "enable_multimodal")):
        flags = {
            "backend": "sglang",
            "is_embedding": bool(info.get("is_embedding")),
            "enable_multimodal": info.get("enable_multimodal"),
        }
        if "reasoning_parser" in info:
            flags["reasoning"] = bool(info["reasoning_parser"])
        return flags
    vllm_config = info.get("vllm_config")
    if isinstance(vllm_config, dict):
        flags = {"backend": "vllm"}
        so_config = vllm_config.get("structured_outputs_config")
        if isinstance(so_config, dict) and "reasoning_parser" in so_config:
            flags["reasoning"] = bool(so_config["reasoning_parser"])
        return flags
    return {}


def fetch_endpoint_model(endpoint: dict) -> dict | None:
    base = endpoint["url"].rstrip("/")
    try:
        pinned_ip = _validate_endpoint_url(base)
    except ValueError:
        return None
    root = _sglang_root(base)
    headers = {"Authorization": f"Bearer {endpoint.get('api_key', '')}"}

    # Server info: SGLang always serves it, vLLM only in dev mode
    # (VLLM_SERVER_DEV_MODE=1). Try the current /server_info first (JSON format,
    # which SGLang ignores) and fall back to SGLang's deprecated
    # /get_server_info alias. SGLang exposes max_req_input_len (the real
    # per-request limit from --context-length, not the model's theoretical max),
    # is_embedding, enable_multimodal and reasoning_parser. A 200 alone doesn't
    # prove the backend (a proxy/gateway could answer 200 for that path), so a
    # response is only used when it has a recognizable shape.
    # The endpoint is served at the server root (see _sglang_root), not /v1.
    server_flags: dict = {}
    for path in ("/server_info?config_format=json", "/get_server_info"):
        try:
            r = _pinned_get(f"{root}{path}", pinned_ip, headers)
            if 200 <= r.status < 300:
                info = r.json()
                server_flags = _server_info_flags(info)
                if server_flags:
                    mrl = info.get("max_req_input_len")
                    if mrl is not None:
                        return {"id": info.get("served_model_name") or "", "max_model_len": mrl, **server_flags}
                    # Both paths describe the same server, so the alias adds
                    # nothing; the context length comes from the fallbacks below.
                    break
        except Exception:
            pass  # unreachable, non-JSON or blocked: try the next path

    # vLLM (or SGLang without max_req_input_len): /v1/models gives id + max_model_len.
    model_id = None
    try:
        r = _pinned_get(f"{base}/models", pinned_ip, headers)
        models = r.json().get("data", [])
        if models:
            model_id = models[0].get("id")
            mml = models[0].get("max_model_len")
            if mml is not None:
                return {"id": model_id or "", "max_model_len": mml, **server_flags}
    except Exception:
        pass

    # Older SGLang: /get_model_info returns context_length. Also at the root.
    try:
        r = _pinned_get(f"{root}/get_model_info", pinned_ip, headers)
        info = r.json()
        if "context_length" in info:
            return {"id": model_id or info.get("model_path", ""), "max_model_len": info["context_length"], **server_flags}
    except Exception:
        pass

    # The server info responded with capability flags but no context length
    # anywhere — still return them so the modality and reasoning overrides fire.
    if server_flags:
        return {"id": model_id or "", "max_model_len": None, **server_flags}

    return None


# ---------------------------------------------------------------------------
# models.dev fuzzy matching
# ---------------------------------------------------------------------------

_NOISE = re.compile(
    r"^\d{2,}[bm]?$"
    r"|^\d$"                       # single digits are version fragments, not distinctive
    r"|^fp\d+$|^bf\d+$|^q\d.*$|^[abkm]$"
    r"|^instruct$|^chat$|^hf$|^gguf$|^it$|^preview$"
)


def _tokens(s: str) -> set[str]:
    s = s.split(":")[0]
    s = re.sub(r"[-_](?:fp|bf)\d+$", "", s, flags=re.IGNORECASE)
    parts = re.split(r"[-_/.]+", s.lower())
    expanded: list[str] = []
    for p in parts:
        expanded.extend(re.split(r"(?<=[a-z])(?=\d)|(?<=\d)(?=[a-z])", p))
    return {t for t in expanded if t and not _NOISE.match(t)}

# A number that is a model size (70b, a3b, 125m, 8x7b), a precision (fp8, bf16, int4) or a
# quantization (q5_k_m) is not a version.
_NOT_VERSION_BEFORE = re.compile(r"(?:fp|bf|int|q)$")
_NOT_VERSION_AFTER = re.compile(r"[bmk](?![a-z])|x\d")


def _versions(s: str) -> set[str]:
    """The major version numbers in an id: "2" in coder-v2, "4" in v4.1, "3" in qwen3.

    _tokens drops digits so they never count towards a match; the version guard reads
    the generations from here instead."""
    s = s.split(":")[0].lower()
    found = set()
    for m in re.finditer(r"(\d+)(?:\.\d+)*", s):
        if _NOT_VERSION_BEFORE.search(s, 0, m.start()) or _NOT_VERSION_AFTER.match(s, m.end()):
            continue
        found.add(m.group(1).lstrip("0") or "0")
    return found


def _normalize_id(s: str) -> str:
    s = s.split("/")[-1].split(":")[0]
    return re.sub(r"[-_.]", "", s).lower()


# Distinctive task/modality tokens. A model carrying one of these must not be
# fuzzy-matched to a candidate that lacks it (e.g. a speech model to a text one).
_KIND_TOKENS = {
    "speech", "audio", "voice", "tts", "stt", "asr", "whisper",
    "vision", "embed", "embedding", "rerank", "reranker", "ocr",
    "moderation", "guard",
}


def find_in_modelsdev(model_id: str, models: list[dict], config_name: str | None = None) -> dict | None:
    if config_name:
        needle = _normalize_id(config_name)
        for m in models:
            if _normalize_id(m.get("id", "")) == needle:
                return m

    base = model_id.split("/")[-1] if "/" in model_id else model_id
    needle = _tokens(base)
    if not needle:
        return None
    needle_versions = _versions(base)
    needle_kind = needle & _KIND_TOKENS

    best, best_score = None, 0
    for m in models:
        hay = _tokens(m.get("id", "") + " " + m.get("name", ""))
        hay_versions = _versions(m.get("id", "") + " " + m.get("name", ""))
        if needle_versions and hay_versions and not (needle_versions & hay_versions):
            continue
        # A distinctive task/modality token must agree (don't match speech↔text, etc.).
        hay_kind = hay & _KIND_TOKENS
        if (needle_kind or hay_kind) and not (needle_kind & hay_kind):
            continue
        score = len(needle & hay)
        if score > best_score and score >= 2:
            best, best_score = m, score
    return best


# ---------------------------------------------------------------------------
# Pricing (average across providers)
# ---------------------------------------------------------------------------

def _build_price_index(models: list[dict]) -> dict[str, list[dict]]:
    """Group models.dev entries by normalized id, once, so _average_price is
    an O(1) lookup instead of re-scanning the whole catalogue per model."""
    idx: dict[str, list[dict]] = {}
    for m in models:
        nid = _normalize_id(m.get("id", ""))
        if nid:
            idx.setdefault(nid, []).append(m)
    return idx


def _average_price(
    dev_match: dict, price_index: dict[str, list[dict]]
) -> tuple[float | None, float | None, float | None, float | None]:
    """Average input/output/cache-read/cache-write cost (USD per million
    tokens) across every models.dev provider that lists the same base model,
    ignoring zero/missing prices (a $0 listing is not a real price and would
    skew the average down).

    Returns (input_avg, output_avg, cache_read_avg, cache_write_avg); each
    component is None when no provider exposes a usable (>0) price for it.
    """
    needle = _normalize_id(dev_match.get("id", ""))
    if not needle:
        return None, None, None, None
    buckets: dict[str, list[float]] = {
        "input": [], "output": [], "cache_read": [], "cache_write": [],
    }
    for m in price_index.get(needle, []):
        c = m.get("cost") or {}
        row = {}
        for key in buckets:
            try:
                row[key] = float(c.get(key) or 0)
            except (TypeError, ValueError):
                row[key] = 0.0
        for key in buckets:
            if row[key] > 0:
                buckets[key].append(row[key])
    return (
        round(sum(buckets["input"]) / len(buckets["input"]), 6) if buckets["input"] else None,
        round(sum(buckets["output"]) / len(buckets["output"]), 6) if buckets["output"] else None,
        round(sum(buckets["cache_read"]) / len(buckets["cache_read"]), 6) if buckets["cache_read"] else None,
        round(sum(buckets["cache_write"]) / len(buckets["cache_write"]), 6) if buckets["cache_write"] else None,
    )


def _consensus_bool(dev_match: dict, price_index: dict[str, list[dict]], key: str) -> bool | None:
    """Majority vote on a boolean field across every models.dev provider that
    lists the same base model. Providers that don't report a boolean are
    ignored, so a single reporting provider is a unanimous consensus. Votes are
    counted per listing, not per provider: a provider listing the same base
    model twice (e.g. ``m`` and ``m:free``) votes twice. Returns None on a tie
    or when no provider reports a value.
    """
    needle = _normalize_id(dev_match.get("id", ""))
    if not needle:
        return None
    votes = [m[key] for m in price_index.get(needle, []) if isinstance(m.get(key), bool)]
    yes = sum(votes)
    no = len(votes) - yes
    if yes == no:
        return None
    return yes > no


# ---------------------------------------------------------------------------
# Server-authoritative modalities
# ---------------------------------------------------------------------------

def _server_modalities(ep_model: dict, pending_in, current_in) -> tuple:
    """Return (srv_in, srv_out) from SGLang server capability flags.

    Each component is the authoritative modality list, or None to mean
    "don't touch this field". pending_in is the input_modalities already
    proposed by models.dev (if any); current_in is the operator's current
    value. The base is pending_in, else current_in, else ["text"].

    enable_multimodal null/missing is SGLang's auto-detect default and says
    nothing about the model's modalities, so it leaves both fields untouched.
    False strips image/video from the base but keeps text and audio. True adds
    image only when the base has no non-text input modality, so an audio-only
    model is left as is. is_embedding marks an embedding model: text in,
    ["embedding"] out.
    """
    if ep_model.get("is_embedding"):
        return ["text"], ["embedding"]
    multimodal = ep_model.get("enable_multimodal")
    if multimodal is None:
        return None, None
    base = pending_in or current_in or ["text"]
    if multimodal is True:
        if any(m != "text" for m in base):
            return base, None
        return [*base, "image"], None
    return [m for m in base if m not in ("image", "video")] or ["text"], None


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def sync_model(model_def: dict) -> dict:
    """Return proposed updates for one model definition.

    Returns a dict with:
      updates   – {field: new_value} for fields that changed
      removals  – list of obsolete field names present in model_def
      matched   – models.dev model id that was matched, or None
      endpoint_ok – whether at least one endpoint responded
      modelsdev_price – {input, output} averaged models.dev price (either may
                    be None), or None when there is no match or no price
      modelsdev_ok – False when models.dev is unavailable: the fetch failed or
                    returned no models (an empty catalogue counts as a failure)
    """
    dev_models, price_index = get_modelsdev()

    ep_model = None
    for ep in model_def.get("endpoints", []):
        ep_model = fetch_endpoint_model(ep)
        if ep_model:
            break

    dev_match = None
    if dev_models:
        ep_id = (model_def.get("endpoints") or [{}])[0].get("model") or model_def.get("name", "")
        dev_match = find_in_modelsdev(ep_id, dev_models, config_name=model_def.get("name"))

    updates: dict = {}
    modelsdev_price = None
    dev_limit = (dev_match.get("limit") or {}) if dev_match else {}

    # context_window is the total input+output budget. The endpoint's
    # max_model_len is authoritative — an operator can configure it below the
    # model's theoretical max — so prefer it and fall back to models.dev.
    ep_ctx = ep_model.get("max_model_len") if ep_model else None
    # A models.dev limit of 0 or less (e.g. an embedding listing with
    # limit.output: 0) means "not reported", not a real cap.
    dev_ctx = dev_limit.get("context")
    dev_ctx = dev_ctx if isinstance(dev_ctx, (int, float)) and dev_ctx > 0 else None
    context_window = ep_ctx if ep_ctx is not None else dev_ctx
    if context_window is not None and model_def.get("context_window") != context_window:
        updates["context_window"] = context_window

    # max_output_tokens is a separate cap on generation only. A vLLM/SGLang
    # endpoint shares one budget and has no such cap, so only models.dev can
    # supply it; leave the field untouched when there is no match.
    out_tokens = dev_limit.get("output")
    if not (isinstance(out_tokens, (int, float)) and out_tokens > 0):
        out_tokens = None
    if out_tokens is not None and model_def.get("max_output_tokens") != out_tokens:
        updates["max_output_tokens"] = out_tokens

    # A models.dev match is trusted to correct these fields (the matcher guards against
    # cross-version and cross-kind mis-matches, so a match means the same model). When there
    # is no match, nothing here is touched, so operator-set values are preserved.
    if dev_match:
        for field, new_val in [
            ("knowledge_cutoff",   _normalize_knowledge(dev_match.get("knowledge"))),
            ("input_modalities",   (dev_match.get("modalities") or {}).get("input")),
            ("output_modalities",  (dev_match.get("modalities") or {}).get("output")),
        ]:
            if new_val is not None and model_def.get(field) != new_val:
                updates[field] = new_val

        # Reasoning: models.dev providers disagree on this flag, so take the
        # majority across providers of the same base model rather than whichever
        # listing matched first. A missing value counts as false, so an unset
        # field isn't reported as a change when the consensus is false.
        reasoning = _consensus_bool(dev_match, price_index, "reasoning")
        if reasoning is not None and bool(model_def.get("supports_reasoning")) != reasoning:
            updates["supports_reasoning"] = reasoning

        # Description: only fill in when the operator left it blank — never
        # overwrite a hand-written description with the models.dev blurb.
        dev_desc = dev_match.get("description")
        if dev_desc and not model_def.get("description"):
            updates["description"] = dev_desc

        # Pricing: average across providers offering the same base model on
        # models.dev, excluding $0 listings. Only for models that opt in with
        # auto_price: true — otherwise the operator's hand-set price is kept,
        # but the averages are still returned so the editor can offer them.
        avg_in, avg_out, _, _ = _average_price(dev_match, price_index)
        if avg_in is not None or avg_out is not None:
            modelsdev_price = {"input": avg_in, "output": avg_out}
        if model_def.get("auto_price") is True:
            if avg_in is not None and model_def.get("input_cost_per_million") != avg_in:
                updates["input_cost_per_million"] = avg_in
            if avg_out is not None and model_def.get("output_cost_per_million") != avg_out:
                updates["output_cost_per_million"] = avg_out

        # Cache pricing is a separate opt-in (auto_cache_price) so an operator
        # can keep hand-set plain prices while still letting models.dev manage
        # the cache rates, or the other way around.
        if model_def.get("auto_cache_price") is True:
            _, _, avg_cache_read, avg_cache_write = _average_price(dev_match, price_index)
            if avg_cache_read is not None and model_def.get("cached_input_cost_per_million") != avg_cache_read:
                updates["cached_input_cost_per_million"] = avg_cache_read
            if avg_cache_write is not None and model_def.get("cache_write_cost_per_million") != avg_cache_write:
                updates["cache_write_cost_per_million"] = avg_cache_write

    # A reasoning parser reported by the backend's server info is authoritative
    # over models.dev: Lumen only receives thinking separately when the server
    # runs one. A missing value still counts as false.
    if ep_model and "reasoning" in ep_model:
        if bool(model_def.get("supports_reasoning")) != ep_model["reasoning"]:
            updates["supports_reasoning"] = ep_model["reasoning"]
        else:
            updates.pop("supports_reasoning", None)

    # Update cannot recognize a decision model: SGLang serves one in embedding
    # mode, and models.dev does not tell them apart. A hand-set decision marker
    # is kept, along with the modalities the server flags would overwrite.
    current_out = model_def.get("output_modalities")
    decision = isinstance(current_out, (list, tuple)) and "decision" in current_out
    if decision:
        updates.pop("output_modalities", None)

    # SGLang /get_server_info capability flags are authoritative over models.dev
    # when set explicitly — they reflect what the operator configured on the
    # serving backend. A null enable_multimodal (auto-detect) leaves the
    # operator's or models.dev's modalities as they are.
    if ep_model and ep_model.get("backend") == "sglang" and not decision:
        srv_in, srv_out = _server_modalities(
            ep_model,
            updates.get("input_modalities"),
            model_def.get("input_modalities"),
        )
        if srv_in is not None:
            if model_def.get("input_modalities") != srv_in:
                updates["input_modalities"] = srv_in
            elif "input_modalities" in updates:
                del updates["input_modalities"]
        if srv_out is not None:
            if model_def.get("output_modalities") != srv_out:
                updates["output_modalities"] = srv_out
            elif "output_modalities" in updates:
                del updates["output_modalities"]

    # An embedding or decision model's output price is always 0 (the config sync
    # forces it), so never propose another one. This mirrors
    # lumen.models.model_config's bills_input_only inline: scripts/monitor loads
    # this file by path without the lumen package, so it must not import from lumen.
    out_modalities = updates.get("output_modalities", model_def.get("output_modalities"))
    if isinstance(out_modalities, (list, tuple)) and ("embedding" in out_modalities or "decision" in out_modalities):
        updates.pop("output_cost_per_million", None)
        if modelsdev_price is not None:
            modelsdev_price["output"] = 0

    removals = [f for f in OBSOLETE_FIELDS if f in model_def]

    return {
        "updates": updates,
        "removals": removals,
        "matched": dev_match.get("id") if dev_match else None,
        "endpoint_ok": ep_model is not None,
        "modelsdev_price": modelsdev_price,
        "modelsdev_ok": bool(dev_models),
    }

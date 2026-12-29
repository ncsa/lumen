import logging
import math
import os
import threading
import time

import bleach
import yaml
from markupsafe import Markup

from lumen.commands import apply_models_from_yaml, model_alias_config_errors
from lumen.extensions import db, is_valid_rate_limit
from lumen.services import model_cache
from lumen.services.audit import SYSTEM, audit_action, record_config_change
from lumen.services.key_expiry import ADMIN_KEY_MAX_TTL, parse_key_ttl
from lumen.services.otel_config import otel_config_errors
from lumen.services.stats_fold import DEFAULT_FOLD_INTERVAL, DEFAULT_FOLD_LAG

_ANNOUNCEMENT_ALLOWED_TAGS = {"a", "b", "br", "em", "i", "li", "ol", "p", "strong", "ul"}
_ANNOUNCEMENT_ALLOWED_ATTRS = {"a": ["href", "title", "target"]}
DEFAULT_GITHUB_URL = "https://github.com/ncsa/lumen"

logger = logging.getLogger(__name__)


def _web_url(key, value, fallback):
    """Return value when it is an http(s) URL; otherwise warn (if set) and return fallback.

    These URLs are rendered as link targets, so a javascript: or data: value would run in the browser.
    """
    if not value:
        return fallback
    if isinstance(value, str) and value.lower().startswith(("http://", "https://")):
        return value
    logger.warning("app.%s must start with http:// or https://; ignoring %r", key, str(value)[:200])
    return fallback

# Lumen 2.0 reads config version 3 only. Older configs must be migrated by hand:
# the users:, projects:, clients:, and groups: sections were removed (groups and
# memberships live in the database), model access is ownership-based (no access/
# model_access keys), and OAuth auto-assignment rules are database rows managed
# on each group's Rules tab (no group_rules: section).
REQUIRED_CONFIG_VERSION = 3
REMOVED_TOP_LEVEL_KEYS = frozenset({"clients", "group_rules", "groups", "projects", "users"})
REMOVED_MODEL_POLICY_KEYS = frozenset({"access", "blacklist", "graylist", "model_access", "whitelist"})
CONFIG_VERSION_ERROR = (
    "config.yaml must declare 'version: 3'. Lumen 2.0 removed the users:, projects:, "
    "clients:, and groups: sections (groups and memberships are managed in the "
    "database), removed the access/model_access keys (model access is ownership-"
    "based, managed on the model detail page), and moved OAuth auto-assignment "
    "rules into the database (managed on each group's Rules tab; the config file "
    "has no group_rules: section)."
)


def config_version_ok(yaml_data: dict) -> bool:
    """True if the config declares the required version."""
    if not isinstance(yaml_data, dict):
        return False
    version = yaml_data.get("version")
    return isinstance(version, int) and not isinstance(version, bool) and version == REQUIRED_CONFIG_VERSION


def removed_config_key_errors(data: dict) -> list[str]:
    """Return removed config keys (version-2 policy and the api.consent flag) that must never be ignored."""
    if not isinstance(data, dict):
        return []

    errors = [
        f"removed key '{key}:' must be migrated to the database before upgrading"
        for key in sorted(REMOVED_TOP_LEVEL_KEYS.intersection(data))
    ]

    defaults = data.get("defaults")
    if isinstance(defaults, dict):
        model_defaults = defaults.get("models")
        if isinstance(model_defaults, dict):
            for key in sorted(REMOVED_MODEL_POLICY_KEYS.intersection(model_defaults)):
                errors.append(f"removed key 'defaults.models.{key}' must be migrated before upgrading")

    models = data.get("models")
    if isinstance(models, list):
        for i, model in enumerate(models):
            if not isinstance(model, dict):
                continue
            label = model.get("name") or f"models[{i}]"
            for key in sorted(REMOVED_MODEL_POLICY_KEYS.intersection(model)):
                errors.append(f"removed key '{label}.{key}' must be migrated before upgrading")

    api = data.get("api")
    if isinstance(api, dict) and "consent" in api:
        errors.append("`api.consent` was removed; API requests always require model acknowledgment. Delete the key")

    return errors


RATE_LIMIT_CHAT_AND_LIMIT_ERROR = (
    "rate_limiting: set either 'chat' or the deprecated 'limit', not both "
    "('limit' is the old name of 'chat' and is removed in 2.7.0)"
)


def rate_limiting_config_errors(data) -> list[str]:
    """Errors in the ``rate_limiting`` section.

    Both ``chat`` and ``limit`` is one. So is a ``chat`` or ``limit`` value that
    flask-limiter cannot parse: it would silently drop it and leave every
    generating route uncapped.
    """
    rl_cfg = data.get("rate_limiting") if isinstance(data, dict) else None
    if not isinstance(rl_cfg, dict):
        return []
    if "chat" in rl_cfg and "limit" in rl_cfg:
        return [RATE_LIMIT_CHAT_AND_LIMIT_ERROR]
    return [
        f"rate_limiting.{key}: {rl_cfg[key]!r} is not a valid rate limit "
        "(expected e.g. '30 per minute')"
        for key in ("chat", "limit")
        if key in rl_cfg and not is_valid_rate_limit(rl_cfg[key])
    ]


def validate_config_structure(data) -> list:
    """Structural check on a config about to be written to disk.

    Returns a list of human-readable error strings (empty when valid). Covers
    the keys :func:`sync_models_from_yaml` accesses unconditionally — a config
    missing one of them passes the version check but raises KeyError on the
    next sync, so it must be rejected before it reaches config.yaml.
    """
    if not isinstance(data, dict):
        return ["config must be a YAML mapping"]
    errors = []
    if not config_version_ok(data):
        errors.append("version: 3 is required")
    errors.extend(removed_config_key_errors(data))
    errors.extend(rate_limiting_config_errors(data))
    errors.extend(otel_config_errors(data))
    keys_cfg = _resolve_path(data, ("api", "keys"))
    if isinstance(keys_cfg, dict):
        for name in KEY_TTL_SETTINGS:
            if name in keys_cfg:
                try:
                    parse_key_ttl(keys_cfg[name])
                except ValueError:
                    errors.append(f"api.keys.{name} must be 0 or a duration such as 12h, 30d or 8w")
    stats_cfg = data.get("stats")
    if stats_cfg is not None:
        if not isinstance(stats_cfg, dict):
            errors.append("stats: must be a mapping")
        else:
            for key in ("fold_interval", "fold_lag"):
                value = stats_cfg.get(key)
                if value is not None and (
                    isinstance(value, bool) or not isinstance(value, (int, float))
                    or not math.isfinite(value) or value <= 0
                ):
                    errors.append(f"stats.{key} must be a positive number of seconds")
    models = data.get("models") or []
    if not isinstance(models, list):
        return errors + ["models: must be a list"]
    for i, model in enumerate(models):
        if not isinstance(model, dict):
            errors.append(f"models[{i}]: must be a mapping")
            continue
        name = model.get("name")
        label = name if isinstance(name, str) and name else f"models[{i}]"
        if not name or not isinstance(name, str):
            errors.append(f"models[{i}]: missing required key 'name'")
        for key in ("input_cost_per_million", "output_cost_per_million"):
            value = model.get(key)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                errors.append(f"{label}: '{key}' must be a number")
        cached_price = model.get("cached_input_cost_per_million")
        if cached_price is not None and (
            isinstance(cached_price, bool) or not isinstance(cached_price, (int, float))
            or not math.isfinite(cached_price) or cached_price < 0
        ):
            errors.append(f"{label}: 'cached_input_cost_per_million' must be a non-negative number or null")
        write_price = model.get("cache_write_cost_per_million")
        if write_price is not None and (
            isinstance(write_price, bool) or not isinstance(write_price, (int, float))
            or not math.isfinite(write_price) or write_price < 0
        ):
            errors.append(f"{label}: 'cache_write_cost_per_million' must be a non-negative number or null")
        if "auto_price" in model and not isinstance(model["auto_price"], bool):
            errors.append(f"{label}: 'auto_price' must be true or false")
        if "auto_cache_price" in model and not isinstance(model["auto_cache_price"], bool):
            errors.append(f"{label}: 'auto_cache_price' must be true or false")
        endpoints = model.get("endpoints")
        if endpoints is None:
            continue
        if not isinstance(endpoints, list):
            errors.append(f"{label}: 'endpoints' must be a list")
            continue
        for j, ep in enumerate(endpoints):
            if not isinstance(ep, dict):
                errors.append(f"{label}: endpoints[{j}] must be a mapping")
                continue
            if not ep.get("url") or not isinstance(ep.get("url"), str):
                errors.append(f"{label}: endpoints[{j}] missing required key 'url'")
            if "api_key" not in ep:
                errors.append(f"{label}: endpoints[{j}] missing required key 'api_key'")
    # Alias validation lives in lumen.commands and is shared with the CLI sync.
    errors.extend(model_alias_config_errors(models))
    return errors

# Shown when an early-access model is acknowledged; overridable via defaults.models.early_access_message.
DEFAULT_EARLY_ACCESS_MESSAGE = (
    "**Early access:** This model is offered as an early-access preview. "
    "It may change, produce inconsistent results, or be removed at any time without notice."
)

# Every key the 'app' section may contain, read either here, in _apply_theme, or
# in create_app. An unrecognised key is almost always a stale name left behind by
# a schema change, and it fails silently because every read is a .get() with a
# default: `app.database_url` survived the move to `app.database.url` for six
# weeks, ignored, which left the entire test suite running against the developer's
# dev database and dropping its tables on every run. Warn rather than fail, so a
# config written for a newer version still boots.
# Keep in step with the keys chart/templates/config-secret.yaml emits under
# 'app:' — tests/unit/test_config_watcher.py parses that template and fails if a
# key it ships is missing here, which is how config_editor and email_themes went
# unlisted: every Helm deploy warned that a key it had just written was ignored,
# and an operator who deleted config_editor to silence the warning would have
# re-enabled the read-write admin config editor (it defaults to true).
KNOWN_APP_KEYS = frozenset({
    "announcement", "config_editor", "database", "debug", "dev_user",
    "diagnostics", "email_themes", "encryption_key", "github_url",
    "graylist_default_notice", "llmhub_url", "logs", "name", "secret_key", "tagline", "theme",
})


def _positive_seconds(value, default: float, key: str) -> float:
    """A positive float from config, or ``default`` with a warning.

    Zero or negative is not a lenient setting: httpx reads it as an *immediate*
    expiry, so `read_timeout: 0` fails every upstream call instantly rather than
    disabling the bound. The Helm schema rejects those values, but editing
    config.yaml directly is the documented hot-reload path and had no such guard.
    Mirrors ``_send_timeout`` in ``wsgi_disconnect``. ``.inf`` and ``.nan`` are
    rejected too: an infinite interval makes ``Event.wait`` raise, and a NaN
    compares false with everything.
    """
    if value is None:
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        parsed = None
    if parsed is None or not math.isfinite(parsed) or parsed <= 0:
        logger.warning(
            "config.yaml: %s must be a positive number, got %r — using %s",
            key, value, default,
        )
        return default
    return parsed


def _non_negative_int(value, default: int, key: str) -> int:
    """A non-negative int from config, or ``default`` with a warning.

    Zero is meaningful here (never retry), so it must survive — which is why this
    cannot use the ``value or default`` idiom used elsewhere in this module.
    """
    if value is None:
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = -1
    if parsed < 0:
        logger.warning(
            "config.yaml: %s must be zero or greater, got %r — using %s",
            key, value, default,
        )
        return default
    return parsed


# api.keys TTL settings, each 0 or <n>h|d|w; ttl is the deprecated fallback for max_ttl.
KEY_TTL_SETTINGS = ("ttl", "max_ttl", "max_admin_ttl", "max_monitor_ttl", "default_ttl")


def _key_ttl(keys_cfg: dict, name: str, unset):
    """``api.keys.<name>`` in seconds, or ``unset`` when absent, or with a warning when invalid."""
    if name not in keys_cfg:
        return unset
    try:
        return parse_key_ttl(keys_cfg[name])
    except ValueError:
        logger.warning(
            "config.yaml: api.keys.%s must be 0 or a duration such as 12h, 30d or 8w, got %r — using %s",
            name, keys_cfg[name], "no value" if unset is None else unset,
        )
        return unset


def _key_max_ttl(keys_cfg: dict) -> int:
    """``api.keys.max_ttl`` in seconds (0 = no limit), falling back to the deprecated ``api.keys.ttl``."""
    if "max_ttl" in keys_cfg:
        if "ttl" in keys_cfg:
            logger.warning("config.yaml: api.keys.ttl is deprecated and ignored because api.keys.max_ttl is set.")
        return _key_ttl(keys_cfg, "max_ttl", 0)
    if "ttl" in keys_cfg:
        logger.warning("config.yaml: api.keys.ttl is deprecated and removed in 2.7; use api.keys.max_ttl.")
    return _key_ttl(keys_cfg, "ttl", 0)


def apply_hot_config(app, yaml_data: dict):
    """Apply hot-reloadable yaml settings to app.config. Called at startup and on config reload."""
    app_cfg = yaml_data.get("app", {})
    if unknown := sorted(str(k) for k in (set(app_cfg) - KNOWN_APP_KEYS)):
        logger.warning(
            "config.yaml: unrecognised key(s) under 'app': %s. They are ignored — check "
            "for a setting renamed by a schema change (app.database_url, for example, "
            "became app.database.url).",
            ", ".join(unknown),
        )
    app.config["APP_NAME"] = app_cfg.get("name", "Lumen")
    app.config["APP_TAGLINE"] = app_cfg.get("tagline", "")
    raw_announcement = app_cfg.get("announcement", "") or ""
    app.config["APP_ANNOUNCEMENT"] = Markup(
        bleach.clean(raw_announcement, tags=_ANNOUNCEMENT_ALLOWED_TAGS, attributes=_ANNOUNCEMENT_ALLOWED_ATTRS, strip=True)
    )
    _dev_raw = app_cfg.get("dev_user", "")
    if isinstance(_dev_raw, dict):
        app.config["DEV_USER"] = _dev_raw.get("email", "")
        app.config["DEV_USER_GROUPS"] = _dev_raw.get("groups") or []
    else:
        app.config["DEV_USER"] = _dev_raw or ""
        app.config["DEV_USER_GROUPS"] = []
    if app.config["DEV_USER"]:
        logger.warning(
            "DEV LOGIN ENABLED — /devlogin bypasses OAuth and logs in as '%s'. "
            "Never set app.dev_user in production. (Active only while app.debug is true.)",
            app.config["DEV_USER"],
        )
    app.config["GITHUB_URL"] = _web_url("github_url", app_cfg.get("github_url"), DEFAULT_GITHUB_URL)
    app.config["LLMHUB_URL"] = _web_url("llmhub_url", app_cfg.get("llmhub_url"), "")

    logs_cfg = app_cfg.get("logs", {})
    werkzeug_level = logging.WARNING if not logs_cfg.get("access", True) else logging.INFO
    logging.getLogger("werkzeug").setLevel(werkzeug_level)
    logging.getLogger("uvicorn.access").setLevel(werkzeug_level)
    # The SQLAlchemy engine/pool logs a DEBUG line per connection checkout/checkin
    # (e.g. "Connection ... being returned to pool", "rollback-on-return"), which
    # is noise at normal levels. Only keep it when app.database.logging is debug.
    # The pool warnings travel under SQLAlchemy's legacy names AND — because the
    # app's pool subclass lives here — under `lumen.services.pool_tracker.TimingQueuePool`
    # (SQLAlchemy names instance loggers from the concrete class' module).
    db_logging = (app_cfg.get("database") or {}).get("logging", "info")
    db_level = logging.DEBUG if str(db_logging).lower() == "debug" else logging.INFO
    for _name in ("sqlalchemy.engine", "sqlalchemy.pool"):
        logging.getLogger(_name).setLevel(db_level)
    try:
        from lumen.services.pool_tracker import TimingQueuePool

        logging.getLogger(f"{TimingQueuePool.__module__}.{TimingQueuePool.__name__}").setLevel(db_level)
    except Exception:
        pass
    app.config["LOG_MODEL_HEALTH"] = logs_cfg.get("model", False)

    oauth2_cfg = yaml_data.get("oauth2", {})
    app.config["OAUTH2_PARAMS"] = oauth2_cfg.get("params") or {}
    app.config["OAUTH2_ALLOW_UNVERIFIED_EMAIL"] = bool(oauth2_cfg.get("allow_unverified_email", False))
    app.config["EMAIL_THEMES"] = app_cfg.get("email_themes") or {}

    # Bounds on upstream LLM calls. read_timeout is the maximum gap *between
    # chunks* of a streaming response, not the total call duration — a
    # twenty-minute generation is fine as long as tokens keep arriving, which is
    # what keeps the default safe. max_retries applies to non-streaming
    # calls; a streaming call must never be auto-retried, because the retry
    # restarts the whole generation while the first may still be draining.
    # A key present but blank ("read_timeout:") parses as None; treat it as absent.
    llm_cfg = yaml_data.get("llm") or {}
    app.config["LLM_CONNECT_TIMEOUT"] = _positive_seconds(llm_cfg.get("connect_timeout"), 5.0, "llm.connect_timeout")
    app.config["LLM_READ_TIMEOUT"] = _positive_seconds(llm_cfg.get("read_timeout"), 300.0, "llm.read_timeout")
    # Non-streaming calls need their own, much larger bound: read_timeout is a
    # between-chunks gap for a stream, but for a single-response call the same
    # setting caps the entire generation, and a long completion or a large audio
    # transcription legitimately takes minutes.
    app.config["LLM_REQUEST_TIMEOUT"] = _positive_seconds(llm_cfg.get("request_timeout"), 600.0, "llm.request_timeout")
    app.config["LLM_MAX_RETRIES"] = _non_negative_int(llm_cfg.get("max_retries"), 1, "llm.max_retries")

    # How often the stats fold runs, and how far behind now its window ends
    # (room for billing transactions that commit after their row's time).
    # Read by the fold thread on every pass, so a reload applies to the next one.
    stats_cfg = yaml_data.get("stats")
    stats_cfg = stats_cfg if isinstance(stats_cfg, dict) else {}
    app.config["STATS_FOLD_INTERVAL"] = _positive_seconds(
        stats_cfg.get("fold_interval"), DEFAULT_FOLD_INTERVAL, "stats.fold_interval")
    app.config["STATS_FOLD_LAG"] = _positive_seconds(stats_cfg.get("fold_lag"), DEFAULT_FOLD_LAG, "stats.fold_lag")

    # Max API key lifetime per key type and the default lifetime (see key_expiry);
    # fixed into each key's expires_at when it is created.
    api_cfg = yaml_data.get("api")
    keys_cfg = (api_cfg.get("keys") if isinstance(api_cfg, dict) else None) or {}
    keys_cfg = keys_cfg if isinstance(keys_cfg, dict) else {}
    app.config["KEY_TTL"] = _key_max_ttl(keys_cfg)
    app.config["KEY_MAX_ADMIN_TTL"] = _key_ttl(keys_cfg, "max_admin_ttl", ADMIN_KEY_MAX_TTL)
    app.config["KEY_MAX_MONITOR_TTL"] = _key_ttl(keys_cfg, "max_monitor_ttl", 0)
    app.config["KEY_DEFAULT_TTL"] = _key_ttl(keys_cfg, "default_ttl", None)

    # api.monitoring.token is deprecated and removed in 2.7: warn on every config
    # load while it is active (truthy, the same test the auth code uses). Also,
    # api_key_required refuses non-ASCII bearer tokens, so such a monitor token
    # can never match. Never log the value: it is a credential.
    monitor_token = _resolve_path(yaml_data, ("api", "monitoring", "token"))
    if monitor_token:
        logger.warning("config.yaml: api.monitoring.token is deprecated and removed in 2.7; "
                       "use a monitoring key (sk_monitor_).")
    if isinstance(monitor_token, str) and not monitor_token.isascii():
        logger.warning("config.yaml: api.monitoring.token contains non-ASCII characters, so no client can use it.")

    # The in-app config editor is on by default; Helm sets it false for git-managed configs.
    app.config["CONFIG_EDITOR"] = bool(app_cfg.get("config_editor", True))

    # Global defaults for models and token (coin) pools, overridable per scope.
    defaults_cfg = yaml_data.get("defaults") or {}
    models_defaults = defaults_cfg.get("models") or {}
    # Legacy app.graylist_default_notice feeds the global ack_message when not set under defaults.models.
    ack_message = models_defaults.get("ack_message") or app_cfg.get("graylist_default_notice") or None
    app.config["MODEL_DEFAULTS"] = {
        "ack_message": ack_message,
        "early_access_message": models_defaults.get("early_access_message") or DEFAULT_EARLY_ACCESS_MESSAGE,
    }
    tokens_defaults = defaults_cfg.get("tokens") or {}
    _td_max = tokens_defaults.get("max", 0)
    app.config["TOKEN_DEFAULTS"] = {
        "max": _td_max,
        "refresh": tokens_defaults.get("refresh", 0),
        "starting": tokens_defaults.get("starting", _td_max),
    }

def _apply_theme(app, yaml_data: dict):
    """Switch the active theme from yaml_data. No-op if unchanged or theme dir not found."""
    app_cfg = yaml_data.get("app", {})
    theme_name = app_cfg.get("theme", "default")
    themes_root = app.config.get("THEMES_ROOT", "")
    theme_dir = os.path.join(themes_root, theme_name)
    if not os.path.isdir(theme_dir):
        logger.warning("config_watcher: theme '%s' not found, keeping current theme", theme_name)
        return
    if app.config.get("THEME_NAME") == theme_name:
        return
    app.config["THEME_NAME"] = theme_name
    with open(os.path.join(theme_dir, "theme.yaml")) as _f:
        app.config["THEME"] = yaml.safe_load(_f)
    if app.jinja_env.cache is not None:
        app.jinja_env.cache.clear()
    logger.info("config_watcher: theme switched to '%s'", theme_name)


# Each entry is a dotted path into the config. A single-element path means any
# change to the whole section triggers a restart.
# This list is also consumed by the admin config editor UI.
RESTART_REQUIRED = [
    ("app", "secret_key"),
    # Read once in create_app into ENCRYPTION_KEY; apply_hot_config never
    # re-reads it. Documented as restart-required (and dangerous to rotate)
    # since it was introduced, but absent from this list, so the editor let it
    # be changed with no warning at all.
    ("app", "encryption_key"),
    ("app", "database"),
    ("app", "debug"),
    ("app", "diagnostics"),
    # Its siblings logs.access and logs.model are applied by apply_hot_config,
    # but the level is set on app.logger in create_app only.
    ("app", "logs", "level"),
    ("oauth2",),
    ("api", "prometheus", "enabled"),
    ("api", "prometheus", "multiproc_dir"),
    ("api", "opentelemetry", "enabled"),
    ("api", "opentelemetry", "endpoint"),
    ("api", "opentelemetry", "interval_seconds"),
    ("api", "opentelemetry", "headers"),
    # Read once at startup: the limiter's storage is configured on the extension,
    # and get_live_state() resolves its backend from the same URL on first use.
    # Documented as restart-required since it was introduced, but absent from
    # this list, so the config editor offered a hot reload that silently did
    # nothing -- the process kept the old storage while the UI said it had changed.
    ("rate_limiting", "storage_url"),
]


# Sentinel substituted for secret values before the config is sent to the admin
# browser.  On save, any field still equal to MASK is replaced with the on-disk
# value (see restore_config_secrets) so the real secret is preserved.
# NOTE: assumes no real secret's literal value equals MASK; astronomically
# unlikely for secret_key/tokens, but documented here for the next reader.
MASK = "********"

# Secret-bearing dotted paths masked before the config is sent to the admin
# browser.  Only truthy values are masked — a blank stays blank so the UI can
# distinguish "no secret configured" from "secret hidden".
# *** If you add a new secret to config.yaml, add its dotted path here too. ***
# (models[].endpoints[].api_key is handled separately — see mask_config_secrets.)
SENSITIVE_KEYS = [
    ("app", "secret_key"),
    ("app", "encryption_key"),
    ("app", "database", "url"),
    ("oauth2", "client_secret"),
    ("api", "prometheus", "token"),
    ("api", "prometheus", "debug_token"),
    ("api", "opentelemetry", "headers"),
    ("api", "monitoring", "token"),
    ("rate_limiting", "storage_url"),
]


def _resolve_path(data, path):
    cur = data
    for part in path:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(part)
    return cur


def _set_path(data, path, value):
    """Walk ``path`` into nested dicts and set the leaf to ``value``.

    No-op if any intermediate key is missing or not a dict — never synthesizes
    intermediate keys, so masking/restoring an absent path leaves structure
    unchanged.  Reuses :func:`_resolve_path` for the parent walk.
    """
    parent = _resolve_path(data, path[:-1])
    if isinstance(parent, dict) and path[-1] in parent:
        parent[path[-1]] = value


def _iter_endpoints(data):
    """Yield ``(model_name, endpoint_dict)`` for every endpoint in every model.

    Shape-guarded: skips non-dict models/endpoints so a hand-edited or partial
    config won't raise.  Used by :func:`mask_config_secrets` and
    :func:`_find_unrestorable_masks`, which walk every endpoint uniformly.
    """
    models = data.get("models") if isinstance(data, dict) else None
    if not isinstance(models, list):
        return
    for model in models:
        if not isinstance(model, dict):
            continue
        endpoints = model.get("endpoints")
        if not isinstance(endpoints, list):
            continue
        for ep in endpoints:
            if isinstance(ep, dict):
                yield model.get("name", "?"), ep


def mask_config_secrets(data):
    """Replace every sensitive value in ``data`` with ``MASK`` (in place).

    Walks the dotted paths in :data:`SENSITIVE_KEYS` and the nested
    ``models[].endpoints[].api_key`` list-of-lists via :func:`_iter_endpoints`.
    Only truthy values are masked; blanks are left blank.  Shape-guarded so a
    hand-edited or partial config won't raise mid-mask.
    """
    for path in SENSITIVE_KEYS:
        if _resolve_path(data, path):
            _set_path(data, path, MASK)

    for _name, ep in _iter_endpoints(data):
        if ep.get("api_key"):
            ep["api_key"] = MASK


def restore_config_secrets(data, on_disk):
    """Substitute the on-disk value for any field in ``data`` still == MASK.

    For dotted paths, the on-disk value at the same path is used.  For
    ``models[].endpoints[].api_key``, models are matched by ``name`` and
    endpoints **by URL** within the model.  This correctly handles remove,
    reorder, and insert of unique-URL endpoints (each URL identifies its key).
    For the documented round-robin pattern (multiple endpoints sharing one
    URL), keys are restored positionally within the URL group — but only when
    the group's endpoint count is unchanged; an added/removed duplicate-URL
    endpoint is ambiguous and left as MASK so the caller's safety check
    rejects the save.  If a model name appears more than once on disk the
    match is also ambiguous, so endpoints for that name are left as MASK.
    Mutates ``data`` in place.
    """
    for path in SENSITIVE_KEYS:
        if _resolve_path(data, path) == MASK:
            disk_value = _resolve_path(on_disk, path)
            if disk_value:
                _set_path(data, path, disk_value)

    incoming_models = data.get("models") if isinstance(data, dict) else None
    disk_models = on_disk.get("models") if isinstance(on_disk, dict) else None
    if not isinstance(incoming_models, list) or not isinstance(disk_models, list):
        return

    # On-disk endpoints collected by model name.  If a name appears more than
    # once on disk, all entries are kept so len(candidates) != 1 signals
    # ambiguity → skip → leave MASK → _find_unrestorable_masks rejects.
    disk_endpoints_by_name: dict[str, list[list]] = {}
    for dm in disk_models:
        if not isinstance(dm, dict):
            continue
        name = dm.get("name")
        eps = dm.get("endpoints")
        if isinstance(name, str) and isinstance(eps, list):
            disk_endpoints_by_name.setdefault(name, []).append(eps)

    for im in incoming_models:
        if not isinstance(im, dict):
            continue
        name = im.get("name")
        ieps = im.get("endpoints")
        if not isinstance(name, str) or not isinstance(ieps, list):
            continue
        candidates = disk_endpoints_by_name.get(name)
        if not candidates or len(candidates) != 1:
            continue  # no match or duplicate names → leave MASK → 400
        deps = candidates[0]

        # Group disk endpoints by URL: url → [api_key, ...] (in order).
        disk_keys_by_url: dict[str, list] = {}
        for dep in deps:
            if isinstance(dep, dict) and isinstance(dep.get("url"), str):
                disk_keys_by_url.setdefault(dep["url"], []).append(dep.get("api_key"))

        # Group incoming endpoints by URL the same way.
        incoming_by_url: dict[str, list] = {}
        for iep in ieps:
            if isinstance(iep, dict) and isinstance(iep.get("url"), str):
                incoming_by_url.setdefault(iep["url"], []).append(iep)

        # Restore: match by URL.  For a unique URL (one disk, one incoming) this
        # is unambiguous regardless of position.  For duplicate URLs (round-
        # robin), restore positionally within the group — but only when the
        # count matches; a changed count (add/remove within the group) is
        # ambiguous → leave MASK → 400.
        for url, ieps_at_url in incoming_by_url.items():
            disk_keys = disk_keys_by_url.get(url)
            if not disk_keys or len(disk_keys) != len(ieps_at_url):
                continue  # no disk match or count mismatch → leave MASK → 400
            for i, iep in enumerate(ieps_at_url):
                if iep.get("api_key") == MASK and disk_keys[i]:
                    iep["api_key"] = disk_keys[i]


def _find_unrestorable_masks(data) -> list[str]:
    """Return dotted-path strings for secrets still == MASK after restore.

    Used to build a precise 400 message naming the field(s) the admin must
    re-enter.  Empty list means every masked secret was restored (or none were
    present).
    """
    still_masked: list[str] = []
    for path in SENSITIVE_KEYS:
        if _resolve_path(data, path) == MASK:
            still_masked.append(".".join(path))

    for name, ep in _iter_endpoints(data):
        if ep.get("api_key") == MASK:
            still_masked.append(f"models[{name}].endpoints[{ep.get('url', '?')}].api_key")
    return still_masked


def _check_restart_required(old_data, new_data):
    for path in RESTART_REQUIRED:
        if _resolve_path(old_data, path) != _resolve_path(new_data, path):
            logger.warning(
                "config.yaml changed: '%s' requires a restart to take effect",
                ".".join(path),
            )


# A failed model sync is retried after 1 poll, then 2, 4, ... polls, capped here
# (5 minutes at the 5 s poll interval) so a long database outage does not hammer
# the database or fill the log every five seconds.
_POLL_INTERVAL = 5
_MAX_RETRY_POLLS = 60


def _watcher(app, config_path):
    # A reload only completes once the model sync commits: the validated file is
    # held in pending_data and retried with backoff — no further file edit
    # required — while the previous config stays fully active in memory and in
    # the database. "config.yaml reloaded" is logged only after a successful
    # sync, so a failed sync is never mistaken for an applied one. A newer file
    # revision supersedes any pending candidate from an older one: the candidate
    # is dropped before the new file is read, so a replacement that fails to
    # load can never resurrect it once it is no longer on disk.
    last_mtime = None
    pending_data = None
    retry_wait = 0          # polls between attempts; 0 until the first failure
    polls_until_retry = 0
    while True:
        time.sleep(_POLL_INTERVAL)
        try:
            mtime = os.path.getmtime(config_path)
            if last_mtime is None:
                last_mtime = mtime
                continue
            if mtime != last_mtime:
                last_mtime = mtime
                # This revision replaces whatever was queued from the previous
                # one — drop the candidate and its backoff before the file is
                # even opened, so a read/parse/validation failure here leaves
                # only the running config instead of resurrecting the old file.
                pending_data = None
                retry_wait = polls_until_retry = 0  # a new file is attempted right away

                with open(config_path) as f:
                    new_data = yaml.safe_load(f)

                config_errors = []
                if not config_version_ok(new_data or {}):
                    config_errors.append(CONFIG_VERSION_ERROR)
                config_errors.extend(removed_config_key_errors(new_data or {}))
                config_errors.extend(rate_limiting_config_errors(new_data or {}))
                if config_errors:
                    logger.error("config_watcher: reload skipped — %s", "; ".join(config_errors))
                    continue

                _check_restart_required(app.config.get("YAML_DATA", {}), new_data)
                pending_data = new_data
            if pending_data is None:
                continue
            if polls_until_retry > 0:
                polls_until_retry -= 1
                continue
            try:
                with app.app_context():
                    # One action and one transaction: the config paths outside models,
                    # then the model sync's own rows. A failed sync writes neither.
                    try:
                        with audit_action("config", "config.yaml reload", note="reload", actor=SYSTEM) as parent:
                            record_config_change(app.config.get("YAML_DATA"), pending_data, parent, models=False)
                            apply_models_from_yaml(pending_data, parent)
                        db.session.commit()
                    except Exception:
                        db.session.rollback()
                        raise
            except Exception as e:
                first_failure = retry_wait == 0
                retry_wait = 1 if first_failure else min(retry_wait * 2, _MAX_RETRY_POLLS)
                polls_until_retry = retry_wait - 1  # the next poll counts as one
                # Warn once; the repeats during an outage are debug-level noise.
                log = logger.warning if first_failure else logger.debug
                log(
                    "config_watcher: sync_models_from_yaml failed — config reload pending, "
                    "keeping the previous config and retrying in %d s: %s",
                    retry_wait * _POLL_INTERVAL, e,
                )
                continue
            model_cache.refresh(app)
            if retry_wait:
                logger.info("config_watcher: model sync succeeded after retry")
            retry_wait = 0
            data, pending_data = pending_data, None
            # The database already matches the file; a failure here is an
            # in-memory application error that a retry would only repeat, so it
            # is logged once and the file is not re-synced.
            try:
                with app.app_context():
                    app.config["YAML_DATA"] = data
                    apply_hot_config(app, data)
                    _apply_theme(app, data)
            except Exception:
                logger.exception(
                    "config_watcher: models synced to the database but applying in-memory "
                    "settings failed; fix the config or restart to apply them"
                )
                continue
            app.logger.info("config.yaml reloaded")
        except Exception:
            logger.exception("config_watcher error")


def start_config_watcher(app, config_path):
    t = threading.Thread(target=_watcher, args=(app, config_path), daemon=True)
    t.start()

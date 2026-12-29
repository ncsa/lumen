import hashlib
import logging
import os
import sys
import time
from http import HTTPStatus

import bleach
import click
import yaml
from flask import Flask, current_app, g, jsonify, render_template, request, session
from flask.helpers import get_debug_flag
from jinja2 import BaseLoader, ChoiceLoader, TemplateNotFound
from markupsafe import Markup
from sqlalchemy import text
from sqlalchemy.exc import OperationalError, ProgrammingError
from werkzeug.middleware.proxy_fix import ProxyFix


class _ThemeLoader(BaseLoader):
    """Jinja2 loader that resolves templates from the active theme directory at render time."""

    def __init__(self, themes_root, app):
        self._themes_root = themes_root
        self._app = app

    def get_source(self, environment, template):
        try:
            theme_name = g.theme_name
        except RuntimeError:  # pragma: no cover - templates only render inside a Flask app context
            theme_name = self._app.config.get("THEME_NAME", "default")
        path = os.path.join(self._themes_root, theme_name, "templates", template)
        if not os.path.isfile(path):
            raise TemplateNotFound(template)
        mtime = os.path.getmtime(path)
        with open(path) as f:
            source = f.read()
        _app = self._app
        _themes_root = self._themes_root

        def uptodate():
            try:
                current = g.theme_name
            except RuntimeError:  # pragma: no cover - templates only render inside a Flask app context
                current = _app.config.get("THEME_NAME", "default")
            expected = os.path.join(_themes_root, current, "templates", template)
            return expected == path and mtime == os.path.getmtime(path)

        return source, path, uptodate


logger = logging.getLogger(__name__)

#: Set once a process has reported serving a request without the ASGI bridge.
_warned_no_bridge = False

_MIN_SECRET_LENGTH = 32

_NO_BRIDGE_MESSAGE = (
    "Request served without the ASGI bridge: no 'lumen.t0_monotonic' mark in the WSGI "
    "environ, so request_logs.queue_wait, preflight, started_at and send_blocked will "
    "all be NULL, client disconnects are undetectable, and the send timeout is not "
    "enforced. Serve 'asgi:app' (which installs DisconnectAwareWSGIMiddleware), not "
    "'run:app --interface wsgi'. See asgi.py and lumen/services/wsgi_disconnect.py."
)


def _served_without_bridge_is_expected() -> bool:
    """True for the two deployments that legitimately have no bridge and no queue.

    The Flask test client sets neither SERVER_SOFTWARE nor a real server, and the
    Werkzeug dev server identifies itself in SERVER_SOFTWARE. Both are checked off
    ``request.environ`` rather than app config so this stays correct when a test
    drives a non-testing app through ``werkzeug.test``.
    """
    if current_app.testing:
        return True
    return request.environ.get("SERVER_SOFTWARE", "").startswith("Werkzeug")


# Fallback when the limit's own window cannot be read. One minute matches the
# default limit ("30 per minute") and is short enough not to punish a client
# that merely burst.
_RATE_LIMIT_RETRY_AFTER_FALLBACK = 60


def _rejection_source() -> str:
    """Which surface the rejected request came from, matching request_logs.source."""
    return "api" if request.path.startswith("/v1/") else "chat"


def _observe_rejection_quietly(reason: str, source: str, model: str) -> None:
    """Count a rejection, never at the cost of the response.

    Never *triggers* the import of the metrics middleware — the same rule (and
    the same ``sys.modules`` lookup) as ``pool_tracker._observe_wait``: the
    metrics middleware is only imported when Prometheus or OpenTelemetry is enabled, and like the
    other quiet observers it must stay a no-op until the app imports it in the
    right order. A counter that cannot be incremented is not a reason to fail a
    request that was already being rejected cleanly.
    """
    middleware = sys.modules.get("lumen.blueprints.metrics.middleware")
    if middleware is None:
        return
    try:
        middleware.observe_rejection(reason, source, model)
    except Exception:  # pragma: no cover - defensive guard so instrumentation errors never escalate  # noqa: BLE001
        pass


def _loaded_by_non_serving_cli():
    """True when a `flask` CLI command other than `run` is loading the app.

    Every CLI command runs create_app() to get the config and db binding, but
    those processes never serve requests, so the background workers have no
    reason to run there. It actively hurts for `flask db upgrade`: the workers
    query the database with the current models while the schema is still on the
    previous revision, so any migration that adds a column produces a burst of
    "column ... does not exist" tracebacks before the upgrade lands.

    Only Flask's own CLI counts. Other launchers are click apps too — uvicorn's
    console script imports asgi.py inside a live click context whose command is
    named "uvicorn" — so a bare context check would disable the workers on
    every production replica. Flask's CLI is the one that sets
    FLASK_RUN_FROM_CLI before loading the app (flask.cli.FlaskGroup
    .make_context), so require that first. Within Flask's CLI, detection uses
    the click context rather than sys.argv, because the app module here is
    itself named "run" ("flask --app run db upgrade") and argv cannot tell
    that apart from the `run` command.
    """
    if os.environ.get("FLASK_RUN_FROM_CLI") != "true":
        return False  # uvicorn, `uv run lumen`, tests — not the Flask CLI
    ctx = click.get_current_context(silent=True)
    if ctx is None:
        return False
    return ctx.info_name != "run"


def _in_reloader_watcher():
    """True in the `flask run` process that only watches files for the reloader.

    With the reloader on, `flask run` loads the app, then starts a child process
    that loads it again and serves; the parent never serves a request. Werkzeug
    sets WERKZEUG_RUN_MAIN only in that child, so the parent is a Flask `run`
    command with reloading on and no WERKZEUG_RUN_MAIN.
    """
    if os.environ.get("FLASK_RUN_FROM_CLI") != "true" or os.environ.get("WERKZEUG_RUN_MAIN"):
        return False
    ctx = click.get_current_context(silent=True)
    if ctx is None or ctx.info_name != "run":
        return False
    reload = ctx.params.get("reload")
    return get_debug_flag() if reload is None else bool(reload)


def _startup_db_hint(e: Exception) -> str:
    """Diagnostics for a failed startup database task, matched to the error.

    A missing table or column means the schema is behind the code, and running
    ``flask db upgrade`` is the fix. Any other failure — a constraint violation
    from bad config data, for example — is misdiagnosed by that advice, so the
    exception itself is the whole hint.
    """
    if isinstance(e, (OperationalError, ProgrammingError)):
        return f"{e} (run 'flask db upgrade' first if the database schema is older than the code)"
    return str(e)


def _warn_if_request_logs_has_retention(app):
    """Log an ERROR if a retention policy exists on request_logs. Never raises.

    ``request_logs`` is never pruned (#167) and nothing in Lumen adds a retention
    policy to it, but one added by hand in SQL would silently drop raw history.
    This is the tripwire: one catalog query per serving process start, on
    PostgreSQL only. A database without TimescaleDB has no such catalog and so no
    policy; any other failure is logged at WARNING, because startup must not
    depend on it.
    """
    from lumen.commands import REQUEST_LOGS_RETENTION_ERROR, _retention_job
    from lumen.extensions import db

    if db.engine.dialect.name != "postgresql":
        return
    try:
        job = _retention_job(db.session)
    except Exception as e:  # noqa: BLE001 - a tripwire must never block startup
        db.session.rollback()
        orig = getattr(e, "orig", None)
        # 42P01 undefined_table: no TimescaleDB, so no timescaledb_information.jobs.
        if getattr(orig, "sqlstate", None) == "42P01":
            return
        app.logger.warning("Could not check request_logs for a retention policy: %s", e)
        return
    if job is not None:
        app.logger.error(REQUEST_LOGS_RETENTION_ERROR, job[0], job[1])


def _log_timescale_health(app):
    """Log the TimescaleDB health summary once per serving process. Never raises.

    WARNING per problem; ERROR when the extension is missing or ``request_logs``
    is not a hypertable. Startup carries on either way: this only makes a broken
    or drifted TimescaleDB setup visible. A retention policy on ``request_logs``
    is left out, because ``_warn_if_request_logs_has_retention`` has just logged
    it as an ERROR; it still suppresses the INFO "healthy" summary. Same failure
    handling as that tripwire.
    """
    from lumen.extensions import db
    from lumen.services import metrics_snapshot, timescale_health

    if db.engine.dialect.name != "postgresql":
        return
    try:
        health = timescale_health.check(db.session)
    except Exception as e:  # noqa: BLE001 - a health check must never block startup
        db.session.rollback()
        orig = getattr(e, "orig", None)
        # 42P01 undefined_table: a catalog view this check reads does not exist.
        if getattr(orig, "sqlstate", None) == "42P01":
            return
        app.logger.warning("Could not check TimescaleDB health: %s", e)
        return
    # The baseline the metrics refresher compares its checks against.
    metrics_snapshot.publish_timescale_health(health)
    found = timescale_health.keyed_problems(health)
    found.pop("retention:request_logs", None)
    for key, problem in found.items():
        fatal = key in timescale_health.FATAL_PROBLEMS
        app.logger.log(logging.ERROR if fatal else logging.WARNING, "TimescaleDB: %s", problem)
    if not found and not health.request_logs_retention:
        app.logger.info(
            "TimescaleDB %s: request_logs hypertable, %d aggregates and %d expected jobs present.",
            health.installed_version, len(health.aggregates), len(health.jobs),
        )


def compact_number(n) -> str:
    """Format a count for display: full number below a million, else "3.2 million" / "16.1 billion"."""
    n = n or 0
    for size, word in ((1_000_000_000_000, "trillion"), (1_000_000_000, "billion"), (1_000_000, "million")):
        if abs(n) >= size:
            return f"{n / size:,.1f} {word}"
    return f"{n:,}"


def create_app():
    app = Flask(__name__)
    app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)

    from config import Config
    app.config.from_object(Config)

    # Validate config.yaml at startup
    config_yaml_path = app.config["CONFIG_YAML"]
    if not os.path.exists(config_yaml_path):
        print(
            f"ERROR: config.yaml not found at '{config_yaml_path}'. App cannot start.",
            file=sys.stderr,
        )
        sys.exit(1)

    with open(config_yaml_path) as f:
        yaml_data = yaml.safe_load(f)

    from lumen.services.config_watcher import (
        CONFIG_VERSION_ERROR,
        config_version_ok,
        rate_limiting_config_errors,
        removed_config_key_errors,
    )
    if not config_version_ok(yaml_data or {}):
        print(f"ERROR: {CONFIG_VERSION_ERROR} App cannot start.", file=sys.stderr)
        sys.exit(1)
    if config_errors := removed_config_key_errors(yaml_data) + rate_limiting_config_errors(yaml_data):
        print(
            "ERROR: Invalid config.yaml: " + "; ".join(config_errors) + ". App cannot start.",
            file=sys.stderr,
        )
        sys.exit(1)

    # A model is active unless explicitly disabled (or the legacy active: false).
    active_models = [
        m for m in yaml_data.get("models", [])
        if not m.get("disabled", False) and m.get("active", True)
    ]
    if not active_models:
        print(
            "ERROR: config.yaml contains no active models. App cannot start.",
            file=sys.stderr,
        )
        sys.exit(1)

    # Initialize Prometheus registry with DB collector
    from prometheus_client import CollectorRegistry

    from lumen.blueprints.metrics.routes import LumenDBCollector
    from lumen.services.otel_config import normalize_otel_config, otel_enabled

    prom_registry = CollectorRegistry()
    prom_registry.register(LumenDBCollector())
    app.config["PROMETHEUS_REGISTRY"] = prom_registry

    # Wrap wsgi_app with HTTP metrics middleware if Prometheus or OpenTelemetry
    # is enabled. PROMETHEUS_MULTIPROC_DIR must be set before prometheus_client
    # metric objects are created (imported), so we set it here before importing
    # the middleware.
    prom_cfg = yaml_data.get("api", {}).get("prometheus", {})
    if prom_cfg.get("enabled", False) and not prom_cfg.get("token", ""):
        app.logger.error(
            "prometheus is enabled but api.prometheus.token is not set; disabling Prometheus."
        )
        prom_cfg = {**prom_cfg, "enabled": False}
        api_cfg_updated = {**yaml_data.get("api", {}), "prometheus": prom_cfg}
        yaml_data = {**yaml_data, "api": api_cfg_updated}
    yaml_data = normalize_otel_config(yaml_data, app.logger)
    app.config["YAML_DATA"] = yaml_data
    if prom_cfg.get("enabled", False):
        multiproc_dir = prom_cfg.get("multiproc_dir", "")
        if multiproc_dir:
            os.environ.setdefault("PROMETHEUS_MULTIPROC_DIR", multiproc_dir)
        else:
            # Without a shared directory prometheus_client stays in
            # single-process mode: each worker keeps a private registry and a
            # scrape returns whichever worker happened to answer it. Counters
            # then appear to jump backwards at random, which Prometheus reads
            # as a counter reset -- wrong numbers, no error, nothing logged.
            # Silent for the 1x1 deployment, where single-process mode is
            # exactly right.
            from lumen.services.db_pool import detect_workers

            if detect_workers() > 1:
                app.logger.warning(
                    "prometheus is enabled with %d worker processes but "
                    "api.prometheus.multiproc_dir is not set; /metrics will "
                    "report only the worker that serves each scrape.",
                    detect_workers(),
                )
    if prom_cfg.get("enabled", False) or otel_enabled(app):
        # Before importing the middleware: importing it constructs the metric
        # objects, and prometheus_client opens each mmap eagerly at construction.
        # A recycled pid would otherwise inherit a dead worker's gauge values.
        from lumen.blueprints.metrics.multiproc import clear_own_stale_gauges
        clear_own_stale_gauges()

        from lumen.blueprints.metrics.middleware import make_metrics_middleware, reap_dead_workers
        app.wsgi_app = make_metrics_middleware(app.wsgi_app)
        # Clear out any worker that died without running mark_process_dead
        # (SIGKILL, OOM kill) before this process starts writing its own files.
        reap_dead_workers()

    # Both hooks are registered unconditionally, NOT under the prometheus flag:
    # the metrics middleware is only installed when Prometheus or OpenTelemetry
    # is enabled, so a value captured there is absent in a default deployment,
    # and lumen.queue_wait is needed by request logging regardless.
    @app.before_request
    def _record_queue_wait():
        # How long the request sat between arriving at the ASGI bridge and a WSGI
        # worker thread picking it up. The t0 mark is set by the bridge
        # (services/wsgi_disconnect.py); it is absent under the test client and
        # the dev server, where there is no queue and nothing to measure.
        t0 = request.environ.get("lumen.t0_monotonic")
        if t0 is not None:
            request.environ["lumen.queue_wait"] = time.monotonic() - t0
            return None
        # No T0: this request did not come through the ASGI bridge, so queue_wait,
        # preflight, started_at and send_blocked will all store SQL NULL. That is
        # correct under the test client and the dev server, and silent by design.
        # Anywhere else it means the server is bypassing asgi.py -- the mistake
        # that made a whole 500-user load test unmeasurable, with nothing logged.
        if _served_without_bridge_is_expected():
            return None
        if os.environ.get("LUMEN_REQUIRE_BRIDGE", "").strip().lower() not in ("", "0", "false"):
            logger.error(_NO_BRIDGE_MESSAGE)
            body = jsonify({"error": "Server misconfigured: request did not pass through "
                                     "the ASGI bridge, so it cannot be measured."})
            return body, HTTPStatus.INTERNAL_SERVER_ERROR
        # Warn-once: this is a deployment-wide property, not a per-request one, so
        # one line per process says it without flooding the log under load.
        global _warned_no_bridge
        if not _warned_no_bridge:
            _warned_no_bridge = True
            logger.error(_NO_BRIDGE_MESSAGE)
        return None

    @app.teardown_request
    def _stash_url_rule(exc):
        # The metrics middleware labels by the matched rule, but its closures run
        # with no request context at all: routing has not happened on the way in,
        # and Flask's wsgi_app pops the context in its finally BEFORE returning
        # the response iterable. environ is the only channel out. teardown_request
        # rather than after_request, because after_request is skipped when a
        # non-Exception BaseException unwinds the request.
        request.environ["lumen.url_rule"] = request.url_rule.rule if request.url_rule else None

    # Configure rate limiting
    rl_cfg = yaml_data.get("rate_limiting", {})
    if rl_url := rl_cfg.get("storage_url"):
        app.config["RATELIMIT_STORAGE_URI"] = rl_url
    else:
        # Same in-memory storage Flask-Limiter would pick, set explicitly so it
        # does not warn on every app start; the log warning below still fires.
        app.config["RATELIMIT_STORAGE_URI"] = "memory://"
        app.logger.warning(
            "rate_limiting.storage_url is not set; rate limits are per-worker and ineffective "
            "in multi-worker deployments. Set to a Redis URL for shared rate limiting."
        )

    # Override Flask config from yaml app/oauth2 sections
    app_cfg = yaml_data.get("app", {})
    secret_key = os.environ.get("LUMEN_SECRET_KEY") or app_cfg.get("secret_key", "")
    if not isinstance(secret_key, str) or len(secret_key) < _MIN_SECRET_LENGTH:
        app.logger.error(
            "app.secret_key (or LUMEN_SECRET_KEY) must be a random string of at least "
            "%d characters. App cannot start.",
            _MIN_SECRET_LENGTH,
        )
        sys.exit(1)
    app.config["SECRET_KEY"] = secret_key
    encryption_key = os.environ.get("LUMEN_ENCRYPTION_KEY") or app_cfg.get("encryption_key", "")
    if not isinstance(encryption_key, str) or len(encryption_key) < _MIN_SECRET_LENGTH:
        app.logger.error(
            "app.encryption_key (or LUMEN_ENCRYPTION_KEY) must be a random string of at least "
            "%d characters. App cannot start.",
            _MIN_SECRET_LENGTH,
        )
        sys.exit(1)
    app.config["ENCRYPTION_KEY"] = encryption_key
    db_cfg = app_cfg.get("database", {})
    if db_cfg.get("url") and not os.environ.get("DATABASE_URL"):
        db_url = db_cfg["url"].replace("postgres://", "postgresql://", 1)
        app.config["SQLALCHEMY_DATABASE_URI"] = db_url
    from lumen.services.db_pool import build_engine_options, detect_replicas, detect_workers
    workers = detect_workers()
    replicas = detect_replicas()
    engine_options = build_engine_options(
        app.config["SQLALCHEMY_DATABASE_URI"],
        db_cfg,
        workers=workers,
        replicas=replicas,
    )
    if engine_options:
        app.config["SQLALCHEMY_ENGINE_OPTIONS"] = engine_options
    # What the pool was sized against, kept for /metrics/debug: the per-process
    # pool numbers only make sense next to the multiplier they were divided by.
    app.config["POOL_TOPOLOGY"] = {"workers": workers, "replicas": replicas}
    if "debug" in app_cfg:
        app.config["DEBUG"] = app_cfg["debug"]
    app.config["SESSION_COOKIE_SECURE"] = not app.debug
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    app.config["PERMANENT_SESSION_LIFETIME"] = 86400
    from lumen.services.config_watcher import _apply_theme, apply_hot_config
    apply_hot_config(app, yaml_data)
    # Cap request body size so Werkzeug rejects oversized uploads with 413
    # before buffering the body into memory.  Derived from the chat upload
    # config with a 2x margin for multipart encoding overhead and a sane
    # ceiling so a misconfigured max_size_mb cannot re-enable the attack.
    _upload_cfg = yaml_data.get("chat", {}).get("upload", {})
    _max_upload_mb = min(int(_upload_cfg.get("max_size_mb", 10)), 100)
    app.config["MAX_CONTENT_LENGTH"] = _max_upload_mb * 1024 * 1024 * 2

    app.config["APP_VERSION"] = os.environ.get("APP_VERSION", "develop")
    app.config["GIT_COMMIT"] = os.environ.get("GIT_COMMIT", "N/A")

    logs_cfg = app_cfg.get("logs", {})
    log_level = getattr(logging, logs_cfg.get("level", "INFO").upper(), logging.INFO)
    app.logger.setLevel(log_level)

    # Always check template freshness so per-request theme switching reloads theme templates
    # when the active theme changes between requests.
    app.jinja_env.auto_reload = True

    # Load theme — dynamic loader so hot reload works when app.theme changes in config.yaml
    themes_root = os.path.join(os.path.dirname(os.path.dirname(__file__)), "themes")
    app.config["THEMES_ROOT"] = themes_root
    # Pre-load all valid theme configs for fast per-request skin override lookups
    _theme_cache: dict = {}
    for _entry in os.scandir(themes_root):
        if _entry.is_dir():
            _theme_yaml = os.path.join(_entry.path, "theme.yaml")
            if os.path.isfile(_theme_yaml):
                with open(_theme_yaml) as _f:
                    _theme_cache[_entry.name] = yaml.safe_load(_f)
    app.config["THEME_CACHE"] = _theme_cache
    app.jinja_loader = ChoiceLoader([_ThemeLoader(themes_root, app), app.jinja_loader])
    _apply_theme(app, yaml_data)
    if not app.config.get("THEME_NAME"):
        # Requested theme not found; fall back to default
        _apply_theme(app, {"app": {"theme": "default"}})

    from flask import send_from_directory as _send_from_directory

    @app.before_request
    def apply_theme_for_request():
        cache = app.config.get("THEME_CACHE", {})
        email = session.get("entity_email", "")
        if email:
            email_themes = app.config.get("EMAIL_THEMES", {})
            for pattern, theme_name in email_themes.items():
                if theme_name in cache:
                    if pattern.startswith("@") and email.lower().endswith(pattern.lower()):
                        g.theme = cache[theme_name]
                        g.theme_name = theme_name
                        return
                    elif email.lower() == pattern.lower():
                        g.theme = cache[theme_name]
                        g.theme_name = theme_name
                        return
        g.theme = app.config["THEME"]
        g.theme_name = app.config["THEME_NAME"]

    @app.route("/theme-static/<path:filename>")
    def theme_static(filename):
        theme_dir = os.path.join(app.config["THEMES_ROOT"], g.theme_name, "static")
        return _send_from_directory(theme_dir, filename)

    from flask import abort as _abort
    from flask import redirect as _redirect

    from .extensions import limiter as _limiter

    # Browsers and crawlers request /favicon.ico on their own, before or without any
    # page (and so without a session). No login decorator, and exempt from the
    # limiter so these background fetches never spend anyone's request budget.
    @app.route("/favicon.ico")
    @_limiter.exempt
    def favicon():
        ico = ((g.theme or {}).get("favicon") or {}).get("ico")
        if not ico:
            _abort(HTTPStatus.NOT_FOUND)
        if ico.startswith(("http://", "https://", "//")):
            return _redirect(ico)
        theme_dir = os.path.join(app.config["THEMES_ROOT"], g.theme_name, "static")
        return _send_from_directory(theme_dir, ico)

    oauth2_cfg = yaml_data.get("oauth2", {})
    for key in ("client_id", "client_secret", "server_metadata_url", "scopes"):
        env_val = os.environ.get(f"OAUTH2_{key.upper()}")
        if env_val:
            app.config[f"OAUTH2_{key.upper()}"] = env_val
        elif key in oauth2_cfg:
            app.config[f"OAUTH2_{key.upper()}"] = oauth2_cfg[key]

    # Initialize extensions
    from .extensions import db, limiter, migrate, oauth
    from .services.ctx_probe import install_ctx_probe
    from .services.pool_tracker import init_pool_tracking, record_teardown
    # Stack-capturing DB/context diagnostics (pool checkout tracking and app-context
    # push/pop probes, surfaced via /metrics/debug). On by default; app.diagnostics:
    # false disables them for deployments that don't want the per-request overhead.
    if app_cfg.get("diagnostics", True):
        init_pool_tracking()
        install_ctx_probe()
    db.init_app(app)
    migrate.init_app(app, db)
    oauth.init_app(app)
    limiter.init_app(app)

    # Registered after db.init_app so it runs BEFORE Flask-SQLAlchemy's own teardown:
    # Flask calls teardown_appcontext functions in reverse registration order.
    # scoped_session.remove() closes the session — which ROLLBACKs — before clearing
    # its registry, and SessionTransaction.close() detaches the transaction from the
    # session before closing its connections. So a rollback that raises leaves the
    # connection checked out with nothing left holding a handle on it, while the
    # still-registered session (the registry is a plain dict keyed by id(app_ctx))
    # pins it for the life of the process. Flask's teardown loop has no except, so
    # until now that error escaped AppContext.pop() and was never logged.
    @app.teardown_appcontext
    def release_db_session(exc):
        try:
            # Ring-buffer this teardown's scope key so /metrics/debug can tell whether
            # a leaked checkout's app context ever went through teardown at all.
            record_teardown(had_session=db.session.registry.has())
            db.session.remove()
        except Exception:
            app.logger.exception("db.session.remove() failed during app-context teardown")
            try:
                # Dropping the registry entry releases the last strong reference to
                # the connection fairy, so SQLAlchemy's weakref finalizer resets or
                # invalidates the connection and checks it back in. Required either
                # way: without it Flask-SQLAlchemy's teardown retries the same
                # failing close() and the error escapes pop() as before.
                db.session.registry.clear()
            except Exception:
                app.logger.exception("could not clear the DB session registry")

    from flask_wtf.csrf import CSRFProtect
    csrf = CSRFProtect(app)
    if rl_cfg.get("storage_url"):
        app.logger.warning(
            "rate_limiting.storage_url requires a restart to take effect; it is not hot-reloaded."
        )

    if app.config["DEV_USER"]:
        if app.config["SESSION_COOKIE_SECURE"]:
            app.logger.error(
                "DEV_USER is set (%s) but the app is running in production mode. "
                "Refusing to start — DEV_USER must not be used in production.",
                app.config["DEV_USER"],
            )
            sys.exit(1)
        app.logger.warning("DEV_USER is set (%s). OAuth is bypassed. DO NOT use in production.",
                           app.config["DEV_USER"])

    if app.config.get("OAUTH2_CLIENT_ID"):
        oauth.register(
            name="provider",
            client_id=app.config["OAUTH2_CLIENT_ID"],
            client_secret=app.config["OAUTH2_CLIENT_SECRET"],
            server_metadata_url=app.config["OAUTH2_SERVER_METADATA_URL"],
            client_kwargs={"scope": app.config["OAUTH2_SCOPES"]},
        )
    elif not app.config["DEV_USER"]:
        app.logger.error("Neither oauth2.client_id nor app.dev_user is configured. App cannot start.")
        sys.exit(1)

    # Import all models so Flask-Migrate can detect them
    from lumen.blueprints.admin.routes import admin_bp
    from lumen.blueprints.admin_api.routes import admin_api_bp
    from lumen.blueprints.anthropic.routes import anthropic_bp
    from lumen.blueprints.api.routes import api_bp

    # Register blueprints
    from lumen.blueprints.auth.routes import auth_bp
    from lumen.blueprints.chat.routes import chat_bp
    from lumen.blueprints.connect.routes import connect_bp
    from lumen.blueprints.groups.routes import groups_bp
    from lumen.blueprints.help.routes import help_bp
    from lumen.blueprints.metrics.routes import metrics_bp
    from lumen.blueprints.models_page.routes import models_page_bp
    from lumen.blueprints.oauth.routes import oauth_bp
    from lumen.blueprints.profile.routes import profile_bp
    from lumen.blueprints.projects.routes import projects_bp

    from . import models  # noqa: F401

    app.register_blueprint(auth_bp)
    app.register_blueprint(chat_bp)
    app.register_blueprint(models_page_bp)
    app.register_blueprint(projects_bp)
    app.register_blueprint(groups_bp)
    app.register_blueprint(profile_bp)
    app.register_blueprint(api_bp)
    csrf.exempt(api_bp)
    app.register_blueprint(anthropic_bp)
    app.register_blueprint(admin_bp)
    app.register_blueprint(admin_api_bp)
    app.register_blueprint(metrics_bp)
    app.register_blueprint(help_bp)
    app.register_blueprint(connect_bp)
    app.register_blueprint(oauth_bp)
    # Only the two machine-facing JSON views skip CSRF; /device, /oauth/authorize
    # and /oauth/consent stay protected because a logged-in browser submits them.
    csrf.exempt(app.view_functions["oauth.device_authorization"])
    csrf.exempt(app.view_functions["oauth.token"])

    @app.route("/healthz")
    def healthz():
        try:
            db.session.execute(text("SELECT 1"))
        except Exception:
            return "", HTTPStatus.SERVICE_UNAVAILABLE
        return "", HTTPStatus.OK

    @app.after_request
    def set_security_headers(resp):
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        if not app.debug:
            resp.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        return resp

    # Rate limit error handler
    @app.errorhandler(HTTPStatus.TOO_MANY_REQUESTS)
    def ratelimit_handler(e):
        # Retry-After matters more here than it looks. 300 students whose
        # OpenAI-SDK clients all receive a bare 429 retry on their own
        # independent schedules and can synchronise into a storm; the SDK
        # honours Retry-After and spreads them out instead. Derived from the
        # limit's own window so it tells the truth, but defensively: a
        # flask-limiter internal changing shape must degrade to a sane default,
        # never 500 the error handler.
        retry_after = _RATE_LIMIT_RETRY_AFTER_FALLBACK
        try:
            retry_after = max(1, int(e.limit.limit.get_expiry()))
        except Exception:  # noqa: BLE001 - any shape change lands here
            logger.debug("could not derive Retry-After from the rate limit", exc_info=True)

        # reason="rate_limit" with an empty model: the request body has not been
        # parsed at this point, so which model was wanted is genuinely unknown.
        # Reporting it empty is honest; guessing would not be.
        _observe_rejection_quietly("rate_limit", _rejection_source(), "")

        headers = {"Retry-After": str(retry_after)}
        if request.path.startswith("/v1/"):
            return jsonify({"error": {"message": "Rate limit exceeded. Please slow down.",
                                       "type": "rate_limit_error", "code": "rate_limit_exceeded"}}), HTTPStatus.TOO_MANY_REQUESTS, headers
        return jsonify({"error": "Rate limit exceeded. Please slow down."}), HTTPStatus.TOO_MANY_REQUESTS, headers

    # Friendly themed pages for not-found and server errors (JSON for API clients).
    @app.errorhandler(HTTPStatus.NOT_FOUND)
    def not_found_handler(e):
        if request.path.startswith("/v1/"):
            return jsonify({"error": {"message": "Not found", "type": "invalid_request_error",
                                       "code": "not_found"}}), HTTPStatus.NOT_FOUND
        return render_template("errors/404.html"), HTTPStatus.NOT_FOUND

    @app.errorhandler(HTTPStatus.INTERNAL_SERVER_ERROR)
    def server_error_handler(e):
        if request.path.startswith("/v1/"):
            return jsonify({"error": {"message": "Internal server error", "type": "api_error",
                                       "code": "internal_error"}}), HTTPStatus.INTERNAL_SERVER_ERROR
        return render_template("errors/500.html"), HTTPStatus.INTERNAL_SERVER_ERROR

    # Register CLI commands
    from lumen.commands import (
        backfill_aggregate_cmd,
        check_aggregate_cmd,
        check_stats_cmd,
        erase_entity_cmd,
        init_db_cmd,
        reassign_model_cmd,
        upgrade_cmd,
        wait_for_migrations_cmd,
    )
    app.cli.add_command(init_db_cmd)
    app.cli.add_command(reassign_model_cmd)
    app.cli.add_command(erase_entity_cmd)
    app.cli.add_command(backfill_aggregate_cmd)
    app.cli.add_command(check_aggregate_cmd)
    app.cli.add_command(wait_for_migrations_cmd)
    app.cli.add_command(upgrade_cmd)
    app.cli.add_command(check_stats_cmd)

    # Resolve the session's entity_uuid into g.entity / g.entity_id once per
    # request. Static files skip the lookup; g still gets the None defaults.
    from .decorators import load_logged_in_entity as _load_logged_in_entity

    @app.before_request
    def _resolve_logged_in_entity():
        if request.endpoint in ("static", "theme_static"):
            g.entity = None
            g.entity_id = None
            return
        _load_logged_in_entity()

    # Context processor: inject app_name and nav_projects into all templates
    @app.context_processor
    def inject_nav():
        result = {
            "app_name": app.config["APP_NAME"],
            "app_tagline": app.config["APP_TAGLINE"],
            "app_announcement": app.config.get("APP_ANNOUNCEMENT", Markup("")),
            "app_announcement_key": hashlib.md5(str(app.config.get("APP_ANNOUNCEMENT", "")).encode(), usedforsecurity=False).hexdigest()[:16],
            "is_admin": False,
            "github_url": app.config.get("GITHUB_URL", ""),
            "app_version": app.config.get("APP_VERSION", "develop"),
            "git_commit": app.config.get("GIT_COMMIT", "N/A"),
            "is_logged_in": g.get("entity") is not None,
            "theme": g.theme,
        }
        entity = g.get("entity")
        if entity is None:
            result["nav_projects"] = []
            return result

        # Cache is_admin and project membership in the session to avoid 3 DB queries per request.
        # Cache is populated on first request after login and cleared on logout.
        # "v" invalidates caches written by older code (bump when the cached shape
        # or the membership query changes, e.g. inactive projects now included,
        # or project ids becoming UUIDs).
        nav_cache = session.get("_nav")
        if nav_cache is not None and nav_cache.get("v") == 3:
            result["is_admin"] = nav_cache["is_admin"]
            result["nav_projects"] = nav_cache["project_ids"]
            return result

        from sqlalchemy import select

        from lumen.decorators import is_admin as _is_admin
        from lumen.extensions import db
        from lumen.models.entity import Entity
        from lumen.models.entity_manager import EntityManager
        is_admin_val = _is_admin(entity)
        result["is_admin"] = is_admin_val

        assocs = db.session.execute(
            select(EntityManager).filter_by(user_entity_id=entity.id)
        ).scalars().all()
        project_ids = [a.project_entity_id for a in assocs]
        if project_ids:
            # Deactivated projects still count: a manager needs the Projects
            # menu to reach and re-enable them.
            projects = db.session.execute(
                select(Entity)
                .where(
                    Entity.id.in_(project_ids),
                    Entity.entity_type == "project",
                )
                .order_by(Entity.name)
            ).scalars().all()
            # The cookie is readable, so it holds the public UUIDs, never integer ids.
            managed_project_ids = [str(c.uuid) for c in projects]
        else:
            managed_project_ids = []

        session["_nav"] = {"v": 3, "is_admin": is_admin_val, "project_ids": managed_project_ids}
        result["nav_projects"] = managed_project_ids
        return result

    # Register markdown Jinja2 filter
    import markdown as _markdown
    _md = _markdown.Markdown(extensions=["tables", "fenced_code", "toc", "codehilite"])

    def _md_filter(text):
        # WARNING: output is marked safe — never apply to user-supplied content.
        # Only use on operator-controlled fields (e.g. mc.notice from config.yaml).
        _md.reset()
        return Markup(_md.convert(text or ""))

    # Model notices are admin-entered in the UI, so their HTML is cleaned after rendering.
    _notice_tags = {
        "p", "br", "strong", "em", "b", "i", "a", "ul", "ol", "li", "code", "pre", "blockquote",
        "h1", "h2", "h3", "h4", "h5", "h6", "table", "thead", "tbody", "tr", "th", "td", "hr",
    }

    def _md_safe_filter(text):
        _md.reset()
        html = _md.convert(text or "")
        return Markup(bleach.clean(
            html,
            tags=_notice_tags,
            attributes={"a": ["href", "title"]},
            protocols={"http", "https", "mailto"},
            strip=True,
        ))

    app.jinja_env.filters["markdown"] = _md_filter
    app.jinja_env.filters["markdown_safe"] = _md_safe_filter
    app.jinja_env.filters["compact_number"] = compact_number

    # Sync models from yaml on every serving startup. group_rules is never read from
    # config.yaml: auto-join rules are database rows managed on each group's
    # Rules tab.
    if yaml_data.get("group_rules"):
        print("WARNING: config.yaml group_rules is not supported — auto-join rules are managed "
              "in the database (each group's Rules tab); remove the section from config.yaml "
              "and recreate any rules you still want in the UI.",
              file=sys.stderr)
    from lumen.commands import sync_models_from_yaml
    from lumen.extensions import db

    non_serving_cli = _loaded_by_non_serving_cli()
    primed = False
    with app.app_context():
        # Only a serving process syncs. A CLI command never serves, `flask init-db`
        # syncs itself (and must record its own "init-db" audit rows, which a
        # startup sync committed first would leave it nothing to record), and
        # `flask db upgrade` may still be on a schema older than the models.
        if not non_serving_cli:
            try:
                sync_models_from_yaml(yaml_data, "startup")
            except Exception as e:
                # A failed flush leaves the session in pending-rollback state; roll
                # it back so the metrics priming below gets a usable session instead
                # of dying with PendingRollbackError and masking this error.
                db.session.rollback()
                print(f"WARNING: Could not sync models from yaml: {_startup_db_hint(e)}",
                      file=sys.stderr)
            _warn_if_request_logs_has_retention(app)
            _log_timescale_health(app)
            try:
                # Prime the metrics snapshot synchronously: without it every rolling
                # restart serves an empty snapshot for a whole refresh interval, and
                # a fleet mid-restart mixes primed and unprimed workers. Once primed,
                # the refresher waits one interval before its first pass instead of
                # repeating this and the TimescaleDB check above straight away.
                from lumen.services.metrics_snapshot import refresh_snapshot
                refresh_snapshot()
                primed = True
            except Exception as e:
                print(f"WARNING: Could not prime the metrics snapshot: {_startup_db_hint(e)}",
                      file=sys.stderr)

    # Start background threads once per serving process.
    # - Werkzeug dev server: double-imports the app; only run in the child (WERKZEUG_RUN_MAIN=true).
    # - Uvicorn: asgi.py calls create_app() once and a2wsgi serves requests from a
    #   thread pool (wsgiWorkers sizes that pool, not a process count), so there is
    #   one set of these threads per container.
    # - BACKGROUND_WORKER=false opts out entirely. It exists for the test suite and
    #   for one-off `python -c` scripts, which have no click context for
    #   _loaded_by_non_serving_cli to detect. Do not set it on a serving replica:
    #   the config watcher keeps this process's app.config in sync with config.yaml,
    #   so that pod would stop picking up config changes. Every replica runs these
    #   workers: on PostgreSQL the coin refill takes an advisory lock, so only one
    #   replica refills at a time and the others skip that pass; health probes
    #   converge on the same result.
    if os.environ.get("WERKZEUG_RUN_MAIN") is not None:
        _run_background = os.environ.get("WERKZEUG_RUN_MAIN") == "true"
    else:
        _run_background = os.environ.get("BACKGROUND_WORKER", "true") != "false"

    # A CLI command loads the app too, but never serves; see
    # _loaded_by_non_serving_cli for why the workers must stay off there.
    if _run_background and non_serving_cli:
        _run_background = False

    if _run_background:
        from lumen.services.health import start_health_checker
        start_health_checker(app)

        from lumen.services.token_refill import start_coin_refiller
        start_coin_refiller(app)

        from lumen.services.config_watcher import start_config_watcher
        start_config_watcher(app, config_yaml_path)

        from lumen.blueprints.oauth.routes import start_auth_request_janitor
        start_auth_request_janitor(app)

        from lumen.services.key_expiry import start_key_expirer
        start_key_expirer(app)

        # Shared work whose result lands in the database, so it belongs behind
        # this guard; a no-op until the stats cutover.
        from lumen.services.stats_fold import start_fold_thread
        start_fold_thread(app)

    # Deliberately outside the guard above: BACKGROUND_WORKER=false keeps extra
    # workers from duplicating *shared* work, but the snapshot is per-process
    # in-memory state, so skipping it would leave that worker serving an empty
    # /metrics forever. Started regardless of api.prometheus.enabled too — it is
    # the application's own cache of its own state, not a Prometheus feature.
    if not non_serving_cli:
        from lumen.services.metrics_snapshot import start_snapshot_refresher
        start_snapshot_refresher(app, primed=primed)

        # Imported only when enabled: the OTLP exporter is slow to import.
        # The reloader's watcher would report as one more instance that never
        # serves a request.
        if _run_background and otel_enabled(app) and not _in_reloader_watcher():
            from lumen.services.otel_export import start_otel_exporter
            start_otel_exporter(app)

    return app

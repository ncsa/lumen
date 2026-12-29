"""``api.opentelemetry`` settings, kept apart from the exporter.

Importing the OTLP exporter costs every process startup, so the app factory
reads these settings first and imports :mod:`lumen.services.otel_export` only
when export is enabled.
"""
import math
import threading

DEFAULT_INTERVAL = 30


def otel_config(yaml_data) -> dict:
    """The ``api.opentelemetry`` mapping, or ``{}`` when absent or malformed."""
    api = yaml_data.get("api") if isinstance(yaml_data, dict) else None
    cfg = api.get("opentelemetry") if isinstance(api, dict) else None
    return cfg if isinstance(cfg, dict) else {}


def otel_enabled_from_yaml(yaml_data) -> bool:
    cfg = otel_config(yaml_data)
    endpoint = cfg.get("endpoint")
    return cfg.get("enabled") is True and isinstance(endpoint, str) and bool(endpoint.strip())


def otel_enabled(app) -> bool:
    return otel_enabled_from_yaml(app.config["YAML_DATA"])


def valid_interval(interval) -> bool:
    """An export interval in seconds that ``Event.wait`` accepts, at least 1."""
    if isinstance(interval, bool) or not isinstance(interval, (int, float)):
        return False
    try:
        return math.isfinite(interval) and 1 <= interval <= threading.TIMEOUT_MAX
    except OverflowError:  # an int too large to compare with TIMEOUT_MAX as a float
        return False


def otel_config_errors(data) -> list[str]:
    """Errors in ``api.opentelemetry`` for a config about to be written to disk."""
    cfg = otel_config(data)
    if "interval_seconds" in cfg and not valid_interval(cfg["interval_seconds"]):
        return ["api.opentelemetry.interval_seconds must be a number of seconds, at least 1"]
    return []


def normalize_otel_config(yaml_data, log) -> dict:
    """Keep invalid settings from starting an exporter or breaking the worker's wait."""
    cfg = otel_config(yaml_data)
    if not cfg:
        return yaml_data

    updated = dict(cfg)
    if not isinstance(cfg.get("enabled", False), bool):
        log.error("api.opentelemetry.enabled must be a boolean; disabling OpenTelemetry.")
        updated["enabled"] = False
    elif cfg.get("enabled") and not otel_enabled_from_yaml(yaml_data):
        log.error("api.opentelemetry.endpoint is not set or blank; disabling OpenTelemetry.")
        updated["enabled"] = False

    if not valid_interval(cfg.get("interval_seconds", DEFAULT_INTERVAL)):
        log.warning("api.opentelemetry.interval_seconds is invalid; using %s", DEFAULT_INTERVAL)
        updated["interval_seconds"] = DEFAULT_INTERVAL

    if not isinstance(cfg.get("headers", {}), dict):
        log.warning("api.opentelemetry.headers is not a mapping; ignoring it")
        updated["headers"] = {}

    return {**yaml_data, "api": {**yaml_data["api"], "opentelemetry": updated}}

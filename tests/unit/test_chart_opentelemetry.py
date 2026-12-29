"""The Helm chart writes the api.opentelemetry settings into config.yaml.

Renders the chart with `helm template`; the helm check (skip locally, fail in CI)
lives in test_chart_migration, whose helpers this module reuses.
"""
import yaml

from tests.unit.test_chart_migration import _render


def _otel(extra=None):
    docs = _render(extra)
    config = yaml.safe_load(docs[("Secret", "rel-lumen-config")]["stringData"]["config.yaml"])
    return config["api"]["opentelemetry"]


def test_defaults_disable_export():
    assert _otel() == {"enabled": False, "interval_seconds": 30}


def test_enabled_endpoint_and_headers_render():
    rendered = _otel({
        "api.opentelemetry.enabled": "true",
        "api.opentelemetry.endpoint": "http://otel-collector:4318/v1/metrics",
        "api.opentelemetry.intervalSeconds": "15",
        "api.opentelemetry.headers.Authorization": "Bearer-secret",
    })
    assert rendered["enabled"] is True
    assert rendered["endpoint"] == "http://otel-collector:4318/v1/metrics"
    assert rendered["interval_seconds"] == 15
    assert rendered["headers"]["Authorization"] == "Bearer-secret"

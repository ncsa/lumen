"""Optional OTLP/HTTP export alongside the existing Prometheus scrape."""
import logging
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, HTTPServer
from queue import Queue
from unittest.mock import Mock

import pytest
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
from opentelemetry.sdk.metrics.export import AggregationTemporality, MetricExportResult
from opentelemetry.sdk.resources import Resource
from prometheus_client import REGISTRY, CollectorRegistry, Counter, Gauge, Histogram, Info

from lumen.services import otel_export
from tests.unit.test_create_app_startup import _base_config, _build


def test_default_config_does_not_enable_export(app):
    assert not otel_export.otel_enabled(app)
    assert otel_export.start_otel_exporter(app) is None


@pytest.mark.parametrize("settings", [{}, {"endpoint": None}, {"endpoint": ""}, {"endpoint": "   "}, {"endpoint": 4318}])
def test_enabled_without_endpoint_is_disabled(tmp_path, monkeypatch, caplog, settings):
    data = _base_config()
    data["api"] = {"opentelemetry": {"enabled": True, **settings}}
    with caplog.at_level(logging.ERROR):
        built = _build(tmp_path, monkeypatch, data)
    assert "api.opentelemetry.endpoint is not set" in caplog.text
    assert built.config["YAML_DATA"]["api"]["opentelemetry"]["enabled"] is False
    assert not otel_export.otel_enabled(built)


@pytest.mark.parametrize("enabled", ["false", "true", 1, False])
def test_export_requires_boolean_true(tmp_path, monkeypatch, enabled):
    data = _base_config()
    data["api"] = {"opentelemetry": {"enabled": enabled, "endpoint": "http://127.0.0.1:4318"}}
    built = _build(tmp_path, monkeypatch, data)
    assert not otel_export.otel_enabled(built)
    assert built.config["YAML_DATA"]["api"]["opentelemetry"]["enabled"] is False


@pytest.mark.parametrize("interval", [0, -1, None, True, "soon", float("nan"), float("inf"), threading.TIMEOUT_MAX + 1, pytest.param(10**400, id="overflow")])
def test_invalid_interval_falls_back(caplog, interval):
    data = {"api": {"opentelemetry": {"interval_seconds": interval}}}
    updated = otel_export.normalize_otel_config(data, logging.getLogger("test"))
    assert updated["api"]["opentelemetry"]["interval_seconds"] == 30
    assert "interval_seconds is invalid" in caplog.text


def test_non_mapping_headers_are_ignored(caplog):
    data = {"api": {"opentelemetry": {"headers": "Authorization"}}}
    updated = otel_export.normalize_otel_config(data, logging.getLogger("test"))
    assert updated["api"]["opentelemetry"]["headers"] == {}
    assert "headers is not a mapping" in caplog.text


@pytest.mark.parametrize(("url", "expected"), [
    ("http://collector:4318", "http://collector:4318/v1/metrics"),
    ("http://collector:4318/?tenant=a", "http://collector:4318/v1/metrics?tenant=a"),
    ("https://example.org/custom", "https://example.org/custom"),
    ("https://example.org/v1/metrics?tenant=a", "https://example.org/v1/metrics?tenant=a"),
])
def test_endpoint_only_defaults_the_path_for_a_bare_origin(url, expected):
    assert otel_export._endpoint(url) == expected


def test_families_convert_counter_gauge_and_histogram():
    registry = CollectorRegistry()
    Counter("requests_total", "reqs", ["method"], registry=registry).labels("GET").inc(3)
    Gauge("users", "users", ["status"], registry=registry).labels("active").set(2)
    Info("build", "metadata", registry=registry).info({"version": "1"})
    hist = Histogram("latency_seconds", "lat", ["path"], registry=registry, buckets=(0.1, 0.5, 1.0))
    for value in (0.2, 0.3, 1.5):
        hist.labels("/x").observe(value)
    hist.labels("/y").observe(0.02)

    payload = otel_export.families_to_metrics_data(registry.collect(), Resource.create())
    metrics = {m.name: m.data for m in payload.resource_metrics[0].scope_metrics[0].metrics}
    assert set(metrics) == {"requests_total", "users", "latency_seconds"}
    counter = metrics["requests_total"]
    assert counter.is_monotonic and counter.aggregation_temporality == AggregationTemporality.CUMULATIVE
    point, = counter.data_points
    assert point.value == 3 and point.attributes == {"method": "GET"}
    assert 0 < point.start_time_unix_nano <= point.time_unix_nano
    gauge, = metrics["users"].data_points
    assert gauge.value == 2 and gauge.attributes == {"status": "active"}
    points = {p.attributes["path"]: p for p in metrics["latency_seconds"].data_points}
    assert points["/x"].count == 3
    assert points["/x"].sum == pytest.approx(2)
    assert list(points["/x"].explicit_bounds) == [0.1, 0.5, 1.0]
    assert list(points["/x"].bucket_counts) == [0, 2, 0, 1]
    assert list(points["/y"].bucket_counts) == [1, 0, 0, 0]


@pytest.fixture
def collector():
    """Capture the real exporter's protobuf requests on a loopback-only receiver."""
    posts = Queue()

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            posts.put((self.path, self.headers, body))
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/x-protobuf")
            self.end_headers()

    with HTTPServer(("127.0.0.1", 0), Receiver) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.05,))
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", posts
        finally:
            otel_export.stop_otel_exporter()
            server.shutdown()
            thread.join()


def _point(metric, kind, labels):
    for point in getattr(metric, kind).data_points:
        if {kv.key: kv.value.string_value for kv in point.attributes} == labels:
            return point
    pytest.fail(f"No {metric.name} point with labels {labels}")


@pytest.mark.parametrize("prometheus", [True, False])
def test_worker_posts_http_metrics_with_or_without_scraping(tmp_path, monkeypatch, collector, prometheus):
    origin, posts = collector
    path = "/v1/metrics?tenant=test"
    data = _base_config()
    data["api"] = {
        "prometheus": {"enabled": prometheus, "token": "scrape-test"},
        "opentelemetry": {
            "enabled": True, "endpoint": origin + path, "interval_seconds": 1,
            "headers": {"X-Tenant": "test"},
        },
    }
    built = _build(tmp_path, monkeypatch, data)
    built.testing = True
    client = built.test_client()
    posts.get(timeout=5)  # The initial batch precedes our request.
    labels = {"method": "GET", "path_template": "/healthz"}
    status_labels = {**labels, "status": str(HTTPStatus.OK.value)}
    count = REGISTRY.get_sample_value("lumen_http_requests_total", status_labels) or 0
    observations = REGISTRY.get_sample_value("lumen_http_request_duration_seconds_count", labels) or 0
    with client.get("/healthz") as response:
        assert response.status_code == HTTPStatus.OK
    target, headers, body = posts.get(timeout=5)
    assert target == path
    assert headers["Content-Type"] == "application/x-protobuf"
    assert headers["X-Tenant"] == "test"
    resource, = ExportMetricsServiceRequest.FromString(body).resource_metrics
    attrs = {kv.key: kv.value.string_value for kv in resource.resource.attributes}
    assert attrs["service.name"] == "lumen"
    assert attrs["service.instance.id"]
    metrics = {m.name: m for m in resource.scope_metrics[0].metrics}
    assert "lumen_metrics_snapshot_age_seconds" in metrics
    counter = _point(metrics["lumen_http_requests_total"], "sum", status_labels)
    assert counter.as_double == count + 1
    hist = _point(metrics["lumen_http_request_duration_seconds"], "histogram", labels)
    assert hist.count == sum(hist.bucket_counts) == observations + 1

    with client.get("/metrics") as response:
        assert response.status_code == (HTTPStatus.UNAUTHORIZED if prometheus else HTTPStatus.NOT_FOUND)
    with client.get("/metrics", headers={"Authorization": "Bearer scrape-test"}) as response:
        assert response.status_code == (HTTPStatus.OK if prometheus else HTTPStatus.NOT_FOUND)
        if prometheus:
            assert "lumen_http_requests_total" in response.get_data(as_text=True)


def test_exporter_initialization_error_does_not_prevent_startup(tmp_path, monkeypatch, caplog):
    data = _base_config()
    data["api"] = {"opentelemetry": {"enabled": True, "endpoint": "http://collector:4318"}}
    monkeypatch.setattr(otel_export, "OTLPMetricExporter", Mock(side_effect=ValueError("bad settings")))
    built = _build(tmp_path, monkeypatch, data)
    built.testing = True
    with built.test_client().get("/healthz") as response:
        assert response.status_code == HTTPStatus.OK
    assert "Could not start OpenTelemetry metrics export" in caplog.text


def test_worker_recovers_from_collector_errors(app, monkeypatch, caplog):
    sent = threading.Event()
    exporter = Mock()

    def send(payload):
        if exporter.export.call_count == 1:
            raise RuntimeError("collector down")
        if exporter.export.call_count == 2:
            return MetricExportResult.FAILURE
        sent.set()
        return MetricExportResult.SUCCESS

    exporter.export.side_effect = send
    monkeypatch.setattr(otel_export, "OTLPMetricExporter", lambda **kwargs: exporter)
    monkeypatch.setitem(app.config, "YAML_DATA", {"api": {"opentelemetry": {
        "enabled": True, "endpoint": "http://localhost:4318", "interval_seconds": 1,
    }}})
    thread = otel_export.start_otel_exporter(app)
    try:
        assert sent.wait(5)
    finally:
        otel_export.stop_otel_exporter()
    assert not thread.is_alive()
    assert "collector down" in caplog.text
    assert caplog.text.count("OpenTelemetry metrics export failed") == 2
    exporter.shutdown.assert_called_once()

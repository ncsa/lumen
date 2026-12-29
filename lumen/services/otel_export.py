"""Optional OTLP/HTTP export of Lumen's existing Prometheus metrics."""
import logging
import os
import socket
import threading
from urllib.parse import urlsplit

from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.sdk.metrics.export import (
    AggregationTemporality,
    Histogram,
    HistogramDataPoint,
    Metric,
    MetricExportResult,
    MetricsData,
    NumberDataPoint,
    ResourceMetrics,
    ScopeMetrics,
    Sum,
)
from opentelemetry.sdk.metrics.export import Gauge as OTelGauge
from opentelemetry.sdk.resources import SERVICE_INSTANCE_ID, SERVICE_NAME, Resource
from opentelemetry.sdk.util.instrumentation import InstrumentationScope
from prometheus_client import REGISTRY

from lumen.timeutils import as_utc_aware, utcnow

logger = logging.getLogger(__name__)

_exporters: list[tuple[threading.Event, threading.Thread, OTLPMetricExporter]] = []
_SCOPE = InstrumentationScope("lumen", "")
_DEFAULT_INTERVAL = 30


def _unix_nano() -> int:
    return int(as_utc_aware(utcnow()).timestamp() * 1_000_000_000)


_START_TIME_NS = _unix_nano()


def _config(yaml_data) -> dict:
    api = yaml_data.get("api") if isinstance(yaml_data, dict) else None
    cfg = api.get("opentelemetry") if isinstance(api, dict) else None
    return cfg if isinstance(cfg, dict) else {}


def otel_enabled_from_yaml(yaml_data) -> bool:
    cfg = _config(yaml_data)
    endpoint = cfg.get("endpoint")
    return cfg.get("enabled") is True and isinstance(endpoint, str) and bool(endpoint.strip())


def otel_enabled(app) -> bool:
    return otel_enabled_from_yaml(app.config["YAML_DATA"])


def normalize_otel_config(yaml_data, log) -> dict:
    """Keep invalid settings from starting an exporter or breaking the worker's wait."""
    cfg = _config(yaml_data)
    if not cfg:
        return yaml_data

    updated = dict(cfg)
    if not isinstance(cfg.get("enabled", False), bool):
        log.error("api.opentelemetry.enabled must be a boolean; disabling OpenTelemetry.")
        updated["enabled"] = False
    elif cfg.get("enabled") and not otel_enabled_from_yaml(yaml_data):
        log.error("api.opentelemetry.endpoint is not set or blank; disabling OpenTelemetry.")
        updated["enabled"] = False

    interval = cfg.get("interval_seconds", _DEFAULT_INTERVAL)
    try:
        seconds = float(interval)
    except (TypeError, ValueError, OverflowError):
        seconds = 0
    # A bounded comparison also rejects NaN and infinity.
    if isinstance(interval, bool) or not 1 <= seconds <= threading.TIMEOUT_MAX:
        log.warning("api.opentelemetry.interval_seconds is invalid; using %s", _DEFAULT_INTERVAL)
        updated["interval_seconds"] = _DEFAULT_INTERVAL

    if not isinstance(cfg.get("headers", {}), dict):
        log.warning("api.opentelemetry.headers is not a mapping; ignoring it")
        updated["headers"] = {}

    return {**yaml_data, "api": {**yaml_data["api"], "opentelemetry": updated}}


def _endpoint(url: str) -> str:
    """Use the configured signal URL verbatim, defaulting only an empty path."""
    url = url.strip()
    parts = urlsplit(url)
    if parts.path in ("", "/"):
        return parts._replace(path="/v1/metrics").geturl()
    return url


def _histogram_points(family, now_ns):
    """Convert cumulative Prometheus buckets to OTLP counts per interval."""
    grouped = {}
    for sample in family.samples:
        if sample.name.endswith("_created"):
            continue
        labels = dict(sample.labels)
        le = labels.pop("le", None)
        key = tuple(sorted(labels.items()))
        item = grouped.setdefault(key, {"buckets": [], "sum": 0.0})
        if le is not None:
            item["buckets"].append((float(le), int(sample.value)))
        elif sample.name.endswith("_sum"):
            item["sum"] = float(sample.value)

    points = []
    for labels, item in grouped.items():
        # Prometheus emits ordered buckets ending in +Inf. Its value is the
        # total count, and OTLP leaves that final upper bound implicit.
        bounds, counts = [], []
        previous = 0
        for bound, cumulative in item["buckets"]:
            bounds.append(bound)
            counts.append(cumulative - previous)
            previous = cumulative
        points.append(HistogramDataPoint(
            attributes=dict(labels), start_time_unix_nano=_START_TIME_NS, time_unix_nano=now_ns,
            count=previous, sum=item["sum"], bucket_counts=counts, explicit_bounds=bounds[:-1],
            min=None, max=None,
        ))
    return points


def families_to_metrics_data(families, resource) -> MetricsData:
    """Convert one snapshot of the two registries into a cumulative OTLP batch."""
    now_ns = _unix_nano()
    metrics = []
    for family in families:
        name = family.name
        if family.type == "histogram":
            points = _histogram_points(family, now_ns)
            data = Histogram(data_points=points, aggregation_temporality=AggregationTemporality.CUMULATIVE)
        elif family.type in ("counter", "gauge", "untyped"):
            samples = [s for s in family.samples if not s.name.endswith("_created")]
            if not samples:
                continue
            points = [
                NumberDataPoint(
                    attributes=sample.labels, start_time_unix_nano=_START_TIME_NS,
                    time_unix_nano=now_ns, value=float(sample.value),
                )
                for sample in samples
            ]
            if family.type == "counter":
                name = samples[0].name  # Preserve the Prometheus _total suffix.
                data = Sum(data_points=points, aggregation_temporality=AggregationTemporality.CUMULATIVE, is_monotonic=True)
            else:
                data = OTelGauge(data_points=points)
        else:
            continue
        if points:
            metrics.append(Metric(name=name, description=family.documentation, unit="", data=data))

    scope = ScopeMetrics(scope=_SCOPE, metrics=metrics, schema_url="")
    return MetricsData(resource_metrics=[ResourceMetrics(resource=resource, scope_metrics=[scope], schema_url="")])


def start_otel_exporter(app):
    """Each serving worker exports its own HTTP series and the cached DB snapshot."""
    if not otel_enabled(app):
        return None

    cfg = _config(app.config["YAML_DATA"])
    interval = float(cfg.get("interval_seconds", _DEFAULT_INTERVAL))
    headers = {str(k): str(v) for k, v in cfg.get("headers", {}).items() if k and v is not None}
    attrs = {SERVICE_NAME: "lumen", SERVICE_INSTANCE_ID: f"{socket.gethostname()}:{os.getpid()}"}
    if app.config.get("APP_VERSION"):
        attrs["service.version"] = app.config["APP_VERSION"]
    try:
        resource = Resource.create(attrs)
        exporter = OTLPMetricExporter(endpoint=_endpoint(cfg["endpoint"]), headers=headers or None)
    except Exception:
        logger.exception("Could not start OpenTelemetry metrics export")
        return None

    stop = threading.Event()

    def run():
        while not stop.is_set():
            try:
                # Only the DB collector needs Flask (for pool state). Never
                # export the merged multiprocess scrape from every worker.
                with app.app_context():
                    families = list(app.config["PROMETHEUS_REGISTRY"].collect())
                families.extend(REGISTRY.collect())
                payload = families_to_metrics_data(families, resource)
                if exporter.export(payload) == MetricExportResult.FAILURE:
                    logger.warning("OpenTelemetry metrics export failed")
            except Exception:
                logger.exception("OpenTelemetry metrics export failed")
            stop.wait(interval)

    thread = threading.Thread(target=run, daemon=True, name="otel-export")
    _exporters.append((stop, thread, exporter))
    thread.start()
    return thread


def stop_otel_exporter(timeout: float = 5.0) -> None:
    """Stop all workers created by the test process's app factories."""
    exporters, _exporters[:] = list(_exporters), []
    for stop, _, exporter in exporters:
        stop.set()
        exporter.shutdown()
    for _, thread, _ in exporters:
        thread.join(timeout)

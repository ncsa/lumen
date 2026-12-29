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

from lumen.services.otel_config import DEFAULT_INTERVAL, otel_config, otel_enabled
from lumen.timeutils import as_utc_aware, utcnow

logger = logging.getLogger(__name__)

_exporters: list[tuple[threading.Event, threading.Thread]] = []
_SCOPE = InstrumentationScope("lumen", "")


def _unix_nano() -> int:
    return int(as_utc_aware(utcnow()).timestamp() * 1_000_000_000)


# Start of the cumulative series this process counts itself (its HTTP metrics).
_START_TIME_NS = _unix_nano()
# OTLP's "unknown" start time, for totals read from the database: they count
# since long before this worker booted, so stamping them with its start would
# look like a burst on every restart.
_UNKNOWN_START_NS = 0


def _endpoint(url: str) -> str:
    """Use the configured signal URL verbatim, defaulting only an empty path."""
    url = url.strip()
    parts = urlsplit(url)
    if parts.path in ("", "/"):
        return parts._replace(path="/v1/metrics").geturl()
    return url


def _histogram_points(family, start_ns, now_ns):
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
            attributes=dict(labels), start_time_unix_nano=start_ns, time_unix_nano=now_ns,
            count=previous, sum=item["sum"], bucket_counts=counts, explicit_bounds=bounds[:-1],
            min=None, max=None,
        ))
    return points


def families_to_metrics_data(families, resource, snapshot_families=()) -> MetricsData:
    """Convert one snapshot of the two registries into a cumulative OTLP batch.

    ``families`` are counted by this process since it started. ``snapshot_families``
    are database totals with no known start, so their cumulative series carry
    OTLP's unknown start time instead.
    """
    now_ns = _unix_nano()
    metrics = []
    sources = [(f, _START_TIME_NS) for f in families] + [(f, _UNKNOWN_START_NS) for f in snapshot_families]
    for family, start_ns in sources:
        name = family.name
        if family.type == "histogram":
            points = _histogram_points(family, start_ns, now_ns)
            data = Histogram(data_points=points, aggregation_temporality=AggregationTemporality.CUMULATIVE)
        elif family.type in ("counter", "gauge", "untyped"):
            samples = [s for s in family.samples if not s.name.endswith("_created")]
            if not samples:
                continue
            points = [
                NumberDataPoint(
                    attributes=sample.labels, start_time_unix_nano=start_ns,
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

    cfg = otel_config(app.config["YAML_DATA"])
    interval = float(cfg.get("interval_seconds", DEFAULT_INTERVAL))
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
        try:
            while not stop.is_set():
                try:
                    # Only the DB collector needs Flask (for pool state). Never
                    # export the merged multiprocess scrape from every worker.
                    with app.app_context():
                        snapshot = list(app.config["PROMETHEUS_REGISTRY"].collect())
                    payload = families_to_metrics_data(REGISTRY.collect(), resource, snapshot)
                    if exporter.export(payload) == MetricExportResult.FAILURE:
                        logger.warning("OpenTelemetry metrics export failed")
                except Exception:
                    logger.exception("OpenTelemetry metrics export failed")
                stop.wait(interval)
        finally:
            # The worker owns the HTTP session. A timed-out join must never
            # close it while export() is still sending a request.
            exporter.shutdown()

    thread = threading.Thread(target=run, daemon=True, name="otel-export")
    _exporters.append((stop, thread))
    thread.start()
    return thread


def stop_otel_exporter(timeout: float = 5.0) -> None:
    """Stop all workers created by the test process's app factories."""
    exporters, _exporters[:] = list(_exporters), []
    for stop, _ in exporters:
        stop.set()
    for _, thread in exporters:
        thread.join(timeout)

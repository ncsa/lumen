"""Tests for the /metrics Prometheus endpoint."""
import threading
import time
from http import HTTPStatus

from lumen.extensions import db


def _set_prometheus(app, config):
    original = app.config.get("YAML_DATA", {})
    app.config["YAML_DATA"] = {**original, "api": {**original.get("api", {}), "prometheus": config}}
    return original


def test_metrics_disabled_returns_404(client):
    resp = client.get("/metrics")
    assert resp.status_code == HTTPStatus.NOT_FOUND


def test_metrics_enabled_no_token_returns_401(app, client):
    # Startup disables prometheus when token is missing, but a config hot reload
    # replaces YAML_DATA directly without re-running that startup check, so this
    # 401 guard is reachable in production if token is cleared at runtime.
    original = _set_prometheus(app, {"enabled": True})
    try:
        resp = client.get("/metrics")
        assert resp.status_code == HTTPStatus.UNAUTHORIZED
    finally:
        app.config["YAML_DATA"] = original


def test_metrics_enabled_with_correct_token_returns_200(app, client):
    original = _set_prometheus(app, {"enabled": True, "token": "secret"})
    try:
        resp = client.get("/metrics", headers={"Authorization": "Bearer secret"})
        assert resp.status_code == HTTPStatus.OK
    finally:
        app.config["YAML_DATA"] = original


def test_metrics_enabled_with_wrong_token_returns_401(app, client):
    original = _set_prometheus(app, {"enabled": True, "token": "secret"})
    try:
        resp = client.get("/metrics", headers={"Authorization": "Bearer wrong"})
        assert resp.status_code == HTTPStatus.UNAUTHORIZED
    finally:
        app.config["YAML_DATA"] = original


def test_metrics_enabled_missing_auth_returns_401(app, client):
    original = _set_prometheus(app, {"enabled": True, "token": "secret"})
    try:
        resp = client.get("/metrics")
        assert resp.status_code == HTTPStatus.UNAUTHORIZED
    finally:
        app.config["YAML_DATA"] = original


def test_metrics_cumulative_totals_are_counters(app, client):
    # The cumulative model totals must keep their _total names but be typed as
    # counters (not gauges), so dashboards keep working after the type change.
    original = _set_prometheus(app, {"enabled": True, "token": "secret"})
    try:
        # Primed first: an unprimed snapshot deliberately emits no model series
        # at all (see test_unprimed_snapshot_emits_no_model_series).
        with app.app_context():
            from lumen.services.metrics_snapshot import refresh_snapshot
            refresh_snapshot()
        body = client.get("/metrics", headers={"Authorization": "Bearer secret"}).get_data(as_text=True)
    finally:
        app.config["YAML_DATA"] = original

    for name in (
        "lumen_model_requests_total",
        "lumen_model_input_tokens_total",
        "lumen_model_output_tokens_total",
        "lumen_model_cost_coins_total",
    ):
        assert f"# TYPE {name} counter" in body


def test_metrics_debug_requires_token(app, client):
    original = _set_prometheus(app, {"enabled": True, "token": "secret"})
    try:
        assert client.get("/metrics/debug").status_code == HTTPStatus.UNAUTHORIZED
    finally:
        app.config["YAML_DATA"] = original


def test_metrics_debug_uses_debug_token_when_configured(app, client):
    """With debug_token set, /metrics/debug rejects the scrape token and accepts debug_token;
    /metrics keeps using the scrape token."""
    original = _set_prometheus(app, {"enabled": True, "token": "secret", "debug_token": "stronger"})
    try:
        assert client.get("/metrics/debug",
                          headers={"Authorization": "Bearer secret"}).status_code == HTTPStatus.UNAUTHORIZED
        assert client.get("/metrics/debug",
                          headers={"Authorization": "Bearer stronger"}).status_code == HTTPStatus.OK
        assert client.get("/metrics",
                          headers={"Authorization": "Bearer secret"}).status_code == HTTPStatus.OK
    finally:
        app.config["YAML_DATA"] = original


def test_metrics_debug_falls_back_to_scrape_token(app, client):
    """Without debug_token, /metrics/debug accepts the scrape token as before."""
    original = _set_prometheus(app, {"enabled": True, "token": "secret"})
    try:
        assert client.get("/metrics/debug",
                          headers={"Authorization": "Bearer secret"}).status_code == HTTPStatus.OK
    finally:
        app.config["YAML_DATA"] = original


def test_metrics_debug_returns_checkouts_and_thread_dump(app, client):
    original = _set_prometheus(app, {"enabled": True, "token": "secret"})
    try:
        resp = client.get("/metrics/debug", headers={"Authorization": "Bearer secret"})
    finally:
        app.config["YAML_DATA"] = original
    assert resp.status_code == HTTPStatus.OK
    body = resp.get_data(as_text=True)
    assert "=== all DB pool checkouts ===" in body
    assert "=== thread dump ===" in body
    # The scope report cross-references checkouts against teardowns and the
    # session registry, so a capture can tell whether a leaked checkout's app
    # context ever went through teardown.
    assert "=== scope keys: checkouts vs teardowns vs session registry ===" in body
    assert "teardown(s) recorded" in body
    # The push/pop probes' catches ship in the same capture.
    assert "=== app-context anomalies" in body


def test_metrics_debug_reports_pool_status(app, client):
    """The pool's own view ships with the tracker's, so one capture can tell a
    real leaked connection from a stale tracker entry."""
    original = _set_prometheus(app, {"enabled": True, "token": "secret"})
    try:
        resp = client.get("/metrics/debug", headers={"Authorization": "Bearer secret"})
    finally:
        app.config["YAML_DATA"] = original
    body = resp.get_data(as_text=True)
    assert "=== DB pool status ===" in body
    assert "=== what retains those checkouts ===" in body
    # The test app runs on SQLite, whose pool has no queue semantics.
    assert "checked_out=" in body or "no queue semantics" in body


def test_metrics_debug_reports_deployment_facts(app, client):
    """The capture carries the static sizing context — workers x replicas, the
    wsgi thread pool, engine options and the server's max_connections — so the
    live pool numbers can be judged without hunting through configs."""
    original = _set_prometheus(app, {"enabled": True, "token": "secret"})
    try:
        resp = client.get("/metrics/debug", headers={"Authorization": "Bearer secret"})
    finally:
        app.config["YAML_DATA"] = original
    body = resp.get_data(as_text=True)
    assert "=== deployment ===" in body
    assert "worker processes:" in body
    assert "wsgi thread pool:" in body
    # The test app runs on SQLite, which has no max_connections.
    assert "postgres max_connections: n/a (sqlite)" in body


def test_metrics_exposes_stranded_pool_gauge(app, client):
    original = _set_prometheus(app, {"enabled": True, "token": "secret"})
    try:
        body = client.get("/metrics", headers={"Authorization": "Bearer secret"}).get_data(as_text=True)
    finally:
        app.config["YAML_DATA"] = original
    assert 'lumen_db_pool_connections{state="stranded"}' in body


def _count_statements_on_this_thread(engine):
    """Count SQL statements issued by the calling thread.

    Thread-scoped on purpose: the snapshot refresher is a daemon thread that
    queries on its own cadence, and its statements are exactly the ones this
    phase moved *off* the scrape path.
    """
    from sqlalchemy import event

    counted = []
    caller = threading.get_ident()

    def before_cursor_execute(conn, cursor, statement, parameters, context, executemany):
        if threading.get_ident() == caller:
            counted.append(statement)

    event.listen(engine, "before_cursor_execute", before_cursor_execute)
    return counted, lambda: event.remove(engine, "before_cursor_execute", before_cursor_execute)


def test_scraping_metrics_executes_no_sql(app, client):
    """The point of the phase: /metrics must not touch the database.

    It used to run a GROUP BY over model_stats plus two COUNT(*) over entities on
    every scrape, taking a pooled connection to do it — so it competed for the
    pool it was reporting on, and could block up to pool_timeout during exactly
    the burst it exists to describe.
    """
    with app.app_context():
        from lumen.services.metrics_snapshot import refresh_snapshot
        refresh_snapshot()
        engine = db.engine

    original = _set_prometheus(app, {"enabled": True, "token": "secret"})
    statements, unsubscribe = _count_statements_on_this_thread(engine)
    try:
        for _ in range(20):
            resp = client.get("/metrics", headers={"Authorization": "Bearer secret"})
            assert resp.status_code == HTTPStatus.OK
    finally:
        unsubscribe()
        app.config["YAML_DATA"] = original

    assert statements == []


def test_snapshot_age_is_exported_and_grows(app, client):
    original = _set_prometheus(app, {"enabled": True, "token": "secret"})
    try:
        with app.app_context():
            from lumen.services.metrics_snapshot import refresh_snapshot
            refresh_snapshot()
        first = _snapshot_age(client)
        time.sleep(0.05)
        second = _snapshot_age(client)
        with app.app_context():
            refresh_snapshot()
        after_refresh = _snapshot_age(client)
    finally:
        app.config["YAML_DATA"] = original

    # Staleness has to be visible rather than silent: the age grows while the
    # refresher is idle, and drops back when a pass lands.
    assert second > first
    assert after_refresh < second


def _snapshot_age(client) -> float:
    body = client.get("/metrics", headers={"Authorization": "Bearer secret"}).get_data(as_text=True)
    for line in body.splitlines():
        if line.startswith("lumen_metrics_snapshot_age_seconds "):
            return float(line.split()[1])
    raise AssertionError(f"lumen_metrics_snapshot_age_seconds missing from:\n{body}")


def test_unprimed_snapshot_emits_no_model_series(app, client):
    """Cold start: absent, not zero.

    absent -> present is an ordinary new series to Prometheus, whereas
    present(1e6) -> present(0) -> present(1e6) is two counter resets and a
    fabricated rate spike on every restart.
    """
    from lumen.services import metrics_snapshot

    original = _set_prometheus(app, {"enabled": True, "token": "secret"})
    saved = metrics_snapshot._snapshot
    try:
        metrics_snapshot._snapshot = metrics_snapshot._UNPRIMED
        body = client.get("/metrics", headers={"Authorization": "Bearer secret"}).get_data(as_text=True)
    finally:
        metrics_snapshot._snapshot = saved
        app.config["YAML_DATA"] = original

    assert "lumen_model_" not in body
    assert "lumen_users" not in body
    # The age gauge is still emitted while unprimed — it is precisely the signal
    # an operator alerts on for this state — as are the pool gauges.
    assert "lumen_metrics_snapshot_age_seconds " in body
    assert "lumen_db_pool_connections" in body


def test_snapshot_age_comes_from_the_collector_not_a_prometheus_gauge(app):
    """Contract (g): the age is yielded by LumenDBCollector, not exported as a
    prometheus_client Gauge.

    Under PROMETHEUS_MULTIPROC_DIR a Gauge must declare a multiprocess_mode and
    every mode is wrong for an age: livesum reports 4x the age at 4 workers,
    mostrecent reports whichever worker wrote last. Computed on the process
    serving the scrape, the age describes the same snapshot whose sample values
    are in the same response.
    """
    from prometheus_client import REGISTRY, generate_latest

    with app.app_context():
        collector_output = generate_latest(app.config["PROMETHEUS_REGISTRY"]).decode()
    default_output = generate_latest(REGISTRY).decode()

    assert "lumen_metrics_snapshot_age_seconds " in collector_output
    assert "lumen_metrics_snapshot_age_seconds" not in default_output


# --- TimescaleDB health gauges (#173) ----------------------------------------------


def _scrape(app, client):
    original = _set_prometheus(app, {"enabled": True, "token": "secret"})
    try:
        return client.get("/metrics", headers={"Authorization": "Bearer secret"}).get_data(as_text=True)
    finally:
        app.config["YAML_DATA"] = original


def _samples(body, prefix="lumen_timescaledb_"):
    """``{sample line without value: value}`` for every sample starting with *prefix*."""
    return {
        line.rsplit(" ", 1)[0]: float(line.rsplit(" ", 1)[1])
        for line in body.splitlines()
        if line.startswith(prefix)
    }


def test_no_timescale_series_before_the_first_check_or_on_sqlite(app, client):
    """The test app runs on SQLite: the refresher never publishes a check there."""
    from lumen.services import metrics_snapshot

    with app.app_context():
        assert metrics_snapshot.refresh_timescale_health() is None
    assert "lumen_timescaledb_" not in _scrape(app, client)


def test_timescale_gauges_after_a_check(app, client):
    from datetime import datetime, timedelta, timezone

    from lumen.services import metrics_snapshot
    from lumen.services.timescale_health import Aggregate, Job, TimescaleHealth

    finished = datetime.now(timezone.utc) - timedelta(minutes=10)
    health = TimescaleHealth(
        installed_version="2.26.0",
        available_version="2.27.2",
        request_logs_hypertable=True,
        aggregates=(
            Aggregate("request_counts_hourly", False, "_materialized_hypertable_3"),
            Aggregate("request_metrics_1m", True, "_materialized_hypertable_7"),
            Aggregate("request_counts_daily", False, "_materialized_hypertable_9"),
        ),
        jobs=(
            ("refresh:request_counts_hourly",
             Job(1000, "policy_refresh_continuous_aggregate", "request_counts_hourly", "Failed", 3, finished)),
            ("compression:request_logs",
             Job(1001, "policy_compression", "request_logs", "Success", 0, finished)),
            ("retention:request_metrics_1m",
             Job(1004, "policy_retention", "request_metrics_1m", None, None, None)),
            ("refresh:request_counts_daily",
             Job(1005, "policy_refresh_continuous_aggregate", "request_counts_daily", "Success", 0, finished)),
        ),
        request_logs_retention=True,
    )
    metrics_snapshot.publish_timescale_health(health)
    body = _scrape(app, client)
    samples = _samples(body)

    assert samples['lumen_timescaledb_extension_update_available{available="2.27.2",installed="2.26.0"}'] == 1
    assert samples['lumen_timescaledb_hypertable_present{table="request_logs"}'] == 1
    assert samples['lumen_timescaledb_aggregate_present{view="request_counts_hourly"}'] == 1
    assert samples['lumen_timescaledb_aggregate_present{view="request_counts_hourly_by_entity"}'] == 0
    assert samples['lumen_timescaledb_aggregate_materialized_only{view="request_counts_hourly"}'] == 0
    assert samples['lumen_timescaledb_aggregate_materialized_only{view="request_metrics_1m"}'] == 1
    assert samples['lumen_timescaledb_aggregate_present{view="request_counts_daily"}'] == 1
    assert samples['lumen_timescaledb_aggregate_materialized_only{view="request_counts_daily"}'] == 0
    # A missing aggregate has no materialized_only value to report.
    assert 'lumen_timescaledb_aggregate_materialized_only{view="request_counts_hourly_by_entity"}' not in samples

    assert samples['lumen_timescaledb_job_present{job="refresh:request_counts_hourly"}'] == 1
    assert samples['lumen_timescaledb_job_present{job="refresh:request_counts_hourly_by_entity"}'] == 0
    assert samples['lumen_timescaledb_job_present{job="compression:request_logs"}'] == 1
    assert samples['lumen_timescaledb_job_present{job="refresh:request_counts_daily"}'] == 1
    assert samples['lumen_timescaledb_job_last_run_failed{job="refresh:request_counts_daily"}'] == 0
    assert samples['lumen_timescaledb_job_failures_total{job="refresh:request_counts_daily"}'] == 0
    assert samples['lumen_timescaledb_job_last_run_failed{job="refresh:request_counts_hourly"}'] == 1
    assert samples['lumen_timescaledb_job_last_run_failed{job="compression:request_logs"}'] == 0
    assert samples['lumen_timescaledb_job_failures_total{job="refresh:request_counts_hourly"}'] == 3
    # A job that never ran yet has no stats: zero failures, no success age.
    assert samples['lumen_timescaledb_job_failures_total{job="retention:request_metrics_1m"}'] == 0
    # A missing job keeps its counter series at 0, so it never disappears and reappears.
    assert samples['lumen_timescaledb_job_failures_total{job="refresh:request_counts_hourly_by_entity"}'] == 0
    assert 'lumen_timescaledb_job_last_run_failed{job="refresh:request_counts_hourly_by_entity"}' not in samples
    assert 'lumen_timescaledb_job_last_success_age_seconds{job="retention:request_metrics_1m"}' not in samples
    age = samples['lumen_timescaledb_job_last_success_age_seconds{job="compression:request_logs"}']
    assert 590 < age < 700
    assert "# TYPE lumen_timescaledb_job_failures_total counter" in body

    assert samples["lumen_timescaledb_request_logs_retention_policy"] == 1
    assert 0 <= samples["lumen_timescaledb_health_age_seconds"] < 60


def test_timescale_gauges_for_a_failed_job_that_never_succeeded(app, client):
    """A job that ran but never succeeded is read as Failed with no success time (#417)."""
    from lumen.services import metrics_snapshot
    from lumen.services.timescale_health import Job, TimescaleHealth

    health = TimescaleHealth(
        installed_version="2.27.2",
        available_version="2.27.2",
        request_logs_hypertable=True,
        jobs=(
            ("refresh:request_counts_hourly",
             Job(1000, "policy_refresh_continuous_aggregate", "request_counts_hourly", "Failed", 1, None)),
        ),
    )
    metrics_snapshot.publish_timescale_health(health)
    samples = _samples(_scrape(app, client))

    assert samples['lumen_timescaledb_job_present{job="refresh:request_counts_hourly"}'] == 1
    assert samples['lumen_timescaledb_job_last_run_failed{job="refresh:request_counts_hourly"}'] == 1
    assert samples['lumen_timescaledb_job_failures_total{job="refresh:request_counts_hourly"}'] == 1
    # Never succeeded: there is no success time to measure an age from.
    assert 'lumen_timescaledb_job_last_success_age_seconds{job="refresh:request_counts_hourly"}' not in samples


def test_missing_extension_reports_everything_absent(app, client):
    from lumen.services import metrics_snapshot
    from lumen.services.timescale_health import EXPECTED_JOBS, TimescaleHealth

    metrics_snapshot.publish_timescale_health(
        TimescaleHealth(installed_version=None, available_version="2.27.2"),
    )
    samples = _samples(_scrape(app, client))

    # Not an update: ALTER EXTENSION cannot help an extension that is not installed.
    assert samples['lumen_timescaledb_extension_update_available{available="2.27.2",installed=""}'] == 0
    assert samples['lumen_timescaledb_hypertable_present{table="request_logs"}'] == 0
    for name in EXPECTED_JOBS:
        assert samples[f'lumen_timescaledb_job_present{{job="{name}"}}'] == 0
    assert samples["lumen_timescaledb_request_logs_retention_policy"] == 0


def test_timescale_gauges_execute_no_sql(app, client):
    from lumen.services import metrics_snapshot
    from lumen.services.timescale_health import TimescaleHealth

    metrics_snapshot.publish_timescale_health(TimescaleHealth("2.27.2", "2.27.2", True))
    with app.app_context():
        engine = db.engine
    statements, unsubscribe = _count_statements_on_this_thread(engine)
    try:
        assert "lumen_timescaledb_health_age_seconds" in _scrape(app, client)
    finally:
        unsubscribe()
    assert statements == []


def test_metrics_exports_per_model_usage_and_endpoint_health(app, client, monkeypatch):
    """A primed snapshot's usage rows and endpoint health become labelled samples."""
    from lumen.services import metrics_snapshot
    from lumen.services.metrics_snapshot import MetricsSnapshot, ModelUsage
    from lumen.timeutils import utcnow

    snapshot = MetricsSnapshot(
        primed=True,
        captured_at=time.monotonic(),
        captured_wall=utcnow(),
        model_usage={("m1", "api"): ModelUsage(requests=3, input_tokens=40, output_tokens=50, cost=1.5)},
        endpoint_health=(("m1", "http://up.example", True), ("m1", "http://down.example", False)),
        users_active=2,
        users_total=5,
    )
    monkeypatch.setattr(metrics_snapshot, "_snapshot", snapshot)
    original = _set_prometheus(app, {"enabled": True, "token": "secret"})
    try:
        body = client.get("/metrics", headers={"Authorization": "Bearer secret"}).get_data(as_text=True)
    finally:
        app.config["YAML_DATA"] = original

    assert 'lumen_model_requests_total{model="m1",source="api"} 3.0' in body
    assert 'lumen_model_input_tokens_total{model="m1",source="api"} 40.0' in body
    assert 'lumen_model_output_tokens_total{model="m1",source="api"} 50.0' in body
    assert 'lumen_model_cost_coins_total{model="m1",source="api"} 1.5' in body
    assert 'lumen_model_endpoint_healthy{endpoint_url="http://up.example",model="m1"} 1.0' in body
    assert 'lumen_model_endpoint_healthy{endpoint_url="http://down.example",model="m1"} 0.0' in body
    assert 'lumen_users{status="active"} 2.0' in body
    assert 'lumen_users{status="total"} 5.0' in body


_MP_CHILD = """
from prometheus_client import Counter
Counter("lumen_mp_route_probe", "probe counter").inc(7)
"""


def test_metrics_aggregates_the_multiprocess_dir(app, client, tmp_path, monkeypatch):
    """With PROMETHEUS_MULTIPROC_DIR set, /metrics serves what every worker wrote there."""
    import os
    import subprocess
    import sys

    # Imported before the env var is set, so this process's own metric objects
    # are not created in multiprocess mode inside tmp_path.
    import lumen.blueprints.metrics.middleware  # noqa: F401

    # A separate worker process writes its counter into the shared directory.
    subprocess.run(
        [sys.executable, "-c", _MP_CHILD],
        env={**os.environ, "PROMETHEUS_MULTIPROC_DIR": str(tmp_path)},
        check=True,
    )
    monkeypatch.setenv("PROMETHEUS_MULTIPROC_DIR", str(tmp_path))
    original = _set_prometheus(app, {"enabled": True, "token": "secret"})
    try:
        resp = client.get("/metrics", headers={"Authorization": "Bearer secret"})
    finally:
        app.config["YAML_DATA"] = original

    assert resp.status_code == HTTPStatus.OK
    body = resp.get_data(as_text=True)
    assert "lumen_mp_route_probe_total 7.0" in body
    # The DB collector is still served alongside the aggregate.
    assert "lumen_metrics_snapshot_age_seconds" in body


def _debug_body(app, client):
    original = _set_prometheus(app, {"enabled": True, "token": "secret"})
    try:
        resp = client.get("/metrics/debug", headers={"Authorization": "Bearer secret"})
    finally:
        app.config["YAML_DATA"] = original
    assert resp.status_code == HTTPStatus.OK
    return resp.get_data(as_text=True)


def test_metrics_debug_reports_an_unreachable_postgres(app, client, monkeypatch):
    """A failing max_connections query is reported in the capture, not a 500."""
    from lumen.services import db_pool

    def unreachable(uri):
        raise ConnectionRefusedError("no server")

    monkeypatch.setitem(app.config, "SQLALCHEMY_DATABASE_URI", "postgresql://u:p@db.invalid/x")
    monkeypatch.setattr(db_pool, "query_max_connections", unreachable)

    body = _debug_body(app, client)
    assert "postgres max_connections: unavailable (ConnectionRefusedError)" in body
    assert "pool budget:" not in body


def test_metrics_debug_reports_the_pool_budget(app, client, monkeypatch):
    """With max_connections known and a sized pool, the capture states the budget."""
    from lumen.services import db_pool

    monkeypatch.setitem(app.config, "SQLALCHEMY_DATABASE_URI", "postgresql://u:p@db.invalid/x")
    monkeypatch.setitem(app.config, "SQLALCHEMY_ENGINE_OPTIONS", {"pool_size": 5, "max_overflow": 2})
    monkeypatch.setitem(app.config, "POOL_TOPOLOGY", {"workers": 2, "replicas": 3})
    monkeypatch.setattr(db_pool, "query_max_connections", lambda uri: 100)

    body = _debug_body(app, client)
    assert "postgres max_connections: 100" in body
    assert "pool budget: (pool_size+max_overflow) x workers x replicas = 42 of 100" in body

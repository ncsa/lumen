"""The scheduling store: URL resolution, fail-open guard, health check, gauge and counter."""
import logging
import subprocess
import sys
import threading
from http import HTTPStatus

import pytest
import redis
from prometheus_client import REGISTRY, CollectorRegistry
from prometheus_client.multiprocess import MultiProcessCollector, mark_process_dead

from lumen.services import scheduling_store
from lumen.services.config_watcher import apply_hot_config
from lumen.services.scheduling_config import SchedulingConfig
from lumen.services.scheduling_store import (
    BACKOFF,
    KEY_PREFIX,
    SchedulingStore,
    get_scheduling_store,
    key,
    resolve_store_url,
    set_enabled,
)

LOGGER = "lumen.services.scheduling_store"


class FakeClient:
    """Stands in for redis.Redis: ``ping`` fails while ``down`` is set."""

    def __init__(self):
        self.down = False
        self.pings = 0

    def ping(self):
        self.pings += 1
        if self.down:
            raise redis.ConnectionError("Connection refused.")
        return True


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture(autouse=True)
def enabled(monkeypatch):
    monkeypatch.setattr(scheduling_store, "_enabled", True)


@pytest.fixture
def clock(monkeypatch):
    fake = FakeClock()
    monkeypatch.setattr(scheduling_store, "_clock", fake)
    return fake


@pytest.fixture
def store():
    """A store on a fake client; its state starts unreported, like a fresh process."""
    s = SchedulingStore("redis://store.invalid:6379/0")
    s._client = FakeClient()
    return s


def _up():
    return REGISTRY.get_sample_value("lumen_scheduling_store_up")


def _fallbacks(op):
    return REGISTRY.get_sample_value("lumen_scheduling_fallbacks_total", {"op": op}) or 0.0


def _all_fallbacks():
    return sum(s.value for m in REGISTRY.collect() if m.name == "lumen_scheduling_fallbacks"
               for s in m.samples if s.name.endswith("_total"))


def _records(caplog, level):
    return [r for r in caplog.records if r.name == LOGGER and r.levelno == level]


def _failing(client):
    raise redis.ConnectionError("Connection refused.")


# --- keys and URL ---------------------------------------------------------------


def test_keys_live_under_the_fixed_prefix():
    assert KEY_PREFIX == "lumen:sched:"
    assert key("queue", "llama") == "lumen:sched:queue:llama"
    assert key("usage", "k1", "llama") == "lumen:sched:usage:k1:llama"


def _config(own=None, rate_limit=None):
    return {
        "SCHEDULING": SchedulingConfig(store={"url": own}),
        "RATELIMIT_STORAGE_URI": rate_limit,
    }


@pytest.mark.parametrize("own, rate_limit, expected", [
    ("redis://own:6379/1", "redis://rl:6379/0", "redis://own:6379/1"),
    (None, "redis://rl:6379/0", "redis://rl:6379/0"),
    (None, "rediss://rl:6380/0", "rediss://rl:6380/0"),
    (None, "memory://", None),
    (None, "unix:///run/redis.sock", None),
    (None, None, None),
])
def test_url_order_is_own_url_then_redis_rate_limit_url_then_none(own, rate_limit, expected):
    assert resolve_store_url(_config(own, rate_limit)) == expected


# --- off reasons and the hot enabled flag ------------------------------------------


def test_off_reasons():
    assert SchedulingStore(None).reason == "no_url"
    assert SchedulingStore("redis://localhost:abc/0").reason == "no_client"
    set_enabled(False)
    assert SchedulingStore(None).reason == "disabled"


def test_set_enabled_flips_available_and_builds_the_client_lazily():
    s = SchedulingStore("redis://store.invalid:6379/0")
    set_enabled(False)
    assert not s.available()
    assert s.client is None
    assert s._client is None, "a disabled store must not build a client"

    set_enabled(True)
    try:
        assert s.available()
        assert isinstance(s.client, redis.Redis)
    finally:
        s._client.close()

    set_enabled(False)
    assert not s.available()
    assert s.client is None


def test_apply_hot_config_pushes_enabled_into_the_store(app, restore_config):
    with app.app_context():
        apply_hot_config(app, {"scheduling": {"enabled": False}})
        assert scheduling_store._enabled is False
        apply_hot_config(app, {})
        assert scheduling_store._enabled is True
        # A block that does not parse turns scheduling off.
        apply_hot_config(app, {"scheduling": {"enabled": "yes"}})
        assert scheduling_store._enabled is False


# --- guard -----------------------------------------------------------------------


def test_guard_returns_the_result_and_reports_up(store, clock, caplog):
    with caplog.at_level(logging.INFO, logger=LOGGER):
        assert store.guard("probe", lambda c: c.ping()) is True
    assert _up() == 1
    assert len(_records(caplog, logging.INFO)) == 1


def test_guard_on_a_failing_op_falls_back_counts_and_logs_once(store, clock, caplog):
    store.guard("probe", lambda c: c.ping())
    before = _fallbacks("enqueue")

    with caplog.at_level(logging.INFO, logger=LOGGER):
        assert store.guard("enqueue", _failing, default="fallback") == "fallback"
        clock.now += BACKOFF
        assert store.guard("enqueue", _failing) is None

    assert _fallbacks("enqueue") == before + 2
    assert _up() == 0
    errors = _records(caplog, logging.ERROR)
    assert len(errors) == 1, "ERROR once per transition, not once per failure"
    assert "unreachable" in errors[0].getMessage()


def test_backoff_skips_the_client_while_down(store, clock):
    calls = []
    store.guard("enqueue", _failing)

    assert not store.available()
    assert store.guard("enqueue", lambda c: calls.append(1), default="skipped") == "skipped"
    assert calls == []

    clock.now += BACKOFF - 0.01
    assert not store.available()
    clock.now += 0.01
    assert store.available()
    store.guard("enqueue", lambda c: calls.append(1))
    assert calls == [1]


def test_guard_on_an_off_store_neither_calls_nor_counts():
    s = SchedulingStore(None)
    before = _fallbacks("enqueue")
    assert s.guard("enqueue", _failing, default=0) == 0
    assert _fallbacks("enqueue") == before


# --- check_once (one health-loop iteration) ------------------------------------------


def test_failing_ping_sets_gauge_to_zero_without_counting(store, clock, caplog):
    store.check_once()
    assert _up() == 1
    before = _all_fallbacks()

    store._client.down = True
    with caplog.at_level(logging.INFO, logger=LOGGER):
        store.check_once()
        store.check_once()
    assert _up() == 0
    assert len(_records(caplog, logging.ERROR)) == 1
    assert _all_fallbacks() == before


def test_recovery_sets_gauge_to_one_and_logs_info_once(store, clock, caplog):
    store._client.down = True
    store.check_once()
    assert not store.available()

    store._client.down = False
    with caplog.at_level(logging.INFO, logger=LOGGER):
        store.check_once()
        store.check_once()
    assert _up() == 1
    infos = _records(caplog, logging.INFO)
    assert len(infos) == 1
    assert "recovered" in infos[0].getMessage()
    assert store.available(), "a successful ping ends the back-off"


def test_check_once_pings_even_inside_the_backoff(store, clock):
    store.guard("enqueue", _failing)
    pings = store._client.pings
    store.check_once()
    assert store._client.pings == pings + 1


def test_no_url_logs_one_error_when_enabled_and_does_not_count(caplog):
    s = SchedulingStore(None)
    before = _all_fallbacks()
    with caplog.at_level(logging.INFO, logger=LOGGER):
        s.check_once()
        s.check_once()
    assert _up() == 0
    errors = _records(caplog, logging.ERROR)
    assert len(errors) == 1
    assert "no store configured" in errors[0].getMessage()
    assert _all_fallbacks() == before


def test_disabled_logs_info_and_reads_zero(store, caplog):
    store.check_once()
    assert _up() == 1
    caplog.clear()
    set_enabled(False)
    with caplog.at_level(logging.INFO, logger=LOGGER):
        store.check_once()
    assert _up() == 0
    assert not _records(caplog, logging.ERROR)
    assert "disabled" in _records(caplog, logging.INFO)[0].getMessage()
    assert store._client.pings == 1, "a disabled store is never pinged"


def test_unbuildable_client_logs_an_error_without_the_url(caplog):
    s = SchedulingStore("redis://:hunter2@localhost:99999999/0")
    with caplog.at_level(logging.INFO, logger=LOGGER):
        s.check_once()
    errors = _records(caplog, logging.ERROR)
    assert len(errors) == 1
    assert "could not be built" in errors[0].getMessage()
    assert "hunter2" not in errors[0].getMessage()
    assert _up() == 0


# --- singleton and health thread ------------------------------------------------------


def test_without_an_app_the_store_is_off_and_not_kept(monkeypatch):
    monkeypatch.setattr(scheduling_store, "_store", None)
    monkeypatch.setattr(scheduling_store, "has_app_context", lambda: False)
    assert get_scheduling_store().reason == "no_url"
    assert scheduling_store._store is None


def test_the_singleton_is_built_once_from_the_app_config(app, monkeypatch, restore_config):
    monkeypatch.setattr(scheduling_store, "_store", None)
    app.config["SCHEDULING"] = SchedulingConfig(store={"url": "redis://own:6379/1"})
    with app.app_context():
        first = get_scheduling_store()
    app.config["SCHEDULING"] = SchedulingConfig(store={"url": "redis://other:6379/1"})
    assert get_scheduling_store(app) is first
    assert first.url == "redis://own:6379/1", "the URL is restart-only"


def test_health_thread_checks_at_once_and_stops(app, monkeypatch, caplog):
    checked = threading.Event()
    calls = []

    class Probe:
        def check_once(self):
            calls.append(1)
            checked.set()
            if len(calls) == 1:
                raise RuntimeError("boom")

    monkeypatch.setattr(scheduling_store, "_store", Probe())
    monkeypatch.setattr(scheduling_store, "HEALTH_INTERVAL", 0.01)
    try:
        with caplog.at_level(logging.ERROR, logger=LOGGER):
            t = scheduling_store.start_health_thread(app)
            assert checked.wait(5)
            for _ in range(500):
                if len(calls) >= 2:
                    break
                threading.Event().wait(0.01)
    finally:
        scheduling_store.stop_health_threads()
    assert not t.is_alive()
    assert len(calls) >= 2, "the loop survives a failed check"
    assert any("health check error" in r.getMessage() for r in caplog.records)


# --- metrics --------------------------------------------------------------------------


def test_both_metrics_are_scraped(app, client):
    original = app.config.get("YAML_DATA", {})
    app.config["YAML_DATA"] = {**original, "api": {**original.get("api", {}),
                                                   "prometheus": {"enabled": True, "token": "secret"}}}
    try:
        resp = client.get("/metrics", headers={"Authorization": "Bearer secret"})
    finally:
        app.config["YAML_DATA"] = original
    assert resp.status_code == HTTPStatus.OK
    body = resp.get_data(as_text=True)
    assert "# TYPE lumen_scheduling_store_up gauge" in body
    assert "# TYPE lumen_scheduling_fallbacks_total counter" in body


# A worker that sets the gauge and exits. prometheus_client picks its value class
# at import from PROMETHEUS_MULTIPROC_DIR, so this needs a real process.
_GAUGE_CHILD = """
import os, sys
from lumen.services import scheduling_store
scheduling_store._store_up.set(int(sys.argv[1]))
print(os.getpid())
"""


def _run_child(multiproc_dir, value):
    import os

    env = {**os.environ, "PROMETHEUS_MULTIPROC_DIR": str(multiproc_dir)}
    result = subprocess.run([sys.executable, "-c", _GAUGE_CHILD, str(value)],
                            env=env, capture_output=True, text=True, check=True)
    return int(result.stdout.strip())


def _merged_up(multiproc_dir):
    registry = CollectorRegistry()
    MultiProcessCollector(registry, path=str(multiproc_dir))
    samples = [s for m in registry.collect() if m.name == "lumen_scheduling_store_up"
               for s in m.samples]
    assert len(samples) == 1, f"one fleet number, not one series per process: {samples}"
    return samples[0].value


def test_store_up_is_one_when_any_live_worker_reaches_the_store(tmp_path):
    up_pid = _run_child(tmp_path, 1)
    _run_child(tmp_path, 0)
    assert _merged_up(tmp_path) == 1

    mark_process_dead(up_pid, str(tmp_path))
    assert _merged_up(tmp_path) == 0, "a dead worker's last 1 must not hold the gauge up"

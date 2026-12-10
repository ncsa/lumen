"""The scheduling store against a real Redis.

Set ``LUMEN_TEST_REDIS_URL`` to run these; they skip otherwise. Keys are written
under a per-test prefix and deleted afterwards, so a shared Redis is safe.
"""
import logging
import os
import uuid

import pytest
from prometheus_client import REGISTRY

from lumen.services import scheduling_store
from lumen.services.scheduling_store import SchedulingStore, key

REDIS_URL_ENV = "LUMEN_TEST_REDIS_URL"

pytestmark = pytest.mark.skipif(
    not os.environ.get(REDIS_URL_ENV),
    reason=f"{REDIS_URL_ENV} is not set; skipping Redis scheduling-store tests",
)


@pytest.fixture
def store(monkeypatch):
    monkeypatch.setattr(scheduling_store, "_enabled", True)
    s = SchedulingStore(os.environ[REDIS_URL_ENV])
    yield s
    if s._client is not None:
        s._client.close()


def test_check_once_connects_and_reads_up(store, caplog):
    with caplog.at_level(logging.INFO, logger="lumen.services.scheduling_store"):
        store.check_once()
    assert REGISTRY.get_sample_value("lumen_scheduling_store_up") == 1
    assert any("connected" in r.getMessage() for r in caplog.records)
    assert store.available()


def test_guard_round_trips_a_key(store):
    k = key("test", uuid.uuid4().hex)
    try:
        assert store.guard("test", lambda c: c.set(k, "1", ex=60)) is True
        assert store.guard("test", lambda c: c.get(k)) == "1"
    finally:
        store.client.delete(k)


def test_an_unreachable_store_reads_down_and_logs_once(monkeypatch, caplog):
    """Port 1 refuses connections, so the ping fails fast."""
    monkeypatch.setattr(scheduling_store, "_enabled", True)
    s = SchedulingStore("redis://127.0.0.1:1/0")
    try:
        with caplog.at_level(logging.INFO, logger="lumen.services.scheduling_store"):
            s.check_once()
            s.check_once()
    finally:
        s._client.close()
    assert REGISTRY.get_sample_value("lumen_scheduling_store_up") == 0
    assert len([r for r in caplog.records if r.levelno == logging.ERROR]) == 1
    assert not s.available()

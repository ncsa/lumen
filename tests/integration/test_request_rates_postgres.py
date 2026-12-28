"""Per-model request rates read from ``request_metrics_1m`` on real Timescale.

``/v1/models`` and the model detail page used to count raw ``request_logs``
rows; on PostgreSQL they now sum the real-time one-minute aggregate. Proven
here:

1. Rows for one model split across two ``source`` values are summed, and the
   windows land on the same whole-minute edges the SQLite path uses.
2. A row in the current minute shows in ``last_hour``/``last_day`` with no
   refresh — it is above the watermark, so only real-time aggregation sees it —
   and not in ``last_minute``, which is the previous whole minute only.
3. Materialising everything with ``refresh_continuous_aggregate`` changes no
   count.
4. Neither call site sums ``request_logs`` for its token windows: they read
   the aggregate. The cache-reporting flags cannot come from it — the aggregate
   has no cache columns — so they are one bounded count over the last day of
   raw logs, answered from ``model_cache`` for a health interval.
5. ``?tokens=true`` with the monitoring token sums input/output tokens from
   the aggregate over the same windows, plus ``last_month``, and carries
   those cache flags.
6. A bucket holding several requests counts each of them: the aggregate keeps
   one row per minute, model and source, so the windows sum its ``requests``
   column rather than counting its rows.

The clock is pinned to the database's ``now()`` (``request_rates._now``) so the
row ages below are exact. This module runs against ``pg_migrated_isolated`` —
a database of its own — because it refreshes the aggregate, which moves its
watermark for every later module that shares the database.
"""

import os
from datetime import timedelta, timezone
from http import HTTPStatus

import pytest
from sqlalchemy import event, exc, text

from tests.conftest import entity_uuid, no_snapshot_refresher

from .conftest import TEST_CONFIG

VIEW = "request_metrics_1m"
MONITOR = "monitor-rates-pg"


def _refresh(engine, deadline=90.0):
    """Materialise the whole view, retrying while its one-minute policy job holds it."""
    import time as _time
    end = _time.monotonic() + deadline
    while True:
        try:
            with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
                conn.execute(text(f"CALL refresh_continuous_aggregate('{VIEW}', NULL, NULL)"))
            return
        except exc.OperationalError as err:
            if "concurrent refresh" not in str(err) or _time.monotonic() > end:
                raise
            _time.sleep(1)


@pytest.fixture(scope="module")
def pg_migrated(pg_migrated_isolated):
    return pg_migrated_isolated[1]


@pytest.fixture(scope="module")
def pg_app(pg_migrated_isolated):
    """A real Flask app bound to the migrated PostgreSQL database.

    ``config.Config`` reads DATABASE_URL at class-definition time and the root
    conftest's SQLite app has already imported it, so the URI is swapped on the
    class for the duration of ``create_app`` and restored afterwards.
    """
    pg_url = pg_migrated_isolated[0]
    previous_env = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = pg_url
    os.environ["CONFIG_YAML"] = TEST_CONFIG
    os.environ["BACKGROUND_WORKER"] = "false"
    from config import Config
    previous_uri = Config.SQLALCHEMY_DATABASE_URI
    Config.SQLALCHEMY_DATABASE_URI = pg_url
    from lumen import create_app
    with pytest.MonkeyPatch.context() as mp:
        no_snapshot_refresher(mp)
        application = create_app()
    Config.SQLALCHEMY_DATABASE_URI = previous_uri
    application.config["TESTING"] = True
    application.config["WTF_CSRF_ENABLED"] = False
    application.config["YAML_DATA"] = {**application.config.get("YAML_DATA", {}),
                                       "api": {"monitoring": {"token": MONITOR}}}
    with application.app_context():
        from lumen.extensions import db
        assert db.engine.dialect.name == "postgresql", (
            f"the test app is on {db.engine.dialect.name}; every assertion below "
            "would exercise the SQLite path"
        )
    yield application
    if previous_env is None:
        os.environ.pop("DATABASE_URL", None)
    else:
        os.environ["DATABASE_URL"] = previous_env


@pytest.fixture(scope="module")
def now(pg_migrated):
    with pg_migrated.connect() as conn:
        return conn.execute(text("SELECT now()")).scalar().astimezone(timezone.utc)


@pytest.fixture(autouse=True)
def pinned_clock(monkeypatch, now):
    from lumen.services import request_rates
    monkeypatch.setattr(request_rates, "_now", lambda: now)


def _log(model_id, when, source, input_tokens=0, output_tokens=0):
    from lumen.extensions import db
    from lumen.models.request_log import RequestLog
    db.session.add(RequestLog(time=when, model_config_id=model_id, source=source,
                              input_tokens=input_tokens, output_tokens=output_tokens))


@pytest.fixture(scope="module")
def seeded(pg_app, now):
    """History only — no row in the current minute yet.

    Model ``a`` has rows in both ``api`` and ``chat`` in the previous whole
    minute, 30 minutes ago and 5 hours ago, plus one 2 days ago; model ``b``
    has one row 30 minutes ago; one row has no model. Model ``t`` carries
    token counts in both sources, from the previous whole minute to 40 days ago.
    Model ``s`` has five ``api`` rows sharing one timestamp in each of the
    previous whole minute, 30 minutes ago and 5 hours ago, so each group is one
    ``(bucket, model, source)`` row in the aggregate holding five requests.
    """
    previous_minute = now.replace(second=0, microsecond=0) - timedelta(seconds=30)
    with pg_app.app_context():
        from lumen.extensions import db
        from lumen.models.entity import Entity
        from lumen.models.model_config import ModelConfig
        a = ModelConfig(model_name="rates-a", input_cost_per_million=1, output_cost_per_million=2)
        b = ModelConfig(model_name="rates-b", input_cost_per_million=1, output_cost_per_million=2)
        t = ModelConfig(model_name="rates-t", input_cost_per_million=1, output_cost_per_million=2)
        s = ModelConfig(model_name="rates-s", input_cost_per_million=1, output_cost_per_million=2)
        user = Entity(entity_type="user", email="rates@example.com", name="Rates", initials="RA", active=True)
        db.session.add_all([a, b, t, s, user])
        db.session.flush()
        for when, source in [
            (previous_minute, "api"),
            (previous_minute, "chat"),
            (now - timedelta(minutes=30), "api"),
            (now - timedelta(minutes=30), "chat"),
            (now - timedelta(minutes=30), "chat"),
            (now - timedelta(hours=5), "api"),
            (now - timedelta(days=2), "chat"),
        ]:
            _log(a.id, when, source)
        _log(b.id, now - timedelta(minutes=30), "api")
        _log(None, previous_minute, "api")
        for when, source, inputs, outputs in [
            (previous_minute, "api", 1, 10),
            (previous_minute, "chat", 2, 20),
            (now - timedelta(minutes=30), "chat", 4, 40),
            (now - timedelta(hours=5), "api", 8, 80),
            (now - timedelta(days=2), "chat", 16, 160),
            (now - timedelta(days=40), "api", 32, 320),
        ]:
            _log(t.id, when, source, inputs, outputs)
        for when in [previous_minute, now - timedelta(minutes=30), now - timedelta(hours=5)]:
            for _ in range(5):
                _log(s.id, when, "api")
        db.session.commit()
        return {"a": a.id, "b": b.id, "t": t.id, "s": s.id, "user": user.id}


def _rates(pg_app, model_config_id=None):
    from lumen.services import request_rates
    with pg_app.app_context():
        return request_rates.rates(model_config_id)


@pytest.mark.postgres
def test_rates_sum_sources_and_honour_the_windows(pg_app, seeded):
    assert _rates(pg_app) == {
        seeded["a"]: {"last_minute": 2, "last_hour": 5, "last_day": 6},
        seeded["b"]: {"last_minute": 0, "last_hour": 1, "last_day": 1},
        seeded["t"]: {"last_minute": 2, "last_hour": 3, "last_day": 4},
        seeded["s"]: {"last_minute": 5, "last_hour": 10, "last_day": 15},
    }
    assert _rates(pg_app, seeded["b"]) == {seeded["b"]: {"last_minute": 0, "last_hour": 1, "last_day": 1}}


@pytest.mark.postgres
def test_rates_sum_requests_within_a_bucket(pg_app, seeded):
    """Five requests in one minute are five, not one.

    The aggregate holds one row per minute, model and source, so each group of
    five same-timestamp rows is a single row with ``requests = 5``. The total
    must be ``SUM(requests)``, not the number of aggregate rows.
    """
    assert _rates(pg_app, seeded["s"]) == {
        seeded["s"]: {"last_minute": 5, "last_hour": 10, "last_day": 15},
    }


@pytest.mark.postgres
def test_current_minute_counts_without_a_refresh_and_survives_one(pg_app, pg_migrated, seeded, now):
    """The current-minute row is reached only through real-time aggregation.

    History is materialised first, which moves the watermark to the start of
    the current minute; the row written afterwards sits above it.
    """
    _refresh(pg_migrated)
    with pg_app.app_context():
        from lumen.extensions import db
        _log(seeded["a"], now, "api")
        db.session.commit()

    expected = {"last_minute": 2, "last_hour": 6, "last_day": 7}
    assert _rates(pg_app, seeded["a"]) == {seeded["a"]: expected}

    _refresh(pg_migrated)
    assert _rates(pg_app, seeded["a"]) == {seeded["a"]: expected}


@pytest.mark.postgres
def test_call_sites_never_select_from_request_logs(pg_app, seeded):
    from lumen.extensions import db

    client = pg_app.test_client()
    with client.session_transaction() as sess:
        sess["entity_uuid"] = entity_uuid(pg_app, seeded["user"])
        sess["entity_name"] = "Rates"
        sess["initials"] = "RA"

    statements = []

    def _record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    with pg_app.app_context():
        engine = db.engine
    event.listen(engine, "before_cursor_execute", _record)
    try:
        auth = {"Authorization": f"Bearer {MONITOR}"}
        listed = client.get("/v1/models", headers=auth)
        assert listed.status_code == HTTPStatus.OK
        one = client.get("/v1/models/rates-a", headers=auth)
        assert one.status_code == HTTPStatus.OK
        page = client.get("/models/rates-a")
        assert page.status_code == HTTPStatus.OK
    finally:
        event.remove(engine, "before_cursor_execute", _record)

    models = {m["id"]: m["requests"] for m in listed.get_json()["data"]}
    assert models["rates-a"]["last_hour"] >= 5
    assert one.get_json()["requests"] == models["rates-a"]
    # /v1/models loads the snapshot's counts and get_model reuses them, so the
    # aggregate is read twice: once for the list and once for the detail page.
    assert sum(VIEW in st for st in statements) == 2, statements
    assert not [st for st in statements if "request_logs" in st], statements


@pytest.mark.postgres
def test_monitor_token_counts_from_the_aggregate(pg_app, seeded):
    from lumen.extensions import db
    from lumen.services import model_cache, request_rates

    inputs = {"last_minute": 3, "last_hour": 7, "last_day": 15, "last_month": 31}
    outputs = {k: v * 10 for k, v in inputs.items()}
    with pg_app.app_context():
        assert request_rates.token_windows(seeded["t"]) == {
            seeded["t"]: {"input_tokens": inputs, "output_tokens": outputs},
        }
        engine = db.engine

    statements = []

    def _record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    client = pg_app.test_client()
    auth = {"Authorization": f"Bearer {MONITOR}"}
    # Start from a cold cache, so which statements the requests run does not
    # depend on what an earlier test happened to warm.
    model_cache.clear()
    event.listen(engine, "before_cursor_execute", _record)
    try:
        listed = client.get("/v1/models?tokens=true", headers=auth)
        one = client.get("/v1/models/rates-t?tokens=true", headers=auth)
    finally:
        event.remove(engine, "before_cursor_execute", _record)

    row = {m["id"]: m for m in listed.get_json()["data"]}["rates-t"]
    assert row["input_tokens"] == inputs
    assert row["output_tokens"] == outputs
    assert "tokens" not in row
    assert {k: one.get_json()[k] for k in ("input_tokens", "output_tokens")} == {
        k: row[k] for k in ("input_tokens", "output_tokens")
    }
    # The token windows come from the aggregate. The cache flags cannot: the
    # aggregate has no cache columns, so the listing runs one bounded count over
    # the last day of raw logs. The second request shares that answer, because
    # model_cache keeps it for a health interval - it is a periodic count, not
    # a per-request scan of the hypertable.
    logs = [st for st in statements if "request_logs" in st]
    assert len(logs) == 1, logs
    assert "cached_input_tokens" in logs[0] and "cache_write_tokens" in logs[0]
    assert "GROUP BY request_logs.model_config_id" in logs[0]
    # The seeded rows report no cache counts, so this model looks like a backend
    # that reports nothing - the state the monitor warns about.
    assert row["cache_metrics"]["reads"] is False
    assert row["cache_metrics"]["writes"] is False
    assert row["cache_metrics"]["requests"] >= 1

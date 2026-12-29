
from datetime import date, datetime

import pytest
from alembic import command
from sqlalchemy import event, inspect, text

from monitor import detail, overview, probe
from monitor.db import make_engine, make_session_factory
from monitor.migrate import alembic_config, downgrade, upgrade
from monitor.models import DailyStat

TABLES = {"daily_stats", "probes", "samples"}


def _tables(url):
    engine = make_engine(url)
    try:
        return set(inspect(engine).get_table_names()) - {"alembic_version"}
    finally:
        engine.dispose()


def _check_constraints(url, table):
    engine = make_engine(url)
    try:
        return {check["name"] for check in inspect(engine).get_check_constraints(table)}
    finally:
        engine.dispose()


def _round_trip(url):
    upgrade(url)
    assert _tables(url) == TABLES
    # The models and the migrations describe the same schema.
    command.check(alembic_config(url))
    downgrade(url, "base")
    assert _tables(url) == set()
    upgrade(url)
    assert _tables(url) == TABLES


def test_sqlite_upgrade_downgrade(tmp_path):
    _round_trip(f"sqlite:///{tmp_path / 'monitor.db'}")


@pytest.mark.postgres
def test_postgres_upgrade_downgrade(postgres_url):
    try:
        _round_trip(postgres_url)
        # `command.check` does not compare CHECK constraints, so name it here.
        assert "ck_daily_stats_source" in _check_constraints(postgres_url, "daily_stats")
    finally:
        downgrade(postgres_url, "base")


def _columns(url, table):
    engine = make_engine(url)
    try:
        return {column["name"] for column in inspect(engine).get_columns(table)}
    finally:
        engine.dispose()


SPLIT_DAILY = {"input_tokens", "output_tokens", "input_tokens_covered_until", "output_tokens_covered_until"}
SPLIT_SAMPLES = {"input_tokens_last_minute", "output_tokens_last_minute"}
COMBINED_DAILY = {"tokens", "tokens_covered_until"}


def test_split_tokens_revision_swaps_the_combined_columns_for_the_split(tmp_path):
    url = f"sqlite:///{tmp_path / 'monitor.db'}"
    upgrade(url, "0002")
    engine = make_engine(url)
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO daily_stats (day, model, source, last_updated, requests, tokens, estimated, final, polls, polls_ok, healthy_sum) "
            "VALUES ('2026-10-17', 'qwen', 'lumen', '2026-10-17 05:00:00', 10, 1000, 0, 0, 0, 0, 0)"
        ))
    engine.dispose()
    upgrade(url, "0003")
    assert SPLIT_DAILY <= _columns(url, "daily_stats")
    assert SPLIT_SAMPLES <= _columns(url, "samples")
    assert not COMBINED_DAILY & _columns(url, "daily_stats")
    assert "tokens_last_minute" not in _columns(url, "samples")
    downgrade(url, "0002")
    assert not SPLIT_DAILY & _columns(url, "daily_stats")
    assert not SPLIT_SAMPLES & _columns(url, "samples")
    assert COMBINED_DAILY <= _columns(url, "daily_stats")
    assert "tokens_last_minute" in _columns(url, "samples")
    engine = make_engine(url)
    with engine.connect() as conn:
        # The other columns survive; the combined tokens come back empty.
        assert conn.execute(text("SELECT requests, tokens FROM daily_stats WHERE model = 'qwen'")).one() == (10, None)
    engine.dispose()


QUERY_INDEXES = {"daily_stats": "ix_daily_stats_model_source_day", "samples": "ix_samples_sampled_at"}


def _indexes(url, table):
    """Index name -> indexed columns."""
    engine = make_engine(url)
    try:
        return {index["name"]: index["column_names"] for index in inspect(engine).get_indexes(table)}
    finally:
        engine.dispose()


def _assert_query_indexes(url):
    upgrade(url)
    assert _indexes(url, "daily_stats")["ix_daily_stats_model_source_day"] == ["model", "source", "day"]
    assert _indexes(url, "samples")["ix_samples_sampled_at"] == ["sampled_at"]
    downgrade(url, "0006")
    for table, name in QUERY_INDEXES.items():
        assert name not in _indexes(url, table)


def test_sqlite_query_indexes_revision(tmp_path):
    _assert_query_indexes(f"sqlite:///{tmp_path / 'monitor.db'}")


@pytest.mark.postgres
def test_postgres_query_indexes_revision(postgres_url):
    try:
        _assert_query_indexes(postgres_url)
    finally:
        downgrade(postgres_url, "base")


def _query_plans(url, run):
    """`EXPLAIN QUERY PLAN` of every statement `run(session)` sends, as one text per statement."""
    engine = make_engine(url)
    statements = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        statements.append((statement, parameters))

    try:
        with make_session_factory(engine)() as session:
            event.listen(engine, "before_cursor_execute", capture)
            try:
                run(session)
            finally:
                event.remove(engine, "before_cursor_execute", capture)
            plans = []
            for statement, parameters in statements:
                rows = session.connection().exec_driver_sql("EXPLAIN QUERY PLAN " + statement, parameters).all()
                plans.append((statement, " | ".join(row[-1] for row in rows)))
            session.rollback()
        return plans
    finally:
        engine.dispose()


def test_hot_queries_use_the_query_indexes(tmp_path):
    """The dashboard's latest rows, the detail page's carried-forward price and the samples prune use the new indexes."""
    url = f"sqlite:///{tmp_path / 'monitor.db'}"
    upgrade(url)

    [(_, latest)] = _query_plans(url, lambda s: overview._latest(s, "lumen", DailyStat.input_price, ["qwen", "big"]))
    assert QUERY_INDEXES["daily_stats"] in latest, latest

    [(_, before)] = _query_plans(url, lambda s: detail._latest_before(s, "qwen", "lumen", date(2026, 10, 17)))
    assert QUERY_INDEXES["daily_stats"] in before, before

    plans = _query_plans(url, lambda s: probe.prune(s, datetime(2026, 10, 1)))
    [samples] = [plan for statement, plan in plans if "DELETE FROM samples" in statement]
    assert QUERY_INDEXES["samples"] in samples, samples

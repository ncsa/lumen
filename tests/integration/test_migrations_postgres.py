"""The migration chain, run against a real PostgreSQL + TimescaleDB.

These are the tests the SQLite suite structurally cannot be: they prove that
``request_logs`` really is a hypertable, that the continuous aggregate exists and
refreshes, and that the extension the container cannot boot without is actually
required. If someone replaces the hypertable with a plain table, at least one
test here must fail — otherwise this file is decoration.
"""

from datetime import timedelta

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from lumen.extensions import db
from tests.unit.test_migrations import _script_dir

from .conftest import migrate_db

pytestmark = pytest.mark.postgres

_COMMENT_DIFF_KINDS = {"modify_comment", "add_table_comment", "remove_table_comment"}
_COUNTER_TABLES = ("api_keys", "entity_balances", "entity_stats", "model_stats")
_ALLOWED_TIMESTAMPTZ_COLUMNS = {("request_logs", "time"), ("request_logs", "started_at")}


def test_timescaledb_extension_is_installed(pg_migrated):
    """The migration runs CREATE EXTENSION unconditionally on PostgreSQL.

    This is not a nice-to-have: the upgrade step runs ``flask db upgrade``
    before the app may start, so a database without the extension fails the
    migration and the app never starts.
    """
    with pg_migrated.connect() as conn:
        version = conn.execute(text(
            "SELECT extversion FROM pg_extension WHERE extname = 'timescaledb'"
        )).scalar()
    assert version is not None, "timescaledb extension is not installed"


def test_request_logs_is_a_hypertable(pg_migrated):
    """The gate: this fails if request_logs is ever demoted to a plain table."""
    with pg_migrated.connect() as conn:
        row = conn.execute(text(
            "SELECT hypertable_name FROM timescaledb_information.hypertables "
            "WHERE hypertable_name = 'request_logs'"
        )).scalar()
    assert row == "request_logs", (
        "request_logs is not a hypertable — the analytics queries, the chunk "
        "interval and any future retention/compression policy all depend on it"
    )


def test_request_logs_chunk_interval_is_seven_days(pg_migrated):
    with pg_migrated.connect() as conn:
        interval = conn.execute(text(
            "SELECT time_interval FROM timescaledb_information.dimensions "
            "WHERE hypertable_name = 'request_logs' AND column_name = 'time'"
        )).scalar()
    assert interval is not None and interval.days == 7, f"unexpected chunk interval: {interval!r}"


def test_continuous_aggregate_exists(pg_migrated):
    with pg_migrated.connect() as conn:
        name = conn.execute(text(
            "SELECT view_name FROM timescaledb_information.continuous_aggregates "
            "WHERE view_name = 'request_counts_hourly'"
        )).scalar()
    assert name == "request_counts_hourly"


def test_continuous_aggregate_is_real_time(pg_migrated):
    """``materialized_only`` must be false, and it is not the 2.13+ default.

    ``i9j0k1l2m3n4`` created this view without setting it, which was real-time
    on the TimescaleDB of the day and materialised-only from 2.13 onwards —
    silently, on a version upgrade, with nothing in the migration chain to say
    so. ``j4k5l6m7n8o9`` sets it explicitly; this is the assertion that keeps it
    set, and the only one that fails on the *setting* rather than on a symptom.
    """
    with pg_migrated.connect() as conn:
        materialized_only = conn.execute(text(
            "SELECT materialized_only FROM timescaledb_information.continuous_aggregates "
            "WHERE view_name = 'request_counts_hourly'"
        )).scalar()
    assert materialized_only is False, (
        "request_counts_hourly is materialised-only: every org-wide /usage chart "
        "reads it and nothing else, so they all lose the last one to two hours"
    )


def test_continuous_aggregate_reflects_inserted_rows(pg_migrated):
    """Insert, refresh, read back — including the bucket that is still open.

    The aggregate's own policy lags real time by three hours, so the
    refresh has to be explicit — the same reason ``seed_analytics.py`` calls it
    directly. The first two rows are dated well into the past so they fall
    outside the policy's ``end_offset`` window and are eligible for
    materialisation.

    **The current-bucket row is the load-bearing part.** Seeded with history
    alone, this test passes whether or not the view is real-time: the org-wide
    ``/usage`` charts could be missing the last two hours of every day and the
    assertions below would still read 2 == 2. So a third row is written into the
    *current* hour, and written **after** the refresh, which puts it provably
    above the watermark where only real-time aggregation can reach it.

    The refresh window therefore ends an hour back rather than at ``NULL``:
    ``NULL`` would materialise the open bucket and move the watermark past it,
    which is precisely what switches real-time aggregation off for that bucket
    (and, since ``pg_migrated`` is shared for the session, for every later test).
    """
    with pg_migrated.begin() as conn:
        conn.execute(text("""
            INSERT INTO request_logs (time, source, input_tokens, output_tokens, cost, duration)
            VALUES (now() - INTERVAL '3 days', 'api', 100, 200, 0.5, 1.5),
                   (now() - INTERVAL '3 days', 'api', 300, 400, 1.5, 2.5)
        """))

    # refresh_continuous_aggregate cannot run inside a transaction block. The hourly
    # view is built on request_counts_hourly_by_entity and reads its materialised
    # rows, so the child is refreshed first.
    with pg_migrated.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        for view in ("request_counts_hourly_by_entity", "request_counts_hourly"):
            conn.execute(text(
                f"CALL refresh_continuous_aggregate('{view}', "
                "now() - INTERVAL '30 days', now() - INTERVAL '1 hour')"
            ))

    # Returns the row's own timestamp so the bucket can be named exactly rather
    # than by re-reading the clock and racing an hour boundary.
    with pg_migrated.begin() as conn:
        current = conn.execute(text("""
            INSERT INTO request_logs (time, source, input_tokens, output_tokens, cost, duration)
            VALUES (now(), 'api', 700, 800, 2.5, 3.5)
            RETURNING time
        """)).scalar()

    with pg_migrated.connect() as conn:
        requests, in_tok, out_tok = conn.execute(text(
            "SELECT SUM(requests), SUM(input_tokens), SUM(output_tokens) "
            "FROM request_counts_hourly"
        )).one()
        current_requests = conn.execute(text(
            "SELECT SUM(requests) FROM request_counts_hourly "
            "WHERE bucket = time_bucket('1 hour', CAST(:t AS TIMESTAMPTZ))"
        ), {"t": current}).scalar()

    assert current_requests == 1, (
        "the request made in the current hour is invisible through the aggregate — "
        "materialized_only is true, so the org-wide /usage charts read zero for it"
    )
    assert requests == 3
    assert in_tok == 1100
    assert out_tok == 1400


def test_migration_cuts_the_stats_fold_over_automatically(pg_migrated):
    """``f5b6c7d8e9f0`` sets the cutover an hour back, with no operator step.

    Old pods bumping mid-rollout are safe: their rows carry no
    ``stats_deferred`` marker, and the fold adds only marked rows.
    """
    with pg_migrated.connect() as conn:
        rows = conn.execute(text("SELECT id, cutover_at, folded_until FROM stats_fold_state")).all()
        now = conn.execute(text("SELECT now() AT TIME ZONE 'UTC'")).scalar()
    [(row_id, cutover_at, folded_until)] = rows
    assert row_id == 1
    assert cutover_at == folded_until
    # The session's migration ran at most a few minutes before this test.
    assert now - timedelta(hours=1, minutes=30) <= cutover_at <= now - timedelta(minutes=59)


def test_models_match_migrated_schema(app, pg_migrated):
    """Whole-schema autogenerate diff between ORM models and migrated PostgreSQL.

    Catches any drift in tables, columns, types, nullability, indexes, unique
    constraints or foreign keys. Comment-prose diffs are excluded because a few
    historical columns carry slightly different comment text.
    """
    with app.app_context():
        metadata = db.metadata

    def _flatten(diffs):
        items = []
        for diff in diffs:
            if isinstance(diff, list):
                items.extend(diff)
            else:
                items.append(diff)
        return [item for item in items if item[0] not in _COMMENT_DIFF_KINDS]

    with pg_migrated.connect() as conn:
        ctx = MigrationContext.configure(
            conn,
            opts={"compare_type": True, "compare_server_default": False},
        )
        structural_diffs = _flatten(compare_metadata(ctx, metadata))
    assert structural_diffs == [], f"ORM models and migrations diverged: {structural_diffs}"


def test_counter_tables_have_hot_fillfactor(pg_migrated):
    """Counter tables use fillfactor=80 so frequent UPDATEs stay HOT."""
    with pg_migrated.connect() as conn:
        rows = dict(conn.execute(text(
            "SELECT relname, reloptions FROM pg_class "
            "WHERE relname = ANY(:names) AND relkind = 'r'"
        ), {"names": list(_COUNTER_TABLES)}).all())
    assert set(rows) == set(_COUNTER_TABLES)
    for table, opts in rows.items():
        assert opts and "fillfactor=80" in opts, f"{table} missing fillfactor=80: {opts!r}"


def test_all_timestamps_are_naive_utc_except_request_logs(pg_migrated):
    """Only request_logs's hypertable time/started_at columns may be timestamptz."""
    with pg_migrated.connect() as conn:
        aware = set(conn.execute(text(
            "SELECT table_name, column_name "
            "FROM information_schema.columns "
            "WHERE table_schema = 'public' "
            "  AND data_type = 'timestamp with time zone' "
            "  AND table_name IN ("
            "      SELECT table_name FROM information_schema.tables "
            "      WHERE table_schema = 'public' AND table_type = 'BASE TABLE'"
            "  )"
        )).all())
    assert aware == _ALLOWED_TIMESTAMPTZ_COLUMNS


def test_single_ghost_entity_constraint(pg_migrated_isolated):
    """The partial unique index permits at most one ghost entity row."""
    _, engine = pg_migrated_isolated
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM entities WHERE entity_type = 'ghost'"))
        conn.execute(text(
            "INSERT INTO entities (uuid, entity_type, name, initials, active) "
            "VALUES (gen_random_uuid(), 'ghost', 'Deleted User', 'DU', false)"
        ))
    with pytest.raises(IntegrityError, match="uq_entities_single_ghost"):
        with engine.begin() as conn:
            conn.execute(text(
                "INSERT INTO entities (uuid, entity_type, name, initials, active) "
                "VALUES (gen_random_uuid(), 'ghost', 'Ghost Two', 'G2', false)"
            ))


def test_head_migration_downgrades_and_upgrades_cleanly(pg_migrated_isolated):
    """The latest migration cleanly steps down one revision and upgrades back to head."""
    url, engine = pg_migrated_isolated
    head = _script_dir().get_current_head()
    engine.dispose()
    migrate_db(url, "downgrade", "-1")
    with engine.connect() as conn:
        assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one() != head
    engine.dispose()
    migrate_db(url, "upgrade", "head")
    with engine.connect() as conn:
        assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == head

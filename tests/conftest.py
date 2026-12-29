import copy
import gc
import os
import warnings
import weakref
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path

import pytest

from lumen.services import health as _health
from lumen.services import metrics_snapshot, model_cache, stats_cutover, stats_fold

TEST_CONFIG = str(Path(__file__).parent / "fixtures" / "test_config.yaml")
# Flask-SQLAlchemy resolves relative sqlite paths against the instance dir.
DB_PATH = Path(__file__).parent.parent / "instance" / "test_lumen.db"

# The background-worker guarantees must hold before ANY test module loads, not
# just once the session app fixture instantiates. The app fixture sets these
# env vars itself (lazily, on first `app` request), but several tests create
# their own apps with plain create_app() and no fixture request at all; if one
# of those runs first, the process would start the health loop, coin refiller,
# config watcher and friends against a non-test environment. Their passes
# commit probe results into the shared database and re-publish the
# process-wide model snapshot mid-test, which surfaces as sporadic 503/404
# failures in unrelated tests. Setting the env here, at import time, covers
# every in-process create_app regardless of fixture ordering.
os.environ["BACKGROUND_WORKER"] = "false"
os.environ["CONFIG_YAML"] = TEST_CONFIG

# Suite stand-in for the health loop. The real start_health_checker spins a
# daemon that probes every endpoint and re-publishes the process-wide model
# snapshot on a 60s schedule; a running copy races every later test's clean_db
# teardown and snapshot reads - the sporadic 404/503/audio failures. Any code
# path that calls it gets a thread that never wakes up instead. test_health.py
# tests the real function through the real_start_health_checker fixture, with
# threading replaced so no daemon runs.
def _dormant_health_checker(app):
    import threading
    def _sleep():
        threading.Event().wait()
    t = threading.Thread(target=_sleep, daemon=True)
    t.start()

_real_start_health_checker = _health.start_health_checker
_health.start_health_checker = _dormant_health_checker


_late_resource_warnings = pytest.StashKey[list]()


def _collect_resource_warnings():
    """Run the garbage collector and return the ResourceWarnings it raised."""
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", ResourceWarning)
        gc.collect()
    return [f"{w.category.__name__}: {w.message}" for w in caught if issubclass(w.category, ResourceWarning)]


@pytest.hookimpl(wrapper=True, trylast=True)
def pytest_runtestloop(session):
    """Collect right after the last test's teardown, session fixtures included.

    ``filterwarnings = ["error"]`` only covers warnings raised while a test
    runs. A connection, file or socket still open when the tests end is
    reported by the garbage collector afterwards, where pytest prints it and
    exits 0. This wrapper is innermost, so it runs before pytest-cov's, whose
    report work would otherwise trigger that collection (and which sets the
    sqlite ``unclosed database`` warning to ``default`` for the session).
    """
    try:
        return (yield)
    finally:
        session.stash[_late_resource_warnings] = _collect_resource_warnings()


def pytest_sessionfinish(session, exitstatus):
    """Fail the run on a ResourceWarning raised after the last test.

    Collects once more for anything that became garbage since the test loop
    ended. This cannot see leaks that only surface at interpreter shutdown.
    """
    leaks = session.stash.get(_late_resource_warnings, []) + _collect_resource_warnings()
    if not leaks:
        return
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    if reporter is not None:
        reporter.ensure_newline()
        reporter.write_sep("=", "ResourceWarning after the last test", red=True)
        for line in leaks:
            reporter.write_line(line)
        reporter.write_line("Find the test that opened it with PYTHONTRACEMALLOC=20 (see Warnings in AGENTS.md).")
    if session.exitstatus == pytest.ExitCode.OK:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


@pytest.fixture
def real_start_health_checker():
    """The real start_health_checker, for a test that replaces threading so no daemon runs."""
    return _real_start_health_checker


@pytest.fixture(scope="session")
def app(tmp_path_factory):
    # A database file unique to this pytest process. The teardown below drops
    # every table and deletes the file, so two pytest runs sharing one path
    # destroy each other: the second run's tests fail mid-flight with
    # "no such table: request_logs" from the autouse clean_db fixture, which
    # reads as a bug in whatever was being tested. That is not hypothetical --
    # it showed up while two agents ran different test files in this tree at the
    # same time, and it would show up again under pytest-xdist or two terminals.
    # DATABASE_URL wins over the yaml url (see config.py and create_app), so
    # setting it here is enough to isolate the run.
    db_path = tmp_path_factory.mktemp("db") / "test_lumen.db"
    os.environ.update({
        "CONFIG_YAML": TEST_CONFIG,
        "BACKGROUND_WORKER": "false",
        "DATABASE_URL": f"sqlite:///{db_path}",
    })
    from lumen import create_app
    application = create_app()
    application.config["TESTING"] = True
    application.config["WTF_CSRF_ENABLED"] = False
    # The session app would otherwise run the background metrics-snapshot
    # refresher for the whole suite. A pass lands on its own ~interval
    # schedule (between every test, at worst), and each one may publish a model
    # snapshot from a half-built or half-deleted database that the test then
    # reads - sporadic 404/503 in model and endpoint tests. Pool tests stop the
    # thread with stopped_refresher for the same reason; stop it once here.
    metrics_snapshot.stop_snapshot_refresher()
    with application.app_context():
        from lumen.extensions import db
        # Ask the engine where the file actually is instead of assuming the repo
        # root: Flask-SQLAlchemy resolves a relative sqlite path against
        # app.instance_path. Then refuse to run against the dev database — this
        # suite drops every table at teardown and deletes every row between
        # tests, so a misrouted URI destroys real data silently. That is not
        # hypothetical: `app.database_url` in the test config went unread for six
        # weeks after the key moved to `app.database.url`, and the whole suite ran
        # against instance/lumen_dev.db the entire time.
        db_file = db.engine.url.database
        assert (
            db.engine.url.get_backend_name() == "sqlite"
            and db_file
            and Path(db_file).name == "test_lumen.db"
        ), (
            f"tests are pointed at {db_file!r} (backend "
            f"{db.engine.url.get_backend_name()}), which is not the dedicated test "
            "database; this suite drops every table at teardown and deletes every "
            "row between tests, so a misrouted URI destroys real data silently"
        )
        db.create_all()
    yield application
    with application.app_context():
        from lumen.extensions import db
        db.drop_all()
        backend = db.engine.url.get_backend_name()
        # The session app is still reachable after this teardown, so nothing
        # else closes its pooled connections: they surfaced as two
        # "ResourceWarning: unclosed database" after the last test.
        db.engine.dispose()
    if backend == "sqlite":
        Path(db_file).unlink(missing_ok=True)


def no_snapshot_refresher(monkeypatch):
    """Make ``create_app`` skip the background metrics-snapshot refresher and stats fold.

    Every ``create_app`` starts a ``metrics-snapshot`` daemon thread that wakes
    on its own schedule and checks out a pooled connection. A throwaway app's
    thread outlives the test that made it, and its passes land on whatever test
    happens to be running, as phantom sessions and checkouts. Call this before
    ``create_app`` with ``monkeypatch``, or, from a module-scoped fixture, with
    the object from ``pytest.MonkeyPatch.context()``.

    The stats fold thread is skipped for the same reason, and because a pass
    landing mid-test would fold rows the test means to fold itself.
    """
    monkeypatch.setattr(metrics_snapshot, "start_snapshot_refresher", lambda app, **kwargs: None)
    monkeypatch.setattr(stats_fold, "start_fold_thread", lambda app: None)


@pytest.fixture
def stopped_refresher():
    """Leave the test's refresher the only one in the process, and stop it after.

    Stopping first matters: ``create_app`` starts a refresher for the session
    fixture's app, and ``pool.checkedout()`` is process-global, so a pass on that
    thread makes a test's pool assertion read a checkout the refresher under
    test does not own (observed as a 1-in-3 flake).

    Stopping after matters because the thread has to end deterministically.
    Throwing into it from a patched ``_sleep`` (``raise SystemExit``) also ends
    it, but pytest replaces ``threading.excepthook`` — which normally swallows
    ``SystemExit`` — so every such test reports a
    PytestUnhandledThreadExceptionWarning, and real thread failures then hide
    among the noise.
    """
    metrics_snapshot.stop_snapshot_refresher()
    yield
    metrics_snapshot.stop_snapshot_refresher()


@contextmanager
def _disposing_new_app_engines():
    """Dispose the engines of every app created inside the block.

    Nothing else disposes them, so their connections (SQLite or psycopg) stay
    open until a later garbage collection, which reports a ResourceWarning
    inside whichever test happens to be running then. Apps that existed
    before the block (the session app) keep their engines.
    """
    from lumen.extensions import db

    # Flask-SQLAlchemy keeps no public list of the apps it is bound to.
    before = weakref.WeakSet(db._app_engines.keys())
    yield
    for app, engines in list(db._app_engines.items()):
        if app not in before:
            for engine in engines.values():
                engine.dispose()


@pytest.fixture(autouse=True)
def dispose_test_app_engines():
    """Apps a test builds with create_app()."""
    with _disposing_new_app_engines():
        yield


@pytest.fixture(scope="module", autouse=True)
def dispose_module_app_engines():
    """Apps a module-scoped fixture builds, e.g. the PostgreSQL modules' ``pg_app``."""
    with _disposing_new_app_engines():
        yield


@pytest.fixture(autouse=True)
def reset_timescale_health():
    """Forget any published TimescaleDB health check after each test.

    The startup log publishes its check as the refresher's baseline, and the
    gauges on /metrics appear as soon as one is published, so a test that runs
    the startup check with a mocked PostgreSQL must not leak it into the next.
    """
    yield
    metrics_snapshot._timescale = None


@pytest.fixture(autouse=True)
def clear_model_cache():
    """Start every test with no model snapshot, so none survives from a test
    whose models and endpoints the next test's ``clean_db`` has deleted."""
    model_cache.clear()


@pytest.fixture(autouse=True)
def clear_cutover_cache():
    """Start every test with no cached ``cutover_at``, so billing reads this
    test's ``stats_fold_state`` rather than one an earlier test left behind."""
    stats_cutover.clear_cutover_cache()


@pytest.fixture(autouse=True)
def clean_db(app):
    yield
    with app.app_context():
        from lumen.extensions import db
        for table in reversed(db.metadata.sorted_tables):
            db.session.execute(table.delete())
        db.session.commit()


@pytest.fixture
def post_cutover(app):
    """Put the test after the stats cutover, so the fold owns every request it makes.

    The suite's ``create_all()`` database has no ``stats_fold_state`` row, which
    reads as "not cut over"; this inserts it with the cutover an hour back.
    ``clean_db`` deletes it again after the test.
    """
    from lumen.extensions import db
    from lumen.models.stats_fold_state import StatsFoldState
    from lumen.timeutils import utcnow
    with app.app_context():
        at = utcnow() - timedelta(hours=1)
        db.session.add(StatsFoldState(id=1, cutover_at=at, folded_until=at))
        db.session.commit()
    stats_cutover.clear_cutover_cache()


def fold(app):
    """Run one fold pass whose window covers everything billed so far."""
    from lumen.services.stats_fold import fold_lag, fold_once
    from lumen.timeutils import utcnow
    return fold_once(app, now=utcnow() + fold_lag(app) + timedelta(seconds=1))


@pytest.fixture
def restore_config(app):
    """Snapshot app.config and restore it afterward.

    apply_hot_config mutates the shared session-scoped app.config; restoring
    prevents leakage into later tests (e.g. CONFIG_EDITOR / DEV_USER).
    """
    saved = dict(app.config)
    yield
    app.config.clear()
    app.config.update(saved)


_SHARED_CONFIG_KEYS = ("YAML_DATA", "MODEL_DEFAULTS", "WTF_CSRF_ENABLED")
_MISSING = object()


@pytest.fixture(autouse=True)
def restore_shared_config(request):
    """Put back the ``app.config`` keys tests change most, after every test that uses ``app``.

    A safety net, not the fix: a test that changes shared config must still
    restore it itself (``monkeypatch.setitem(app.config, ...)``). This catches
    the ones that forget, which would otherwise leak into every later test of
    the session-scoped app. It deep-copies ``YAML_DATA``, ``MODEL_DEFAULTS``
    and ``WTF_CSRF_ENABLED`` before the test, so in-place edits to the nested
    dicts are undone too, and puts the copies back afterward (a key that was
    absent is removed again).

    The opt-in ``restore_config`` fixture is different: it saves a shallow copy
    of the whole ``app.config`` for tests that run ``apply_hot_config``. The two
    can run together; this one tears down after ``restore_config`` and so has
    the last word on these three keys.
    """
    if "app" not in request.fixturenames:
        yield
        return
    config = request.getfixturevalue("app").config
    saved = {key: copy.deepcopy(config[key]) if key in config else _MISSING for key in _SHARED_CONFIG_KEYS}
    yield
    for key, value in saved.items():
        if value is _MISSING:
            config.pop(key, None)
        else:
            config[key] = value


@pytest.fixture
def client(app):
    return app.test_client()


@pytest.fixture
def test_user(app):
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity import Entity
        entity = Entity(
            entity_type="user",
            email="testuser@example.com",
            name="Test User",
            initials="TU",
            gravatar_hash="abc123",
            active=True,
        )
        db.session.add(entity)
        db.session.commit()
        db.session.refresh(entity)
        # Capture scalar values before context closes
        return {"id": entity.id, "uuid": str(entity.uuid), "name": entity.name, "initials": entity.initials, "gravatar_hash": entity.gravatar_hash or ""}


@pytest.fixture
def auth_client(client, test_user):
    with client.session_transaction() as sess:
        sess["entity_uuid"] = test_user["uuid"]
        sess["entity_name"] = test_user["name"]
        sess["initials"] = test_user["initials"]
        sess["gravatar_hash"] = test_user["gravatar_hash"]
    return client


@pytest.fixture
def test_model(app):
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.model_config import ModelConfig
        m = ModelConfig(
            model_name="test-model",
            input_cost_per_million=1.0,
            output_cost_per_million=2.0,
        )
        db.session.add(m)
        db.session.commit()
        db.session.refresh(m)
        return {"id": m.id, "model_name": m.model_name}


@pytest.fixture
def audio_model(app, test_model):
    """test_model marked as a speech-to-text model (``input_modalities: ["audio"]``).

    The audio routes refuse any model without the marker, so every test that
    sends test_model to /v1/audio/* uses this fixture.
    """
    from lumen.extensions import db
    from lumen.models.model_config import ModelConfig
    with app.app_context():
        db.session.get(ModelConfig, test_model["id"]).input_modalities = ["audio"]
        db.session.commit()
    # Drop the snapshot rather than reload it here: the next request loads it
    # lazily, so endpoints a later fixture adds are still seen.
    model_cache.clear()
    return test_model


def set_model_owner(model_id, owner_entity_id):
    """Set (or clear) a model's owner. Call inside an app context; commits."""
    from lumen.extensions import db
    from lumen.models.model_config import ModelConfig
    db.session.get(ModelConfig, model_id).owner_entity_id = owner_entity_id
    db.session.commit()


def make_group_with_member(entity_id, name="test-group", active=True):
    """Create a group containing entity_id; returns the group id. Call inside an app context; commits."""
    from lumen.extensions import db
    from lumen.models.group import Group
    from lumen.models.group_member import GroupMember
    g = Group(name=name, active=active)
    db.session.add(g)
    db.session.flush()
    db.session.add(GroupMember(entity_id=entity_id, group_id=g.id))
    db.session.commit()
    return g.id


def entity_uuid(app, entity_id):
    """The public uuid string of the entity with this integer id, for the session cookie and URLs."""
    from lumen.extensions import db
    from lumen.models.entity import Entity
    with app.app_context():
        return str(db.session.get(Entity, entity_id).uuid)


def key_uuid(app, key_id):
    """The public uuid string of the API key with this integer id, for building key URLs."""
    from lumen.extensions import db
    from lumen.models.api_key import APIKey
    with app.app_context():
        return str(db.session.get(APIKey, key_id).uuid)


def key_by_public_id(public_id):
    """The APIKey row a route returned as JSON ``id`` (its uuid string). Call inside an app context."""
    import uuid

    from sqlalchemy import select

    from lumen.extensions import db
    from lumen.models.api_key import APIKey
    return db.session.execute(select(APIKey).where(APIKey.uuid == uuid.UUID(public_id))).scalar_one()


AUDIT_COLUMNS = ("actor_entity_id", "target", "target_ref", "key", "old_value", "new_value", "note")


def _audit_select():
    from sqlalchemy import select

    from lumen.models.audit_log import AuditLog
    return select(AuditLog).order_by(AuditLog.id)


def audit_rows():
    """Every audit_logs row as ``(actor_entity_id, target, target_ref, key, old_value, new_value, note)``, oldest first.

    Parents and children alike; see audit_tree for the grouping. Call inside an app context.
    """
    from lumen.extensions import db
    return [tuple(getattr(row, c) for c in AUDIT_COLUMNS) for row in db.session.scalars(_audit_select())]


def audit_tree():
    """Every action as ``(row, [child rows])``, oldest first, rows as in audit_rows.

    A single-row action has no children. Call inside an app context.
    """
    from lumen.extensions import db
    rows = db.session.scalars(_audit_select()).all()
    children = {}
    for row in rows:
        if row.part_of is not None:
            children.setdefault(row.part_of, []).append(tuple(getattr(row, c) for c in AUDIT_COLUMNS))
    return [(tuple(getattr(row, c) for c in AUDIT_COLUMNS), children.get(row.id, []))
            for row in rows if row.part_of is None]


def assert_no_childless_parents():
    """Fail unless every action in audit_logs is well formed.

    No row whose key is in CONTAINER_ACTIONS stands without children; a child's parent
    is never itself a child (one level); and every child shares its parent's actor and
    created_at. Call inside an app context.
    """
    from lumen.extensions import db
    from lumen.services.audit import CONTAINER_ACTIONS
    rows = {row.id: row for row in db.session.scalars(_audit_select())}
    parents = {row.part_of for row in rows.values() if row.part_of is not None}
    for row in rows.values():
        if row.part_of is None:
            assert row.key not in CONTAINER_ACTIONS or row.id in parents, f"container without children: {row.key!r}"
            continue
        parent = rows[row.part_of]
        assert parent.part_of is None, f"row {row.id} is a child of a child"
        assert (row.actor_entity_id, row.created_at) == (parent.actor_entity_id, parent.created_at), \
            f"row {row.id} differs from its parent in actor or time"


def assert_audit_free_of(*items):
    """Fail if any audit row holds the name or email of an entity in ``items``, or a string in ``items``.

    Audit rows name users only by uuid and never hold a secret: pass the test users
    (their name and email are checked) and any secret values a test used. Give them
    values that cannot occur by chance in a row. Checks the id, key, both values and
    the note. Call inside an app context.
    """
    needles = set()
    for item in items:
        values = [item] if isinstance(item, str) else [item.name, item.email]
        needles |= {v.lower() for v in values if v}
    assert needles, "nothing to look for"
    for row in audit_rows():
        text = " ".join(str(v) for v in row[2:] if v is not None).lower()
        for needle in needles:
            assert needle not in text, f"audit row holds {needle!r}: {row!r}"


def make_project(name, owner_id=None, **fields):
    """Create a project with its required owner; returns the Entity. Call inside an app context; commits.

    Every project must have an owner who is also one of its managers
    (ck_entities_project_owner, fk_entities_owner_membership). With no
    owner_id, a dedicated owner user is created for the project.
    """
    from lumen.extensions import db
    from lumen.models.entity import Entity
    from lumen.models.entity_manager import EntityManager
    if owner_id is None:
        owner = Entity(entity_type="user", email=f"owner-{name.replace(' ', '-')}@example.invalid",
                       name=f"Owner of {name}", initials="OW", active=True)
        db.session.add(owner)
        db.session.flush()
        owner_id = owner.id
    fields.setdefault("initials", name[:2].upper())
    fields.setdefault("active", True)
    project = Entity(entity_type="project", name=name, owner_entity_id=owner_id, **fields)
    db.session.add(project)
    db.session.flush()
    db.session.add(EntityManager(user_entity_id=owner_id, project_entity_id=project.id))
    db.session.commit()
    return project


@pytest.fixture
def admin_user(app):
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity import Entity
        entity = Entity(
            entity_type="user",
            email="admin@example.com",
            name="Admin User",
            initials="AU",
            gravatar_hash="def456",
            active=True,
        )
        db.session.add(entity)
        db.session.commit()
        db.session.refresh(entity)
        return {"id": entity.id, "uuid": str(entity.uuid), "name": entity.name, "initials": entity.initials, "gravatar_hash": entity.gravatar_hash or ""}


@pytest.fixture
def admin_client(client, admin_user):
    with client.session_transaction() as sess:
        sess["entity_uuid"] = admin_user["uuid"]
        sess["entity_name"] = admin_user["name"]
        sess["initials"] = admin_user["initials"]
        sess["gravatar_hash"] = admin_user["gravatar_hash"]
        sess["admin_mode"] = True
    return client


@pytest.fixture
def admin_client_no_mode(client, admin_user):
    """Admin-eligible user with admin mode off (the default after login)."""
    with client.session_transaction() as sess:
        sess["entity_uuid"] = admin_user["uuid"]
        sess["entity_name"] = admin_user["name"]
        sess["initials"] = admin_user["initials"]
        sess["gravatar_hash"] = admin_user["gravatar_hash"]
    return client


@pytest.fixture
def test_model_endpoint(app, test_model):
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.model_endpoint import ModelEndpoint
        ep = ModelEndpoint(
            model_config_id=test_model["id"],
            url="http://localhost:9999/v1",
            api_key="test-api-key-123",
            model_name="dummy",
            healthy=True,
        )
        db.session.add(ep)
        db.session.commit()
        db.session.refresh(ep)
        return {"id": ep.id, "model_config_id": ep.model_config_id, "healthy": ep.healthy}

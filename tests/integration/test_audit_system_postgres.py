"""Replicas running the key clamp or the model sync at once record each change once (#862).

Each test runs two calls on threads against one PostgreSQL database, so each has
its own session and connection. The first one is held up just after it would
have read its starting state without the lock, and the second one runs meanwhile;
with the lock the second one waits instead, and finds the work already done.
"""
import threading
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import select

from lumen import commands
from lumen.extensions import db
from lumen.models.api_key import KEY_TYPE_NORMAL, APIKey
from lumen.models.audit_log import AuditLog
from lumen.models.entity import Entity
from lumen.services import key_expiry
from lumen.timeutils import utcnow
from tests.conftest import assert_no_childless_parents

from .conftest import pg_app as make_pg_app

pytestmark = pytest.mark.postgres

# How long the first call waits for the second one to get past the same point.
# With the lock the second one never can, so the first one goes on after this.
HOLD_SECONDS = 1


@pytest.fixture(scope="module")
def pg_app(pg_migrated_isolated):
    with make_pg_app(pg_migrated_isolated[0]) as application:
        with application.app_context():
            assert db.engine.dialect.name == "postgresql", "the test app is not on PostgreSQL"
        yield application


def _first_then_second(app, call, first_reached, second_done):
    """Run ``call`` on a thread named "first", then, once it sets ``first_reached``, on one named "second"."""
    def run():
        with app.app_context():
            call()
        if threading.current_thread().name == "second":
            second_done.set()

    first = threading.Thread(target=run, name="first")
    second = threading.Thread(target=run, name="second")
    first.start()
    assert first_reached.wait(timeout=30), "the first call never got going"
    second.start()
    for thread in (first, second):
        thread.join(timeout=60)
    assert not any(thread.is_alive() for thread in (first, second)), "a call never finished"


def _rows(app, **filters):
    with app.app_context():
        assert_no_childless_parents()
        return db.session.execute(select(AuditLog).filter_by(**filters)).scalars().all()


def test_two_concurrent_clamps_shorten_and_record_a_key_once(pg_app, monkeypatch):
    """The second run reads a later time; a first run that had read its own before
    waiting would find the key still over its earlier limit and clamp it again."""
    monkeypatch.setitem(pg_app.config, "KEY_TTL", 30 * 86400)
    monkeypatch.setitem(pg_app.config, "KEY_MAX_ADMIN_TTL", 0)
    monkeypatch.setitem(pg_app.config, "KEY_MAX_MONITOR_TTL", 0)
    with pg_app.app_context():
        user = Entity(entity_type="user", email=f"{uuid.uuid4().hex[:10]}@example.invalid", name="Owner",
                      initials="OW", active=True)
        db.session.add(user)
        db.session.flush()
        key = APIKey(entity_id=user.id, name="long", key_hash=uuid.uuid4().hex.ljust(64, "0"),
                     key_type=KEY_TYPE_NORMAL, expires_at=utcnow() + timedelta(days=90))
        db.session.add(key)
        db.session.commit()
        key_uuid = str(key.uuid)

    now = utcnow()
    first_reached, second_done = threading.Event(), threading.Event()

    def clock():
        if threading.current_thread().name == "first":
            first_reached.set()
            second_done.wait(timeout=HOLD_SECONDS)
            return now
        return now + timedelta(milliseconds=50)

    monkeypatch.setattr(key_expiry, "utcnow", clock)
    _first_then_second(pg_app, key_expiry.clamp_key_expiry, first_reached, second_done)

    rows = _rows(pg_app, target="key", target_ref=key_uuid)
    assert [row.key for row in rows] == ["expires_at"]
    with pg_app.app_context():
        assert db.session.execute(select(APIKey.expires_at).where(APIKey.uuid == key.uuid)).scalar_one() == \
            now + timedelta(days=30)


def test_two_concurrent_syncs_record_a_model_change_once(pg_app, monkeypatch):
    """Two replicas starting with a changed price: the second one syncs after the
    first one committed and finds nothing left to change."""
    name = f"m-{uuid.uuid4().hex[:8]}"

    def config(price):
        return {"models": [{"name": name, "input_cost_per_million": price, "output_cost_per_million": 2,
                            "endpoints": [{"url": "http://a/v1", "api_key": "k"}]}]}

    with pg_app.app_context():
        commands.sync_models_from_yaml(config(1), "startup")

    first_reached, second_done = threading.Event(), threading.Event()
    second_snapshot = threading.Event()
    real_snapshots = commands._model_snapshots
    taken = threading.local()

    def snapshots(*args):
        result = real_snapshots(*args)
        if not getattr(taken, "before", False):
            taken.before = True
            if threading.current_thread().name == "first":
                first_reached.set()
                second_snapshot.wait(timeout=HOLD_SECONDS)
            else:
                second_snapshot.set()
        return result

    monkeypatch.setattr(commands, "_model_snapshots", snapshots)
    _first_then_second(pg_app, lambda: commands.sync_models_from_yaml(config(2.5), "startup"),
                       first_reached, second_done)

    rows = _rows(pg_app, target="model", target_ref=name, key="input_cost_per_million")
    assert [(row.old_value, row.new_value) for row in rows] == [("1", "2.5")]

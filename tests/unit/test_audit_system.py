"""Audit rows written by system jobs, config reloads and the CLI (#862).

- The startup and ``init-db`` model sync is one ``config.yaml sync`` action (note
  ``startup`` / ``init-db``) with one ``model`` child per changed field, endpoint
  and alias, and a single ``created`` child per new model.
- A watcher reload is one ``config.yaml reload`` action (note ``reload``): the
  changed config paths outside ``models``, then the model sync's children.
- The key clamp is one ``max TTL clamp`` action with an ``expires_at`` child per
  shortened key; ``reassign-model`` writes ``reassigned to``.

An action with one change is a plain row with the action's note, and one without
changes writes nothing. Endpoint keys and config secrets show only as "(changed)".
"""
import logging
from datetime import timedelta
from unittest.mock import patch

import click
import pytest
import yaml
from sqlalchemy import create_engine, select

from lumen.commands import apply_models_from_yaml, init_db_cmd, reassign_model_cmd, sync_models_from_yaml
from lumen.extensions import db
from lumen.models.api_key import KEY_TYPE_NORMAL, APIKey
from lumen.models.audit_log import AuditLog
from lumen.models.entity import Entity
from lumen.models.model_config import ModelConfig
from lumen.services import key_expiry
from lumen.services.audit import config_changes
from tests.conftest import assert_audit_free_of, assert_no_childless_parents, audit_rows, audit_tree
from tests.unit.test_commands import reassign_data  # noqa: F401 (fixture)

KEY_A = "sk-endpoint-secret-A7Q2"
KEY_B = "sk-endpoint-secret-B9X4"
SECRET = "oauth-secret-Z3K8"
DAY = 86400


def _model(name="m1", input_cost=1, url="http://a/v1", api_key=KEY_A, **extra):
    return {"name": name, "input_cost_per_million": input_cost, "output_cost_per_million": 2,
            "endpoints": [{"url": url, "api_key": api_key}], **extra}


def _tree():
    """Every action (see audit_tree), after checking the actions are well formed and hold no secret."""
    assert_no_childless_parents()
    assert_audit_free_of(KEY_A, KEY_B, SECRET)
    return audit_tree()


def _clear():
    db.session.execute(AuditLog.__table__.delete())
    db.session.commit()


def _sync(app, *models, source="reload"):
    """Sync ``models`` and return the actions it wrote, with the earlier ones cleared first."""
    with app.app_context():
        _clear()
        sync_models_from_yaml({"models": list(models)}, source)
        return _tree()


def _sync_parent(note, *children):
    return ((None, "config", None, "config.yaml sync", None, None, note), list(children))


def _child(ref, key, old=None, new=None):
    return (None, "model", ref, key, old, new, None)


# ---------------------------------------------------------------------------
# Model sync (startup, init-db)
# ---------------------------------------------------------------------------

def test_first_sync_records_each_created_model_under_one_action(app):
    assert _sync(app, _model("m1"), _model("m2"), source="startup") == [
        _sync_parent("startup", _child("m1", "created"), _child("m2", "created")),
    ]


def test_an_unchanged_sync_writes_nothing(app):
    model = _model(input_cost=0.1, aliases=["m1-latest"], description="A model", end_date="2027-01-01",
                   input_modalities=["text"], context_window=1000)
    _sync(app, model)
    assert _sync(app, model, source="startup") == []


def test_one_change_is_a_plain_row_with_the_source_as_note(app):
    _sync(app, _model("m1", input_cost=0.054335), _model("m2"))
    assert _sync(app, _model("m1", input_cost=0.056721), _model("m2"), source="init-db") == [
        ((None, "model", "m1", "input_cost_per_million", "0.054335", "0.056721", "init-db"), []),
    ]


def test_two_changes_are_one_action_with_two_children(app):
    _sync(app, _model("m1"), _model("m2"))
    assert _sync(app, _model("m1", input_cost=2.5), _model("m2", disabled=True), source="startup") == [
        _sync_parent("startup", _child("m1", "input_cost_per_million", "1", "2.5"),
                     _child("m2", "disabled", "off", "on")),
    ]


def test_endpoint_alias_and_field_changes_are_one_child_each(app):
    _sync(app, _model(aliases=["m1-old"], description="first"))
    changed = _model(url="http://b/v1", aliases=["m1-latest"], description="second", disabled=True)
    changed["endpoints"].append({"url": "http://c/v1", "api_key": KEY_B})
    ((_, children),) = _sync(app, changed)
    assert children == [
        _child("m1", "disabled", "off", "on"),
        _child("m1", "description", None, "(changed)"),
        _child("m1", "endpoints[http://b/v1].url", None, "http://b/v1"),
        _child("m1", "endpoints[http://c/v1].url", None, "http://c/v1"),
        _child("m1", "endpoints[http://a/v1].url", "http://a/v1", None),
        _child("m1", "alias", None, "m1-latest"),
        _child("m1", "alias", "m1-old", None),
    ]


def test_an_endpoint_key_change_shows_changed_never_the_key(app):
    _sync(app, _model())
    moved = _model(api_key=KEY_B)
    moved["endpoints"][0]["model"] = "upstream-name"
    assert _sync(app, moved, source="init-db") == [_sync_parent(
        "init-db",
        _child("m1", "endpoints[http://a/v1].api_key", None, "(changed)"),
        _child("m1", "endpoints[http://a/v1].model", None, "upstream-name"),
    )]


def _shared_url(*endpoints):
    """m1 with several endpoints on one URL, each ``(api_key, upstream model)``."""
    return _model(endpoints=[{"url": "http://a/v1", "api_key": key, "model": name} for key, name in endpoints])


def test_endpoints_sharing_a_url_each_record_their_model_change(app):
    _sync(app, _shared_url((KEY_A, "one"), (KEY_A, "two")))
    changed = _shared_url((KEY_A, "new-one"), (KEY_A, "new-two"))
    assert _sync(app, changed) == [_sync_parent(
        "reload",
        # A shared URL cannot name either endpoint, so they are named by position.
        _child("m1", "endpoints[0].model", "one", "new-one"),
        _child("m1", "endpoints[1].model", "two", "new-two"),
    )]
    # The same config again changes nothing and writes nothing.
    assert _sync(app, changed) == []


def test_endpoints_sharing_a_url_each_record_their_key_rotation(app):
    _sync(app, _shared_url((KEY_A, "one"), (KEY_A + "-2", "two")))
    rotated = _shared_url((KEY_B, "one"), (KEY_B + "-2", "two"))
    assert _sync(app, rotated) == [_sync_parent(
        "reload",
        _child("m1", "endpoints[0].api_key", None, "(changed)"),
        _child("m1", "endpoints[1].api_key", None, "(changed)"),
    )]
    with app.app_context():
        assert_audit_free_of(KEY_A + "-2", KEY_B + "-2")
    assert _sync(app, rotated) == []


def _interleaved(*models_and_keys):
    """m1 with endpoints A, B, A (A's URL used twice), each ``(api_key, upstream model)``."""
    urls = ["http://a/v1", "http://b/v1", "http://a/v1"]
    return _model(endpoints=[{"url": url, "api_key": key, "model": name}
                             for url, (key, name) in zip(urls, models_and_keys)])


@pytest.mark.parametrize(("changed", "keys"), [
    # Only B's upstream model: B is the second endpoint, whatever A's URL does.
    (((KEY_A, "one"), (KEY_A, "new-two"), (KEY_A + "-2", "three")), ["endpoints[1].model"]),
    # Both of A's keys rotate: the first and the third endpoint.
    (((KEY_B, "one"), (KEY_A, "two"), (KEY_B + "-2", "three")), ["endpoints[0].api_key", "endpoints[2].api_key"]),
])
def test_interleaved_endpoints_on_one_url_are_named_as_the_editor_names_them(app, changed, keys):
    before = _interleaved((KEY_A, "one"), (KEY_A, "two"), (KEY_A + "-2", "three"))
    after = _interleaved(*changed)
    editor = [key.removeprefix("models[m1].") for key in config_changes({"models": [before]}, {"models": [after]})]
    _sync(app, before)
    tree = _sync(app, after)
    synced = [row[3] for row, _ in tree] if len(keys) == 1 else [child[3] for child in tree[0][1]]
    assert synced == editor == keys
    with app.app_context():
        assert_audit_free_of(KEY_A + "-2", KEY_B + "-2")
    assert _sync(app, after) == []


def test_an_endpoint_url_with_a_query_names_its_changes_without_it(app):
    """A query (Azure's api-version, or a key) is left out of the key, which it would cut short."""
    url = f"https://host/v1?api-version=2024-06-01&key={KEY_A}"
    _sync(app, _model(url=url))
    moved = _model(url=url, api_key=KEY_B)
    moved["endpoints"][0]["model"] = "upstream-name"
    assert _sync(app, moved) == [_sync_parent(
        "reload",
        _child("m1", "endpoints[https://host/v1].api_key", None, "(changed)"),
        _child("m1", "endpoints[https://host/v1].model", None, "upstream-name"),
    )]
    assert _sync(app, _model()) == [_sync_parent(
        "reload",
        _child("m1", "endpoints[http://a/v1].url", None, "http://a/v1"),
        _child("m1", "endpoints[https://host/v1].url", None, "(cleared)"),
    )]


def test_an_endpoint_url_that_does_not_parse_never_shows_its_credential(app):
    """Without a scheme the URL cannot name the endpoint, and its value loses its credential."""
    url = f"user:{KEY_B}@host/v1?token={KEY_B}"
    _sync(app, _model())
    added = _model()
    added["endpoints"].append({"url": url, "api_key": KEY_A, "model": "one"})
    ((row, []),) = _sync(app, added)
    assert row[3] == "endpoints[1].url"
    rotated = _model()
    rotated["endpoints"].append({"url": url, "api_key": KEY_A + "-2", "model": "two"})
    assert _sync(app, rotated) == [_sync_parent(
        "reload",
        _child("m1", "endpoints[1].api_key", None, "(changed)"),
        _child("m1", "endpoints[1].model", "one", "two"),
    )]
    with app.app_context():
        assert_audit_free_of(KEY_A + "-2")


def test_a_model_removed_from_the_config_is_recorded_as_disabled(app):
    _sync(app, _model("m1"), _model("m2", url="http://b/v1"))
    assert _sync(app, _model("m1")) == [_sync_parent(
        "reload", _child("m2", "disabled", "off", "on"), _child("m2", "endpoints[http://b/v1].url", "http://b/v1", None),
    )]
    # Already disabled with no active endpoint: nothing more to record.
    assert _sync(app, _model("m1")) == []


def _aliases(app):
    with app.app_context():
        return {c.model_name: sorted(a.alias for a in c.aliases)
                for c in db.session.execute(select(ModelConfig)).scalars()}


@pytest.mark.parametrize("taker_first", [True, False])
def test_an_alias_moved_between_models_is_recorded_on_both(app, taker_first):
    """An alias moving from B to A is removed on B and added on A, in either YAML order."""
    a, b = _model("a", url="http://a/v1"), _model("b", url="http://b/v1", aliases=["latest"])
    _sync(app, a, b)
    a_new, b_new = {**a, "aliases": ["latest"]}, {**b, "aliases": []}
    models = (a_new, b_new) if taker_first else (b_new, a_new)
    ((parent, children),) = _sync(app, *models)
    assert parent[3] == "config.yaml sync"
    assert sorted(children, key=lambda r: r[2]) == [
        _child("a", "alias", None, "latest"),
        _child("b", "alias", "latest", None),
    ]
    assert _aliases(app) == {"a": ["latest"], "b": []}
    # The same config again changes nothing and writes nothing.
    assert _sync(app, *models) == []


def test_an_unknown_source_is_refused(app):
    with app.app_context(), pytest.raises(ValueError, match="unknown sync source"):
        sync_models_from_yaml({"models": []}, "cron")


def test_sync_commits_once_after_the_action(app):
    with app.app_context(), patch.object(db.session, "commit", wraps=db.session.commit) as commit:
        sync_models_from_yaml({"models": [_model("m1"), _model("m2")]}, "startup")
        assert commit.call_count == 1
    with app.app_context():
        db.session.rollback()
        assert len(audit_rows()) == 3
        assert {c.model_name for c in db.session.execute(select(ModelConfig)).scalars()} == {"m1", "m2"}


def test_apply_models_only_flushes(app):
    """apply_models_from_yaml leaves committing to its caller: a rollback undoes it."""
    from lumen.services.audit import audit_action
    with app.app_context():
        with audit_action("config", "config.yaml sync") as parent:
            apply_models_from_yaml({"models": [_model()]}, parent)
        assert db.session.execute(select(ModelConfig)).scalar_one().model_name == "m1"
        db.session.rollback()
        assert db.session.execute(select(ModelConfig)).first() is None
        assert audit_rows() == []


def test_a_failed_sync_writes_no_rows(app):
    with app.app_context():
        with patch("lumen.commands._deactivate_removed_models", side_effect=RuntimeError("db down")), \
             pytest.raises(RuntimeError):
            sync_models_from_yaml({"models": [_model()]}, "reload")
        db.session.rollback()
        assert audit_rows() == []


def test_init_db_records_its_source(app, restore_config):
    app.config["YAML_DATA"] = {"models": [_model("cli-model")]}
    result = app.test_cli_runner().invoke(init_db_cmd)
    assert result.exit_code == 0, result.output
    with app.app_context():
        assert _tree() == [((None, "model", "cli-model", "created", None, None, "init-db"), [])]


def test_flask_init_db_on_a_fresh_app_records_init_db(tmp_path, monkeypatch):
    """Through create_app as `flask init-db` runs it: loading the app syncs nothing, so
    the command's own sync finds the changes and records them with its note."""
    from tests.unit.test_create_app_startup import _base_config, _build

    data = {**_base_config(), "models": [_model("cli-model"), _model("cli-model-2")]}
    # The schema exists before the app loads, so a startup sync would succeed. Made
    # with an engine of its own: a throwaway app's failed startup sync would leave a
    # connection behind in its error's traceback.
    engine = create_engine(f"sqlite:///{tmp_path / 'startup.db'}")
    db.metadata.create_all(engine)
    engine.dispose()
    monkeypatch.setenv("FLASK_RUN_FROM_CLI", "true")
    with click.Context(click.Command("init-db"), info_name="init-db"):
        app = _build(tmp_path, monkeypatch, data)
    with app.app_context():
        assert db.session.execute(select(ModelConfig)).first() is None
        assert audit_rows() == []

        result = app.test_cli_runner().invoke(init_db_cmd)
        assert result.exit_code == 0, result.output
        assert _tree() == [_sync_parent("init-db", _child("cli-model", "created"), _child("cli-model-2", "created"))]


# ---------------------------------------------------------------------------
# Config watcher reload
# ---------------------------------------------------------------------------

def _watch(app, config_file, polls=2, sync=None):
    """Run ``_watcher`` through a reload of ``config_file`` (a changed mtime on poll 2)."""
    from tests.unit.test_config_watcher import _run_watcher
    with patch("lumen.services.config_watcher.apply_hot_config"), patch("lumen.services.config_watcher._apply_theme"):
        _run_watcher(app, config_file, polls=polls, sync=sync or apply_models_from_yaml)


def _old_config():
    return {"version": 3, "app": {"name": "Before"}, "oauth2": {"client_secret": "old-" + SECRET},
            "rate_limiting": {"chat": "60 per minute"}, "models": [_model(input_cost=0.054335)]}


@pytest.fixture
def reload_from(app, tmp_path, restore_config):
    """Start from _old_config (synced and audited away); returns ``write(new)`` for the next file."""
    old = _old_config()
    app.config["YAML_DATA"] = old
    with app.app_context():
        sync_models_from_yaml(old, "startup")
        _clear()
    config_file = tmp_path / "config.yaml"

    def write(new):
        config_file.write_text(yaml.dump(new))
        return config_file
    return write


def test_reload_is_one_action_with_config_and_model_children(app, reload_from):
    new = _old_config()
    new["rate_limiting"]["chat"] = "120 per minute"
    new["models"][0]["input_cost_per_million"] = 0.056721
    config_file = reload_from(new)
    with patch.object(db.session, "commit", wraps=db.session.commit) as commit:
        _watch(app, config_file)
    assert commit.call_count == 1
    with app.app_context():
        assert _tree() == [(
            (None, "config", None, "config.yaml reload", None, None, "reload"),
            [
                # No config / models[…] row: the model sync is the one source for models.
                (None, "config", "rate_limiting", "rate_limiting.chat", "60 per minute", "120 per minute", None),
                (None, "model", "m1", "input_cost_per_million", "0.054335", "0.056721", None),
            ],
        )]


def test_a_price_only_reload_is_a_single_row_noted_reload(app, reload_from):
    new = _old_config()
    new["models"][0]["input_cost_per_million"] = 0.056721
    _watch(app, reload_from(new))
    with app.app_context():
        assert _tree() == [((None, "model", "m1", "input_cost_per_million", "0.054335", "0.056721", "reload"), [])]


def test_a_reload_masks_secrets(app, reload_from):
    new = _old_config()
    new["oauth2"]["client_secret"] = SECRET
    _watch(app, reload_from(new))
    with app.app_context():
        assert _tree() == [((None, "config", "oauth2", "oauth2.client_secret", None, "(changed)", "reload"), [])]


def test_an_unchanged_reload_writes_nothing(app, reload_from):
    _watch(app, reload_from(_old_config()))
    with app.app_context():
        assert audit_rows() == []


def test_a_failed_reload_writes_nothing_and_its_retry_writes_once(app, reload_from, caplog):
    new = _old_config()
    new["app"]["name"] = "After"
    new["models"][0]["input_cost_per_million"] = 0.056721
    config_file = reload_from(new)
    seen_before_retry = []

    def flaky(data, parent):
        if not seen_before_retry:
            apply_models_from_yaml(data, parent)  # the sync's changes are made, then lost
            seen_before_retry.append(None)
            raise RuntimeError("db down")
        price = db.session.execute(select(ModelConfig.input_cost_per_million)).scalar_one()
        seen_before_retry[0] = (audit_rows(), str(price))
        return apply_models_from_yaml(data, parent)

    with caplog.at_level(logging.WARNING, logger="lumen.services.config_watcher"):
        _watch(app, config_file, polls=4, sync=flaky)
    assert any("sync_models_from_yaml failed" in r.getMessage() for r in caplog.records)
    assert seen_before_retry == [([], "0.054335")]
    with app.app_context():
        assert _tree() == [(
            (None, "config", None, "config.yaml reload", None, None, "reload"),
            [
                (None, "config", "app", "app.name", "Before", "After", None),
                (None, "model", "m1", "input_cost_per_million", "0.054335", "0.056721", None),
            ],
        )]


# ---------------------------------------------------------------------------
# Key clamp
# ---------------------------------------------------------------------------

def _key(name, uid, **fields):
    key = APIKey(entity_id=uid, name=name, key_hash=name.ljust(64, "0"), key_type=KEY_TYPE_NORMAL, **fields)
    db.session.add(key)
    return key


def _iso(value):
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture
def clamp_now(app, restore_config, monkeypatch):
    now = key_expiry.utcnow().replace(microsecond=0)
    monkeypatch.setattr("lumen.services.key_expiry.utcnow", lambda: now)
    app.config.update(KEY_TTL=30 * DAY, KEY_MAX_ADMIN_TTL=0, KEY_MAX_MONITOR_TTL=0)
    return now


def test_clamp_is_one_action_with_a_child_per_shortened_key(app, clamp_now, test_user):
    now = clamp_now
    long_at = now + timedelta(days=90)
    with app.app_context():
        uid = test_user["id"]
        never, long_key = _key("never", uid), _key("long", uid, expires_at=long_at)
        _key("short", uid, expires_at=now + timedelta(days=1))
        _key("revoked", uid, revoked_at=now)
        db.session.commit()
        limit = _iso(now + timedelta(days=30))

        assert key_expiry.clamp_key_expiry() == {KEY_TYPE_NORMAL: 2}
        ((parent, children),) = _tree()
        assert parent == (None, "key", None, "max TTL clamp", None, None, None)
        assert sorted(children, key=lambda r: r[2]) == sorted([
            (None, "key", str(never.uuid), "expires_at", None, limit, None),
            (None, "key", str(long_key.uuid), "expires_at", _iso(long_at), limit, None),
        ], key=lambda r: r[2])
        assert_audit_free_of(*db.session.execute(select(Entity)).scalars())

        # A second run shortens nothing and writes nothing.
        assert key_expiry.clamp_key_expiry() == {}
        assert len(audit_rows()) == 3


def test_clamp_of_a_single_key_is_a_plain_row(app, clamp_now, test_user):
    long_at = clamp_now + timedelta(days=90)
    with app.app_context():
        key = _key("long", test_user["id"], expires_at=long_at)
        db.session.commit()
        assert key_expiry.clamp_key_expiry() == {KEY_TYPE_NORMAL: 1}
        assert _tree() == [((None, "key", str(key.uuid), "expires_at", _iso(long_at),
                             _iso(clamp_now + timedelta(days=30)), None), [])]


def test_expire_keys_writes_nothing(app, test_user):
    with app.app_context():
        _key("overdue", test_user["id"], expires_at=key_expiry.utcnow() - timedelta(hours=1))
        db.session.commit()
        assert key_expiry.expire_keys() == 1
        assert audit_rows() == []


# ---------------------------------------------------------------------------
# reassign-model
# ---------------------------------------------------------------------------

def test_reassign_model_writes_its_row(app, reassign_data):  # noqa: F811
    runner = app.test_cli_runner()
    result = runner.invoke(reassign_model_cmd, ["old-model", "new-model"])
    assert result.exit_code == 0, result.output
    with app.app_context():
        assert _tree() == [((None, "model", "old-model", "reassigned to", None, "new-model", None), [])]
        assert_audit_free_of("reassign@example.com")

    # A re-run that finds nothing left to move writes nothing.
    assert runner.invoke(reassign_model_cmd, ["old-model", "new-model"]).exit_code == 0
    with app.app_context():
        assert len(audit_rows()) == 1


def test_reassign_model_records_partial_when_interrupted_after_moving_data(app, reassign_data, monkeypatch):  # noqa: F811
    from lumen import commands

    runner = app.test_cli_runner()

    # Fail after Conversation commit, before model_stats / final audit commit.
    def _boom():
        raise RuntimeError("stats lock failed")

    monkeypatch.setattr(commands, "lock_fold_state", _boom)
    result = runner.invoke(reassign_model_cmd, ["old-model", "new-model"])
    assert result.exit_code != 0
    with app.app_context():
        assert _tree() == [((None, "model", "old-model", "reassigned to", None, "new-model", "partial"), [])]
        db.session.execute(db.delete(AuditLog))
        db.session.commit()

    # Simulate PostgreSQL chunk walk failing after moving some rows.
    from contextlib import nullcontext

    monkeypatch.setattr(commands, "stats_walk_lock", lambda: nullcontext(True))
    monkeypatch.setattr(commands, "_retention_job", lambda conn: None)
    monkeypatch.setattr(commands, "_aggregates_with_column", lambda conn, col: [])
    monkeypatch.setattr(commands, "_reassign_start", lambda conn, col, fid, b: None)

    def _partial_walk(col, fid, tid, on_moved=None):
        if on_moved is not None:
            on_moved(5)
        raise SystemExit(1)

    monkeypatch.setattr(commands, "_move_request_logs", _partial_walk)
    with app.app_context():
        monkeypatch.setattr(db.engine.dialect, "name", "postgresql")
        assert runner.invoke(reassign_model_cmd, ["old-model", "new-model"]).exit_code == 1
        assert _tree() == [((None, "model", "old-model", "reassigned to", None, "new-model", "partial"), [])]
        db.session.execute(db.delete(AuditLog))
        db.session.commit()

        # Failing before any rows moved writes nothing.
        def _empty_fail(col, fid, tid, on_moved=None):
            raise SystemExit(1)

        monkeypatch.setattr(commands, "_move_request_logs", _empty_fail)
        assert runner.invoke(reassign_model_cmd, ["old-model", "new-model"]).exit_code == 1
        assert audit_rows() == []


# ---------------------------------------------------------------------------
# Maintenance commands: check-stats --fix, backfill-aggregate, upgrade
# ---------------------------------------------------------------------------

def test_check_stats_fix_records_repair_and_clean_run_writes_nothing(app, test_user, test_model):
    from lumen.commands import check_stats_cmd
    from lumen.models.request_log import RequestLog
    from lumen.models.stats_fold_state import StatsFoldState
    from lumen.timeutils import utcnow

    now = utcnow()
    with app.app_context():
        db.session.add(StatsFoldState(id=1, cutover_at=now - timedelta(hours=2), folded_until=now))
        db.session.add(RequestLog(
            time=now - timedelta(hours=1), entity_id=test_user["id"], model_config_id=test_model["id"],
            source="chat", input_tokens=10, output_tokens=5, cost=0.1, stats_deferred=True,
        ))
        db.session.commit()

    runner = app.test_cli_runner()
    # Read-only run writes nothing.
    assert runner.invoke(check_stats_cmd, []).exit_code == 1
    with app.app_context():
        assert audit_rows() == []

    # --fix repairs both model_stats and entity_stats and records one system row.
    result = runner.invoke(check_stats_cmd, ["--fix"])
    assert result.exit_code == 0, result.output
    with app.app_context():
        assert _tree() == [((None, "system", "stats", "check-stats --fix", None, "2 rows repaired", None), [])]

    # Re-running --fix with no drift writes nothing more.
    assert runner.invoke(check_stats_cmd, ["--fix"]).exit_code == 0
    with app.app_context():
        assert len(audit_rows()) == 1


def test_backfill_aggregate_records_success_force_and_partial_failure(app, monkeypatch):
    from contextlib import nullcontext
    from datetime import datetime

    from sqlalchemy.exc import DBAPIError

    from lumen import commands
    from lumen.commands import backfill_aggregate_cmd

    class _FakeConn:
        def execute(self, stmt, params=None):
            return type("R", (), {"scalar": lambda self: None})()

    monkeypatch.setattr(commands, "_autocommit_connection", lambda: nullcontext(_FakeConn()))
    monkeypatch.setattr(commands, "_continuous_aggregates", lambda conn: ["request_counts_hourly_by_entity"])
    monkeypatch.setattr(commands, "_bucket_column", lambda conn, name: "bucket")
    monkeypatch.setattr(commands, "_retention_drop_after", lambda conn: None)

    runner = app.test_cli_runner()
    with app.app_context():
        monkeypatch.setattr(db.engine.dialect, "name", "postgresql")
        # Single month
        monkeypatch.setattr(commands, "_refresh_months", lambda conn, name, start, now: ["2026-01"])
        assert runner.invoke(backfill_aggregate_cmd, ["--from", "2026-01"]).exit_code == 0
        # Multi-month with --force
        monkeypatch.setattr(commands, "_refresh_months", lambda conn, name, start, now: ["2026-01", "2026-02"])
        assert runner.invoke(backfill_aggregate_cmd, ["--from", "2026-01", "--force"]).exit_code == 0
        # Partial failure still records months already refreshed
        def _fail(conn, name, start, now):
            err = DBAPIError("CALL ...", {}, Exception("boom"))
            raise commands._RefreshFailed(datetime(2026, 3, 1), ["2026-01", "2026-02"], err)

        monkeypatch.setattr(commands, "_refresh_months", _fail)
        assert runner.invoke(backfill_aggregate_cmd, ["--from", "2026-01"]).exit_code == 1
        # Empty refresh writes nothing
        monkeypatch.setattr(commands, "_refresh_months", lambda conn, name, start, now: [])
        assert runner.invoke(backfill_aggregate_cmd, ["--from", "2026-01"]).exit_code == 0

        assert _tree() == [
            ((None, "system", "request_counts_hourly_by_entity", "backfill-aggregate", None, "2026-01", None), []),
            ((None, "system", "request_counts_hourly_by_entity", "backfill-aggregate",
              None, "2026-01 .. 2026-02 (2 months)", "force"), []),
            ((None, "system", "request_counts_hourly_by_entity", "backfill-aggregate",
              None, "2026-01 .. 2026-02 (2 months)", "partial"), []),
        ]


def test_upgrade_records_schema_and_backfill_and_noop_writes_nothing(app, monkeypatch):
    from lumen import commands
    from lumen.commands import upgrade_cmd

    runner = app.test_cli_runner()
    monkeypatch.setattr(commands, "_warn_if_timescaledb_behind", lambda: None)

    # No-op upgrade (revisions equal, no backfill) writes nothing.
    monkeypatch.setattr(commands, "_current_revisions", lambda: ("rev2",))
    monkeypatch.setattr(commands, "migrate_upgrade", lambda: None)
    monkeypatch.setattr(commands, "POST_MIGRATION_STEPS", ())
    assert runner.invoke(upgrade_cmd, []).exit_code == 0
    with app.app_context():
        assert audit_rows() == []

    # Schema-only upgrade writes one plain row.
    revs = iter([("rev1",), ("rev2",)])
    monkeypatch.setattr(commands, "_current_revisions", lambda: next(revs))
    assert runner.invoke(upgrade_cmd, []).exit_code == 0
    with app.app_context():
        assert _tree() == [((None, "system", "database", "schema", "rev1", "rev2", "upgrade"), [])]
        db.session.execute(db.delete(AuditLog))
        db.session.commit()

    # Schema upgrade + aggregate backfill writes one "upgrade" action with children.
    revs = iter([("rev1",), ("rev2",)])
    monkeypatch.setattr(commands, "_current_revisions", lambda: next(revs))
    orig_backfill = commands._backfill_missing_months

    def _fake_backfill(refreshed=None):
        if refreshed is not None:
            refreshed.append(("request_counts_hourly_by_entity", ["2026-01", "2026-02"], False))

    monkeypatch.setattr(commands, "_backfill_missing_months", _fake_backfill)
    monkeypatch.setattr(commands, "POST_MIGRATION_STEPS", (_fake_backfill,))
    assert runner.invoke(upgrade_cmd, []).exit_code == 0
    monkeypatch.setattr(commands, "_backfill_missing_months", orig_backfill)
    with app.app_context():
        assert _tree() == [
            ((None, "system", "database", "upgrade", None, None, "upgrade"), [
                (None, "system", "database", "schema", "rev1", "rev2", None),
                (None, "system", "request_counts_hourly_by_entity", "backfill-aggregate",
                 None, "2026-01 .. 2026-02 (2 months)", "upgrade"),
            ]),
        ]
        db.session.execute(db.delete(AuditLog))
        db.session.commit()

    # Partial backfill failure during upgrade still records what already ran.
    revs = iter([("rev2",), ("rev2",)])
    monkeypatch.setattr(commands, "_current_revisions", lambda: next(revs))

    def _failing_backfill(refreshed=None):
        if refreshed is not None:
            refreshed.append(("request_counts_hourly_by_entity", ["2026-01"], True))
        raise SystemExit(1)

    monkeypatch.setattr(commands, "_backfill_missing_months", _failing_backfill)
    monkeypatch.setattr(commands, "POST_MIGRATION_STEPS", (_failing_backfill,))
    assert runner.invoke(upgrade_cmd, []).exit_code == 1
    monkeypatch.setattr(commands, "_backfill_missing_months", orig_backfill)
    with app.app_context():
        assert _tree() == [
            ((None, "system", "request_counts_hourly_by_entity", "backfill-aggregate",
              None, "2026-01", "upgrade, partial"), []),
        ]


def test_system_actor_sentinel_ignores_active_request_context(app, test_user):
    from flask import g

    from lumen.services.audit import SYSTEM, record_audit

    with app.test_request_context("/"):
        g.entity = db.session.get(Entity, test_user["id"])
        record_audit(("system", "stats"), "check-stats --fix", None, "1 row repaired", actor=SYSTEM)
        db.session.commit()
    with app.app_context():
        assert _tree() == [((None, "system", "stats", "check-stats --fix", None, "1 row repaired", None), [])]

"""Audit rows written by system jobs, config changes and the CLI (#862).

The config.yaml model sync writes one system ``model`` row per model it creates or
changes, the config watcher one system ``config`` row per reload, the key clamp one
``key`` row per key it shortens and ``reassign-model`` one ``model`` row. Secrets
(endpoint keys and the config.yaml secret paths) only ever show as "(changed)", and
a run that changes nothing writes nothing.
"""
import logging
from datetime import timedelta
from unittest.mock import patch

import pytest
import yaml
from sqlalchemy import select

from lumen.commands import _deactivate_removed_models, init_db_cmd, reassign_model_cmd, sync_models_from_yaml
from lumen.extensions import db
from lumen.models.api_key import KEY_TYPE_NORMAL, APIKey
from lumen.models.audit_log import AuditLog
from lumen.models.entity import Entity
from lumen.services import key_expiry
from lumen.services.audit import config_changes, record_config_change
from lumen.timeutils import utcnow
from tests.conftest import assert_audit_free_of, audit_rows
from tests.unit.test_commands import reassign_data  # noqa: F401 (fixture)

KEY_A = "sk-endpoint-secret-A7Q2"
KEY_B = "sk-endpoint-secret-B9X4"
SECRET = "oauth-secret-Z3K8"
DAY = 86400


def _model(name="m1", input_cost=1, url="http://a/v1", api_key=KEY_A, **extra):
    return {"name": name, "input_cost_per_million": input_cost, "output_cost_per_million": 2,
            "endpoints": [{"url": url, "api_key": api_key}], **extra}


def _rows():
    """Every audit row, after checking none holds an endpoint key or a config secret."""
    assert_audit_free_of(KEY_A, KEY_B, SECRET)
    return audit_rows()


def _sync(app, *models, source="reload"):
    with app.app_context():
        sync_models_from_yaml({"models": list(models)}, source)
        return _rows()


# ---------------------------------------------------------------------------
# config_changes / record_config_change
# ---------------------------------------------------------------------------

def test_config_changes_lists_changed_leaves_as_dotted_paths():
    old = {"version": 3, "app": {"name": "A", "debug": False}, "rate_limiting": {"chat": "60/minute"}}
    new = {"version": 3, "app": {"name": "B", "debug": False}, "rate_limiting": {"chat": "120/minute"},
           "chat": {"remove": "hide"}}
    assert config_changes(old, new) == {
        "app.name": ("A", "B"),
        "rate_limiting.chat": ("60/minute", "120/minute"),
        "chat.remove": (None, "hide"),
    }
    assert config_changes(new, old)["chat.remove"] == ("hide", None)
    assert config_changes(old, old) == {}
    assert config_changes(None, {}) == {}


def test_config_changes_keys_models_by_name_and_endpoints_by_url():
    old = {"models": [_model("m1"), _model("m2")]}
    new = {"models": [_model("m2"), _model("m1", input_cost=5, input_modalities=["text", "image"])]}
    assert config_changes(old, new) == {
        "models[m1].input_cost_per_million": (1, 5),
        "models[m1].input_modalities": (None, ["text", "image"]),
    }
    new["models"][1]["endpoints"][0]["api_key"] = KEY_B
    assert "models[m1].endpoints[http://a/v1].api_key" in config_changes(old, new)


def test_config_changes_keys_other_lists_by_position():
    old = {"x": [{"a": 1}, {"a": 2}], "y": [[1], [2]]}
    new = {"x": [{"a": 1}, {"a": 3}], "y": [[1], [3]]}
    assert config_changes(old, new) == {"x[1].a": (2, 3), "y[1]": ([2], [3])}


def test_record_config_change_masks_secrets_and_targets_the_first_section(app):
    old = {"version": 3, "oauth2": {"client_id": "c1", "client_secret": "old-" + SECRET},
           "models": [_model("m1")], "app": {"database": {"url": "postgresql://u:" + SECRET + "@db/x"}}}
    new = {"version": 3, "oauth2": {"client_id": "c2", "client_secret": SECRET},
           "models": [_model("m1", api_key=KEY_B)],
           "app": {"database": {"url": {"nested": SECRET}}}}
    with app.app_context():
        assert record_config_change({**old, "models": [_model("m1", api_key=KEY_A)]}, new) is True
        db.session.commit()
        (row,) = _rows()
    category, actor, target_type, target_ref, message = row
    assert (category, actor, target_type, target_ref) == ("config", None, "config", "oauth2")
    assert message == ("oauth2.client_id: c1 → c2; oauth2.client_secret: (changed); "
                       "models[m1].endpoints[http://a/v1].api_key: (changed); "
                       "app.database.url.nested: (changed); app.database.url: (changed)")


def test_record_config_change_writes_nothing_when_equal(app):
    data = {"version": 3, "app": {"name": "Same"}, "models": [_model()]}
    with app.app_context():
        assert record_config_change(data, yaml.safe_load(yaml.dump(data))) is False
        db.session.commit()
        assert audit_rows() == []


# ---------------------------------------------------------------------------
# Model sync
# ---------------------------------------------------------------------------

def test_first_sync_records_each_created_model_with_its_source(app):
    rows = _sync(app, _model("m1"), _model("m2"), source="startup")
    assert rows == [
        ("model", None, "model", "m1", "config.yaml sync (startup): created"),
        ("model", None, "model", "m2", "config.yaml sync (startup): created"),
    ]


def test_an_unchanged_sync_writes_nothing(app):
    model = _model(input_cost=0.1, aliases=["m1-latest"], description="A model", end_date="2027-01-01",
                   input_modalities=["text"], context_window=1000)
    _sync(app, model)
    with app.app_context():
        db.session.execute(AuditLog.__table__.delete())
        db.session.commit()
    assert _sync(app, model, source="startup") == []


def test_a_price_change_writes_one_row_with_old_and_new(app):
    _sync(app, _model("m1"), _model("m2"))
    with app.app_context():
        db.session.execute(AuditLog.__table__.delete())
        db.session.commit()
    rows = _sync(app, _model("m1", input_cost=2.5), _model("m2"))
    assert rows == [("model", None, "model", "m1",
                     "config.yaml sync (reload): input_cost_per_million: 1 → 2.5")]


def test_endpoint_alias_and_field_changes_are_listed(app):
    _sync(app, _model(aliases=["m1-old"], description="first"))
    with app.app_context():
        db.session.execute(AuditLog.__table__.delete())
        db.session.commit()
    changed = _model(url="http://b/v1", aliases=["m1-latest"], description="second", disabled=True)
    changed["endpoints"].append({"url": "http://c/v1", "api_key": KEY_B})
    ((*_, message),) = _sync(app, changed)
    assert message == ("config.yaml sync (reload): disabled: off → on; description: (changed); "
                       "endpoints: +http://b/v1, +http://c/v1, −http://a/v1; aliases: +m1-latest, −m1-old")


def test_an_endpoint_key_change_shows_changed_never_the_key(app):
    _sync(app, _model())
    with app.app_context():
        db.session.execute(AuditLog.__table__.delete())
        db.session.commit()
    moved = _model(api_key=KEY_B)
    moved["endpoints"][0]["model"] = "upstream-name"
    ((*_, message),) = _sync(app, moved, source="init-db")
    assert message == ("config.yaml sync (init-db): endpoints[http://a/v1].api_key: (changed); "
                       "endpoints[http://a/v1].model: — → upstream-name")


def test_a_model_removed_from_the_config_is_recorded_as_disabled(app):
    _sync(app, _model("m1"), _model("m2", url="http://b/v1"))
    with app.app_context():
        db.session.execute(AuditLog.__table__.delete())
        db.session.commit()
    assert _sync(app, _model("m1")) == [
        ("model", None, "model", "m2", "config.yaml sync (reload): disabled: off → on; endpoints: −http://b/v1"),
    ]
    # Already disabled with no active endpoint: nothing more to record.
    assert _sync(app, _model("m1"))[1:] == []
    with app.app_context():
        assert len(audit_rows()) == 1
        _deactivate_removed_models({"m1"}, "x: ")
        assert len(db.session.new) == 0


def test_an_unknown_source_is_refused(app):
    with app.app_context(), pytest.raises(ValueError, match="unknown sync source"):
        sync_models_from_yaml({"models": []}, "cron")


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
        assert ("model", None, "model", "cli-model", "config.yaml sync (init-db): created") in _rows()


# ---------------------------------------------------------------------------
# Config watcher
# ---------------------------------------------------------------------------

def _watch_once(app, config_file, sync=None):
    """Run ``_watcher`` through one reload of ``config_file`` (a changed mtime on poll 2)."""
    from tests.unit.test_config_watcher import _run_watcher
    with patch("lumen.services.config_watcher.apply_hot_config"), patch("lumen.services.config_watcher._apply_theme"):
        _run_watcher(app, config_file, polls=2, sync=sync or sync_models_from_yaml)


def test_watcher_writes_its_config_and_model_rows_in_one_commit(app, tmp_path, restore_config):
    old = {"version": 3, "app": {"name": "Before"}, "oauth2": {"client_secret": "old-" + SECRET},
           "models": [_model()]}
    app.config["YAML_DATA"] = old
    with app.app_context():
        sync_models_from_yaml(old, "startup")
        db.session.execute(AuditLog.__table__.delete())
        db.session.commit()
    new = {**old, "app": {"name": "After"}, "oauth2": {"client_secret": SECRET}, "models": [_model(input_cost=3)]}
    config_file = tmp_path / "config.yaml"
    config_file.write_text(yaml.dump(new))

    commits = []
    real_commit = db.session.commit

    def counting_commit():
        commits.append(1)
        real_commit()

    with patch.object(db.session, "commit", side_effect=counting_commit):
        _watch_once(app, config_file)

    assert len(commits) == 1  # the sync's commit, holding the config row and then the model row
    with app.app_context():
        assert _rows() == [
            ("config", None, "config", "app",
             # Paths follow the file, which yaml.dump wrote with sorted keys.
             "app.name: Before → After; models[m1].input_cost_per_million: 1 → 3; oauth2.client_secret: (changed)"),
            ("model", None, "model", "m1", "config.yaml sync (reload): input_cost_per_million: 1 → 3"),
        ]


def test_watcher_failed_sync_leaves_no_rows(app, tmp_path, restore_config, caplog):
    app.config["YAML_DATA"] = {"version": 3, "app": {"name": "Before"}, "models": []}
    config_file = tmp_path / "config.yaml"
    config_file.write_text(yaml.dump({"version": 3, "app": {"name": "After"}, "models": [_model()]}))

    def failing_sync(data, source):
        assert source == "reload"
        raise RuntimeError("db down")

    with caplog.at_level(logging.WARNING, logger="lumen.services.config_watcher"):
        _watch_once(app, config_file, sync=failing_sync)
    assert any("sync_models_from_yaml failed" in r.getMessage() for r in caplog.records)
    with app.app_context():
        assert audit_rows() == []


# ---------------------------------------------------------------------------
# Key clamp
# ---------------------------------------------------------------------------

def _key(name, uid, **fields):
    key = APIKey(entity_id=uid, name=name, key_hash=name.ljust(64, "0"), key_type=KEY_TYPE_NORMAL, **fields)
    db.session.add(key)
    return key


def test_clamp_writes_one_row_per_shortened_key(app, restore_config, test_user, monkeypatch):
    now = utcnow().replace(microsecond=0)
    monkeypatch.setattr("lumen.services.key_expiry.utcnow", lambda: now)
    app.config.update(KEY_TTL=30 * DAY, KEY_MAX_ADMIN_TTL=0, KEY_MAX_MONITOR_TTL=0)
    long_at = now + timedelta(days=90)
    with app.app_context():
        uid = test_user["id"]
        never, long_key = _key("never", uid), _key("long", uid, expires_at=long_at)
        _key("short", uid, expires_at=now + timedelta(days=1))
        _key("revoked", uid, revoked_at=now)
        db.session.commit()
        refs = {str(never.uuid): None, str(long_key.uuid): long_at}

        assert key_expiry.clamp_key_expiry() == {KEY_TYPE_NORMAL: 2}
        limit = (now + timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
        rows = sorted(_rows(), key=lambda r: r[3])
        assert rows == sorted([
            ("key", None, "key", ref,
             f"expires_at: {old.strftime('%Y-%m-%dT%H:%M:%SZ') if old else '—'} → {limit} (max TTL lowered)")
            for ref, old in refs.items()
        ], key=lambda r: r[3])
        assert_audit_free_of(*db.session.execute(select(Entity)).scalars())

        # A second run shortens nothing and writes nothing.
        assert key_expiry.clamp_key_expiry() == {}
        assert len(audit_rows()) == 2


def test_expire_keys_writes_nothing(app, test_user):
    with app.app_context():
        _key("overdue", test_user["id"], expires_at=utcnow() - timedelta(hours=1))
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
        assert audit_rows() == [("model", None, "model", "old-model", "history reassigned to new-model")]
        assert_audit_free_of("reassign@example.com")

    # A re-run that finds nothing left to move writes nothing.
    assert runner.invoke(reassign_model_cmd, ["old-model", "new-model"]).exit_code == 0
    with app.app_context():
        assert len(audit_rows()) == 1

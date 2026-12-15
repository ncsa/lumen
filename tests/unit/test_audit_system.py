"""Audit rows written by system jobs, config changes and the CLI (#862).

The config.yaml model sync writes one system ``model`` row per model it creates or
changes, the config watcher one system ``config`` row per reload, the key clamp one
``key`` row per key it shortens and ``reassign-model`` one ``model`` row. Secrets
(endpoint keys and the config.yaml secret paths) only ever show as "(changed)", and
a run that changes nothing writes nothing.
"""
import logging
import time
from datetime import timedelta
from unittest.mock import patch

import pytest
import yaml
from sqlalchemy import select

from lumen.commands import init_db_cmd, reassign_model_cmd, sync_models_from_yaml
from lumen.extensions import db
from lumen.models.api_key import KEY_TYPE_NORMAL, APIKey
from lumen.models.audit_log import AuditLog
from lumen.models.entity import Entity
from lumen.models.model_config import ModelConfig
from lumen.services import key_expiry
from lumen.services.audit import _UNSET as UNSET
from lumen.services.audit import EMAIL_KEYS_PATH, config_changes, record_audit, record_config_change, redact_emails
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
        "chat.remove": (UNSET, "hide"),
    }
    assert config_changes(new, old)["chat.remove"] == ("hide", UNSET)
    assert config_changes(old, old) == {}
    assert config_changes(None, {}) == {}


def test_config_changes_keys_models_by_name_and_endpoints_by_url():
    old = {"models": [_model("m1"), _model("m2")]}
    new = {"models": [_model("m2"), _model("m1", input_cost=5, input_modalities=["text", "image"])]}
    assert config_changes(old, new) == {
        "models[m1].input_cost_per_million": (1, 5),
        "models[m1].input_modalities": (UNSET, ["text", "image"]),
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
                       "app.database.url: (changed)")


@pytest.mark.parametrize("secret", [
    {"value": "private-" + SECRET},
    ["private-" + SECRET],
    "private-" + SECRET,
])
def test_a_secret_of_any_shape_is_opaque(app, secret):
    """A mapping or list where a secret belongs is never descended into, on either side of a change."""
    with_secret = {"version": 3, "models": [_model(api_key=secret)], "oauth2": {"client_secret": secret}}
    plain = {"version": 3, "models": [_model(api_key="other")], "oauth2": {"client_secret": "other"}}
    with app.app_context():
        for old, new in ((plain, with_secret), (with_secret, plain)):
            assert record_config_change(old, new) is True
        db.session.commit()
        rows = audit_rows()
    assert_audit_free_of("private-" + SECRET, "value")
    assert [r[4] for r in rows] == [
        "models[m1].endpoints[http://a/v1].api_key: (changed); oauth2.client_secret: (changed)",
    ] * 2


def test_null_and_absent_are_different_values(app):
    """A key set to null where it was absent (or the reverse) is a change, rendered so it shows."""
    assert config_changes({"app": {}}, {"app": {"config_editor": None}}) != {}
    with app.app_context():
        record_config_change({"app": {"name": "L"}}, {"app": {"name": "L", "config_editor": None}})
        record_config_change({"app": {"name": "L", "config_editor": None}}, {"app": {"name": "L"}})
        record_config_change({"app": {"x": [], "n": 1}}, {"app": {"n": 1}})
        record_config_change({"app": {"x": {}}}, {"app": {"x": None}})
        db.session.commit()
        assert [r[4] for r in audit_rows()] == [
            "app.config_editor: (unset) → null",
            "app.config_editor: null → (unset)",
            "app.x: [] → (unset)",
            "app.x: {} → null",
        ]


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


def _aliases(app):
    with app.app_context():
        return {c.model_name: sorted(a.alias for a in c.aliases)
                for c in db.session.execute(select(ModelConfig)).scalars()}


@pytest.mark.parametrize("taker_first", [True, False])
def test_an_alias_moved_between_models_is_recorded_on_both(app, taker_first):
    """An alias moving from B to A shows as −latest on B and +latest on A, in either YAML order."""
    a, b = _model("a", url="http://a/v1"), _model("b", url="http://b/v1", aliases=["latest"])
    _sync(app, a, b)
    with app.app_context():
        db.session.execute(AuditLog.__table__.delete())
        db.session.commit()
    a_new, b_new = {**a, "aliases": ["latest"]}, {**b, "aliases": []}
    models = (a_new, b_new) if taker_first else (b_new, a_new)
    rows = _sync(app, *models)
    assert sorted(rows, key=lambda r: r[3]) == [
        ("model", None, "model", "a", "config.yaml sync (reload): aliases: +latest"),
        ("model", None, "model", "b", "config.yaml sync (reload): aliases: −latest"),
    ]
    assert _aliases(app) == {"a": ["latest"], "b": []}
    # The same config again changes nothing and writes nothing.
    assert _sync(app, *models) == rows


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


# ---------------------------------------------------------------------------
# Email addresses never reach a row
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("text, redacted", [
    ("mail a@b.com, or c.d@e-f.org.", "mail (email), or (email)."),
    ("http://u:pw@db.example.com/x", "http://u:(email)/x"),
    ("http://ann@host.example/v1", "http://(email)/v1"),
    ("@example.org and a@b and a@.com and a@b.", "@example.org and a@b and a@.com and a@b."),
    ("a@b.c@d.e", "(email)@d.e"),
    ("[user:0b7e] and no address", "[user:0b7e] and no address"),
])
def test_redact_emails(text, redacted):
    assert redact_emails(text) == redacted


def test_the_email_scan_is_linear():
    """Long text without an address, or with many separators, scans in linear time."""
    texts = ["a" * (1 << 20), "a" * (1 << 20) + "@", ("a" * 50 + "@") * 20000, "@" * (1 << 20)]
    start = time.perf_counter()
    for text in texts:
        assert redact_emails(text) == text
    assert time.perf_counter() - start < 2  # a backtracking regex takes minutes here


def test_record_audit_drops_a_target_id_holding_an_address(app):
    with app.app_context():
        db.session.add(ModelConfig(model_name="ann@example.com", input_cost_per_million=1,
                                   output_cost_per_million=1))
        db.session.flush()
        config = db.session.execute(select(ModelConfig)).scalar_one()
        record_audit("model", "renamed from ann@example.com", target=config)
        record_audit("config", "x", target=("config", "bob@example.com"))
        db.session.commit()
        assert audit_rows() == [
            ("model", None, "model", None, "renamed from (email)"),
            ("config", None, "config", None, "x"),
        ]


def test_a_top_level_key_holding_an_address_is_opaque_and_other_changes_stay(app):
    old = {"version": 3, "app": {"name": "A"}}
    new = {"ann@example.com": {"theme": "uic"}, "version": 3, "app": {"name": "B"}}
    with app.app_context():
        record_config_change(old, new)
        record_config_change(new, old)
        db.session.commit()
        assert audit_rows() == [
            ("config", None, "config", EMAIL_KEYS_PATH, f"{EMAIL_KEYS_PATH}: (changed); app.name: A → B"),
            ("config", None, "config", "app", f"app.name: B → A; {EMAIL_KEYS_PATH}: (changed)"),
        ]

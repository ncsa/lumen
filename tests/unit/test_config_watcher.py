"""Tests for config_watcher._check_restart_required, _watcher, and start_config_watcher."""
import logging

import pytest


def _check(old, new, caplog):
    from lumen.services.config_watcher import _check_restart_required
    with caplog.at_level(logging.WARNING, logger="lumen.services.config_watcher"):
        _check_restart_required(old, new)


def test_identical_data_no_warnings(caplog):
    data = {"app": {"secret_key": "abc", "database_url": "postgres://x"}}
    _check(data, data, caplog)
    assert caplog.records == []


def test_secret_key_change_warns(caplog):
    _check({"app": {"secret_key": "old"}}, {"app": {"secret_key": "new"}}, caplog)
    messages = " ".join(r.message for r in caplog.records)
    assert "secret_key" in messages
    assert "restart" in messages


def test_database_change_warns(caplog):
    _check(
        {"app": {"database": {"url": "sqlite:///a.db"}}},
        {"app": {"database": {"url": "sqlite:///b.db"}}},
        caplog,
    )
    assert any("database" in r.message for r in caplog.records)


def test_debug_change_warns(caplog):
    _check({"app": {"debug": False}}, {"app": {"debug": True}}, caplog)
    assert any("debug" in r.message for r in caplog.records)


def test_prometheus_enabled_change_warns(caplog):
    _check({"api": {"prometheus": {"enabled": False}}}, {"api": {"prometheus": {"enabled": True}}}, caplog)
    assert any("prometheus" in r.message for r in caplog.records)


def test_prometheus_multiproc_dir_change_warns(caplog):
    _check(
        {"api": {"prometheus": {"multiproc_dir": "/a"}}},
        {"api": {"prometheus": {"multiproc_dir": "/b"}}},
        caplog,
    )
    assert any("multiproc_dir" in r.message for r in caplog.records)


def test_oauth2_client_id_change_warns(caplog):
    _check({"oauth2": {"client_id": "aaa"}}, {"oauth2": {"client_id": "bbb"}}, caplog)
    assert any("oauth2" in r.message for r in caplog.records)


def test_oauth2_added_key_warns(caplog):
    _check({}, {"oauth2": {"client_secret": "xyz"}}, caplog)
    assert any("oauth2" in r.message for r in caplog.records)


def test_app_name_change_no_warning(caplog):
    """app.name is hot-reloadable — changing it must not emit a restart warning."""
    _check({"app": {"name": "Lumen"}}, {"app": {"name": "My Lumen"}}, caplog)
    assert caplog.records == []


def test_chat_config_change_no_warning(caplog):
    """chat.* keys are hot-reloadable — no restart warning."""
    _check({"chat": {"remove": "hide"}}, {"chat": {"remove": "delete"}}, caplog)
    assert caplog.records == []


def test_restart_keys_covered():
    """Smoke-check that the known restart-required keys are present in RESTART_REQUIRED."""
    from lumen.services.config_watcher import RESTART_REQUIRED
    keys = {tuple(p) for p in RESTART_REQUIRED}
    assert ("app", "secret_key") in keys
    assert ("app", "database") in keys
    assert ("api", "prometheus", "enabled") in keys
    # Both are read once in create_app and never re-read by apply_hot_config, so
    # without an entry here the editor accepts a change that silently does nothing.
    assert ("app", "encryption_key") in keys
    assert ("app", "logs", "level") in keys


def test_start_config_watcher_creates_daemon_thread(app, tmp_path):
    from unittest.mock import MagicMock, patch

    from lumen.services.config_watcher import start_config_watcher

    config_path = str(tmp_path / "config.yaml")
    with patch("lumen.services.config_watcher.threading.Thread") as mock_cls:
        mock_thread = MagicMock()
        mock_cls.return_value = mock_thread
        start_config_watcher(app, config_path)

    mock_cls.assert_called_once()
    assert mock_cls.call_args[1]["daemon"] is True
    mock_thread.start.assert_called_once()


def test_watcher_reloads_config_on_mtime_change(app, tmp_path, restore_config):
    from unittest.mock import patch

    import yaml

    from lumen.services.config_watcher import _watcher

    config_file = tmp_path / "config.yaml"
    config_file.write_text(yaml.dump({"version": 3, "app": {"name": "Reloaded"}}))

    sleep_count = 0

    def fake_sleep(n):
        nonlocal sleep_count
        sleep_count += 1
        if sleep_count >= 3:
            raise SystemExit("stop")

    mtime_values = [1.0, 2.0]
    mtime_idx = 0

    def fake_getmtime(path):
        nonlocal mtime_idx
        v = mtime_values[mtime_idx] if mtime_idx < len(mtime_values) else 2.0
        mtime_idx += 1
        return v

    with patch("lumen.services.config_watcher.time.sleep", side_effect=fake_sleep):
        with patch("lumen.services.config_watcher.os.path.getmtime", side_effect=fake_getmtime):
            try:
                _watcher(app, str(config_file))
            except SystemExit:
                pass

    with app.app_context():
        assert app.config.get("APP_NAME") == "Reloaded"


@pytest.mark.parametrize(("bad_data", "expected_error"), [
    ({"version": 2, "app": {"name": "OldVersion"}}, "version: 3"),
    ({"version": 3, "groups": {}, "app": {"name": "RemovedPolicy"}}, "groups:"),
    ({"version": 3, "api": {"consent": False}, "app": {"name": "RemovedConsent"}}, "api.consent"),
    ({"version": 3, "rate_limiting": {"chat": "5 per minute", "limit": "5 per minute"},
      "app": {"name": "ChatAndLimit"}}, "not both"),
    ({"version": 3, "rate_limiting": {"chat": "lots per minute"},
      "app": {"name": "BadChat"}}, "rate_limiting.chat"),
    ({"version": 3, "rate_limiting": {"limit": "30 per minnute"},
      "app": {"name": "BadLimit"}}, "rate_limiting.limit"),
])
def test_watcher_skips_invalid_config(
    app, tmp_path, restore_config, caplog, bad_data, expected_error,
):
    """An incompatible reload is skipped and leaves the running config untouched."""
    from unittest.mock import patch

    import yaml

    from lumen.services.config_watcher import _watcher

    config_file = tmp_path / "config.yaml"
    config_file.write_text(yaml.dump(bad_data))
    with app.app_context():
        app.config["APP_NAME"] = "Original"

    sleep_count = 0

    def fake_sleep(n):
        nonlocal sleep_count
        sleep_count += 1
        if sleep_count >= 3:
            raise SystemExit("stop")

    mtime_values = [1.0, 2.0]
    mtime_idx = 0

    def fake_getmtime(path):
        nonlocal mtime_idx
        v = mtime_values[mtime_idx] if mtime_idx < len(mtime_values) else 2.0
        mtime_idx += 1
        return v

    with caplog.at_level(logging.ERROR, logger="lumen.services.config_watcher"), \
         patch("lumen.services.config_watcher.time.sleep", side_effect=fake_sleep), \
         patch("lumen.services.config_watcher.os.path.getmtime", side_effect=fake_getmtime):
        try:
            _watcher(app, str(config_file))
        except SystemExit:
            # fake_sleep raises SystemExit to break out of the watcher's infinite
            # loop after a fixed number of iterations; reaching here is the
            # expected end of the run, not a failure.
            pass

    with app.app_context():
        assert app.config.get("APP_NAME") == "Original"
    assert any(expected_error in r.getMessage() for r in caplog.records)


def test_watcher_skips_when_mtime_unchanged(app, tmp_path, restore_config):
    from unittest.mock import patch

    import yaml

    from lumen.services.config_watcher import _watcher

    config_file = tmp_path / "config.yaml"
    config_file.write_text(yaml.dump({"app": {"name": "Original"}}))
    with app.app_context():
        app.config["APP_NAME"] = "Original"

    sleep_count = 0

    def fake_sleep(n):
        nonlocal sleep_count
        sleep_count += 1
        if sleep_count >= 3:
            raise SystemExit("stop")

    with patch("lumen.services.config_watcher.time.sleep", side_effect=fake_sleep):
        with patch("lumen.services.config_watcher.os.path.getmtime", return_value=1.0):
            try:
                _watcher(app, str(config_file))
            except SystemExit:
                pass

    with app.app_context():
        assert app.config.get("APP_NAME") == "Original"


def test_watcher_handles_read_error_gracefully(app, tmp_path, restore_config):
    from unittest.mock import patch

    from lumen.services.config_watcher import _watcher

    config_file = tmp_path / "config.yaml"
    config_file.write_text("app:\n  name: Test\n")

    sleep_count = 0

    def fake_sleep(n):
        nonlocal sleep_count
        sleep_count += 1
        if sleep_count >= 3:
            raise SystemExit("stop")

    mtime_values = [1.0, 2.0]
    mtime_idx = 0

    def fake_getmtime(path):
        nonlocal mtime_idx
        v = mtime_values[mtime_idx] if mtime_idx < len(mtime_values) else 2.0
        mtime_idx += 1
        return v

    with patch("lumen.services.config_watcher.time.sleep", side_effect=fake_sleep):
        with patch("lumen.services.config_watcher.os.path.getmtime", side_effect=fake_getmtime):
            with patch("builtins.open", side_effect=OSError("disk error")):
                try:
                    _watcher(app, str(config_file))
                except SystemExit:
                    pass


def test_dev_user_set_logs_warning(app, caplog, restore_config):
    """A configured dev_user emits a loud warning so an accidental prod setting is visible."""
    import logging

    from lumen.services.config_watcher import apply_hot_config
    with caplog.at_level(logging.WARNING, logger="lumen.services.config_watcher"):
        with app.app_context():
            apply_hot_config(app, {"app": {"dev_user": "dev@example.com"}})
    assert any("DEV LOGIN ENABLED" in r.message for r in caplog.records)


def test_no_dev_user_no_warning(app, caplog, restore_config):
    import logging

    from lumen.services.config_watcher import apply_hot_config
    with caplog.at_level(logging.WARNING, logger="lumen.services.config_watcher"):
        with app.app_context():
            apply_hot_config(app, {"app": {}})
    assert not any("DEV LOGIN ENABLED" in r.message for r in caplog.records)


def test_apply_hot_config_llmhub_url(app, restore_config):
    """app.llmhub_url is hot-loaded; absent means empty (Models page hides the link)."""
    from lumen.services.config_watcher import apply_hot_config
    with app.app_context():
        apply_hot_config(app, {"app": {"llmhub_url": "https://llmhub.example.edu"}})
        assert app.config["LLMHUB_URL"] == "https://llmhub.example.edu"
        apply_hot_config(app, {"app": {}})
        assert app.config["LLMHUB_URL"] == ""


@pytest.mark.parametrize("bad", ["javascript:alert(1)", "data:text/html,x", " https://x.edu", 42])
def test_apply_hot_config_rejects_non_http_urls(app, caplog, restore_config, bad):
    """A link URL that is not http(s) is dropped with a warning: LLMHub hidden, GitHub back to default."""
    from lumen.services.config_watcher import DEFAULT_GITHUB_URL, apply_hot_config
    with caplog.at_level(logging.WARNING, logger="lumen.services.config_watcher"):
        with app.app_context():
            apply_hot_config(app, {"app": {"llmhub_url": bad, "github_url": bad}})
    assert app.config["LLMHUB_URL"] == ""
    assert app.config["GITHUB_URL"] == DEFAULT_GITHUB_URL
    messages = [r.getMessage() for r in caplog.records]
    assert any("app.llmhub_url must start with http:// or https://" in m for m in messages)
    assert any("app.github_url must start with http:// or https://" in m for m in messages)


def test_apply_hot_config_keeps_http_urls(app, caplog, restore_config):
    from lumen.services.config_watcher import DEFAULT_GITHUB_URL, apply_hot_config
    with caplog.at_level(logging.WARNING, logger="lumen.services.config_watcher"):
        with app.app_context():
            apply_hot_config(app, {"app": {"llmhub_url": "http://llmhub.example.edu",
                                           "github_url": "HTTPS://github.com/example/fork"}})
            assert app.config["LLMHUB_URL"] == "http://llmhub.example.edu"
            assert app.config["GITHUB_URL"] == "HTTPS://github.com/example/fork"
            apply_hot_config(app, {"app": {}})
            assert app.config["GITHUB_URL"] == DEFAULT_GITHUB_URL
    assert not any("must start with http" in r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------------------
# apply_hot_config: global defaults and config-editor flag
# ---------------------------------------------------------------------------

def test_apply_hot_config_model_and_token_defaults(app, restore_config):
    from lumen.services.config_watcher import apply_hot_config
    yaml_data = {
        "version": 2,
        "defaults": {
            "models": {"ack_message": "please ack"},
            "tokens": {"max": 500, "refresh": 50, "starting": 250},
        },
    }
    with app.app_context():
        apply_hot_config(app, yaml_data)
        from lumen.services.config_watcher import DEFAULT_EARLY_ACCESS_MESSAGE
        assert app.config["MODEL_DEFAULTS"] == {"ack_message": "please ack",
                                                "early_access_message": DEFAULT_EARLY_ACCESS_MESSAGE}
        assert app.config["TOKEN_DEFAULTS"] == {"max": 500, "refresh": 50, "starting": 250}


def test_apply_hot_config_defaults_when_absent(app, restore_config):
    """With no defaults block, ack_message is unset and token pool defaults to zeros."""
    from lumen.services.config_watcher import apply_hot_config
    with app.app_context():
        apply_hot_config(app, {"version": 2})
        assert "access" not in app.config["MODEL_DEFAULTS"]
        assert app.config["MODEL_DEFAULTS"]["ack_message"] is None
        assert app.config["TOKEN_DEFAULTS"] == {"max": 0, "refresh": 0, "starting": 0}


def test_apply_hot_config_defaults_models_access_never_lands(app, restore_config):
    """The removed defaults.models.access key never lands in MODEL_DEFAULTS."""
    from lumen.services.config_watcher import apply_hot_config
    with app.app_context():
        apply_hot_config(app, {"version": 3, "defaults": {"models": {"access": "allowed"}}})
    assert "access" not in app.config["MODEL_DEFAULTS"]


def test_apply_hot_config_token_starting_defaults_to_max(app, restore_config):
    """When 'starting' is omitted it falls back to 'max'."""
    from lumen.services.config_watcher import apply_hot_config
    with app.app_context():
        apply_hot_config(app, {"version": 2, "defaults": {"tokens": {"max": 300, "refresh": 30}}})
        assert app.config["TOKEN_DEFAULTS"] == {"max": 300, "refresh": 30, "starting": 300}


def test_apply_hot_config_legacy_graylist_notice_feeds_ack_message(app, restore_config):
    """Legacy app.graylist_default_notice maps to defaults.models.ack_message when unset."""
    from lumen.services.config_watcher import apply_hot_config
    with app.app_context():
        apply_hot_config(app, {"version": 2, "app": {"graylist_default_notice": "legacy notice"}})
        assert app.config["MODEL_DEFAULTS"]["ack_message"] == "legacy notice"


def test_apply_hot_config_config_editor_default_true(app, restore_config):
    from lumen.services.config_watcher import apply_hot_config
    with app.app_context():
        apply_hot_config(app, {"version": 2, "app": {}})
        assert app.config["CONFIG_EDITOR"] is True


def test_apply_hot_config_config_editor_disabled(app, restore_config):
    from lumen.services.config_watcher import apply_hot_config
    with app.app_context():
        apply_hot_config(app, {"version": 2, "app": {"config_editor": False}})
        assert app.config["CONFIG_EDITOR"] is False


def test_config_version_ok_gate():
    """Only integer version 3 configs pass; other versions are rejected."""
    from lumen.services.config_watcher import config_version_ok
    assert config_version_ok({"version": 3}) is True
    assert config_version_ok({"version": 4}) is False
    assert config_version_ok({"version": 2}) is False
    assert config_version_ok({"version": 1}) is False
    assert config_version_ok({"version": 3.0}) is False
    assert config_version_ok({"version": "3"}) is False
    assert config_version_ok({}) is False
    assert config_version_ok({"version": None}) is False
    assert config_version_ok({"version": "three"}) is False
    assert config_version_ok({"version": []}) is False


def test_create_app_refuses_old_config_version(tmp_path, monkeypatch):
    """create_app exits with a clear error when config.yaml is not version 3."""
    import pytest
    import yaml as _yaml
    cfg = tmp_path / "old.yaml"
    cfg.write_text(_yaml.dump({"version": 2, "app": {"secret_key": "x", "encryption_key": "y",
                                                     "database": {"url": "sqlite:///:memory:"}},
                               "models": [{"name": "m", "input_cost_per_million": 0,
                                           "output_cost_per_million": 0}]}))
    import config as config_module
    monkeypatch.setattr(config_module.Config, "CONFIG_YAML", str(cfg))
    from lumen import create_app
    with pytest.raises(SystemExit):
        create_app()


def test_create_app_refuses_non_numeric_config_version(tmp_path, monkeypatch, capsys):
    """Malformed version values use the normal startup error instead of traceback."""
    import pytest
    import yaml as _yaml

    cfg = tmp_path / "malformed-version.yaml"
    cfg.write_text(_yaml.dump({
        "version": "three",
        "app": {
            "secret_key": "x",
            "encryption_key": "y",
            "database": {"url": "sqlite:///:memory:"},
        },
        "models": [{
            "name": "m",
            "input_cost_per_million": 0,
            "output_cost_per_million": 0,
        }],
    }))
    import config as config_module

    monkeypatch.setattr(config_module.Config, "CONFIG_YAML", str(cfg))
    from lumen import create_app

    with pytest.raises(SystemExit):
        create_app()
    assert "config.yaml must declare 'version: 3'" in capsys.readouterr().err


def test_create_app_refuses_removed_config_keys(tmp_path, monkeypatch, capsys):
    """Version 3 cannot boot while version-2 database policy remains in YAML."""
    import yaml as _yaml

    cfg = tmp_path / "removed-keys.yaml"
    cfg.write_text(_yaml.dump({
        "version": 3,
        "groups": {"staff": {"rules": [{"field": "affiliation", "contains": "staff"}]}},
        "models": [{
            "name": "m",
            "input_cost_per_million": 0,
            "output_cost_per_million": 0,
        }],
    }))
    import config as config_module

    monkeypatch.setattr(config_module.Config, "CONFIG_YAML", str(cfg))
    from lumen import create_app

    with pytest.raises(SystemExit):
        create_app()
    error = capsys.readouterr().err
    assert "removed key 'groups:'" in error
    assert "App cannot start" in error


@pytest.mark.parametrize("consent", [True, False, None])
def test_create_app_refuses_removed_api_consent(tmp_path, monkeypatch, capsys, consent):
    """api.consent no longer exists; any value, even true, stops startup."""
    import yaml as _yaml

    cfg = tmp_path / "removed-consent.yaml"
    cfg.write_text(_yaml.dump({
        "version": 3,
        "api": {"consent": consent},
        "models": [{
            "name": "m",
            "input_cost_per_million": 0,
            "output_cost_per_million": 0,
        }],
    }))
    import config as config_module

    monkeypatch.setattr(config_module.Config, "CONFIG_YAML", str(cfg))
    from lumen import create_app

    with pytest.raises(SystemExit) as exc:
        create_app()
    assert exc.value.code not in (0, None)
    error = capsys.readouterr().err
    assert "api.consent" in error
    assert "App cannot start" in error


@pytest.mark.parametrize("weak_key", ["secret_key", "encryption_key"])
def test_create_app_refuses_short_security_keys(tmp_path, monkeypatch, caplog, weak_key):
    """Session signing and credential encryption require 32-character keys."""
    import yaml as _yaml

    app_config = {
        "secret_key": "s" * 32,
        "encryption_key": "e" * 32,
        "database": {"url": "sqlite:///:memory:"},
    }
    app_config[weak_key] = "x" * 31
    cfg = tmp_path / "short-key.yaml"
    cfg.write_text(_yaml.dump({
        "version": 3,
        "app": app_config,
        "models": [{"model_name": "test-model"}],
    }))
    import config as config_module

    monkeypatch.setattr(config_module.Config, "CONFIG_YAML", str(cfg))
    monkeypatch.delenv("LUMEN_SECRET_KEY", raising=False)
    monkeypatch.delenv("LUMEN_ENCRYPTION_KEY", raising=False)
    from lumen import create_app

    with pytest.raises(SystemExit):
        create_app()
    assert weak_key in caplog.text
    assert "at least 32 characters" in caplog.text


def test_create_app_refuses_short_environment_key(tmp_path, monkeypatch, caplog):
    """A weak environment override cannot bypass startup validation."""
    import yaml as _yaml

    cfg = tmp_path / "strong-keys.yaml"
    cfg.write_text(_yaml.dump({
        "version": 3,
        "app": {
            "secret_key": "s" * 32,
            "encryption_key": "e" * 32,
            "database": {"url": "sqlite:///:memory:"},
        },
        "models": [{"model_name": "test-model"}],
    }))
    import config as config_module

    monkeypatch.setattr(config_module.Config, "CONFIG_YAML", str(cfg))
    monkeypatch.setenv("LUMEN_ENCRYPTION_KEY", "short")
    from lumen import create_app

    with pytest.raises(SystemExit):
        create_app()
    assert "LUMEN_ENCRYPTION_KEY" in caplog.text
    assert "at least 32 characters" in caplog.text


def test_unknown_app_key_warns(app, caplog, restore_config):
    """A key renamed by a schema change must not fail silently.

    Every read of the app section is a .get() with a default, so an orphaned key
    is simply ignored. `app.database_url` outlived the move to `app.database.url`
    by six weeks that way, which left the whole test suite running against the
    developer's dev database and dropping its tables on every run.
    """
    import logging

    from lumen.services.config_watcher import apply_hot_config
    with caplog.at_level(logging.WARNING, logger="lumen.services.config_watcher"):
        with app.app_context():
            apply_hot_config(app, {"app": {"database_url": "sqlite:///stale.db"}})
    messages = " ".join(r.getMessage() for r in caplog.records)
    assert "unrecognised key" in messages
    assert "database_url" in messages


def test_known_app_keys_do_not_warn(app, caplog, restore_config):
    import logging

    from lumen.services.config_watcher import KNOWN_APP_KEYS, apply_hot_config
    # Empty dicts are inert placeholders for every shape these keys can take
    # (str, bool, mapping); the point is only that the key name is recognised.
    yaml_data = {"app": {key: {} for key in KNOWN_APP_KEYS}}
    with caplog.at_level(logging.WARNING, logger="lumen.services.config_watcher"):
        with app.app_context():
            apply_hot_config(app, yaml_data)
    assert not any("unrecognised key" in r.getMessage() for r in caplog.records)


def test_every_app_cfg_read_is_in_known_app_keys():
    """Reverse guard: every key read off ``app_cfg`` must be recognised.

    KNOWN_APP_KEYS is the allowlist that turns a stale, silently-ignored key
    into a loud warning. Its forward test (test_known_app_keys_do_not_warn)
    builds its input from the constant itself, so it cannot catch the constant
    drifting out of step with the reads in apply_hot_config / _apply_theme —
    which is exactly what happened when the set shipped incomplete. This walks
    the module's AST instead and asserts the set actually covers every read.
    """
    import ast
    from pathlib import Path

    from lumen.services.config_watcher import KNOWN_APP_KEYS

    source = Path(
        Path(__file__).resolve().parents[2] / "lumen" / "services" / "config_watcher.py"
    ).read_text()
    tree = ast.parse(source)

    read_keys = set()
    for node in ast.walk(tree):
        # app_cfg.get("key", default) — first positional literal is the read
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "get"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "app_cfg"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            read_keys.add(node.args[0].value)
        # app_cfg["key"] — subscription form
        elif (
            isinstance(node, ast.Subscript)
            and isinstance(node.value, ast.Name)
            and node.value.id == "app_cfg"
            and isinstance(node.slice, ast.Constant)
            and isinstance(node.slice.value, str)
        ):
            read_keys.add(node.slice.value)

    assert read_keys, "no app_cfg reads found — the AST walk may be stale"
    assert read_keys <= set(KNOWN_APP_KEYS), (
        f"app_cfg keys read but missing from KNOWN_APP_KEYS: {sorted(read_keys - set(KNOWN_APP_KEYS))}"
    )


def test_shipped_configs_have_no_unknown_app_keys():
    """The fixture and the shipped configs must stay in step with the schema.

    This is the check that would have caught the database_url regression on the
    day the key moved, rather than six weeks later.
    """
    from pathlib import Path

    import yaml as _yaml

    from lumen.services.config_watcher import KNOWN_APP_KEYS
    root = Path(__file__).resolve().parents[2]
    for rel in ("tests/fixtures/test_config.yaml", "config.yaml.example", "dev.config.yaml"):
        data = _yaml.safe_load((root / rel).read_text()) or {}
        unknown = sorted(set(data.get("app") or {}) - KNOWN_APP_KEYS)
        assert not unknown, f"{rel} has unrecognised app key(s): {unknown}"


def _chart_app_keys():
    """Keys the Helm chart writes under 'app:' in the config.yaml it generates.

    Parsed rather than rendered because helm is not a test dependency. Template
    action lines ({{- if ... }}) are skipped, so a key emitted only under a
    condition still counts — it can reach a deployed config.yaml.
    """
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    text = (root / "chart" / "templates" / "config-secret.yaml").read_text()
    keys, in_app = [], False
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("{{"):
            continue
        if line == "    app:":
            in_app = True
            continue
        if in_app:
            if len(line) - len(line.lstrip()) <= 4:  # left the app: block
                break
            if m := re.match(r"^      ([A-Za-z_]+):", line):
                keys.append(m.group(1))
    return keys


def test_chart_generated_app_keys_do_not_warn(app, caplog, restore_config):
    """A Helm-deployed config.yaml must not warn about its own keys.

    `config_editor` is emitted unconditionally by the chart but was missing from
    KNOWN_APP_KEYS, so every Helm deploy logged that it was ignored — while it
    was in fact applied, and defaults to True (read-write admin config editor)
    if an operator deletes it to silence the warning.
    """
    import logging

    from lumen.services.config_watcher import KNOWN_APP_KEYS, apply_hot_config

    keys = _chart_app_keys()
    # Guard the parser itself: a template restructure must not silently empty this.
    assert "config_editor" in keys and "database" in keys, keys

    unknown = sorted(set(keys) - KNOWN_APP_KEYS)
    assert not unknown, f"chart/templates/config-secret.yaml emits unrecognised app key(s): {unknown}"

    # Empty dicts are inert placeholders for every shape these keys can take.
    with caplog.at_level(logging.WARNING, logger="lumen.services.config_watcher"):
        with app.app_context():
            apply_hot_config(app, {"app": dict.fromkeys(keys, {})})
    assert not any("unrecognised key" in r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------------------
# apply_hot_config: global defaults and config-editor flag (orthogonal access)
# ---------------------------------------------------------------------------


def test_apply_hot_config_llm_bounds_from_yaml(app, restore_config):
    from lumen.services.config_watcher import apply_hot_config
    yaml_data = {
        "version": 2,
        "llm": {"connect_timeout": 3, "read_timeout": 45, "max_retries": 0},
    }
    with app.app_context():
        apply_hot_config(app, yaml_data)
        assert app.config["LLM_CONNECT_TIMEOUT"] == 3.0
        assert app.config["LLM_READ_TIMEOUT"] == 45.0
        assert app.config["LLM_MAX_RETRIES"] == 0


def test_apply_hot_config_llm_defaults_when_section_absent(app, restore_config):
    from lumen.services.config_watcher import apply_hot_config
    with app.app_context():
        apply_hot_config(app, {"version": 2})
        assert app.config["LLM_CONNECT_TIMEOUT"] == 5.0
        assert app.config["LLM_READ_TIMEOUT"] == 300.0
        assert app.config["LLM_MAX_RETRIES"] == 1


def test_apply_hot_config_llm_defaults_for_missing_keys(app, restore_config):
    """A partial llm section keeps the defaults for the keys it omits."""
    from lumen.services.config_watcher import apply_hot_config
    with app.app_context():
        apply_hot_config(app, {"version": 2, "llm": {"read_timeout": 30}})
        assert app.config["LLM_CONNECT_TIMEOUT"] == 5.0
        assert app.config["LLM_READ_TIMEOUT"] == 30.0
        assert app.config["LLM_MAX_RETRIES"] == 1


def test_apply_hot_config_llm_blank_key_uses_default(app, restore_config):
    """'read_timeout:' with no value parses as None and must fall back, not crash."""
    from lumen.services.config_watcher import apply_hot_config
    with app.app_context():
        apply_hot_config(app, {"version": 2, "llm": {"read_timeout": None}})
        assert app.config["LLM_READ_TIMEOUT"] == 300.0


def test_apply_hot_config_llm_values_are_floats_and_int(app, restore_config):
    """Values are coerced so the SDK never receives a yaml string."""
    from lumen.services.config_watcher import apply_hot_config
    with app.app_context():
        apply_hot_config(app, {"version": 2, "llm": {"connect_timeout": "2.5", "max_retries": "3"}})
        assert app.config["LLM_CONNECT_TIMEOUT"] == 2.5
        assert isinstance(app.config["LLM_CONNECT_TIMEOUT"], float)
        assert app.config["LLM_MAX_RETRIES"] == 3
        assert isinstance(app.config["LLM_MAX_RETRIES"], int)


def test_watcher_reloads_llm_bounds(app, tmp_path, restore_config):
    """A changed llm section is picked up by a hot reload, not just at startup."""
    from unittest.mock import patch

    import yaml

    from lumen.services.config_watcher import _watcher, apply_hot_config

    with app.app_context():
        apply_hot_config(app, {"version": 2, "llm": {"read_timeout": 10, "max_retries": 0}})
        assert app.config["LLM_READ_TIMEOUT"] == 10.0

    config_file = tmp_path / "config.yaml"
    config_file.write_text(yaml.dump({"version": 3, "llm": {"read_timeout": 90, "max_retries": 2}}))

    sleep_count = 0

    def fake_sleep(n):
        nonlocal sleep_count
        sleep_count += 1
        if sleep_count >= 3:
            raise SystemExit("stop")

    mtime_values = [1.0, 2.0]
    mtime_idx = 0

    def fake_getmtime(path):
        nonlocal mtime_idx
        v = mtime_values[mtime_idx] if mtime_idx < len(mtime_values) else 2.0
        mtime_idx += 1
        return v

    with patch("lumen.services.config_watcher.time.sleep", side_effect=fake_sleep), \
         patch("lumen.services.config_watcher.sync_models_from_yaml"), \
         patch("lumen.services.config_watcher.os.path.getmtime", side_effect=fake_getmtime):
        try:
            _watcher(app, str(config_file))
        except SystemExit:
            pass

    with app.app_context():
        assert app.config["LLM_READ_TIMEOUT"] == 90.0
        assert app.config["LLM_MAX_RETRIES"] == 2


def test_shipped_config_example_has_llm_section(app, restore_config):
    """config.yaml.example documents the section and it loads to the stated defaults."""
    from pathlib import Path

    import yaml as _yaml

    from lumen.services.config_watcher import apply_hot_config
    root = Path(__file__).resolve().parents[2]
    data = _yaml.safe_load((root / "config.yaml.example").read_text())
    assert set(data["llm"]) == {"connect_timeout", "read_timeout", "request_timeout", "max_retries"}
    with app.app_context():
        apply_hot_config(app, data)
        assert app.config["LLM_CONNECT_TIMEOUT"] == 5.0
        assert app.config["LLM_READ_TIMEOUT"] == 300.0
        assert app.config["LLM_REQUEST_TIMEOUT"] == 600.0
        assert app.config["LLM_MAX_RETRIES"] == 1


def test_apply_hot_config_stats_fold_settings(app, restore_config):
    from lumen.services.config_watcher import apply_hot_config
    with app.app_context():
        apply_hot_config(app, {"version": 3})
        assert app.config["STATS_FOLD_INTERVAL"] == 60.0
        assert app.config["STATS_FOLD_LAG"] == 300.0
        apply_hot_config(app, {"version": 3, "stats": {"fold_interval": 15, "fold_lag": "45"}})
        assert app.config["STATS_FOLD_INTERVAL"] == 15.0
        assert app.config["STATS_FOLD_LAG"] == 45.0


@pytest.mark.parametrize("bad", [0, -5, "soon", float("inf"), float("nan"), ".inf"])
def test_apply_hot_config_invalid_stats_fold_settings_fall_back(app, restore_config, caplog, bad):
    from lumen.services.config_watcher import apply_hot_config
    with app.app_context():
        apply_hot_config(app, {"version": 3, "stats": {"fold_interval": bad, "fold_lag": bad}})
        assert app.config["STATS_FOLD_INTERVAL"] == 60.0
        assert app.config["STATS_FOLD_LAG"] == 300.0
    messages = [r.getMessage() for r in caplog.records]
    assert any("stats.fold_interval must be a positive number" in m for m in messages)
    assert any("stats.fold_lag must be a positive number" in m for m in messages)


def test_watcher_reloads_stats_fold_settings(app, tmp_path, restore_config):
    """A changed stats section reaches app.config, where the fold thread reads it on its next pass."""
    from unittest.mock import patch

    import yaml

    from lumen.services.config_watcher import _watcher, apply_hot_config
    from lumen.services.stats_fold import fold_interval, fold_lag

    with app.app_context():
        apply_hot_config(app, {"version": 3})
    assert fold_interval(app) == 60.0
    assert fold_lag(app).total_seconds() == 300.0

    config_file = tmp_path / "config.yaml"
    config_file.write_text(yaml.dump({"version": 3, "stats": {"fold_interval": 20, "fold_lag": 90}}))

    sleep_count = 0

    def fake_sleep(n):
        nonlocal sleep_count
        sleep_count += 1
        if sleep_count >= 3:
            raise SystemExit("stop")

    mtime_values = [1.0, 2.0]
    mtime_idx = 0

    def fake_getmtime(path):
        nonlocal mtime_idx
        v = mtime_values[mtime_idx] if mtime_idx < len(mtime_values) else 2.0
        mtime_idx += 1
        return v

    with patch("lumen.services.config_watcher.time.sleep", side_effect=fake_sleep), \
         patch("lumen.services.config_watcher.sync_models_from_yaml"), \
         patch("lumen.services.config_watcher.os.path.getmtime", side_effect=fake_getmtime):
        try:
            _watcher(app, str(config_file))
        except SystemExit:
            # fake_sleep raises SystemExit to end the watcher's loop after the reload.
            pass

    assert fold_interval(app) == 20.0
    assert fold_lag(app).total_seconds() == 90.0


def test_shipped_configs_have_stats_section(app, restore_config):
    from pathlib import Path

    import yaml as _yaml

    from lumen.services.config_watcher import apply_hot_config, validate_config_structure
    root = Path(__file__).resolve().parents[2]
    example = _yaml.safe_load((root / "config.yaml.example").read_text())
    assert example["stats"] == {"fold_interval": 60, "fold_lag": 300}
    dev = _yaml.safe_load((root / "dev.config.yaml").read_text())
    assert set(dev["stats"]) == {"fold_interval", "fold_lag"}
    assert not [e for e in validate_config_structure(dev) if e.startswith("stats")]
    with app.app_context():
        apply_hot_config(app, example)
        assert app.config["STATS_FOLD_INTERVAL"] == 60.0
        assert app.config["STATS_FOLD_LAG"] == 300.0


def test_shipped_config_example_has_no_removed_keys():
    """config.yaml.example must not ship a key that startup rejects."""
    from pathlib import Path

    import yaml as _yaml

    from lumen.services.config_watcher import removed_config_key_errors
    root = Path(__file__).resolve().parents[2]
    data = _yaml.safe_load((root / "config.yaml.example").read_text())
    assert "consent" not in data["api"]
    assert removed_config_key_errors(data) == []


def test_apply_hot_config_does_not_set_api_consent(app, restore_config):
    """The removed api.consent flag no longer maps to an app.config value."""
    from lumen.services.config_watcher import apply_hot_config
    with app.app_context():
        apply_hot_config(app, {"version": 3, "api": {}})
    assert not [k for k in app.config if "CONSENT" in k]


# ---------------------------------------------------------------------------
# validate_config_structure
# ---------------------------------------------------------------------------

def _valid_config():
    return {
        "version": 3,
        "models": [{
            "name": "m",
            "input_cost_per_million": 1.0,
            "output_cost_per_million": 2,
            "endpoints": [{"url": "http://x/v1", "api_key": "k"}],
        }],
    }


def test_validate_config_accepts_valid_config():
    from lumen.services.config_watcher import validate_config_structure
    assert validate_config_structure(_valid_config()) == []


def test_validate_config_accepts_model_without_endpoints():
    from lumen.services.config_watcher import validate_config_structure
    cfg = _valid_config()
    del cfg["models"][0]["endpoints"]
    assert validate_config_structure(cfg) == []


def test_validate_config_rejects_both_chat_and_limit():
    from lumen.services.config_watcher import RATE_LIMIT_CHAT_AND_LIMIT_ERROR, validate_config_structure
    cfg = _valid_config()
    cfg["rate_limiting"] = {"chat": "5 per minute", "limit": "5 per minute"}
    assert RATE_LIMIT_CHAT_AND_LIMIT_ERROR in validate_config_structure(cfg)
    assert "2.7.0" in RATE_LIMIT_CHAT_AND_LIMIT_ERROR


@pytest.mark.parametrize(("key", "value"), [
    ("chat", "lots per minute"),
    ("chat", "30 per minnute"),
    ("chat", ""),
    ("chat", 30),
    ("limit", "lots per minute"),
    ("limit", None),
])
def test_validate_config_rejects_unparseable_chat_or_limit(key, value):
    """flask-limiter drops a limit it cannot parse, leaving chat uncapped, so it is rejected."""
    from lumen.services.config_watcher import validate_config_structure
    cfg = _valid_config()
    cfg["rate_limiting"] = {key: value}
    errors = validate_config_structure(cfg)
    assert len(errors) == 1
    assert f"rate_limiting.{key}" in errors[0]
    assert "not a valid rate limit" in errors[0]


@pytest.mark.parametrize("rate_limiting", [
    {"chat": "5 per minute"},
    {"chat": "5/minute;100/hour"},
    {"limit": "5 per minute"},
    {"chat": "5 per minute", "embedding": "50 per minute", "audio": "2 per minute"},
    None,
])
def test_validate_config_accepts_chat_or_limit_alone(rate_limiting):
    from lumen.services.config_watcher import validate_config_structure
    cfg = _valid_config()
    cfg["rate_limiting"] = rate_limiting
    assert validate_config_structure(cfg) == []


@pytest.mark.parametrize("key", ["clients", "group_rules", "groups", "projects", "users"])
def test_validate_config_rejects_removed_top_level_keys(key):
    from lumen.services.config_watcher import validate_config_structure
    cfg = _valid_config()
    cfg[key] = {}
    assert any(f"'{key}:'" in error for error in validate_config_structure(cfg))


@pytest.mark.parametrize("key", ["access", "blacklist", "graylist", "model_access", "whitelist"])
def test_validate_config_rejects_removed_model_policy_keys(key):
    from lumen.services.config_watcher import validate_config_structure
    cfg = _valid_config()
    cfg["models"][0][key] = "allowed"
    assert any(f"m.{key}" in error for error in validate_config_structure(cfg))


def test_validate_config_rejects_removed_default_model_access():
    from lumen.services.config_watcher import validate_config_structure
    cfg = _valid_config()
    cfg["defaults"] = {"models": {"access": "allowed"}}
    assert any("defaults.models.access" in error for error in validate_config_structure(cfg))


@pytest.mark.parametrize("consent", [True, False, None])
def test_validate_config_rejects_removed_api_consent(consent):
    from lumen.services.config_watcher import removed_config_key_errors, validate_config_structure
    cfg = _valid_config()
    cfg["api"] = {"consent": consent}
    expected = "`api.consent` was removed; API requests always require model acknowledgment. Delete the key"
    assert removed_config_key_errors(cfg) == [expected]
    assert expected in validate_config_structure(cfg)


def test_validate_config_accepts_api_without_consent():
    from lumen.services.config_watcher import validate_config_structure
    cfg = _valid_config()
    cfg["api"] = {"prometheus": {"enabled": False}}
    assert validate_config_structure(cfg) == []


def test_validate_config_rejects_missing_version():
    from lumen.services.config_watcher import validate_config_structure
    cfg = _valid_config()
    del cfg["version"]
    assert any("version" in e for e in validate_config_structure(cfg))


def test_validate_config_rejects_missing_model_name():
    from lumen.services.config_watcher import validate_config_structure
    cfg = _valid_config()
    del cfg["models"][0]["name"]
    assert any("name" in e for e in validate_config_structure(cfg))


def test_validate_config_rejects_non_numeric_costs():
    from lumen.services.config_watcher import validate_config_structure
    cfg = _valid_config()
    cfg["models"][0]["input_cost_per_million"] = "cheap"
    errors = validate_config_structure(cfg)
    assert any("input_cost_per_million" in e for e in errors)


@pytest.mark.parametrize("value", [True, False])
def test_validate_config_accepts_boolean_auto_price(value):
    from lumen.services.config_watcher import validate_config_structure
    cfg = _valid_config()
    cfg["models"][0]["auto_price"] = value
    assert validate_config_structure(cfg) == []


def test_validate_config_rejects_non_boolean_auto_price():
    from lumen.services.config_watcher import validate_config_structure
    cfg = _valid_config()
    cfg["models"][0]["auto_price"] = "yes"
    assert any("auto_price" in e for e in validate_config_structure(cfg))


@pytest.mark.parametrize("value", [True, False])
def test_validate_config_accepts_boolean_auto_cache_price(value):
    from lumen.services.config_watcher import validate_config_structure
    cfg = _valid_config()
    cfg["models"][0]["auto_cache_price"] = value
    assert validate_config_structure(cfg) == []


def test_validate_config_rejects_non_boolean_auto_cache_price():
    from lumen.services.config_watcher import validate_config_structure
    cfg = _valid_config()
    cfg["models"][0]["auto_cache_price"] = "yes"
    assert any("auto_cache_price" in e for e in validate_config_structure(cfg))


def test_validate_config_rejects_missing_costs():
    from lumen.services.config_watcher import validate_config_structure
    cfg = _valid_config()
    del cfg["models"][0]["output_cost_per_million"]
    assert any("output_cost_per_million" in e for e in validate_config_structure(cfg))


def test_validate_config_rejects_endpoint_without_url_or_key():
    from lumen.services.config_watcher import validate_config_structure
    cfg = _valid_config()
    cfg["models"][0]["endpoints"] = [{"api_key": "k"}, {"url": "http://y/v1"}]
    errors = validate_config_structure(cfg)
    assert any("url" in e for e in errors)
    assert any("api_key" in e for e in errors)


def test_validate_config_rejects_non_mapping():
    from lumen.services.config_watcher import validate_config_structure
    assert validate_config_structure(["not", "a", "dict"]) == ["config must be a YAML mapping"]


def _run_watcher(app, config_file, polls, sync, apply_hot_config=None, mtime_change_at=2):
    """Drive ``_watcher`` for ``polls`` iterations with a faked clock. The file's
    mtime changes once, on poll ``mtime_change_at``; ``sync`` replaces
    ``sync_models_from_yaml`` and ``apply_hot_config`` (optional) the in-memory
    application step."""
    from unittest.mock import patch

    from lumen.services.config_watcher import _watcher

    sleep_count = 0

    def fake_sleep(n):
        nonlocal sleep_count
        sleep_count += 1
        if sleep_count > polls:
            raise SystemExit("stop")

    def fake_getmtime(path):
        return 2.0 if sleep_count >= mtime_change_at else 1.0

    patches = [
        patch("lumen.services.config_watcher.sync_models_from_yaml", side_effect=sync),
        patch("lumen.services.config_watcher.time.sleep", side_effect=fake_sleep),
        patch("lumen.services.config_watcher.os.path.getmtime", side_effect=fake_getmtime),
    ]
    if apply_hot_config is not None:
        patches.append(patch("lumen.services.config_watcher.apply_hot_config", side_effect=apply_hot_config))
    for p in patches:
        p.start()
    try:
        _watcher(app, str(config_file))
    except SystemExit:
        pass
    finally:
        for p in patches:
            p.stop()


def test_watcher_backs_off_repeated_sync_failures_and_warns_once(app, tmp_path, restore_config, caplog):
    """A sync that keeps failing is retried after 1, 2, 4, ... polls — not on every
    poll — and only the first failure is a warning; the repeats are debug-level.
    Once the sync succeeds the pending file is applied and logged as reloaded."""
    import yaml

    config_file = tmp_path / "config.yaml"
    config_file.write_text(yaml.dump({"version": 3, "app": {"name": "Backoff"}}))

    attempts = []

    def flaky_sync(data, source):
        attempts.append(len(caplog.records))
        if len(attempts) <= 4:
            raise RuntimeError("db down")

    # Polls: 1 = initial mtime, 2 = change → attempt 1 fails, 3 = attempt 2 (after 1 poll),
    # 5 = attempt 3 (after 2 polls), 9 = attempt 4 (after 4 polls), 17 = attempt 5 succeeds.
    # app.logger ("lumen") is pinned to INFO, so the watcher's child logger needs
    # its own DEBUG level for the repeat-failure records to be captured.
    with caplog.at_level(logging.DEBUG), \
         caplog.at_level(logging.DEBUG, logger="lumen.services.config_watcher"):
        _run_watcher(app, config_file, polls=20, sync=flaky_sync)

    assert len(attempts) == 5
    watcher_records = [r for r in caplog.records if r.name == "lumen.services.config_watcher"]
    failures = [r for r in watcher_records if "sync_models_from_yaml failed" in r.getMessage()]
    assert [r.levelno for r in failures] == [logging.WARNING, logging.DEBUG, logging.DEBUG, logging.DEBUG]
    assert [m.split("retrying in ")[1].split(" s")[0] for m in (r.getMessage() for r in failures)] == ["5", "10", "20", "40"]
    assert any("succeeded after retry" in r.getMessage() for r in watcher_records)
    assert sum(1 for r in caplog.records if r.getMessage() == "config.yaml reloaded") == 1
    with app.app_context():
        assert app.config.get("APP_NAME") == "Backoff"


def test_watcher_retry_schedule_spacing(app, tmp_path, restore_config):
    """The attempts land on the polls the backoff schedule predicts."""
    import yaml

    config_file = tmp_path / "config.yaml"
    config_file.write_text(yaml.dump({"version": 3, "app": {"name": "Spacing"}}))

    from unittest.mock import patch

    from lumen.services.config_watcher import _watcher

    sleep_count = 0
    attempt_polls = []

    def fake_sleep(n):
        nonlocal sleep_count
        sleep_count += 1
        if sleep_count > 17:
            raise SystemExit("stop")

    def always_fail(data, source):
        attempt_polls.append(sleep_count)
        raise RuntimeError("db down")

    with patch("lumen.services.config_watcher.sync_models_from_yaml", side_effect=always_fail), \
         patch("lumen.services.config_watcher.time.sleep", side_effect=fake_sleep), \
         patch("lumen.services.config_watcher.os.path.getmtime", side_effect=lambda p: 2.0 if sleep_count >= 2 else 1.0):
        try:
            _watcher(app, str(config_file))
        except SystemExit:
            pass

    assert attempt_polls == [2, 3, 5, 9, 17]


@pytest.mark.parametrize("bad_kind", ["malformed_yaml", "version_2", "read_failure"])
def test_watcher_rejected_replacement_drops_pending_candidate(
    app, tmp_path, restore_config, caplog, bad_kind,
):
    """A file revision that fails to read, parse, or validate discards the pending
    candidate from the previous revision: a sync left in backoff for the old file
    is never applied once that file is no longer on disk, and a later corrected
    replacement is picked up normally."""
    import builtins
    from unittest.mock import patch

    import yaml

    from lumen.services.config_watcher import _watcher

    bad_replacement = {
        "malformed_yaml": "version: 3\napp: [unclosed\n",
        "version_2": yaml.dump({"version": 2, "app": {"name": "C"}}),
        "read_failure": None,
    }[bad_kind]

    config_file = tmp_path / "config.yaml"
    config_file.write_text(yaml.dump({"version": 3, "app": {"name": "B"}}))
    with app.app_context():
        app.config["APP_NAME"] = "Original"

    sleep_count = 0

    def fake_sleep(n):
        nonlocal sleep_count
        sleep_count += 1
        if sleep_count > 10:
            raise SystemExit("stop")

    def fake_getmtime(path):
        # Poll 3 replaces the still-pending config with the rejected file;
        # poll 8 replaces it with a corrected one.
        if sleep_count == 3 and bad_replacement is not None:
            config_file.write_text(bad_replacement)
        elif sleep_count == 8:
            config_file.write_text(yaml.dump({"version": 3, "app": {"name": "D"}}))
        if sleep_count < 2:
            return 1.0
        if sleep_count < 3:
            return 2.0
        if sleep_count < 8:
            return 3.0
        return 4.0

    real_open = builtins.open

    def fake_open(file, *args, **kwargs):
        if bad_kind == "read_failure" and sleep_count == 3 and str(file) == str(config_file):
            raise OSError("disk error")
        return real_open(file, *args, **kwargs)

    sync_calls = []

    def flaky_sync(data, source):
        sync_calls.append(data["app"]["name"])
        if data["app"]["name"] == "B":
            raise RuntimeError("db down")

    with caplog.at_level(logging.INFO), \
         patch("lumen.services.config_watcher.sync_models_from_yaml", side_effect=flaky_sync), \
         patch("lumen.services.config_watcher.time.sleep", side_effect=fake_sleep), \
         patch("lumen.services.config_watcher.os.path.getmtime", side_effect=fake_getmtime), \
         patch("builtins.open", side_effect=fake_open):
        try:
            _watcher(app, str(config_file))
        except SystemExit:
            pass

    assert sync_calls == ["B", "D"]
    assert sum(1 for r in caplog.records if r.getMessage() == "config.yaml reloaded") == 1
    with app.app_context():
        assert app.config.get("APP_NAME") == "D"
        assert app.config["YAML_DATA"]["app"]["name"] == "D"


def test_watcher_does_not_resync_after_in_memory_apply_failure(app, tmp_path, restore_config, caplog):
    """When the model sync commits but applying in-memory settings raises, the
    database already matches the file: log the failure once and stop — the file
    is not re-synced on later polls and is not reported as reloaded."""
    import yaml

    config_file = tmp_path / "config.yaml"
    config_file.write_text(yaml.dump({"version": 3, "app": {"name": "ApplyFails"}}))

    sync_calls = []

    def ok_sync(data, source):
        sync_calls.append(data["app"]["name"])

    def broken_apply(app_, data):
        raise RuntimeError("bad in-memory setting")

    with caplog.at_level(logging.INFO):
        _run_watcher(app, config_file, polls=8, sync=ok_sync, apply_hot_config=broken_apply)

    assert sync_calls == ["ApplyFails"]
    messages = [r.getMessage() for r in caplog.records]
    assert sum(1 for m in messages if "applying in-memory settings failed" in m) == 1
    assert "config.yaml reloaded" not in messages
    with app.app_context():
        assert app.config["YAML_DATA"]["app"]["name"] == "ApplyFails"


@pytest.mark.parametrize("stats", [
    {"fold_interval": 30},
    {"fold_lag": 600},
    {"fold_interval": 0.5, "fold_lag": 120},
    {},
])
def test_validate_config_structure_accepts_stats(stats):
    from lumen.services.config_watcher import validate_config_structure
    cfg = _valid_config()
    cfg["stats"] = stats
    assert validate_config_structure(cfg) == []


@pytest.mark.parametrize("key", ["fold_interval", "fold_lag"])
@pytest.mark.parametrize("bad", [0, -1, "60", True, float("inf"), float("-inf"), float("nan")])
def test_validate_config_structure_rejects_bad_stats(key, bad):
    from lumen.services.config_watcher import validate_config_structure
    cfg = _valid_config()
    cfg["stats"] = {key: bad}
    assert f"stats.{key} must be a positive number of seconds" in validate_config_structure(cfg)


def test_validate_config_structure_rejects_non_mapping_stats():
    from lumen.services.config_watcher import validate_config_structure
    cfg = _valid_config()
    cfg["stats"] = [60]
    assert "stats: must be a mapping" in validate_config_structure(cfg)


def test_validate_config_structure_rejects_yaml_infinity_and_nan():
    """The editor validates parsed yaml, where `.inf` / `.nan` are floats."""
    import yaml as _yaml

    from lumen.services.config_watcher import validate_config_structure
    for text in ("stats: {fold_interval: .inf}", "stats: {fold_lag: .nan}"):
        cfg = _valid_config()
        cfg.update(_yaml.safe_load(text))
        assert any(e.startswith("stats.") for e in validate_config_structure(cfg)), text

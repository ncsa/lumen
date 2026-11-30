"""The scheduling config block: parsing, bounds, and validation on every load path."""
import logging
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml
from sqlalchemy import select

from lumen.commands import sync_models_from_yaml
from lumen.extensions import db
from lumen.models.model_config import ModelConfig
from lumen.services.config_watcher import (
    MASK,
    RESTART_REQUIRED,
    SENSITIVE_KEYS,
    _check_restart_required,
    _watcher,
    apply_hot_config,
    mask_config_secrets,
    restore_config_secrets,
    validate_config_structure,
)
from lumen.services.scheduling_config import (
    ModelSchedulingOverride,
    SchedulingConfig,
    SchedulingDefaults,
    parse_scheduling,
    scheduling_config_errors,
)

ROOT = Path(__file__).resolve().parents[2]


def _model(**extra):
    return {"name": "sched-model", "input_cost_per_million": 1.0, "output_cost_per_million": 2.0,
            "endpoints": [{"url": "http://gpu/v1", "api_key": "k"}], **extra}


# --- parsing --------------------------------------------------------------------


@pytest.mark.parametrize("data", [{}, {"scheduling": None}, {"scheduling": {}}, None])
def test_missing_block_gives_defaults(data):
    cfg = parse_scheduling(data)
    assert cfg == SchedulingConfig()
    assert cfg.enabled is True
    assert cfg.store.url is None
    assert (cfg.defaults.max_inflight, cfg.defaults.max_queue, cfg.defaults.max_wait) == (16, 200, 120)
    assert (cfg.defaults.affinity_ttl, cfg.defaults.affinity_grace) == (300, 2)
    assert (cfg.priority.default, cfg.priority.max_advantage) == (0, 60)
    assert (cfg.priority.usage_half_life, cfg.priority.usage_weight) == (1800, 5)


def test_overrides_are_parsed():
    cfg = parse_scheduling({"scheduling": {
        "enabled": False,
        "store": {"url": "rediss://user:pw@redis:6380/1"},
        "defaults": {"max_inflight": 4, "max_wait": 30.5},
        "priority": {"default": -2, "usage_weight": 0},
    }})
    assert cfg.enabled is False
    assert cfg.store.url == "rediss://user:pw@redis:6380/1"
    assert cfg.defaults.max_inflight == 4
    assert cfg.defaults.max_wait == 30.5
    assert cfg.defaults.max_queue == 200
    assert cfg.priority.default == -2
    assert cfg.priority.usage_weight == 0


def test_parse_raises_value_error_with_every_problem():
    with pytest.raises(ValueError) as exc:
        parse_scheduling({"scheduling": {"defaults": {"max_inflight": 0, "max_wait": -1}}})
    assert "scheduling.defaults.max_inflight" in str(exc.value)
    assert "scheduling.defaults.max_wait" in str(exc.value)


# --- bounds (decision 9) ----------------------------------------------------------

_ACCEPTED = [
    ("defaults", "max_inflight", 1),
    ("defaults", "max_queue", 0),
    ("defaults", "max_wait", 0.001),
    ("defaults", "affinity_ttl", 0),
    ("defaults", "affinity_grace", 0),
    ("priority", "default", -100),
    ("priority", "default", 7.5),
    ("priority", "max_advantage", 0),
    ("priority", "usage_half_life", 0.5),
    ("priority", "usage_weight", 0),
]

_REJECTED = [
    ("defaults", "max_inflight", 0),
    ("defaults", "max_inflight", 1.5),
    ("defaults", "max_inflight", True),
    ("defaults", "max_inflight", "4"),
    ("defaults", "max_queue", -1),
    ("defaults", "max_queue", False),
    ("defaults", "max_wait", 0),
    ("defaults", "max_wait", "120"),
    ("defaults", "max_wait", float("inf")),
    ("defaults", "affinity_ttl", -1),
    ("defaults", "affinity_grace", -0.5),
    ("priority", "default", True),
    ("priority", "default", float("nan")),
    ("priority", "max_advantage", -1),
    ("priority", "usage_half_life", 0),
    ("priority", "usage_weight", -1),
    ("priority", "usage_weight", "5"),
]


@pytest.mark.parametrize(("section", "key", "value"), _ACCEPTED)
def test_edge_values_are_accepted(section, key, value):
    assert scheduling_config_errors({"scheduling": {section: {key: value}}}) == []


@pytest.mark.parametrize(("section", "key", "value"), _REJECTED)
def test_out_of_range_values_are_rejected(section, key, value):
    errors = scheduling_config_errors({"scheduling": {section: {key: value}}})
    assert len(errors) == 1
    assert errors[0].startswith(f"scheduling.{section}.{key}: ")


@pytest.mark.parametrize("value", [1, 0, "yes", "true"])
def test_enabled_must_be_a_bool(value):
    assert scheduling_config_errors({"scheduling": {"enabled": value}}) == [
        "scheduling.enabled: Input should be a valid boolean"
    ]


@pytest.mark.parametrize("block", [
    {"enabeld": False},
    {"defaults": {"max_inflght": 4}},
    {"priority": {"max_advantag": 1}},
    {"store": {"uri": "redis://x"}},
])
def test_unknown_keys_are_rejected(block):
    errors = scheduling_config_errors({"scheduling": block})
    assert len(errors) == 1
    assert errors[0].endswith(": unknown key")


@pytest.mark.parametrize("block", ["off", ["enabled"], {"defaults": 5}])
def test_non_mapping_sections_are_rejected(block):
    errors = scheduling_config_errors({"scheduling": block})
    assert len(errors) == 1
    assert errors[0].endswith(": must be a mapping")


@pytest.mark.parametrize("url", ["redis://localhost:6379/0", "rediss://u:p@h:6380/2"])
def test_redis_store_urls_are_accepted(url):
    assert scheduling_config_errors({"scheduling": {"store": {"url": url}}}) == []


def test_empty_store_url_means_unset():
    assert parse_scheduling({"scheduling": {"store": {"url": ""}}}).store.url is None


@pytest.mark.parametrize("url", [
    "unix:///var/run/redis.sock", "memory://", "http://redis:6379", "localhost:6379", 6379,
])
def test_non_redis_store_urls_are_rejected(url):
    errors = scheduling_config_errors({"scheduling": {"store": {"url": url}}})
    assert len(errors) == 1
    assert errors[0].startswith("scheduling.store.url: ")


def test_store_url_error_does_not_echo_the_secret():
    errors = scheduling_config_errors({"scheduling": {"store": {"url": "unix://:hunter2@/sock"}}})
    assert errors == ["scheduling.store.url: must start with redis:// or rediss://"]


# --- per-model and per-endpoint ---------------------------------------------------


def test_model_override_has_every_default_key_and_no_priority():
    assert set(ModelSchedulingOverride.model_fields) == set(SchedulingDefaults.model_fields)


@pytest.mark.parametrize(("key", "value"), [(k, v) for s, k, v in _ACCEPTED if s == "defaults"])
def test_model_override_edge_values_are_accepted(key, value):
    assert scheduling_config_errors({"models": [_model(scheduling={key: value})]}) == []


@pytest.mark.parametrize(("key", "value"), [(k, v) for s, k, v in _REJECTED if s == "defaults"])
def test_model_override_bad_values_are_labelled_with_the_model(key, value):
    errors = scheduling_config_errors({"models": [_model(scheduling={key: value})]})
    assert len(errors) == 1
    assert errors[0].startswith(f"sched-model: scheduling.{key}: ")


def test_model_override_rejects_priority_and_typos():
    errors = scheduling_config_errors({"models": [_model(scheduling={"priority": {"default": 1}})]})
    assert errors == ["sched-model: scheduling.priority: unknown key"]


def test_model_without_a_name_is_labelled_by_index():
    model = _model(scheduling={"max_queue": -1})
    del model["name"]
    assert scheduling_config_errors({"models": [model]}) == [
        "models[0]: scheduling.max_queue: Input should be greater than or equal to 0"
    ]


def test_null_model_scheduling_is_no_override():
    assert scheduling_config_errors({"models": [_model(scheduling=None)]}) == []


@pytest.mark.parametrize("value", [1, 64, None])
def test_endpoint_max_inflight_accepted(value):
    model = _model()
    model["endpoints"][0]["max_inflight"] = value
    assert scheduling_config_errors({"models": [model]}) == []


@pytest.mark.parametrize("value", [0, -1, 2.0, True, "4"])
def test_endpoint_max_inflight_rejected_with_labels(value):
    model = _model()
    model["endpoints"].append({"url": "http://gpu2/v1", "api_key": "k", "max_inflight": value})
    errors = scheduling_config_errors({"models": [model]})
    assert len(errors) == 1
    assert errors[0].startswith("sched-model: endpoints[1].max_inflight: ")


@pytest.mark.parametrize("data", [
    None, [], "x", {"models": "nope"}, {"models": ["nope"]},
    {"models": [_model(endpoints="nope")]}, {"models": [_model(endpoints=["nope"])]},
])
def test_shapes_owned_by_the_structural_check_are_skipped(data):
    assert scheduling_config_errors(data) == []


# --- the three validation paths (decision 6) ----------------------------------------


def test_validate_config_structure_returns_scheduling_errors():
    data = {"version": 3, "scheduling": {"defaults": {"max_inflight": 0}},
            "models": [_model(scheduling={"max_wait": 0})]}
    errors = validate_config_structure(data)
    assert "scheduling.defaults.max_inflight: Input should be greater than or equal to 1" in errors
    assert "sched-model: scheduling.max_wait: Input should be greater than 0" in errors


def test_validate_config_structure_accepts_a_valid_block():
    model = _model(scheduling={"max_inflight": 2})
    model["endpoints"][0]["max_inflight"] = 1
    assert validate_config_structure({"version": 3, "scheduling": {"enabled": False}, "models": [model]}) == []


@pytest.mark.parametrize("bad", [
    {"scheduling": {"defaults": {"max_queue": -1}}},
    {"model_scheduling": {"max_inflight": 0}},
    {"endpoint_max_inflight": 0},
])
def test_sync_models_from_yaml_raises_and_writes_nothing(app, bad):
    with app.app_context():
        sync_models_from_yaml({"models": [_model()]})
        before = db.session.execute(select(ModelConfig).filter_by(model_name="sched-model")).scalar_one()
        assert float(before.input_cost_per_million) == 1.0

        changed = _model(input_cost_per_million=9.0)
        if "model_scheduling" in bad:
            changed["scheduling"] = bad["model_scheduling"]
        if "endpoint_max_inflight" in bad:
            changed["endpoints"][0]["max_inflight"] = bad["endpoint_max_inflight"]
        data = {"models": [changed, _model(name="new-model")]}
        if "scheduling" in bad:
            data["scheduling"] = bad["scheduling"]
        with pytest.raises(ValueError, match="scheduling|max_inflight"):
            sync_models_from_yaml(data)

        db.session.rollback()
        db.session.expire_all()
        after = db.session.execute(select(ModelConfig).filter_by(model_name="sched-model")).scalar_one()
        assert float(after.input_cost_per_million) == 1.0
        assert db.session.execute(select(ModelConfig).filter_by(model_name="new-model")).scalar_one_or_none() is None


def test_watcher_skips_a_bad_scheduling_block_without_retrying(app, tmp_path, restore_config, caplog):
    """One watcher run on a bad file: "reload skipped", and the sync is never attempted."""
    config_file = tmp_path / "config.yaml"
    config_file.write_text(yaml.safe_dump({
        "version": 3, "app": {"name": "BadScheduling"},
        "scheduling": {"defaults": {"max_inflight": 0}}, "models": [],
    }))
    app.config["APP_NAME"] = "Original"
    sleeps = 0

    def fake_sleep(_n):
        nonlocal sleeps
        sleeps += 1
        if sleeps > 6:
            raise SystemExit("stop")

    with caplog.at_level(logging.ERROR, logger="lumen.services.config_watcher"), \
         patch("lumen.services.config_watcher.time.sleep", side_effect=fake_sleep), \
         patch("lumen.services.config_watcher.os.path.getmtime",
               side_effect=lambda _p: 2.0 if sleeps >= 2 else 1.0), \
         patch("lumen.services.config_watcher.sync_models_from_yaml") as sync:
        with pytest.raises(SystemExit):
            _watcher(app, str(config_file))

    sync.assert_not_called()
    assert app.config["APP_NAME"] == "Original"
    skipped = [r.getMessage() for r in caplog.records if "reload skipped" in r.getMessage()]
    assert len(skipped) == 1
    assert "scheduling.defaults.max_inflight" in skipped[0]


# --- apply_hot_config --------------------------------------------------------------


def test_apply_hot_config_stores_the_parsed_block(app, restore_config):
    with app.app_context():
        apply_hot_config(app, {"scheduling": {"enabled": False, "defaults": {"max_queue": 0}}})
    assert app.config["SCHEDULING"].enabled is False
    assert app.config["SCHEDULING"].defaults.max_queue == 0

    with app.app_context():
        apply_hot_config(app, {})
    assert app.config["SCHEDULING"] == SchedulingConfig()


def test_apply_hot_config_turns_scheduling_off_on_a_bad_block(app, restore_config, caplog):
    with caplog.at_level(logging.ERROR, logger="lumen.services.config_watcher"), app.app_context():
        apply_hot_config(app, {"scheduling": {"defaults": {"max_inflight": 0}},
                               "app": {"name": "StillApplied"}})
    assert app.config["SCHEDULING"] == SchedulingConfig(enabled=False)
    assert app.config["APP_NAME"] == "StillApplied"
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    assert "scheduling is off" in errors[0].getMessage()
    assert "scheduling.defaults.max_inflight" in errors[0].getMessage()


# --- restart-only and secret ---------------------------------------------------------


def test_store_url_is_restart_only_and_enabled_is_not():
    assert ("scheduling", "store", "url") in RESTART_REQUIRED
    assert not any(path[0] == "scheduling" and path != ("scheduling", "store", "url")
                   for path in RESTART_REQUIRED)


def test_changing_store_url_warns_but_enabled_does_not(caplog):
    old = {"scheduling": {"enabled": True, "store": {"url": "redis://a/0"}}}
    with caplog.at_level(logging.WARNING, logger="lumen.services.config_watcher"):
        _check_restart_required(old, {"scheduling": {"enabled": False, "store": {"url": "redis://a/0"}}})
    assert caplog.records == []
    with caplog.at_level(logging.WARNING, logger="lumen.services.config_watcher"):
        _check_restart_required(old, {"scheduling": {"enabled": True, "store": {"url": "redis://b/0"}}})
    assert any("scheduling.store.url" in r.getMessage() for r in caplog.records)


def test_store_url_is_masked_and_restored():
    assert ("scheduling", "store", "url") in SENSITIVE_KEYS
    on_disk = {"scheduling": {"enabled": True, "store": {"url": "redis://:secret@redis:6379/1"}}}
    sent = yaml.safe_load(yaml.safe_dump(on_disk))
    mask_config_secrets(sent)
    assert sent["scheduling"]["store"]["url"] == MASK
    assert sent["scheduling"]["enabled"] is True
    restore_config_secrets(sent, on_disk)
    assert sent == on_disk


# --- shipped configs ------------------------------------------------------------------


def test_config_example_scheduling_block_is_valid_and_at_defaults():
    data = yaml.safe_load((ROOT / "config.yaml.example").read_text())
    assert scheduling_config_errors(data) == []
    assert parse_scheduling(data) == SchedulingConfig()
    phi3 = next(m for m in data["models"] if m["name"] == "phi3")
    assert phi3["scheduling"] and any("max_inflight" in ep for ep in phi3["endpoints"])


def test_dev_config_turns_scheduling_off():
    data = yaml.safe_load((ROOT / "dev.config.yaml").read_text())
    assert scheduling_config_errors(data) == []
    assert parse_scheduling(data).enabled is False

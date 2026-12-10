"""sync_models_from_yaml writes, updates and clears the scheduling override columns."""
from sqlalchemy import select

from lumen.commands import sync_models_from_yaml
from lumen.extensions import db
from lumen.models.model_config import ModelConfig
from lumen.models.model_endpoint import ModelEndpoint

_SCHED = ("max_inflight", "max_queue", "max_wait", "affinity_ttl", "affinity_grace")


def _model(scheduling=None, endpoints=None):
    model = {"name": "sched-sync", "input_cost_per_million": 1.0, "output_cost_per_million": 2.0,
             "endpoints": endpoints or [{"url": "http://gpu-a/v1", "api_key": "k"}]}
    if scheduling is not None:
        model["scheduling"] = scheduling
    return model


def _overrides():
    config = db.session.execute(select(ModelConfig).filter_by(model_name="sched-sync")).scalar_one()
    db.session.refresh(config)
    return {key: getattr(config, f"sched_{key}") for key in _SCHED}


def _endpoint_limits():
    rows = db.session.execute(
        select(ModelEndpoint).join(ModelConfig).where(ModelConfig.model_name == "sched-sync")
    ).scalars().all()
    for row in rows:
        db.session.refresh(row)
    return {row.url: row.max_inflight for row in rows if row.active}


def test_model_overrides_set_change_and_clear(app):
    with app.app_context():
        sync_models_from_yaml({"models": [_model()]})
        assert _overrides() == dict.fromkeys(_SCHED)

        sync_models_from_yaml({"models": [_model({
            "max_inflight": 8, "max_queue": 0, "max_wait": 30.5, "affinity_ttl": 0, "affinity_grace": 0,
        })]})
        # 0 is a real setting for these three keys, so it must be stored as 0, never NULL.
        assert _overrides() == {"max_inflight": 8, "max_queue": 0, "max_wait": 30.5,
                                "affinity_ttl": 0, "affinity_grace": 0}

        sync_models_from_yaml({"models": [_model({"max_inflight": 4, "max_wait": 60})]})
        assert _overrides() == {"max_inflight": 4, "max_queue": None, "max_wait": 60,
                                "affinity_ttl": None, "affinity_grace": None}

        sync_models_from_yaml({"models": [_model(None)]})
        assert _overrides() == dict.fromkeys(_SCHED)


def test_endpoint_max_inflight_on_insert_update_and_clear(app):
    a = {"url": "http://gpu-a/v1", "api_key": "k"}
    with app.app_context():
        # Insert branch: a new endpoint gets its limit, and one without a limit gets NULL.
        sync_models_from_yaml({"models": [_model(endpoints=[{**a, "max_inflight": 2}])]})
        assert _endpoint_limits() == {"http://gpu-a/v1": 2}
        sync_models_from_yaml({"models": [_model(endpoints=[
            {**a, "max_inflight": 2}, {"url": "http://gpu-b/v1", "api_key": "k"},
        ])]})
        assert _endpoint_limits() == {"http://gpu-a/v1": 2, "http://gpu-b/v1": None}

        # Update branch: change, set, then clear.
        sync_models_from_yaml({"models": [_model(endpoints=[
            {**a, "max_inflight": 6}, {"url": "http://gpu-b/v1", "api_key": "k", "max_inflight": 3},
        ])]})
        assert _endpoint_limits() == {"http://gpu-a/v1": 6, "http://gpu-b/v1": 3}
        sync_models_from_yaml({"models": [_model(endpoints=[a, {"url": "http://gpu-b/v1", "api_key": "k"}])]})
        assert _endpoint_limits() == {"http://gpu-a/v1": None, "http://gpu-b/v1": None}

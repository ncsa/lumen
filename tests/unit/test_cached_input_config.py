"""Cached-input and cache-write model pricing in YAML validation and database sync."""

import pytest
from sqlalchemy import select

from lumen.commands import sync_models_from_yaml
from lumen.extensions import db
from lumen.models.model_config import ModelConfig
from lumen.services.config_watcher import validate_config_structure

CACHE_PRICE_FIELDS = ("cached_input_cost_per_million", "cache_write_cost_per_million")


@pytest.mark.parametrize("field", CACHE_PRICE_FIELDS)
@pytest.mark.parametrize("rate", [None, 0, 0.25])
def test_cache_price_accepts_null_zero_and_positive(field, rate):
    model = {"name": "cached-price", "input_cost_per_million": 1.0,
             "output_cost_per_million": 2.0, field: rate}
    assert validate_config_structure({"version": 3, "models": [model]}) == []


def test_cache_prices_omitted_is_valid():
    model = {"name": "cached-price", "input_cost_per_million": 1.0, "output_cost_per_million": 2.0}
    assert validate_config_structure({"version": 3, "models": [model]}) == []


@pytest.mark.parametrize("field", CACHE_PRICE_FIELDS)
@pytest.mark.parametrize("rate", [True, "0.25", -0.1, float("nan"), float("inf")])
def test_cache_price_rejects_invalid_values(field, rate):
    model = {"name": "cached-price", "input_cost_per_million": 1.0,
             "output_cost_per_million": 2.0, field: rate}
    assert any(field in error for error in validate_config_structure({"version": 3, "models": [model]}))


@pytest.mark.parametrize("field", CACHE_PRICE_FIELDS)
def test_cache_price_syncs_and_clears_when_omitted(app, field):
    model = {"name": "cached-price", "input_cost_per_million": 1.0,
             "output_cost_per_million": 2.0, field: 0}
    with app.app_context():
        sync_models_from_yaml({"models": [model]}, "reload")
        config = db.session.execute(select(ModelConfig).filter_by(model_name="cached-price")).scalar_one()
        assert getattr(config, field) == 0

        model[field] = 0.25
        sync_models_from_yaml({"models": [model]}, "reload")
        db.session.refresh(config)
        assert float(getattr(config, field)) == 0.25

        model.pop(field)
        sync_models_from_yaml({"models": [model]}, "reload")
        db.session.refresh(config)
        assert getattr(config, field) is None

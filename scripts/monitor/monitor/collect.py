"""The price run: Lumen prices, the models.dev range and hardware cost.

Each run re-reads the config and overwrites today's rows with the latest
values, so running it several times a day keeps one row per model and source.
"""

import logging
from datetime import datetime

from sqlalchemy.orm import sessionmaker

from monitor import hardware, lumen_api, modelsdev
from monitor.config import Config, ConfigStore, ModelHardware
from monitor.daily import daily_rows, local_day, upsert_daily
from monitor.db import utcnow
from monitor.models import SOURCES, DailyStat

log = logging.getLogger(__name__)


def _avg_healthy(row: DailyStat, model: dict) -> float:
    """Average healthy instances today from the probe counters on the model's lumen `row`, or the current count before any probe."""
    if row.polls:
        return row.healthy_sum / row.polls
    return float(model["healthy"] or 0)


def _hardware_values(config: Config, entry: ModelHardware | None, avg_healthy: float) -> dict | None:
    hw = config.entry_hardware(entry)
    if hw is None:
        return None
    gpu, gpus = hw
    return {
        "daily_cost": hardware.daily_cost(gpu, gpus, config.kwh, avg_healthy),
        "gpu": entry.gpu,
        "gpus": gpus,
        "gpu_price": gpu.price,
        "energy": gpu.energy,
        "kwh": config.kwh,
        "avg_healthy": avg_healthy,
    }


def collect_prices(store: ConfigStore, session_factory: sessionmaker, now: datetime | None = None) -> dict:
    """Upsert today's lumen, models.dev and hardware rows; returns the number of rows per source.

    Raises when Lumen cannot be read, since its model list drives the run.
    A models.dev failure only skips the models.dev rows.
    """
    store.reload()
    config = store.current
    timeout = config.refresh.timeout.total_seconds()
    day = local_day(now or utcnow(), config.timezone)

    models = lumen_api.fetch_models(config.lumen_url, config.lumen_api_key, timeout)
    dev_models = modelsdev.fetch_modelsdev(timeout)
    if not dev_models:
        log.warning("models.dev returned no models; skipping the models.dev rows")
    price_index = modelsdev.build_price_index(dev_models)
    entries = config.match_models([model["id"] for model in models])

    written = {"lumen": 0, "models.dev": 0, "hardware": 0}
    with session_factory() as session:
        rows = daily_rows(session, day, SOURCES)
        for model in models:
            model_id = model["id"]
            lumen_row = upsert_daily(session, day, model_id, "lumen", rows=rows, input_price=model["input_price"], output_price=model["output_price"],
                                     cached_input_price=model["cached_input_price"], cache_write_price=model["cache_write_price"])
            written["lumen"] += 1

            entry = entries.get(model_id)
            dev_match = modelsdev.match(model_id, model["root"], dev_models, pin=entry.modelsdev_id if entry else None)
            stats = modelsdev.provider_stats(dev_match, price_index) if dev_match else None
            if stats:
                upsert_daily(session, day, model_id, "models.dev", rows=rows, **stats)
                written["models.dev"] += 1

            values = _hardware_values(config, entry, _avg_healthy(lumen_row, model))
            if values:
                upsert_daily(session, day, model_id, "hardware", rows=rows, **values)
                written["hardware"] += 1
        session.commit()
    log.info("price run for %s: %s", day, written)
    return written

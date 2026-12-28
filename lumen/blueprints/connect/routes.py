import re

from flask import Blueprint, current_app, g, render_template, request
from sqlalchemy import select

from lumen.extensions import db
from lumen.models.model_config import ModelConfig, is_decision_model, is_embedding_model
from lumen.services.llm import bulk_model_access_info

connect_bp = Blueprint("connect", __name__)


def _accessible_models(entity_id):
    """Return active models the entity may use, as serialisable dicts.

    Mirrors the access filtering on the models dashboard (active configs minus
    those the entity is blocked from). Returns [] when not logged in.
    """
    if not entity_id:
        return []
    configs = db.session.execute(
        select(ModelConfig).where(ModelConfig.active).order_by(ModelConfig.model_name)
    ).scalars().all()
    statuses, _ = bulk_model_access_info(entity_id, [c.id for c in configs])
    return [
        {
            "id": c.model_name,
            "name": c.model_name,
            "input_modalities": c.input_modalities or [],
            "output_modalities": c.output_modalities or [],
            # Embedding models are left out of the generated OpenCode config:
            # OpenCode chats, and an embedding model cannot.
            "embedding": is_embedding_model(c),
            # Decision models answer only /v1/systemone and /v1/decisions: left
            # out of the client configs, and their examples use /v1/systemone.
            "decision": is_decision_model(c),
            # Capability booleans so the generated OpenCode config can advertise
            # what each model can do (issue #79). None stays None — "unknown"
            # must stay distinguishable from false on the client.
            "supports_function_calling": c.supports_function_calling,
            "supports_reasoning": c.supports_reasoning,
            # Surfaced so the generated OpenCode config can set each model's
            # token limits and pricing (issue #9421). Costs are USD per million
            # tokens, matching OpenCode's models.dev cost units 1:1.
            "context_window": c.context_window,
            "max_output_tokens": c.max_output_tokens,
            "input_cost_per_million": float(c.input_cost_per_million),
            "output_cost_per_million": float(c.output_cost_per_million),
            # Null = cached input is billed at input_cost_per_million; the
            # generated config resolves it so OpenCode's cache-aware costing
            # agrees with what Lumen charges (issue #66).
            "cached_input_cost_per_million": (
                float(c.cached_input_cost_per_million)
                if c.cached_input_cost_per_million is not None else None
            ),
            # Null = cache writes are free (0); the generated config resolves
            # it so cache write pricing agrees with what Lumen charges.
            "cache_write_cost_per_million": (
                float(c.cache_write_cost_per_million)
                if c.cache_write_cost_per_million is not None else None
            ),
        }
        for c in configs
        if statuses.get(c.id, "allowed") != "blocked"
    ]


@connect_bp.route("/connect")
def index():
    models = _accessible_models(g.get("entity_id"))

    requested = request.args.get("model")
    selected = requested if any(m["id"] == requested for m in models) else ""

    app_name = current_app.config["APP_NAME"]
    provider = re.sub(r"[^a-z0-9]", "", app_name.lower()) or "lumen"

    return render_template(
        "connect.html",
        models=models,
        selected_model=selected,
        base_url=request.url_root.rstrip("/") + "/v1",
        provider=provider,
        provider_name=app_name,
    )

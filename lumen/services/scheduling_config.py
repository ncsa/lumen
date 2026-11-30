"""The ``scheduling:`` config block, its per-model overrides and endpoint limits.

Validated with pydantic, unlike the rest of config.yaml: every model forbids
unknown keys (a typo is an error, not a silently ignored setting) and uses
strict types, so ``true`` is never read as 1 and ``"5"`` is never read as 5.
Nothing reads these values on the request path yet; the scheduler that uses
them lands in later releases.
"""
from typing import Annotated, Optional

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, field_validator

# The same schemes live state accepts (live_state._REDIS_SCHEMES), so the
# scheduling store is never a different kind of backend from live state.
REDIS_SCHEMES = ("redis://", "rediss://")

_STRICT = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)

# max_inflight is >= 1: 0 would block the endpoint, and `disabled: true` already does that.
MaxInflight = Annotated[int, Field(ge=1)]


class SchedulingDefaults(BaseModel):
    """Fleet-wide limits; each one can be overridden per model."""

    model_config = _STRICT

    max_inflight: MaxInflight = 16
    max_queue: int = Field(200, ge=0)          # 0 = no queue: 429 as soon as the limit is hit
    max_wait: float = Field(120.0, gt=0)
    affinity_ttl: float = Field(300.0, ge=0)   # 0 = affinity off
    affinity_grace: float = Field(2.0, ge=0)   # 0 = never wait for the preferred endpoint


class SchedulingPriority(BaseModel):
    model_config = _STRICT

    default: float = 0.0
    max_advantage: float = Field(60.0, ge=0)   # 0 = strict FIFO
    usage_half_life: float = Field(1800.0, gt=0)
    usage_weight: float = Field(5.0, ge=0)     # 0 = no usage penalty


class SchedulingStoreSettings(BaseModel):
    """Config for the store. Named *Settings* so it is not confused with the runtime store."""

    model_config = _STRICT

    url: Optional[str] = None

    @field_validator("url")
    @classmethod
    def _redis_url(cls, value):
        if value == "":
            return None
        if value is not None and not value.startswith(REDIS_SCHEMES):
            # Never echo the value: it can contain a password.
            raise ValueError("must start with redis:// or rediss://")
        return value


class SchedulingConfig(BaseModel):
    model_config = _STRICT

    enabled: bool = True
    store: SchedulingStoreSettings = SchedulingStoreSettings()
    defaults: SchedulingDefaults = SchedulingDefaults()
    priority: SchedulingPriority = SchedulingPriority()


class ModelSchedulingOverride(BaseModel):
    """``models[].scheduling``: the same keys and bounds as the defaults, all optional."""

    model_config = _STRICT

    max_inflight: Optional[MaxInflight] = None
    max_queue: Optional[int] = Field(None, ge=0)
    max_wait: Optional[float] = Field(None, gt=0)
    affinity_ttl: Optional[float] = Field(None, ge=0)
    affinity_grace: Optional[float] = Field(None, ge=0)


_ENDPOINT_MAX_INFLIGHT = TypeAdapter(MaxInflight, config=ConfigDict(strict=True))


def _messages(exc: ValidationError, prefix: str) -> list[str]:
    """One ``label: message`` string per pydantic error, in the config editor's style."""
    out = []
    for err in exc.errors():
        path = ".".join([prefix, *(str(part) for part in err["loc"])])
        if err["type"] == "extra_forbidden":
            msg = "unknown key"
        elif err["type"] == "model_type":
            msg = "must be a mapping"
        elif err["type"] == "value_error":
            msg = str(err["ctx"]["error"])
        else:
            msg = err["msg"]
        out.append(f"{path}: {msg}")
    return out


def parse_scheduling(yaml_data) -> SchedulingConfig:
    """The ``scheduling:`` block as a :class:`SchedulingConfig`; a missing block gives the defaults.

    Raises ``ValueError`` with every problem joined by ``"; "`` when the block is invalid.
    """
    raw = yaml_data.get("scheduling") if isinstance(yaml_data, dict) else None
    try:
        return SchedulingConfig.model_validate(raw or {})
    except ValidationError as e:
        raise ValueError("; ".join(_messages(e, "scheduling"))) from None


def scheduling_config_errors(data) -> list[str]:
    """Every scheduling problem in a config: the top-level block, ``models[i].scheduling``
    and ``models[i].endpoints[j].max_inflight``. Empty when valid.

    Shared by :func:`lumen.commands.sync_models_from_yaml`, the config watcher's
    pre-check and the admin config editor, so a bad block is rejected on every path
    before anything is written. Shapes this does not own (``models`` not a list, a
    model or endpoint not a mapping) are skipped: the structural check reports them.
    """
    if not isinstance(data, dict):
        return []
    errors = []
    raw = data.get("scheduling")
    if raw is not None:
        try:
            SchedulingConfig.model_validate(raw)
        except ValidationError as e:
            errors.extend(_messages(e, "scheduling"))

    models = data.get("models")
    if not isinstance(models, list):
        return errors
    for i, model in enumerate(models):
        if not isinstance(model, dict):
            continue
        name = model.get("name")
        label = name if isinstance(name, str) and name else f"models[{i}]"
        if model.get("scheduling") is not None:
            try:
                ModelSchedulingOverride.model_validate(model["scheduling"])
            except ValidationError as e:
                errors.extend(f"{label}: {m}" for m in _messages(e, "scheduling"))
        endpoints = model.get("endpoints")
        if not isinstance(endpoints, list):
            continue
        for j, ep in enumerate(endpoints):
            if not isinstance(ep, dict) or ep.get("max_inflight") is None:
                continue
            try:
                _ENDPOINT_MAX_INFLIGHT.validate_python(ep["max_inflight"])
            except ValidationError as e:
                errors.extend(f"{label}: {m}" for m in _messages(e, f"endpoints[{j}].max_inflight"))
    return errors

# Configuring Models

> 🔒 **Admin only.** This page documents administrator features. Configuration lives in `config.yaml` and the in-app Config editor (`/admin/config`), which are only available to administrators.

Models are the core of Lumen. Each entry tells Lumen how to reach an AI model, what it costs, and what it can do.

## Basic Model Entry

Every model starts with a name and an `endpoints` list:

```yaml
models:
  - name: my-model
    input_cost_per_million: 0.5
    output_cost_per_million: 1.0
    endpoints:
      - url: https://example.com/v1
        api_key: sk-your-key
```

| Field | Required | Description |
|-------|----------|-------------|
| `name` | Yes | Lumen's internal identifier for the model. This is what appears in the chat UI and must be unique within your config. |
| `endpoints` | Yes | One or more back-end servers that provide this model |

## Access Control

Who may use a model is **not** configured in `config.yaml`. A model may have an **owner** (a user): a model with no owner is available to everyone (users and projects), while an owned model is available only to its owner. Other users and projects cannot list the model or retrieve its detail-page or README metadata. Models awaiting acknowledgment remain visible because acknowledgment is a consent requirement, not an access grant. Ownership lives in the database and is edited by admins via the **Access** card on the model detail page (`/models/<name>`) — see [Model Detail](../models/model-detail.md#access-admin-only). Config sync never touches it; the per-model `access:` key was removed in config version 3. If it remains in a config, Lumen ignores it and it does not restrict access; assign an owner in the UI instead.

> **Upgrading:** after upgrading from a version that used the config-based allow/block system, all non-disabled models are **public** until an admin assigns owners.

The remaining per-model fields below stay in `config.yaml`. They control acknowledgement and lifecycle, not who has access.

| Field | Default | Description |
|-------|---------|-------------|
| `needs_ack` | `false` | When `true`, a user must acknowledge the model before using it. This is a **sticky, model-level property** — no group, project, or user scope can add or remove it. It only triggers the consent gate; it does not by itself grant or deny access. |
| `early_access` | `false` | When `true`, the model is an early-access preview: users must acknowledge that it may change or be removed at any time before using it. Works like `needs_ack` (sticky, model-level) and can be combined with it — one dialog acknowledges both at once. The warning text comes from `defaults.models.early_access_message` (a built-in default is used when unset). If a model gains `early_access` (or `needs_ack`) after a user already acknowledged it, the user is prompted once more for the new requirement. |
| `end_date` | unset | Date or datetime (UTC) after which the model is hidden everywhere and rejected, exactly like `disabled`. A bare date includes that entire UTC day: `end_date: 2026-09-01` remains usable through September 1 and expires at midnight starting September 2. An explicit datetime is the exact exclusive cutoff. Leave unset for no end date. |
| `disabled` | `false` | **Hard off.** The model is hidden everywhere and cannot be used. This is **not overridable** by any scope — it always wins. Use it to take a model offline without deleting it. |
| `ack_message` | unset | Optional acknowledgement message shown when `needs_ack` is `true`. Overrides the global `defaults.models.ack_message`. |

Acknowledgements track which requirement types a user accepted, not the exact
message text. Editing a model's `ack_message` or the global acknowledgement and
early-access messages does not prompt users who already accepted those same
requirements to acknowledge them again.

```yaml
models:
  - name: my-model
    needs_ack: true       # require acknowledgement (model-level, sticky)
    ack_message: "This model was trained outside the U.S. — use with awareness."
    early_access: true    # preview model; users must acknowledge it may change or be removed
    end_date: 2026-12-31  # usable through this UTC date; omit for no end date
    input_cost_per_million: 0.5
    output_cost_per_million: 1.0
    endpoints:
      - url: https://example.com/v1
        api_key: sk-your-key
```

### `disabled` is a hard off

Setting `disabled: true` blocks the model for everyone — it disappears from the chat UI and the API, regardless of ownership. This replaces the old `active: false`. To **permanently** remove a model, delete its entry from `config.yaml` entirely.

> The legacy `active:` key is still accepted as input (with a deprecation warning): `active: false` maps to `disabled: true`. Prefer `disabled` in new configs.

### `needs_ack` lives on the model

Acknowledgement is a property of the model, not of any group or scope. Set `needs_ack: true` on the model and every user who has access to the model must acknowledge it once before using it.

## Aliases

`aliases` lets a model be reached under one or more extra names, so a renamed or upgraded model (e.g. `glm-5.2` → `glm-5.3-flash`) keeps working for clients that still request the old ID. Administrators can also manage the list in the config editor's model form via the comma-separated **Aliases** field; edits are saved to `config.yaml`, so they survive reloads.

```yaml
- name: glm-5.3-flash
  aliases:           # optional list of extra requestable names
    - glm
    - glm-5.2
  input_cost_per_million: 1.233658
  output_cost_per_million: 3.973593
  endpoints:
    - url: https://glm-cardassia.ncsa.cloud/v1
      api_key: sk-your-key
```

| Field | Description |
|-------|-------------|
| `aliases` | Optional list of non-empty names that resolve to this model. Each alias points to exactly one canonical model — no alias chains or automatic version selection. |

How aliases behave:

- **They are just names.** Requests for an alias are served by the canonical model the alias points at. The canonical model supplies all policy (ownership, need-to-ack, early-access), pricing, capabilities, health, and accounted usage — aliases never grant access or copy consent from another model.
- **History is preserved.** Usage is recorded under the canonical model, and retired database rows whose names become aliases are kept *disabled* so old conversations and history still point somewhere usable; the alias resolves to its new target, never the retired row.
- **Discovery.**
  - `GET /v1/models` lists each permitted canonical model **and** each of its aliases, so clients that validate their configured model ID against discovery keep working.
  - `GET /v1/models/<alias>` returns the target's metadata under the requested alias ID.
  - `GET /v1/models/<requested>` responds with the **requested** name in the `model` field (whether canonical or an alias); the backend is always called with the canonical name (or the endpoint's `model` override), never the alias.
- **Validation.** Alias names are exact and case-sensitive, capped at 128 characters. The config is rejected if an alias is empty, duplicates another alias, equals its own model's name, or collides with *any* canonical model name — in the config editor, a save that would produce an invalid set is rejected before anything is written. An invalid reload is skipped, leaving the last valid routing intact.

## Pricing

Fields shown to users on the Models page:

| Field | Description | Default |
|-------|-------------|---------|
| `input_cost_per_million` | Coins charged per 1M input tokens | 0.0 |
| `output_cost_per_million` | Coins charged per 1M output tokens | 0.0 |
| `auto_price` | Take input/output prices from models.dev on Update (admin only, not shown to users) | `false` |
| `auto_cache_price` | Take cached input / cache write prices from models.dev on Update, independently of `auto_price` (admin only, not shown to users) | `false` |

Embedding models (`output_modalities: ["embedding"]`, served on `/v1/embeddings`) are priced by `input_cost_per_million` alone: they produce no output tokens, so their output price is always 0. A nonzero `output_cost_per_million` on an embedding model in `config.yaml` is replaced with 0 when the config loads, and Lumen logs a warning once. The config editor sets **Output Cost** to 0 and makes it read-only while **embedding** is ticked under Output Modalities, and **Update** never proposes an output price for an embedding model, even with `auto_price: true`. Embedding billing ignores the cache rates below: every prompt token is billed at `input_cost_per_million`, even when the backend reports cached tokens.

Optional `cached_input_cost_per_million` and `cache_write_cost_per_million` set the coins charged per 1M cached input tokens and per 1M prompt-cache write tokens. Omit `cached_input_cost_per_million` or set it to `null` to use `input_cost_per_million`; omit `cache_write_cost_per_million` or set it to `null` to make cache writes free (0). Set either to `0` to make that part free. Writes are billed only from a count the backend reports (`prompt_tokens_details.cache_creation_input_tokens`, vLLM's `created_cache_tokens`, or the OpenAI client's `cache_write_tokens`); Lumen never infers one. SGLang reports cache reads but no write count, so leave `cache_write_cost_per_million` unset for a SGLang-backed model: its non-cached prompt is billed at the input price either way, and the monitor marks a write price that cannot bill with `!`. Set the rates in YAML or in the admin config editor (Models → Pricing & Limits → Cached Input Cost / Cache Write Cost); they are published as `cached_input_cost_per_million` and `cache_write_cost_per_million` on `GET /v1/models` and `GET /v1/models/<id>` (null when unset) and as `cost.cache.read` / `cost.cache.write` in the generated OpenCode config.

Prices are set by hand unless `auto_price: true` is set; a missing key means manual. **Update** (or **Update All**) in the config editor only changes the prices of models with `auto_price: true`, and keeps the current price if models.dev has none. In the config editor, tick **Automatic price (from models.dev)** in Pricing & Limits; the input and output price fields are then read-only. New models added with **+ New** in the config editor start with it ticked; untick it to set the price by hand. When it is unticked and models.dev has a price, Update says so in its message. **Automatic cache pricing (from models.dev)** is a separate tick next to it: it switches the cached input and cache write fields to read-only and lets Update fill both cache rates from models.dev, leaving hand-set plain prices alone.

See the [Introduction](../introduction.md#tokens-and-coins) for how coin costs are calculated.

## Capabilities

These fields tell the UI what the model can do and help users pick the right one:

| Field | Description |
|-------|-------------|
| `description` | Short text shown next to the model name in the UI |
| `url` | Link to the model's documentation page. A bare HuggingFace repo id (e.g. `meta-models/Muse-Glimmer-30B`) expands to `https://huggingface.co/<id>`, and HuggingFace host variants (`huggingface.com`, `www.`) are rewritten to `huggingface.co`; any other full URL is used as given. `huggingface.co` URLs also show the model's README on the detail page |
| `context_window` | Maximum total tokens for input + output in one request |
| `max_output_tokens` | Maximum tokens the model can generate in a single reply |
| `knowledge_cutoff` | Month the model's training data extends to, e.g. `"2025-04"`. Full dates (`"2025-04-15"`) are truncated to the month. |
| `supports_reasoning` | Whether the model can show step-by-step thinking |
| `supports_function_calling` | Whether the model supports tool/function calling via the API |
| `input_modalities` | What the model accepts: `["text"]`, `["text", "image"]`, `["text", "image", "video"]`, `["text", "image", "video", "audio"]`. `"audio"` marks a speech-to-text model: `POST /v1/audio/transcriptions` and `/v1/audio/translations` refuse any model without it with a 400, including one with no `input_modalities` set; `audio_cost_per_hour` does not count as the marker |
| `output_modalities` | What the model produces: typically `["text"]`. `["embedding"]` marks an embedding model: `POST /v1/chat/completions`, `/v1/completions`, `/v1/messages`, `/v1/audio/transcriptions` and `/v1/audio/translations` refuse it with a 400; it is still listed on `/v1/models`, and left out of the chat model picker and the generated OpenCode config. `/v1/embeddings` does not check the marker (a chat model has no positive marker to refuse on, since `[]` means unknown), nor does `/v1/messages/count_tokens` (a local estimate only). Update sets it for a backend that reports `is_embedding`. Older versions of Update wrote `output_modalities: []` for such a backend, which Lumen reads as unknown (a chat model can have the same entry), so those models stay in chat until marked: run Update, which rewrites `[]` to `["embedding"]` only when the backend reports `is_embedding`, or set the marker by hand (the **embedding** output box in the config editor) |
| `notice` | Optional admin note, always shown in the main column of the model detail page. Rendered as Markdown: use plain text or `###` and lower headings (a `#` heading would add a second page title) |

On Update, `supports_reasoning` comes from the serving backend's reasoning parser when its `/server_info` is reachable (SGLang always; vLLM only in dev mode), and otherwise from the models.dev provider consensus.

All fields except `name`, `input_cost_per_million`, and `output_cost_per_million` are optional. Everything else fills in the UI and API responses.

## Endpoints

Each model can have one or more endpoints:

| Field | Description |
|-------|-------------|
| `url` | Base URL of the backend server (e.g. `https://internal-server/v1`) |
| `api_key` | API key required by the backend |
| `model` | The model name the endpoint actually expects (defaults to the parent `name` if omitted) |
| `max_inflight` | Optional. Requests running at once on this endpoint (integer ≥ 1); overrides the model's `scheduling.max_inflight`. See [Scheduling](#scheduling) |

Setting `model` to a different value lets Lumen map its internal model name to whatever the endpoint calls the same model. This is useful when a single server serves multiple variants.

Round-robin distributes requests across all configured endpoints. A health checker periodically probes each endpoint and automatically routes traffic away from servers that fail.

## Multiple Endpoints for Load Balancing

You can configure multiple endpoints for one model to distribute load:

```yaml
  - name: phi3
    input_cost_per_million: 0.0
    output_cost_per_million: 0.0
    endpoints:
      - url: http://gpu-server-1.internal/v1
        api_key: key-one
        model: phi-3-mini
      - url: http://gpu-server-2.internal/v1
        api_key: key-two
        model: phi-3-mini
      - url: http://gpu-server-3.internal/v1
        api_key: key-three
        model: phi-3-mini
```

The models page shows how many of those endpoints are healthy. If all endpoints for a model are down, the model shows a "down" status and the chat interface hides it.

## Scheduling

> **Takes effect in a later release.** These keys are validated now but not yet used; request handling is unchanged.

A model can override any of the global [`scheduling.defaults`](config-scheduling.md) under its own `scheduling:` block, and each endpoint can set its own `max_inflight`:

```yaml
  - name: phi3
    input_cost_per_million: 0.0
    output_cost_per_million: 0.0
    scheduling:
      max_inflight: 8      # per endpoint, unless the endpoint sets its own
      max_queue: 50
    endpoints:
      - url: http://gpu-server.internal/v1
        api_key: internal-key
        max_inflight: 4    # this endpoint only
```

| Key | Allowed | Description |
|-----|---------|-------------|
| `scheduling.max_inflight` | integer ≥ 1 | Requests running at once on each of this model's endpoints |
| `scheduling.max_queue` | integer ≥ 0 | Requests waiting for this model (`0` = no queue) |
| `scheduling.max_wait` | number > 0 | Seconds a request may wait before a 429 |
| `scheduling.affinity_ttl` | number ≥ 0 | Seconds a session prefers its last endpoint (`0` = off) |
| `scheduling.affinity_grace` | number ≥ 0 | Seconds to wait for the preferred endpoint (`0` = never wait) |
| `endpoints[].max_inflight` | integer ≥ 1 | Overrides `max_inflight` for one endpoint |

Any key left out uses the global default. Priority settings are global only. An unknown key or an out-of-range value rejects the whole config; see [Request Scheduling](config-scheduling.md#validation).

## Ollama (Local Models)

Ollama runs on your own hardware. It uses an OpenAI-compatible API at `http://localhost:11434/v1` and doesn't require a real API key — any non-empty string works:

```yaml
  - name: llama3.2
    input_cost_per_million: 0.0
    output_cost_per_million: 0.0
    supports_reasoning: true
    input_modalities: ["text"]
    output_modalities: ["text"]
    endpoints:
      - url: http://localhost:11434/v1
        api_key: ollama
        model: llama3.2
```

## Duplicate Names

If the same `name` appears twice in `config.yaml`, the later entry wins. This can be useful for environment-specific overrides (e.g., a local dev model vs production).

# Request Scheduling

> 🔒 **Admin only.** This page documents administrator features. Configuration lives in `config.yaml` and the in-app Config editor (`/admin/config`), which are only available to administrators.

> **Takes effect in a later release.** Lumen validates the `scheduling:` block and the per-model and per-endpoint keys below, but nothing uses them yet: request handling is unchanged. The scheduler that queues requests, enforces the limits and applies priority arrives in later releases. Setting the keys now lets you check your configuration before then.

Scheduling limits how many requests run at once on each self-hosted endpoint, queues the rest per model, and lets higher-priority requests go first within a bound.

## The `scheduling` block

Every key is optional; the values shown are the defaults.

```yaml
scheduling:
  enabled: true
  store:
    url: redis://localhost:6379/1   # optional
  defaults:
    max_inflight: 16
    max_queue: 200
    max_wait: 120
    affinity_ttl: 300
    affinity_grace: 2
  priority:
    default: 0
    max_advantage: 60
    usage_half_life: 1800
    usage_weight: 5
```

| Key | Default | Allowed | Description |
|-----|---------|---------|-------------|
| `enabled` | `true` | `true` / `false` | Turns scheduling on or off. Hot-reloads, so it works as a kill switch without a restart. |
| `store.url` | unset | `redis://` or `rediss://` URL | Redis (or a Redis-compatible server) that holds the shared queues and in-flight counts. When unset, `rate_limiting.storage_url` is reused. **Requires a restart** to change, and is masked in the Config editor because it can contain a password. |
| `defaults.max_inflight` | `16` | integer ≥ 1 | Requests running at once on one endpoint. |
| `defaults.max_queue` | `200` | integer ≥ 0 | Requests waiting per model. `0` means no queue: a request gets a 429 as soon as the limit is hit. |
| `defaults.max_wait` | `120` | number > 0 | Seconds a request may wait in the queue before it gets a 429. |
| `defaults.affinity_ttl` | `300` | number ≥ 0 | Seconds a session keeps preferring the endpoint it last used. `0` turns affinity off. |
| `defaults.affinity_grace` | `2` | number ≥ 0 | Seconds to wait for the preferred endpoint before using another. `0` means never wait. |
| `priority.default` | `0` | any number | Priority of a request that has no other priority. |
| `priority.max_advantage` | `60` | number ≥ 0 | The effective priority is clamped to `[-max_advantage, +max_advantage]` seconds. `0` means strict first-in, first-out. |
| `priority.usage_half_life` | `1800` | number > 0 | Seconds for a key's recent usage to decay by half. |
| `priority.usage_weight` | `5` | number ≥ 0 | How strongly recent usage lowers a request's priority. `0` means no usage penalty. |

`usage_half_life` and `usage_weight` are global; they cannot be set per model.

### How far priority can reorder requests

Because the effective priority is clamped to `[-max_advantage, +max_advantage]`, two requests can differ by up to **2 × `max_advantage`** seconds. So a request can be overtaken by one that arrived up to 2 × `max_advantage` seconds after it, but never by one that arrived later than that.

With the defaults (`max_advantage: 60`, `max_wait: 120`), a fully penalised request can keep being overtaken until it times out with a 429. If every request should eventually run, set `max_wait` greater than 2 × `max_advantage`.

## Per-model and per-endpoint overrides

A model can override any of the `defaults` keys under its own `scheduling:` block, and an endpoint can override `max_inflight`. See [Configuring Models](config-models.md#scheduling).

```yaml
models:
  - name: phi3
    scheduling:
      max_inflight: 8
      max_queue: 50
    endpoints:
      - url: http://gpu-server.internal/v1
        api_key: internal-key
        max_inflight: 4
```

The limit for an endpoint resolves in this order: the endpoint's `max_inflight`, then the model's `scheduling` value, then `scheduling.defaults`.

## Validation

Unknown keys are rejected, so a misspelt key is an error rather than a silently ignored setting. Types are strict: `true` is not a number and `"5"` (a quoted string) is not 5. A config with an invalid scheduling key is rejected everywhere:

- The **Config editor** refuses to save it and lists each problem.
- A **hot reload** of the file is skipped with an error in the log; the running configuration stays active.
- **`flask init-db`** and the **startup model sync** fail before writing anything to the database. At startup the rest of the app still comes up with scheduling off, and the models keep their previous state until the file is fixed.

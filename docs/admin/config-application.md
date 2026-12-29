# Application Settings

> 🔒 **Admin only.** This page documents administrator features. Configuration lives in `config.yaml` and the in-app Config editor (`/admin/config`), which are only available to administrators.

These are the core settings that make Lumen work: database, authentication, and general behavior.

## app

| Field | Description |
|-------|-------------|
| `name` | Display name shown in the app header |
| `tagline` | Subtitle shown next to the name |
| `secret_key` | Flask session encryption key (see Security Notes below) |
| `encryption_key` | Used to hash user API keys and encrypt upstream endpoint API keys stored in the database. See **Security Notes** |
| `database.url` | SQLAlchemy connection URL — PostgreSQL (`postgresql://...`) in production, or SQLite (`sqlite:///lumen.db`) for local development |
| `debug` | Enable debug mode (set to `false` in production) |
| `diagnostics` | Optional (default: `true`) — stack-capturing DB/context diagnostics (connection-pool checkout tracking and app-context probes, surfaced via `/metrics/debug`). Set to `false` to remove the per-request capture overhead. Restart required. |
| `theme` | Institutional theme. Themes live in `themes/<name>/`. Built-in: `default`, `illinois`, `uic`, `uis`. Falls back to `default` if not found. |
| `github_url` | Optional — overrides the default GitHub link in the navbar; must start with `http://` or `https://`, otherwise Lumen logs a warning and keeps the default |
| `llmhub_url` | Optional — when set, the Models page links here so users can launch models that are not listed; unset hides the link. Must start with `http://` or `https://`, otherwise Lumen logs a warning and hides the link |
| `config_editor` | Optional (default: `true`) — when `false`, the `/admin/config` editor is read-only. Set this for git-managed configs that should only change through version control. The Helm chart sets it to `false`. |

> The global acknowledgement message has moved to `defaults.models.ack_message` (see [Admin Configuration](config.md#global-defaults)). The legacy `app.graylist_default_notice` is still accepted as input and feeds `defaults.models.ack_message`.

### Database Pool

On PostgreSQL the connection pool is **auto-sized** from the server's
`max_connections`, divided across all worker processes and Kubernetes replicas so
the combined usage cannot exhaust the server:

- `pool_size` per process = 60% of `max_connections` ÷ (workers × replicas)
- `max_overflow` per process = 20% of `max_connections` ÷ (workers × replicas)
- the remaining 20% is reserved for psql, migrations, monitoring, etc.

Worker count is detected from `WEB_CONCURRENCY` or the uvicorn `--workers` flag;
replica count comes from the `LUMEN_REPLICAS` env var (set automatically by the Helm
chart from `replicaCount`). Pre-ping is always enabled to silently replace stale
connections. SQLite has no connection limit, so pool sizing is skipped for it.

The pool also sizes each process's request thread pool. With `LUMEN_WSGI_WORKERS`
unset or `auto` (the default; Helm: `wsgiWorkers`), a process serves
2 × (`pool_size` + `max_overflow`) concurrent requests, clamped to 10–256, since
streaming requests release their connection before the upstream LLM call. It falls
back to 10 only when the pool is unsized: on SQLite, or when `max_connections` can't
be queried and no `pool_size` is configured; an explicit `pool_size` is still used
then. A positive integer sets the thread count directly; any other value warns once
and is treated as `auto`.

Optional overrides under `app.database`:

| Field | Description | Default |
|-------|-------------|---------|
| `pool_size` | Override persistent connections per process | auto-sized |
| `max_overflow` | Override burst connections above `pool_size` per process | auto-sized |
| `max_connections` | Override the detected Postgres `max_connections` (skips the `SHOW max_connections` query) | queried at startup |
| `pool_timeout` | Seconds to wait before raising a timeout error | 30 |
| `pool_recycle` | Recycle connections after N seconds to avoid stale-connection errors | N/A (no recycling) |
| `logging` | SQLAlchemy engine/pool log level, e.g. `debug` to show per-connection checkout/checkin lines | `info` |

Explicit `pool_size` / `max_overflow` are honored only if they fit within 80% of
`max_connections` across all workers × replicas; otherwise they are ignored and the
auto-sized values are used (a warning is logged).

```yaml
app:
  database:
    url: postgresql://lumen:lumen@localhost:5432/lumen
    # pool_size / max_overflow omitted → auto-sized
    pool_timeout: 30
    pool_recycle: 1800
    # logging: debug   # SQLAlchemy engine/pool DEBUG lines (checkout/checkin)
```

### Development User

For local development only. When `dev_user` is set:

```yaml
app:
  dev_user:
    email: dev@example.com
    groups:
      - staff
```

The specified email logs in directly without going through the OAuth identity provider. It also assigns the listed groups to that user. Should not be used in production.

### Logging

Optional settings under `app.logs`:

| Field | Description | Default |
|-------|-------------|---------|
| `level` | Log level — `debug`, `info`, `warning`, `error` | `debug` in development, `info` in production |
| `access` | Log HTTP request details | `true` |
| `model` | Log per-endpoint health check results | `false` |

```yaml
app:
  logs:
    level: debug
    access: true
    model: true
```

## oauth2

Lumen uses [CILogon](https://cilogon.org) for authentication. Register your application at CILogon to get a `client_id` and `client_secret`:

| Field | Description |
|-------|-------------|
| `client_id` | CILogon application ID |
| `client_secret` | CILogon application secret |
| `server_metadata_url` | Well-known URL for the OAuth2 provider (CILogon example: `https://cilogon.org/.well-known/openid-configuration`) |
| `scopes` | CILogon scopes to request; `org.cilogon.userinfo` is required for group matching |
| `params` | Optional extra parameters passed to CILogon (e.g. `idphint` to restrict login to a specific identity provider) |
| `allow_unverified_email` | Accept logins whose provider reports the email as unverified (`email_verified: false`). Defaults to `false`. A missing `email_verified` claim is always accepted. |

```yaml
oauth2:
  client_id: cilogon:/client_id/your-id
  client_secret: your-secret
  server_metadata_url: https://cilogon.org/.well-known/openid-configuration
  scopes: openid email profile org.cilogon.userinfo
  allow_unverified_email: false
  params:
    idphint: urn:mace:incommon:uiuc.edu
```

> **Restart required:** Changing any `oauth2` field requires a restart, except `allow_unverified_email`, which is hot-reloaded.

## chat

Controls behavior of the web chat interface:

```yaml
chat:
  remove: hide
  upload:
    max_size_mb: 10
    max_text_chars: 100000
    allowed_extensions:
      - txt
      - md
      - csv
      - json
      - py
      - js
      - ts
      - html
      - css
      - xml
      - yaml
      - yml
      - pdf
      - png
      - jpg
      - jpeg
      - gif
```

| Field | Description |
|-------|-------------|
| `remove` | `hide` = soft-delete (recoverable) / `delete` = hard delete |
| `upload.max_size_mb` | Maximum file upload size in MB |
| `upload.max_text_chars` | Maximum extracted text characters before truncation |
| `upload.allowed_extensions` | Allowed file extensions (uncomment to customize; backend uses magic-byte detection to classify each file) |

## rate_limiting

Controls how many API requests each user can make. On `/v1`, chat, completions and messages share one per-key budget; `/v1/embeddings` has its own, and the two `/v1/audio/*` routes share another; `count_tokens` and `acknowledge` each have their own of the `chat` size; model listing (`/v1/models`) and `/v1/usage` are not counted:

```yaml
rate_limiting:
  # storage_url: redis://localhost:6379/0    # omit = in-memory (single-process)
  chat: "120 per minute"       # per authenticated user identity
  embedding: "500 per minute"  # optional
  audio: "20 per minute"       # optional
```

| Field | Description |
|-------|-------------|
| `storage_url` | Omit for in-memory (dev only); set to a Redis URL for multi-instance deployments |
| `chat` | Limit for chat, completions, Anthropic messages and the chat UI, in the format `"N per timeframe"` (e.g. `"30 per minute"`, `"1000 per hour"`). Default `"30 per minute"`. A value that is not a valid rate limit is rejected on save and reload, and the app does not start |
| `embedding` | Limit for `/v1/embeddings`, in its own per-key bucket. Unset: a bucket of its own sized at the `chat` value. An invalid value logs a warning and uses the `chat` value |
| `audio` | Limit for `/v1/audio/transcriptions` and `/v1/audio/translations`, which share one per-key bucket. Unset or invalid: as for `embedding` |
| `limit` | **Deprecated** name of `chat`, removed in 2.7.0. Still read when `chat` is absent, with a warning. Setting both `chat` and `limit`, or an invalid `limit`, is an error: the config is rejected on save and reload, and the app does not start |

> **Restart required:** Changing `storage_url` requires a restart because the Redis client is initialized at startup.

## stats

Usage totals (`entity_stats` / `model_stats`) are folded from `request_logs` by a background job:

```yaml
stats:
  fold_interval: 60  # seconds between fold passes
  fold_lag: 300      # seconds the fold window ends behind now
```

| Field | Default | Description |
|-------|---------|-------------|
| `fold_interval` | `60` | Seconds between fold passes |
| `fold_lag` | `300` | How many seconds behind now the fold window ends; leaves room for billing transactions that commit after their request's timestamp |

Totals lag real time by about `fold_lag + fold_interval`. Rows that commit more than `fold_lag` after their timestamp are added later by [`flask check-stats --fix`](commands.md#check-stats).

Changes take effect without a restart, from the next fold pass. An invalid value (not a positive number of seconds) is logged as a warning and the default (`60` / `300`) is used; the rest of the reload still applies. In the Helm chart these are `config.stats.foldInterval` and `config.stats.foldLag`. The keys are not in the config editor.

## api

Settings for the OpenAI-compatible API, monitoring, Prometheus and OpenTelemetry all live under `api`.

```yaml
api:
  keys:
    max_ttl: "0"           # longest lifetime of normal keys: 0 = no limit, or e.g. 12h, 30d, 8w
    max_admin_ttl: "7d"    # longest lifetime of admin keys (default 7d)
    max_monitor_ttl: "0"   # longest lifetime of monitoring keys (default no limit)
    default_ttl: "30d"     # default lifetime of every key type, lowered to its maximum

  monitoring:
    token: "my-secret-token"

  prometheus:
    enabled: false
    token: ""          # required when Prometheus is enabled
    debug_token: ""    # separate token for /metrics/debug; empty = use `token`
    multiproc_dir: ""  # path for multi-worker aggregation (e.g. /tmp/prometheus_multiproc)

  opentelemetry:
    enabled: false
    endpoint: ""            # e.g. http://otel-collector:4318/v1/metrics
    interval_seconds: 30
    headers: {}
```

API requests always require model acknowledgment, just like the web UI: an API key cannot list or use a model with `needs_ack` or `early_access` until its user or project has acknowledged it. See [API access to models awaiting acknowledgment](../guides/connect.md#models-awaiting-acknowledgment).

### api.keys

Four settings control how long API keys live. Each is `0` or a whole number of hours, days or weeks such as `12h`, `30d` or `8w`, up to 100 years.

| Key | Meaning | When unset | Helm value |
|-----|---------|------------|------------|
| `max_ttl` | Longest lifetime of a normal key | `0` (no limit) | `config.api.keys.maxTtl` |
| `max_admin_ttl` | Longest lifetime of an admin key | `7d` | `config.api.keys.maxAdminTtl` |
| `max_monitor_ttl` | Longest lifetime of a monitoring key | `0` (no limit) | `config.api.keys.maxMonitorTtl` |
| `default_ttl` | Default lifetime of every key type (`0` = never) | each type's maximum | `config.api.keys.defaultTtl` |

Each key type follows only its own maximum. A maximum of `0` means no limit, so users may also choose **Never**; with a maximum, **Never** is not offered. On the profile page and on a project, users choose a key's lifetime in **Expires after**, up to the type's maximum; the type's default is pre-selected. A key created through an OAuth key request is a normal key and, when the request asks for no `ttl`, gets the normal key's default.

The default is `default_ttl` lowered to the type's maximum when it is larger; **Never** (`0`) counts as larger than any maximum. A larger `default_ttl` is valid and is lowered quietly, never rejected. Without `default_ttl`, a type's default is its maximum, or **Never** when it has no limit. For example, `default_ttl: 30d` with the other settings unset gives normal and monitoring keys a 30-day default (with **Never** still offered) and admin keys a 7-day default; `max_ttl: 90d` with `default_ttl: 365d` gives normal keys a 90-day default.

An expired key is revoked: a background job checks every minute, and an API request with an overdue key is rejected and revokes it on the spot. Rotating a key keeps its expiry.

Changes take effect without a restart. Lowering a maximum also shortens existing live keys of that type, **Never** keys included, within a minute: each gets at most the new maximum from then. Raising a maximum does not lengthen keys again. When a save in the Config editor lowers a maximum that would shorten keys, it first asks for confirmation, listing each change from the old value to the new one with the number of keys it shortens; **Cancel** saves nothing. An invalid value is logged as a warning and the setting is treated as unset, and the config editor refuses to save it.

> **Deprecated:** `api.keys.ttl`, the single maximum and default from earlier releases, is replaced by `max_ttl` and is removed in 2.7. Until then it is used as `max_ttl` when `max_ttl` is not set, with a deprecation warning on every config load; when both are set, `max_ttl` wins and a warning says `ttl` is ignored. In the Helm chart, `config.api.keys.ttl` is likewise used as `maxTtl` when that is empty; the chart always writes `max_ttl`.

In the Config editor (`/admin/config`) these are the **Max key TTL**, **Max admin key TTL**, **Max monitoring key TTL** and **Default key TTL** fields on the **API Keys** card of the **API** section. The editor flags a malformed value as you type and will not save it; the server checks it again on save. Leaving a field blank removes the setting, so its "when unset" value applies. A legacy `ttl` is shown in **Max key TTL** when `max_ttl` is absent; saving writes it as `max_ttl` and drops `ttl`. When `app.config_editor` is `false` the fields are read-only, like the rest of the editor.

### api.monitoring

> **Deprecated:** use a **monitoring key** instead. An admin creates one on their [Profile](../guides/profile.md#key-types) (**Key type: Monitoring**, prefix `sk_monitor_`); it has the same access as this token, may never expire by default (see `max_monitor_ttl` under [api.keys](#apikeys)), and stops working when its owner leaves the `admins` list. `api.monitoring.token` keeps working for now and is scheduled for removal in the 2.7 release; switch your monitors to a monitoring key before upgrading to 2.7.

A read-only token for uptime monitoring tools (e.g. Uptime Kuma). Pass it as a Bearer token in the
`Authorization` header:

```
Authorization: Bearer my-secret-token
```

The monitoring token can only access `GET /v1/models` and `GET /v1/models/<id>` — it cannot be used to send chat requests or access any other endpoint. Leave `token` empty to disable monitoring access.

### api.prometheus

Optional Prometheus metrics endpoint at `/metrics`:

| Field | Description |
|-------|-------------|
| `enabled` | Enable or disable the metrics endpoint |
| `token` | Bearer token for scrapes. A blank token disables the endpoint at startup |
| `debug_token` | Separate, stronger bearer token required for `/metrics/debug` (it exposes thread dumps and deployment details); empty = `/metrics/debug` uses `token` |
| `multiproc_dir` | Shared directory for multi-worker aggregation; mount a shared volume here in container deployments |

> **Restart required:** Changing `api.prometheus.enabled` or `api.prometheus.multiproc_dir` requires a restart. `api.prometheus.token` is read on each request and takes effect immediately.

`GET /metrics/debug` uses `debug_token` when set (falling back to the scrape `token` otherwise) and returns a plain-text diagnostic dump: every outstanding DB connection-pool checkout (with the endpoint, thread and stack that took it) plus a stack dump of every live thread. Use it when `lumen_db_pool_connections{state="checked_out"}` or `{state="stranded"}` climbs and never falls back — whatever is still listed after several minutes is holding a connection it never returned.

### api.opentelemetry

Lumen can push metrics to a Collector over OTLP/HTTP. Export is off by default and works independently of the Prometheus `/metrics` endpoint. Set `BACKGROUND_WORKER=false` to skip export in one-off scripts.

| Field | Description |
|-------|-------------|
| `enabled` | Set to the YAML boolean `true` to start export. Quoted strings leave export off. |
| `endpoint` | Collector URL. A blank value disables export. Lumen adds `/v1/metrics` to a bare origin and preserves any explicit path and query string. |
| `interval_seconds` | Seconds between batches, at least `1`. The config editor rejects smaller values. At startup, a missing or invalid interval uses `30`. |
| `headers` | Optional HTTP headers such as `Authorization`. Lumen masks the entire map in the config editor and audit log. |

Each worker reports its own HTTP metrics with a distinct `service.instance.id`. Sum HTTP request counts across workers for the fleet total. Each worker also exports the same shared database totals, including the cumulative counter `lumen_model_requests_total` (an OTLP monotonic Sum). Use `max` across worker IDs for those counters to avoid counting requests more than once. These database totals carry an unknown start time (`0`) because they count from before the worker started, so a restart does not show up as a burst. HTTP metrics start when their worker starts.

The following Collector configuration prints received metrics.

```yaml
receivers:
  otlp:
    protocols:
      http:
        endpoint: 0.0.0.0:4318
exporters:
  debug:
    verbosity: detailed
service:
  pipelines:
    metrics:
      receivers: [otlp]
      exporters: [debug]
```

In **Admin → Config → API → OpenTelemetry**, you can enable export and edit the endpoint and interval. Set headers in `config.yaml` or Helm. The editor preserves existing headers, `enabled: false` and a blank endpoint when saving. The Helm keys under `api.opentelemetry` are `enabled`, `endpoint`, `intervalSeconds` and `headers`.

**Restart Lumen** after changing any of these settings.

## Environment Variables

Some settings can be controlled via environment variables. The precedence depends on the setting:

All of the following environment variables take precedence over the corresponding `config.yaml` values:

| Environment Variable | Overrides |
|---------------------|-----------|
| `CONFIG_YAML` | Path to the config file (default: `./config.yaml`) |
| `DATABASE_URL` | `app.database.url` |
| `LUMEN_SECRET_KEY` | `app.secret_key` |
| `LUMEN_ENCRYPTION_KEY` | `app.encryption_key` |
| `OAUTH2_CLIENT_ID` | `oauth2.client_id` |
| `OAUTH2_CLIENT_SECRET` | `oauth2.client_secret` |
| `OAUTH2_SERVER_METADATA_URL` | `oauth2.server_metadata_url` |
| `OAUTH2_SCOPES` | `oauth2.scopes` |

`app.secret_key` and `app.encryption_key` must each be a random string of at least 32 characters, set either in `config.yaml` or via their environment variables. Generate separate values (for example, with `openssl rand -hex 32`); the app will not start with missing or shorter keys.

## Security Notes

- **`app.secret_key`** is used for Flask session signing. If leaked, an attacker can forge user sessions. In production, inject a randomly generated value of at least 32 characters via `LUMEN_SECRET_KEY`.
- **`app.encryption_key`** is used to hash API keys and encrypt upstream endpoint credentials stored in the database. Rotating this value invalidates **all** existing user API keys and makes existing encrypted credentials unreadable. Inject a separate randomly generated value of at least 32 characters via `LUMEN_ENCRYPTION_KEY`.
- Never commit `config.yaml` with real secrets to a shared repository. Use `config.yaml.example` as a template and keep your live config file in a private location or inject secrets via environment variables.

# Lumen Helm Chart

Deploys [Lumen](https://github.com/ncsa/lumen) — an OpenAI-compatible LLM proxy and management platform.

## Prerequisites

- Kubernetes 1.25+
- Helm 3.10+

## Quick Start

```bash
helm install lumen chart/ \
  --set config.secretKey=$(openssl rand -hex 32) \
  --set config.encryptionKey=$(openssl rand -hex 32) \
  --set oauth2.clientId=YOUR_CLIENT_ID \
  --set oauth2.clientSecret=YOUR_CLIENT_SECRET \
  --set ingress.enabled=true \
  --set ingress.host=lumen.example.com
```

## Configuration

### Required Values

| Parameter | Description |
|-----------|-------------|
| `config.secretKey` | Flask session signing key (random string of at least 32 characters; `openssl rand -hex 32` is recommended). Use `existingSecret` instead for production. |
| `config.encryptionKey` | API-key hashing and credential-encryption secret (a different random string of at least 32 characters). |
| `oauth2.clientId` | OIDC client ID |
| `oauth2.clientSecret` | OIDC client secret |

### Using an Existing Secret

Create a secret with the required keys and set `existingSecret`:

```yaml
apiVersion: v1
kind: Secret
metadata:
  name: lumen-credentials
type: Opaque
stringData:
  secret-key: "<random value of at least 32 characters>"
  encryption-key: "<different random value of at least 32 characters>"
  oauth2-client-id: "..."
  oauth2-client-secret: "..."
  database-url: "postgresql://user:pass@host:5432/lumen"  # optional
```

```yaml
existingSecret: lumen-credentials
postgresql:
  enabled: false
  existingSecret: lumen-credentials
  existingSecretKey: database-url
```

### OAuth2 / OIDC

The chart defaults to [CILogon](https://cilogon.org) but supports any OIDC provider:

```yaml
oauth2:
  serverMetadataUrl: "https://accounts.google.com/.well-known/openid-configuration"
  clientId: "..."
  clientSecret: "..."
```

### PostgreSQL

The bundled PostgreSQL uses `timescale/timescaledb:2.31.0-pg17` to match the production docker-compose setup. Override `postgresql.image` if you need a different version, but keep a TimescaleDB image with a pinned tag: TimescaleDB is required, and on a plain `postgres` image the migrations fail and the migration Job fails at `flask db upgrade`. See [Upgrading TimescaleDB](../docs/admin/commands.md#upgrading-timescaledb) in the Admin Guide before changing the tag.

**Bundled (default):**
```yaml
postgresql:
  enabled: true
  image: "timescale/timescaledb:2.31.0-pg17"  # override to pin a different version
  auth:
    username: lumen
    password: strong-password
    database: lumen
```

**External:**
```yaml
postgresql:
  enabled: false
  url: "postgresql://lumen:password@my-postgres.example.com:5432/lumen"
```

An external database must also run TimescaleDB (2.31.0 is the tested version): the migrations create the `timescaledb` extension, so the database user needs permission to do that, or a superuser must create it first.

**External via Secret:**
```yaml
postgresql:
  enabled: false
  existingSecret: my-db-secret
  existingSecretKey: database-url
```

### Redis

Redis is optional. Without it, rate limiting is per-process in-memory (fine for single-replica deployments).

**Required for multi-replica deployments:**
```yaml
redis:
  enabled: true
  auth:
    enabled: true
    password: "strong-redis-password"
```

**External:**
```yaml
redis:
  enabled: false
  url: "redis://:password@my-redis.example.com:6379/0"
```

### Ingress

**Standard Kubernetes Ingress:**
```yaml
ingress:
  enabled: true
  className: nginx
  host: lumen.example.com
  annotations:
    cert-manager.io/cluster-issuer: letsencrypt-prod
  tls:
    - secretName: lumen-tls
      hosts:
        - lumen.example.com
```

**Gateway API (Traefik):**
```yaml
gateway:
  enabled: true
  hostname: lumen.example.com
  parentRef:
    name: traefik-gateway
    namespace: traefik-system
  timeout: "600s"
```

### Group Rules

The chart emits a **version 3** `config.yaml`. Groups — memberships, coin pools, and login auto-join rules — are managed in the app (database), not in config. Auto-join rules are edited on each group's Rules tab; there is no `config.groupRules` value.

### Models

The `models` list is copied verbatim into the `models:` section of the generated `config.yaml`, so it uses the app's config format (snake_case keys, one or more `endpoints` per model; see `config.yaml.example`). The chart does not deploy inference servers — run vLLM, SGLang, or any OpenAI-compatible server separately and point an endpoint at it.

```yaml
models:
  - name: gpt-4o
    input_cost_per_million: 2.5
    output_cost_per_million: 10.0
    context_window: 128000
    endpoints:
      - url: https://api.openai.com/v1
        api_key: "sk-..."
      - url: http://vllm.example.internal:8000/v1   # requests round-robin across healthy endpoints
        api_key: "change-me"
        model: openai/gpt-oss-120b                  # upstream model ID; defaults to name
```

`name`, `input_cost_per_million`, `output_cost_per_million`, and `endpoints` (each with `url` and `api_key`) are required and checked by `values.schema.json`. Removing a model from the list disables it in Lumen rather than deleting it.

## Values Reference

| Parameter | Default | Description |
|-----------|---------|-------------|
| `replicaCount` | `1` | Number of Lumen pods |
| `wsgiProcesses` | `1` | uvicorn worker processes per pod (wired to `--workers` and `WEB_CONCURRENCY`); >1 requires `api.prometheus.multiprocDir` |
| `wsgiWorkers` | `"auto"` | Concurrent requests per uvicorn worker process (a2wsgi threads; a pod serves `wsgiWorkers` × `wsgiProcesses`); `"auto"` = 2× the per-process `database.poolSize + database.maxOverflow` (auto-sized from `max_connections` when empty), clamped to 10–256; a number sets it directly |
| `wsgiSendTimeout` | `300` | Seconds a worker may block handing one response chunk to the server before the client is treated as gone |
| `startupProbe.periodSeconds` / `failureThreshold` | `5` / `60` | Startup probe budget (5 min by default). Covers uvicorn startup only; migrations run in the migration Job before the probe starts — see [Database Migrations](#database-migrations) |
| `startupProbe.initialDelaySeconds` / `timeoutSeconds` | `10` / `5` | Startup probe delay and per-probe timeout |
| `image.repository` | `ncsa/lumen` | Container image repository |
| `image.tag` | `""` | Image tag (defaults to chart appVersion) |
| `image.pullPolicy` | `IfNotPresent` | Image pull policy |
| `migration.backoffLimit` | `6` | Pod retries of the migration Job before it is marked failed; each retry resumes — see [Database Migrations](#database-migrations) |
| `migration.ttlSecondsAfterFinished` | `86400` | Seconds a finished migration Job and its pod logs are kept; `0` deletes it as soon as it finishes; `null` (in a values file, or `--set migration.ttlSecondsAfterFinished=null`) keeps it until the next release replaces it |
| `migration.resources` | `{}` | Resources for the migration container; empty uses the app container's `resources` (by default a 512Mi / 1 CPU limit). Raise it for a large database: an OOM-killed pod uses up a retry, and once `backoffLimit` is spent new pods wait at the gate |
| `resources` | `{}` | Resources of the app container, the `wait-for-migrations` initContainer, the migration Job and the stats-check CronJob; empty uses the chart default (requests 250m CPU / 512Mi, limits 1 CPU / 512Mi). Setting it replaces that default entirely |
| `podSecurityContext` | `{}` | Pod securityContext of the app pods (Deployment, migration Job and stats-check CronJob); empty uses the chart default (`seccompProfile.type: RuntimeDefault`). Keys you set (e.g. `fsGroup`) are merged over that default; set `seccompProfile.type` explicitly to change it |
| `securityContext` | `{}` | Container securityContext of the app container, the `wait-for-migrations` initContainer, the migration Job and the stats-check CronJob; empty uses the chart default (`runAsNonRoot: true`, `runAsUser: 65532`, `runAsGroup: 65532`, `allowPrivilegeEscalation: false`, `capabilities.drop: [ALL]`). Keys you set are merged over that default; set a key explicitly (e.g. `runAsNonRoot: false`) to turn it off. See [Upgrading from UID 1000](#upgrading-from-uid-1000) |
| `statsCheck.enabled` | `true` | Run `flask check-stats --fix` as a CronJob — see [Scheduled stats check](#scheduled-stats-check) |
| `statsCheck.schedule` | `"17 3 * * 0"` | Cron schedule of the stats check (weekly, Sunday 03:17 in the controller manager's time zone, usually UTC) |
| `statsCheck.ttlSecondsAfterFinished` | `null` | Seconds a finished stats-check Job and its pod logs are kept; `null` keeps the last 3 successful and 3 failed runs |
| `statsCheck.resources` | `{}` | Resources for the stats-check container; empty uses the app container's `resources` |
| `config.secretKey` | `""` | Flask session signing key |
| `config.encryptionKey` | `""` | API key hashing secret |
| `config.debug` | `false` | Flask debug mode |
| `config.diagnostics` | `true` | Stack-capturing DB/context diagnostics surfaced via `/metrics/debug`; set `false` to remove the per-request capture overhead |
| `config.announcement` | `""` | Banner shown on every page; HTML sanitized to an allowlist of tags, not Markdown |
| `config.githubUrl` | `https://github.com/ncsa/lumen` | GitHub link in the navbar and on the help page (`app.github_url`); must start with `http://` or `https://`, otherwise the app logs a warning and keeps the default |
| `config.llmhubUrl` | `""` | LLMHub URL linked from the Models page for launching unlisted models; empty hides the link |
| `config.admins` | `[]` | Admin email addresses |
| `config.configEditor` | `false` | Allow editing config.yaml from the `/admin/config` UI (read-only by default since the chart manages the config) |
| `config.defaults.models.ackMessage` | `""` | Global acknowledgement message for `needs_ack` models without their own |
| `config.defaults.tokens.max` / `refresh` / `starting` | `0` | Fallback coin pool for entities with no UI-set limit and no group pool |
| `config.rateLimiting.chat` | `""` | Rate limit per key for chat, completions and messages; empty uses the deprecated `limit` if set, else `"30 per minute"`. This and the three keys below must be empty or a flask-limiter rate such as `"120 per minute"` or `"10/second; 500/hour"`, or `helm template` fails |
| `config.rateLimiting.embedding` | `""` | Rate limit per key for `/v1/embeddings`; empty uses the chat value in its own bucket |
| `config.rateLimiting.audio` | `""` | Rate limit per key for `/v1/audio/*`; empty uses the chat value in its own bucket |
| `config.rateLimiting.limit` | `""` | Deprecated (removed in 2.7.0): old name for `chat`, rendered as `chat`; setting both `chat` and `limit` fails |
| `config.llm.connectTimeout` | `5` | Seconds to establish the connection to a model backend |
| `config.llm.readTimeout` | `300` | Streaming calls: maximum gap between chunks (not total duration) |
| `config.llm.requestTimeout` | `600` | Non-streaming calls: bound on the whole generation |
| `config.llm.maxRetries` | `1` | Retries for non-streaming upstream calls (streaming calls are never retried) |
| `config.stats.foldInterval` | `60` | Seconds between passes of the job that folds `request_logs` into the usage totals |
| `config.stats.foldLag` | `300` | Seconds the fold window ends behind now; usage totals lag real time by about `foldLag + foldInterval` |
| `config.api.keys.maxTtl` | `""` | Maximum lifetime of normal API keys: `0` (no limit) or e.g. `12h`, `30d`, `8w`; empty falls back to `ttl`, else `0`. Expired keys are revoked |
| `config.api.keys.maxAdminTtl` | `""` | Maximum lifetime of admin keys (`0` = no limit); empty uses the server default of `7d` |
| `config.api.keys.maxMonitorTtl` | `""` | Maximum lifetime of monitoring keys (`0` = no limit); empty uses the server default of no limit |
| `config.api.keys.defaultTtl` | `""` | Default lifetime of every key type (`0` = never), lowered to that type's maximum; empty makes each type default to its maximum |
| `config.api.keys.ttl` | `""` | Deprecated, removed in 2.7: use `maxTtl`. Used as `maxTtl` when that is empty |
| `oauth2.serverMetadataUrl` | CILogon OIDC URL | OIDC provider metadata URL |
| `existingSecret` | `""` | Name of pre-existing Secret with credentials |
| `postgresql.enabled` | `true` | Deploy bundled PostgreSQL |
| `postgresql.image` | `timescale/timescaledb:2.31.0-pg17` | PostgreSQL container image |
| `postgresql.url` | `""` | External PostgreSQL URL (when enabled=false); the database must run TimescaleDB |
| `postgresql.existingSecret` | `""` | Secret containing database URL (when enabled=false); the database must run TimescaleDB |
| `redis.enabled` | `false` | Deploy bundled Redis |
| `redis.url` | `""` | External Redis URL (when enabled=false), written into the config Secret as `rate_limiting.storage_url` |
| `ingress.enabled` | `false` | Enable standard Ingress |
| `ingress.host` | `""` | Ingress hostname |
| `gateway.enabled` | `false` | Enable Gateway API HTTPRoute |
| `gateway.hostname` | `""` | Gateway hostname |
| `gateway.timeout` | `"600s"` | Request timeout |
| `models` | `[]` | Model definitions copied verbatim into `config.yaml` (see Models section) |
| `serviceMonitor.enabled` | `false` | Create a Prometheus Operator ServiceMonitor scraping `/metrics`. Does **not** carry `api.prometheus.token` as scrape auth — with a token set, scrapes get 401; see the comment in `templates/servicemonitor.yaml` |
| `serviceMonitor.interval` | `"30s"` | ServiceMonitor scrape interval |
| `serviceMonitor.scrapeTimeout` | `"10s"` | ServiceMonitor scrape timeout |

### Upgrading from UID 1000

The Lumen image and the chart default run as UID/GID 65532 (earlier releases used UID 1000). The chart owns no persistent volume the app writes to: the config Secret is mounted read-only, and the Prometheus multiproc directory is an `emptyDir`. The one thing to check is the theme PVCs (`config.themes`).

**Before upgrading, check every mounted theme, not only the active one.** At startup Lumen reads the `theme.yaml` of every theme under `/app/themes`, so a single theme file that 65532 cannot read stops the app container (and the `wait-for-migrations` initContainer, which mounts the same PVCs) from starting. UID/GID 65532 needs traverse access to every directory and read access to every file on each theme PVC. Either make the files readable (`chmod -R o+rX` on the theme files), set `podSecurityContext.fsGroup: 65532` where the storage supports it, or keep the old identity as below.

To keep the old identity instead, set both keys; the rest of the hardened default is kept:

```yaml
securityContext:
  runAsUser: 1000
  runAsGroup: 1000
```

## Database Migrations

Every install, upgrade and rollback creates a Job, `<fullname>-migrate-<revision>`, that runs the image's `upgrade` mode (`flask upgrade`) and exits:

1. all Alembic migrations up to the image's head, including the automatic usage-stats cutover;
2. the post-migration data steps: a backfill of every month of `request_logs` that is missing from (or only partly in) any of the five continuous aggregates behind the `/usage` charts: `request_counts_hourly_by_entity`, `request_counts_daily_by_entity`, `request_counts_hourly`, `request_counts_hourly_total` and `request_counts_daily`. On a database where the aggregates are complete this is two indexed probes per month for each aggregate and refreshes nothing.

The Job uses the same image, environment, config Secret and `wait-for-db` initContainer as the app. Its name carries the release revision because a Job cannot be changed once created, so a config-only `helm upgrade` also runs a new Job (cheap when there is nothing to migrate or backfill). Helm deletes the previous revision's Job when it creates the new one; if that Job is still running, its pod is stopped mid-run, and the new Job resumes the work. `helm rollback` re-applies the stored manifest of the revision you roll back to, so after a rollback the Job carries that older revision number, not the new one.

**Retries resume.** If the Job's pod fails, Kubernetes starts another one, up to `migration.backoffLimit` times. Each attempt skips migrations already applied and probes for missing months again, so it continues where the last one stopped. A finished Job, with its pod logs, stays for `migration.ttlSecondsAfterFinished` seconds (one day by default). The migration container's memory limit defaults to the app's; set `migration.resources` for a large database.

**App pods wait for it.** The Deployment has a second initContainer, `wait-for-migrations`, after `wait-for-db`. It runs the image's `wait-for-migrations` mode, which only reads the database and exits once it is at the migration head this image expects. It has no timeout: a new pod waits as long as the Job takes, then starts. On a `helm upgrade` the old pods keep serving while the Job runs (the default rolling update keeps them until the new pod is Ready). A pod restart with an already migrated database passes the gate immediately. The gate checks the schema only, so new pods can start while the Job is still backfilling; until it finishes, "All Time" usage charts can be incomplete. Each check is bounded by a connect timeout, but a database that accepts connections and never reaches head (a failed Job, or a database that stops answering queries) also keeps new pods in `Init` with no error of their own; the gate's log says what it is waiting for.

**It is a plain Job, not a Helm hook.** A pre-install hook would run before the chart's Secrets and the bundled PostgreSQL exist. So a failed Job does not fail `helm upgrade --wait`: Helm checks Jobs only with `--wait-for-jobs`. Use `helm upgrade --wait --wait-for-jobs` to have a failed migration fail the release. Without it, a failure shows up as a failed Job (`kubectl get jobs`, `kubectl logs job/<fullname>-migrate-<revision>`) and a new pod that stays in `Init` at the gate. The Deployment's `progressDeadlineSeconds` (the Kubernetes default, 600s) then marks the rollout as not progressing, but nothing is rolled back and the old pods keep serving. Fix the cause, then run `helm upgrade` again to get a new Job.

**The chart needs image 2.3.0 or later.** Older images have no `upgrade` or `wait-for-migrations` mode. Mixed versions fail closed:

- **This chart with an image older than 2.3.0:** the Job fails and the gate initContainer crash-loops, because the image does not know either mode. Nothing new starts; old pods keep serving.
- **An older chart (no Job) with image 2.3.0 or later:** nothing runs the upgrade, and the image no longer migrates on start, so pods wait at startup (and the older chart's startup probe eventually restarts them).
- **`helm rollback` to an older image after the database was migrated:** that image does not know the newer revision, so its Job and its gate both fail immediately. Rolling back across a migration needs a database restore.

The app container never migrates. Its entrypoint runs the same gate once more before uvicorn starts, which passes immediately after the initContainer. Because migrations happen before the container starts, the `startupProbe` only has to cover uvicorn startup (5 minutes by default).

**Stats consistency check:** `flask check-stats` reports any difference between the folded usage totals and `request_logs`, and `--fix` repairs it. It scans all of `request_logs` since the stats cutover and pauses the fold meanwhile, so on a large install run it at a quiet time.

## Scheduled stats check

The usage totals (`model_stats` / `entity_stats`) are filled by the stats fold, which counts a request once its billing transaction has committed. A transaction that commits more than `stats.fold_lag` (300 s by default) after its timestamp, for example one stalled on a lock, lands behind the fold and is never counted. `flask check-stats --fix` finds those rows and adds them to the totals; see [`check-stats`](../docs/admin/commands.md#check-stats) in the Admin Guide.

The chart runs it as a CronJob, `<fullname>-stats-check` (the fullname is shortened to 40 characters), every Sunday at 03:17 (`statsCheck.schedule`). Each run scans every `request_logs` row since the stats cutover and pauses the fold while it does, so pick a quiet time on a large install, or set `statsCheck.enabled: false` and run it yourself. The pod is the migration Job's: same image, env, config mount and scheduling settings. A run is not retried (`backoffLimit: 0`) and never overlaps the previous one (`concurrencyPolicy: Forbid`). A run that starts while a `reassign-model` or `erase-entity` is moving `request_logs` prints `Skipped: …` and succeeds; the next run checks. The last 3 successful and 3 failed runs are kept: `kubectl logs job/<job>` lists each repaired row and `Fixed N row(s).`

## Notes

- **Redis and multi-replica**: With `replicaCount > 1`, configure Redis so rate-limit state is shared across pods.
- **Redis URL and secrets**: The chart has no Secret reference for the Redis URL; it writes `redis.url` (or the bundled Redis URL) into the config Secret as `rate_limiting.storage_url`. That config Secret is chart-managed, so the URL, including any password, is stored in a Kubernetes Secret, not a ConfigMap. Without a URL, rate limiting falls back to in-memory. The app-level `existingSecret` carries the app credentials and optionally `database-url`, not a Redis URL.
- **Chat upload limits**: The chart has no values for `chat.upload` (`max_size_mb`, `max_text_chars`, `allowed_extensions`); the generated config.yaml omits the section and the application defaults apply (10 MB, 100,000 characters). Set them through `config.extraConfig` if you need different limits.

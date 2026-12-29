# Changelog

All notable changes to Lumen will be documented in this file.

## [Unreleased]

**Upgrade:** the Lumen image, the monitor image and the Helm chart run as UID/GID 65532 instead of 1000. Compose: run `sudo chown -R 65532:65532 ./lumen` before pulling, or add `user: "1000:1000"` to `lumen` and `lumen-upgrade`. Helm: every mounted theme PVC must be traversable and readable by 65532, or Lumen fails to start (`chmod -R o+rX` or `podSecurityContext.fsGroup: 65532`); `securityContext.runAsUser: 1000` and `runAsGroup: 1000` keep the old identity. Monitor: its mounted `config.yaml` must be readable by 65532 without opening it to other users: `setfacl -m u:65532:r config.yaml`, or `sudo chown 65532 config.yaml`. (#816)

### Added

- The API Reference endpoint table marks each `/v1/` endpoint as OpenAI-compatible, Anthropic-compatible or Lumen only.
- `POST /v1/systemone` and `POST /v1/decisions` for decision models, marked with `output_modalities: ["decision"]`; they are hidden from chat and client configs and have an output price of 0. (#804)
- Append-only audit log at **Admin → Audit log**: each action summarized in one row that expands (one open at a time) to show its individual changes (target, id, key, old and new value, note), covering users, groups, projects, keys, coins, models, consent, config and system maintenance, plus chat deletions; users are recorded by ID only. (#862)
- Add `examples/`: the RAG helper and the browser OAuth example move there from `scripts/` (now `examples/rag`, `examples/auth`), joined by chat clients in plain Python, the OpenAI SDK, curl and R, each with its own README. (#872)

### Changed

- The Lumen image's entrypoint is a Python module (`python -m lumen.entrypoint`) instead of a shell script. The Lumen and monitor images run as UID/GID 65532. Published images are built on Docker Hardened Images and have no shell; local builds use `python:3.14-slim`. The entrypoint's `bash` mode is gone: use `docker debug` or `kubectl debug`. The monitor image runs the new `monitor start` (migrate, then serve). (#816)
- Remove unused internal functions and unreachable fallbacks (#911)

### Fixed
- UIC and UIS themes: on phones and narrow windows the menu collapses behind a menu button, like the Illinois theme, so Profile, Help, Log Out and the other links are reachable again. (#916)
- Admin coin-pool edits reject `NaN` and `Infinity` with a 400 validation error instead of raising a 500.
- Chat no longer lets model output inject HTML through math rendering, and a literal `%%MATH_N%%` in a reply no longer breaks the message. (#893)
- `seed_analytics.py` runs again against the current schema and reports its progress correctly. (#913)
- Removes the unused `uptoken.sh` script, avatar CSS classes and `appPrompt` dialog helper. (#913)
- `/help` pages keep the example host instead of inserting a `Host`, `X-Forwarded-Host` or `X-Forwarded-Proto` value that is not a plain `http(s)` origin (which allowed `javascript:` links), and are sent with `Cache-Control: no-store`. (#894)
- The chat message box and Send button stay visible at 150% zoom and with the announcement banner; on smaller windows the page scrolls to them. (#799)

## [2.5.1] - 2026-12-13

**Upgrade:** API keys that expire later than now plus their type's maximum TTL (`api.keys.max_ttl`, or the deprecated `api.keys.ttl`), Never keys included, are shortened to that within a minute of startup and whenever a maximum is lowered; the config editor shows how many keys a change shortens. Admins must join a project to create keys in it. `POST /v1/models/<id>/acknowledge` with a project key returns 403 unless a project owner or manager created the key. An unparseable `rate_limiting.limit` stops Lumen from starting and is rejected on save and reload (2.5.0 ran the routes without a limit), and the Helm chart rejects unknown keys under `config.rateLimiting`. (#756, #758, #760, #829, #845)

### Added

- `lumen.sh` adds `--aliases` and remembers the `--aliases`/`--no-aliases` choice in `config.ini`. (#734)
- Admin (`sk_admin_`) and monitoring (`sk_monitor_`) API key types for admins, listed in their own Profile table with a use count. (#737, #759)
- Read-only admin API for admin keys: `GET /v1/organization/users` and `/v1/organization/users/{user_id}`. (#736)
- OpenAPI spec for `/v1/`, served at `GET /v1/openapi.yaml` and in the docs, listing which key types may call each endpoint. (#762)
- OAuth key requests accept `project` (UUID or name) to mint a project key for project members; `user`-role members get one key, and project keys use only approved models. `lumen.sh` adds `--project`. (#760)
- Per-type key lifetimes: `api.keys.default_ttl`, `api.keys.max_ttl`, `api.keys.max_admin_ttl` (default 7d) and `api.keys.max_monitor_ttl` (default no limit). (#758)
- `rate_limiting.chat`, `rate_limiting.embedding` and `rate_limiting.audio` give chat, `/v1/embeddings` and `/v1/audio/*` separate per-key buckets; unset `embedding`/`audio` use `chat`. (#756)

### Changed

- Embedding models always have an output price of 0; the config editor locks the field and the models pages show `—`. (#741)
- Chat and `/v1` log one warning line naming the endpoint and the cause when an upstream endpoint is unreachable, instead of a traceback; chat users see "The model's endpoint is not reachable right now". (#806)
- Shorten the key-reuse rules in step 2 of the `lumen.sh` guide. (#827)

### Deprecated

- `api.keys.ttl`: use `api.keys.max_ttl`; removed in 2.7. (#758, #845)
- `rate_limiting.limit`: use `rate_limiting.chat`; removed in 2.7. (#756, #845)
- `api.monitoring.token`: use a monitoring key; removed in 2.7. (#737, #845)

### Contributors

- <img src="https://github.com/robkooper.png?size=20" width="20" height="20" alt=""> [Rob Kooper](https://github.com/robkooper)

## [2.5.0] - 2026-11-21

**Upgrade:** speech-to-text models must have `audio` in `input_modalities` (the **audio** input box in the config editor, or `config.yaml`), or `/v1/audio/transcriptions` and `/v1/audio/translations` return 400. `/v1/chat/completions`, `/v1/completions`, `/v1/messages` and `/v1/audio/*` also return 400 for models marked as embedding (`output_modalities: ["embedding"]`) instead of forwarding the call to the backend. An unset `cache_write_cost_per_million` now bills cache writes at 0 instead of the input price; set it explicitly to keep the 2.4.0 charge. (#678, #721)

### Added

- `POST /v1/embeddings` for embedding models, billed per input token at the model's input price; embedding models are hidden from chat and the OpenCode config. Embedding models synced by 2.4.0 have `output_modalities: []` and stay in chat until you run **Update** again. (#681)
- `lumen.sh` saves `base_url`, `api_key` and the `--shell`/`--opencode`/`--copilot`/`--embed-key` choices to `~/.config/lumen/config.ini` as next-run defaults, and adds `--shell`/`--no-shell`; `scripts/claude.sh` and `scripts/rag.py` read the same file. (#699)
- Help page for `scripts/rag.py`, a small RAG helper that embeds your files through `/v1/embeddings` and answers questions about them. (#699, #722)

### Changed

- Redesign the Models page as a dashboard with summary cards that filter the list, sortable columns and expandable model rows. (#694)
- Models page shows context window and max output in 1024-based K/M units, or 1000-based when the value is round in decimal. (#714)
- Models page shows an **Acknowledge**, **early access** or (when both are pending) **Accept & Enable** button on rows with a pending requirement, and per-requirement buttons in the expanded row in place of the acceptance date. (#720)
- An unset `cache_write_cost_per_million` now bills cache writes at 0 instead of the input price; set it explicitly to keep the 2.4.0 charge. An unset `cached_input_cost_per_million` still means the input price. (#678)
- POST /v1/chat/completions, /v1/completions, /v1/messages and /v1/audio/* now refuse embedding models with a 400 instead of forwarding the call to the backend, and /v1/audio/* also refuses models whose input modalities do not include audio; the docs now name the endpoints that check these markers. (#721)
- Buttons, nav, outlines and usage charts now use the active theme's primary colour instead of Illinois navy in the UIC, UIS and default themes; browsers without `color-mix()` keep readable primary-button states and a visible keyboard focus ring. (#709)

### Fixed

- Fix models.dev prices not being applied to new models in the config editor, and retry an unreachable models.dev sooner. (#680)
- Stop logging a Pydantic serializer warning when a backend returns values (e.g. chat `metadata` lists) that don't match the OpenAI SDK types; the response is passed through unchanged. (#693)

### Removed

- Remove the `sync_models.py` script; use **Update All** (or **Update** per model) in the admin config editor to refresh model metadata from the backends and models.dev. (#706)

### Contributors

- <img src="https://github.com/robkooper.png?size=20" width="20" height="20" alt=""> [Rob Kooper](https://github.com/robkooper)

## [2.4.0] - 2026-11-19

**Upgrade:** everyone is logged out of the web UI once; 2.3.1 pods keep working during a rolling `helm upgrade`. Per-key cache token totals start at 0 instead of being summed from `request_logs`. (#560, #598, #600)

- **Breaking:** users, projects, groups, API keys, conversations and OAuth requests are addressed by random UUIDs, models by name; old links with numeric ids (`/projects/<n>`, `/groups/<n>`, `/usage?entity_id=<n>`) no longer work. `flask erase-entity` takes a user UUID, or an email when run interactively (`--yes` needs the UUID); `flask reassign-model` takes model names. (#560, #587)
- **Breaking:** the monitor requires Python 3.14 (was 3.11). (#529)

### Added

- Anthropic Messages endpoint (`/v1/messages`, `/v1/messages/count_tokens`) for the Anthropic SDK, browsers and Claude Code, with Lumen access control and billing; usage reports cache reads and writes as `cache_read_input_tokens` / `cache_creation_input_tokens` and leaves both out of `input_tokens`, image blocks accept only http(s) URLs, and a malformed upstream token count is logged. (#61, #608, #609)
- Per-model `cached_input_cost_per_million` and `cache_write_cost_per_million` (unset = input price, 0 = free), published on `/v1/models`, shown on the models table and written into the generated OpenCode config, which `/connect` now offers as `opencode.jsonc`; models.dev autofill fills them with `auto_cache_price: true`. (#66)
- Cache read and write token counts are recorded per request, and `/v1/usage` reports each key's totals. (#66, #509)
- GitHub Copilot CLI: a `/connect` tab and `lumen.sh --copilot`. (#530)
- The Models page links to LLMHub when `app.llmhub_url` is set. (#233)
- Click an avatar to copy its ID. (#560)
- Per-theme favicons and a `/favicon.ico` route. (#479)
- Monitor: cache-price charts on the model page. (#510)
- Monitor: `scripts/monitor/backfill_tokens.py` backfills token counts and history from Lumen's request logs; `--day` redoes one day.
- Python 3.15 is experimental: Lumen installs on it and CI runs it, but failures there do not block a release. (#599)

### Changed

- `/v1` chat, completions, messages and audio requests share one per-key rate-limit budget instead of one each; `count_tokens` keeps its own. (#601)
- The usage page shows request and token totals in human-readable form. (#579)
- A model's notice always shows in the main column; the acknowledgement text shows beside it only for models that need one. (#492)
- `flask erase-entity` prints the `backfill-aggregate` commands that finish its refresh before it starts, so an interrupted run can be completed. (#612)
- Helm: a partial `securityContext` is merged over the chart default, and app pods default to `seccompProfile: RuntimeDefault`. (#614)

### Fixed

- A streamed reply whose backend sends no usage data is billed and logged with an estimate instead of being free. (#603)
- API keys or a monitor token with non-ASCII characters no longer cause a 500. (#609)

### Security

- Model notices and acknowledgement messages are sanitised; `app.github_url` and `app.llmhub_url` must be http(s); client text in refused Anthropic requests is escaped in logs; `lumen.sh` no longer puts the API key on the jq command line. (#609)

## [2.3.1] - 2026-11-07

- Fix `/profile` crashing with "can't compare offset-naive and offset-aware datetimes" on databases with `timestamptz` usage columns
- Add a migration converting legacy `timestamptz` columns (`model_stats.last_used_at`, `api_keys`, `messages`, …) to naive UTC; run `upgrade`, it rewrites those tables

## [2.3.0] - 2026-11-06

**Upgrade:** `flask enable-retention` is removed — `request_logs` is never pruned; the upgrade step backfills `request_counts_hourly_by_entity` (`flask check-aggregate` stays a read-only check); startup logs an ERROR if a retention policy is found on `request_logs`; per-user `/usage` charts now read only `request_counts_hourly_by_entity` and no longer scan `request_logs`. (#167)

**Upgrade:** Lumen no longer migrates on container start. Run the image with `upgrade` first (Compose: new `lumen-upgrade` service; Helm: new migration Job); it applies all migrations, including the usage-stats cutover, and backfills missing aggregate months. Upgrading only the image (Compose without `lumen-upgrade`, or a newer `image.tag` on an older chart) leaves Lumen waiting at startup; the chart needs image 2.3.0+. The chart's `startupProbe` budget drops from 30 to 5 minutes. The Job is tuned with the new Helm `migration.backoffLimit`, `migration.ttlSecondsAfterFinished` and `migration.resources` values, and app pods wait for it in a `wait-for-migrations` initContainer. (#376)

**Upgrade:** The chart and compose example pin `timescaledb:2.31.0-pg17`; after bumping the TimescaleDB image, run `ALTER EXTENSION timescaledb UPDATE` in the database. (#402)

- **Breaking:** Upgrade to SQLAlchemy 2.1; the PostgreSQL driver is now psycopg 3 (`psycopg[binary]`) and psycopg2 is no longer installed. `postgresql://` and `postgres://` URLs need no change; a database URL that names `postgresql+psycopg2://` fails at startup and must be changed to `postgresql://`. (#188)
- **Breaking:** Python 3.14 is required; the Docker image runs on 3.14. Python 3.15 is not supported yet: with SQLAlchemy 2.1 it does not return garbage-collected connections to the pool. (#188)

### Added

- Lumen checks TimescaleDB health at startup and on `/metrics`: extension version drift, a missing `request_logs` hypertable or aggregate, missing or failing background jobs; a background job that has never succeeded is reported as failed instead of failing the check. The chart and compose example state that TimescaleDB is required, and the docs add a TimescaleDB upgrade runbook. (#173, #417)
- `flask upgrade` warns with the exact `ALTER EXTENSION timescaledb UPDATE` command when the TimescaleDB extension is older than the server's; it never runs it. (#437)
- The image runs any `flask` operator command given as its argument (e.g. `docker run <image> check-stats`), and `bash` still opens a shell; operator commands are documented in the Admin Guide. (#402)
- `flask erase-entity` hard-deletes a user for GDPR erasure, moving their request history, usage totals, models and revoked, anonymised API keys to a shared anonymous ghost user; the user's name and email appear only in the confirmation prompt, never with `--yes`, so they stay out of container logs. (#378, #444)
- Chat: copy a single reply, or the whole conversation as Markdown, to the clipboard. (#326)
- `lumen.sh` creates `~/.config/opencode/opencode.jsonc` when no opencode config exists, reads `opencode.jsonc`, and adds `--embed-key`, which also writes the key into the opencode config for apps that don't read the shell rc. `-s` also updates the opencode config and shell rc to the given server. Without `-s`, the script uses the server from the opencode config and stops with an error when that config and your shell setup disagree on the server or key. (#243, #305, #306)
- A standalone monitoring service in `scripts/monitor` tracks Lumen health, uptime and response time, and records daily models.dev, Lumen and hardware/energy costs plus requests and tokens, with a status dashboard and per-model graphs (cost / benefit, stepped prices, output tokens above and input tokens below the centre line); `/v1/models?tokens=true` adds per-model token counts for the monitoring token. Degraded is drawn yellow and down red, Lumen counts as down when more than `lumen.down_above` (default 50%) of models are down, long ranges load fast, and opening a model keeps the overview's time range. `collect` and `serve` refuse to start without an http(s) `lumen.url`, and the images pin uv. (#221, #235, #240, #242, #253, #308, #344, #446)
- Publish the monitor image as `ncsa/lumen-monitor` and `ghcr.io/ncsa/lumen-monitor`, versioned with Lumen. (#229)
- API keys can expire: users choose or change a key's TTL, capped by and defaulting to `api.keys.ttl` (admin API settings; 0 = never), and `lumen.sh --ttl DURATION` asks for one; expired keys are revoked. (#71)

### Changed

- Chat sidebar no longer scans the whole `messages` table when listing conversations; adds a `(conversation_id, created_at)` index on `messages`, built `CONCURRENTLY` on PostgreSQL so chat keeps writing during the upgrade. (#168, #442)
- `/v1/models` and the model detail page read request rates from `request_metrics_1m` instead of scanning `request_logs`, and `request_metrics_1m` now keeps 30 days (`request_logs` is still never pruned). (#169)
- Proxied API and chat requests and `/v1/models` make far fewer database queries, and rejected (403/429) requests no longer re-resolve access and budget; `/v1/models` request and token counts may now be up to a minute old. (#170)
- Billing takes the per-entity balance lock last and no longer runs existence SELECTs, so concurrent requests from one entity or project key queue far less. (#171)
- The coin refiller commits in small batches, runs on one replica at a time, and no longer re-reads balances that get no refill, so billing no longer waits on a refill pass. (#172)
- Drop redundant indexes on `request_logs` and `model_stats`, so each request insert maintains fewer indexes. (#175)
- Cut redundant DB queries: one entity count per metrics pass, no duplicate metrics/TimescaleDB check at startup, usage page skips hidden user-growth charts. (#178)
- Usage heatmap and per-user Year/All charts read smaller hourly-total and daily per-user aggregates. (#429)
- Org-wide `/usage` charts read `request_counts_hourly`, now built on `request_counts_hourly_by_entity`, and a new `request_counts_daily` for Year and All, so org-wide and per-user totals agree and each refresh scans `request_logs` once; the Year range starts at UTC midnight, and `flask check-aggregate` also checks both views and that the five aggregates' monthly totals match. (#177)
- Usage totals (`entity_stats` / `model_stats`) are folded from `request_logs` by a background job instead of being updated on every request, removing two per-entity row locks from billing; `stats.fold_interval` / `stats.fold_lag` (Helm `config.stats.foldInterval` / `foldLag`) tune it and `flask check-stats [--fix]` compares and repairs the totals. The switch happens automatically during the upgrade, including rolling updates, with each request counted exactly once. (#319)
- `flask check-stats --fix` runs weekly as a Helm CronJob (`statsCheck.*`) to add back requests whose billing committed more than `stats.fold_lag` late. On PostgreSQL, `check-stats`, `reassign-model` and `erase-entity` no longer run at the same time: `check-stats` skips, and the others exit with an error. (#445)
- `LUMEN_WSGI_WORKERS` defaults to `auto`, sized at 2× DB pool capacity (10–256); Helm `wsgiWorkers` defaults to `"auto"`. (#238)
- Upgrade front-end libraries (Bootstrap 5.3.8, Bootstrap Icons 1.13.2, KaTeX 0.19.1, marked 18.1.2, DOMPurify 3.4.17, Chart.js 4.6.1); CDN assets are version-pinned and loaded with Subresource Integrity. (#328)
- OAuth key requests that replace an existing key refresh its secret in place, keeping its name and usage stats, instead of revoking it. (#182)
- Hard-deleting an entity, model or endpoint that has request history fails instead of rewriting `request_logs`. (#176)
- Record the API key used for each request in `request_logs` (NULL for chat and older requests). (#407)
- `lumen.sh` no longer adds models without text input (e.g. audio-only) to the opencode config. (#208)

### Removed

- `flask enable-retention`; `request_logs` is never pruned (see the Upgrade note above). (#167)

### Fixed

- `flask reassign-model` moves `request_logs` one chunk at a time, so compressed history no longer hits the decompression limit, and it refreshes the continuous aggregates so `/usage` model breakdowns match. It also refuses to reassign a model to itself. (#174)
- `backfill-aggregate` / `reassign-model` no longer fail when run within the first bucket of a month. (#388)
- The models.dev match for model sync no longer crosses major versions (a `-v2` model no longer takes a `-v1` listing's metadata or price). (#211)

### Security

- Upgrade pypdf to 7.0.0, certifi to 2026.10.23 and joserfc to 1.8.0 to fix known CVEs. (#448)

## [2.2.1] - 2026-10-16

### Fixed

- Pin SQLAlchemy below 2.1, which defaults `postgresql://` URLs to psycopg 3 instead of the installed psycopg2.

## [2.2.0] - 2026-10-15

**Upgrade warning:** Back up the database first. The migrations drop `api_keys.active` (replaced by `revoked_at`), `entity_managers.is_owner` (replaced by `entities.owner_entity_id`) and the `model_group_access` table, so older versions cannot run against the new schema: stop every replica before starting this version; a rolling update is not supported. The upgrade stops if any project has no owner and lists their IDs; give every project an owner (Change Owner on the project page) before upgrading. Downgrading does not restore group model grants or project user memberships; restore the backup instead.

**Breaking:** API requests always require model acknowledgment and `api.consent` has been removed. Remove it from config.yaml (Lumen refuses to start) and from Helm values (the chart schema rejects it). Have users acknowledge models before upgrading. (#48)

### Added

- The `/v1` API allows cross-origin browser requests (CORS), and a browser OAuth (PKCE) example with a reusable JS module is in `scripts/web-oauth`.
- Models can be set to take their price automatically from models.dev; manually set prices are no longer overwritten by Update. ([#117](https://github.com/ncsa/lumen/pull/117))
- API keys can be rotated in place, issuing a new secret while keeping the key's name and usage stats; project keys can only be rotated by the user who created them.
- Projects support users: users can create one API key, managers can add/remove users, only the owner can add/remove managers, and every project always has exactly one owner.
- Show which user created each project API key.
- API keys can retrieve their cumulative usage through `GET /v1/usage`, including the account's remaining coins.
- Lumen is now licensed under the Apache License 2.0.
- OAuth key-request flows: device flow for CLIs and authorization-code + PKCE for web apps mint scoped API keys after a consent page with model acknowledgements and overwrite control. ([#67](https://github.com/ncsa/lumen/issues/67))
- `lumen.sh` logs in through the device flow, stores keys per server in `~/.config/lumen/keys.json` plus a managed shell rc block (`LUMEN_API_KEY` + `LUMEN_BASE_URL`), and syncs Lumen models into the opencode config by default (`--no-opencode`, `--relogin`). ([#67](https://github.com/ncsa/lumen/issues/67))
- Alias entries in `/v1/models` set `parent` to the canonical model ID.
- API keys record OAuth provenance (`client_id`, `requested_by`), shown in the profile key list tooltip.
- Admins can add and remove a user's groups from the Edit User dialog.
- Admins can reset a user's coins from the Coins Available card on their profile.
- API-key consumers can acknowledge model requirements and inspect consent state through the API; `GET /v1/models?include_unacknowledged=true` also lists models still awaiting acknowledgment. ([#92](https://github.com/ncsa/lumen/issues/92))
- Log a warning with email, affiliation and IdP when a login matches no auto-join group.

### Changed

- Illinois theme footer links to Illinois Chat, Lumen, LLMHub and LLMflux; other links moved into footer columns.
- Compact the Model Dashboard table: grouped coin columns, health merged into status, relative check times; acknowledge models from the Access column.
- Request and token totals of a million or more display compactly (e.g. "5.2 million", "16.1 billion").
- Generated opencode configs (`lumen.sh` sync and the Connect page) advertise each model's `modalities`, `attachment`, `tool_call`, and `reasoning` flags, so OpenCode accepts image uploads for vision models instead of rejecting them client-side. ([#79](https://github.com/ncsa/lumen/issues/79))
- The model dashboard lists each model's accepted inputs (text/image/audio) as pills next to its name. ([#79](https://github.com/ncsa/lumen/issues/79))
- Require an owner when creating a project, with a user search in the owner field.
- Only admins in admin mode can create groups.
- Helm chart `models` is copied verbatim into `config.yaml` and uses the config format (snake_case keys, `endpoints` list).
- Config editor model list is sorted A–Z, with disabled models listed after enabled ones; the first model in that order is selected by default.
- Pages are usable on phones and tablets: tables scroll, toolbars wrap, and chat/help/config fill the screen on any device.
- Remove usage stats from group pages. ([#116](https://github.com/ncsa/lumen/pull/116))
- API keys are revoked instead of deleted: Revoke replaces Delete on the profile and project pages, keeps the key's usage history and records when and by whom it was revoked.
- Model Update no longer overwrites prices from models.dev unless the model sets `auto_price: true` (config file or the Automatic price checkbox in the config editor). ([#115](https://github.com/ncsa/lumen/pull/115), [#117](https://github.com/ncsa/lumen/pull/117))
- Update application dependencies.

### Removed

- The `api.consent` setting; API requests always require model acknowledgment. ([#48](https://github.com/ncsa/lumen/issues/48))
- **Breaking:** Group grants for owned models: an owned model is usable only by its owner, and the migration drops existing grants. ([#116](https://github.com/ncsa/lumen/pull/116), [#121](https://github.com/ncsa/lumen/pull/121), [#122](https://github.com/ncsa/lumen/pull/122))
- **Breaking (Helm chart):** In-cluster vLLM/SGLang model deployment; the `models[].replicas`, `engine`, `image`, `gpu` and `storage` values are gone.
- **Breaking (Helm chart):** the unused `oauth2.redirectUri` value; delete it from your values file before upgrading or the chart schema rejects it. Lumen computes the callback URL itself.

### Fixed

- Fix model Update resetting input modalities to text-only on SGLang endpoints.
- Model Update no longer flips or repeatedly reports reasoning; reasoning support is read from the serving backend's `/server_info` when available, otherwise from models.dev provider consensus.
- Chat sidebar and message pane no longer resize while a reply streams.

## [2.1.0] - 2026-09-20

### Added

- Model aliases preserve compatibility with renamed model IDs in API requests and chat, inherit the target model's access controls, and are managed through `config.yaml` or the admin config editor. ([#19](https://github.com/ncsa/lumen/issues/19))
- Publish [help documentation](https://ncsa.github.io/lumen/) on GitHub Pages with rendered architecture and database diagrams.
- Add desktop chat client setup instructions, including ChatWise, to the Connect guide.
- New chats show a notice linking to desktop chat client setup; the notice disappears after the first message. ([#63](https://github.com/ncsa/lumen/pull/63))

### Changed

- Retire removed model endpoints while preserving their request history; retired endpoints are excluded from discovery, routing, and health checks, and require a fresh health probe when reactivated.
- `GET /v1/models` and `GET /v1/models/{id}` no longer count against the per-key API rate limit.
- Hide a group's Models tab from regular members when no models are granted; owners and admins retain access.
- Link user names in group member lists to their profiles for administrators.
- Help examples use a consistent placeholder host and substitute your instance's URL when viewed in the app.
- Clarify where to save OpenCode configuration and how to show only Lumen models with `enabled_providers`.
- Refresh help screenshots for chat and model details.
- Update application dependencies.

### Fixed

- Config-editor saves preserve the configuration version instead of downgrading version 3 files to version 2.
- Config reloads retry failed model syncs with bounded backoff and report success only after the new configuration is applied.
- A failed startup model sync no longer prevents metrics initialization or produces misleading database migration advice.

## [2.0.0] - 2026-08-25

**Breaking configuration change:** Lumen 2.0 requires config version 3. The `groups`, `users`, and `clients`/`projects` sections are no longer managed in `config.yaml`; their records, memberships, limits, and access settings are now database-backed and managed through the Lumen UI. Before upgrading, save the existing `groups.*.rules` values and remove the legacy configuration sections so version 3 passes startup validation. After starting 2.0, log in with an account listed under `admins`, recreate and enable each group's auto-join rules from its Rules tab, and verify them before allowing regular users to sign in.

**Helm upgrade warning:** A rolling Helm upgrade from 1.26 is not supported because the 2.0 database migrations are incompatible with running 1.26 pods. Stop the existing deployment before upgrading the chart.

**Database backup warning:** Back up the database before upgrading to 2.0, regardless of deployment method. Do not rely on a database downgrade for rollback: it cannot reconstruct removed group and access data and will result in data loss; restore the pre-upgrade database backup instead.

### Added

- Users can create and manage groups, members, and model grants through the new Groups pages; admins manage group coin policies. (PR #41)
- Admins manage database-backed auto-join rules per group, with matching login claims keeping memberships synchronized. (PR #41)
- Models support configurable early-access acknowledgements and badges. (PR #41)
- Models support end dates that hide and disable expired entries. (PR #41)
- Model detail pages show when a model was first seen. (PR #41)

### Security

- Startup and Helm reject session-signing and encryption keys shorter than 32 characters. (PR #50)
- Upstream endpoint API keys are encrypted at rest with `app.encryption_key`. (PR #41)
- Model endpoint probes reject unsafe or internal targets, redirects, and DNS rebinding. (PR #41)
- Request bodies are capped before oversized uploads are buffered. (PR #41)
- `/metrics/debug` supports a separate bearer token via `api.prometheus.debug_token`. (PR #41)
- The config editor rejects structurally invalid version 3 configurations before saving. (PR #41)

### Changed

- Database and app-context diagnostics can be disabled with `app.diagnostics: false`. (PR #41)
- The implicit `default` group is removed; users without a group pool continue to use `defaults.tokens`. (PR #41)
- Project ownership transfers use a Change Owner dialog and require the new owner to already be a manager. (PR #41)
- **Breaking:** Config version 3 removes user, project, client, group, and auto-join sections from config and Helm values; migrate old values files. (PR #41)
- **Breaking:** Model access is database-managed: unowned models are public; owned models are limited to their owner and granted groups. Back up the database and assign restricted-model owners when upgrading. (PR #41)
- **Breaking:** Project settings and per-user coin pools move from config to database-backed UI, preserving existing database values. (PR #41)
- Project detail pages use the profile-card and tabbed layout. (PR #41)
- Native browser dialogs are replaced with accessible application modals. (PR #41)
- Projects appear between Profile and Models in navigation. (PR #41)
- Project and admin-user tables expose usage and coin columns, newest-first last-use sorting, and inline admin actions. (PR #41)
- Project and user settings open from inline edit buttons with role-aware access. (PR #41)
- Deactivated projects remain visible to their administrators and managers. (PR #41)
- Profile and project pages show the next refill time. (PR #41)

### Fixed

- Config validation rejects unknown future schema versions. (PR #41)
- Model endpoint probes reject carrier-grade NAT, including IPv4-mapped IPv6, and unspecified IP addresses. (PR #53)
- New model grants cannot target inactive groups. (PR #41)
- Project creation rejects duplicate project names. (PR #41)
- Model consent checks fail closed for deleted models and avoid duplicate lookups. (PR #41)
- Knowledge cutoffs reject values outside `YYYY-MM` and `YYYY-MM-DD` formats. (PR #41)
- PR #41 tests satisfy automated code-quality checks.
- Illinois-theme tables use consistent light-gray borders. (PR #41)
- Blocked, disabled, and expired models no longer expose metadata through detail, profile, or project pages. (PR #41)
- Consent endpoints hide blocked models behind the same response as unknown models. (#54)
- Bare model end dates keep models available through the named UTC date. (PR #41)
- Admin user and project tables show unlimited pools inherited from groups or global defaults. (PR #41)
- Invalid config-version values fail with the normal migration error instead of a traceback. (PR #41)
- Chat hides acknowledgement-required models when the entity has no coin pool. (PR #41)
- Non-serving CLI commands no longer start background workers during migrations and other maintenance commands. (PR #41)
- Data tables consistently render cell borders. (PR #41)
- Models.dev knowledge cutoffs are normalized to `YYYY-MM`. (PR #41)
- Config-editor saves tolerate unwritable backup paths. (PR #41)
- Gravatar hashing works on FIPS-enabled Python builds. (PR #41)

## [1.26.0] - 2026-08-22

### Fixed

- Load testing now serves through the real ASGI bridge (asgi:app) instead of a bare Flask app, so queue-wait/preflight/abort metrics are measured and `LUMEN_WSGI_WORKERS` is honored (#47).
- Load-test accounts are created with `access_type: "allowed"` instead of the legacy unrecognised `"whitelist"` (which denied every model).
- A missing T0 bridge mark is now loudly logged (and a 500 under `LUMEN_REQUIRE_BRIDGE=1`) instead of silently skipped.
- Every new PostgreSQL session is pinned to UTC (`SET TIME ZONE 'UTC'` on connect), fixing `/usage` heatmap and bucket errors on non-UTC servers.
- A client disconnecting in the milliseconds between billing and the final stream yield no longer loses the reply it paid for.
- `/chat/stream` closes the LLM stream in a `finally` instead of relying on garbage collection to bill abandoned streams.
- Billing failures on the streaming API are no longer misreported as upstream failures.
- Bumped dependency floors to the majors actually locked/tested (`openai>=3`, `flask-limiter>=4`, `pypdf>=6`, `psutil>=7`, `pytest>=9`, `pytest-cov>=7`).
- Client disconnects are now detected in production — the ASGI bridge delivers `http.disconnect` and both streaming paths stop/close on it.
- All backend calls are timeout/retry-bounded, configurable under `llm:`.
- A half-open TCP link no longer pins a worker thread; sends are bounded by `LUMEN_WSGI_SEND_TIMEOUT`.
- Abandoned streams are now billed for what they consumed (exact usage, else an estimate) instead of zero cost.
- The test suite no longer runs against the dev database; it requires SQLite at exactly `test_lumen.db`.
- PostgreSQL integration tests use per-module private migrations instead of sharing (and clobbering) one DB.
- The aware-`last_refill_at` test flake is fixed and the branch is actually reached.
- Every span in the LLM paths now uses one monotonic clock (`tests/unit/test_single_clock.py`).
- `/usage` no longer drops the first partial hour of each window.
- Deleted entities no longer reappear in `/usage` after a continuous-aggregate refresh.
- Org-wide `/usage` charts no longer lag up to two hours (continuous aggregate built real-time, `materialized_only=false`).
- Fixed two flaky pool-registry tests and the metrics-snapshot race.
- Helm-deployed config no longer warns about its own `config_editor`/`email_themes` keys.
- `app.encryption_key` and `app.logs.level` are now flagged restart-required.
- Chart README no longer documents a migration Job that does not exist (migrations run inline in the entrypoint).
- Startup-probe budget raised to 30 minutes (configurable) so a migration can complete.
- Chart README/values fixes (image tag, `wsgiSendTimeout`, `config.llm.*`, `startupProbe`, ServiceMonitor auth note, chat.upload note).
- `config.yaml.example` now documents `app.config_editor`, `app.logs`, `app.github_url`, `app.email_themes`.
- Per-entity `/usage` fallback reads the aggregate's materialised hypertable, not raw rows below the watermark.
- Live-request ticket is released before (not after) closing the stream on `/chat/stream`.
- WSGI worker-pool depth counters no longer under-count cancelled ASGI tasks.
- Chart only mounts `PROMETHEUS_MULTIPROC_DIR` when Prometheus is actually enabled.
- Rejection-path metrics no longer force a fresh middleware import.
- Aware `last_refill_at` is normalised to UTC instead of silently dropping its offset.
- The single-clock guard now covers the wsgi_disconnect timing spans.
- `RequestLog` model now declares the composite index its PostgreSQL migration creates.
- `values.schema.json` rejects multi-worker Prometheus deployments without a `multiprocDir`.

### Added

- `flask backfill-aggregate` and `flask enable-retention` commands for the TimescaleDB lifecycle (#43).
- Two TimescaleDB continuous aggregates (`request_counts_hourly_by_entity`, `request_metrics_1m`) so charts stop scanning raw rows.
- Compression for `request_logs` chunks older than 7 days.
- `lumen_stream_aborts_total{source,reason}` metric for mid-stream disconnects.
- `request_logs.aborted` replaces the `cost = 0` abort convention.
- Seven new `request_logs` timing columns (`started_at`, `queue_wait`, `preflight`, `ttft`, `ttft_visible`, `send_blocked`, `outcome`).
- Live per-model request state, shared fleet-wide when Redis is configured.
- `rate_limiting.storage_url` is now flagged restart-required.
- `/metrics` is now a pure memory read backed by a background snapshot thread (+ `lumen_metrics_snapshot_age_seconds`).
- A `LiveState` seam with per-ticket deadlines and per-model in-flight/user counts.
- New queue metrics (`lumen_wsgi_queue_depth`, `lumen_wsgi_threads_{busy,total}`, `lumen_wsgi_queue_wait_seconds`, `lumen_rejections_total`).
- `lumen_db_pool_wait_seconds` records time spent acquiring a DB connection.
- Coin exhaustion returns `insufficient_quota` + `Retry-After`; rate limits now send `Retry-After` (#40).
- Health probing is elected to one process per pod via `flock`.
- ASGI bridge tracks queue wait and running depth, and skips clients that hung up while queued.
- `/metrics` is now correct across multiple WSGI processes (dead-worker reaper, PID reuse, bounded labels).
- Multi-process `/metrics` scale-out: `wsgiProcesses` Helm value, optional `serviceMonitor`, shared `multiprocDir` (#43).
- Unknown keys under `app:` now log a warning on startup/hot-reload.
- `pytest-timeout` added as a CI hang backstop.
- SQLAlchemy engine/pool DEBUG lines controlled by `app.database.logging`.

## [1.25.0] - 2026-08-14

### Changed

- Per-user `/usage` queries read the `request_counts_hourly_by_entity` aggregate (with a raw fallback) so a retention policy is safe to enable.
- CI TimescaleDB pinned to `2.27.2-pg17` (the production version).
- SkipTo button hidden until keyboard focus.
- Profile page reorganised into deep-linkable tabs (Chat & API Keys, Projects, Models).

### Added

- Admin mode: admins act as normal users until they enable an admin-mode switch on their profile.
- Users can delete all webchat conversations and disable conversation storage entirely; conversation count is now a lifetime counter.

## [1.24.2] - 2026-08-11

### Added

- A model `url` may be a bare HuggingFace repo id (auto-expanded to `https://huggingface.co/<id>` on sync).

## [1.24.1] - 2026-08-11

### Fixed

- Disabled models show their HuggingFace README on the detail page (the lookup no longer filters on `active`).

## [1.24.0] - 2026-08-08

### Added

- Connect page and guide now include an **R** example via the `ellmer` package.

### Security

- Fixed stored XSS in the admin users table (unescaped display names).
- Fixed stored XSS on the project detail page (`onclick` string breakout).
- Closed a billing/quota bypass in the OpenAI proxy: forwarded client fields are now a strict allowlist.
- Prefix-cache isolation between users via a derived `cache_salt`.

### Fixed

- `flask db upgrade/downgrade` error out clearly on SQLite instead of failing mid-migration.
- Fixed `marked is not defined` in the graylist consent modal.
- Coin refill no longer clobbers concurrent deductions (single atomic UPDATE).
- Users on the global default coin pool are now refilled.
- First-login balance initialisation stamps naive UTC; the refiller tolerates aware timestamps.
- `subtract_coins()` no longer attempts an INSERT on every request.
- Fixed a permanent DB connection-pool leak in streaming endpoints — `stream_with_context` is banned; streaming generators now run context-free.

### Changed

- The number of concurrent requests per worker is configurable via `LUMEN_WSGI_WORKERS` (Helm `wsgiWorkers`).
- Streaming `/v1/chat/completions` now records `duration` in `request_logs`.
- Minimised the Docker image (multi-stage build, smaller runtime).

## [1.23.0] - 2026-07-15

### Added

- Projects can have an **owner** who can add/remove managers, transfer ownership, and activate/deactivate the project.

## [1.22.0] - 2026-07-05

### Fixed

- Fixed `KeyError: 'project_ids'` for sessions predating the 1.21.0 client→project rename (nav cache now rebuilt).
- `/metrics` collector explicitly releases its session in a `finally`.
- `/chat/stream` releases its DB session before the streaming loop.
- Health checker no longer stalls on one silently-dropping endpoint (bounded probe thread pool + 10s timeout).

### Added

- Profile shows a **Projects** section (access list + usage stats); appears on the admin user view too.
- Model sync now syncs **pricing** from models.dev; queries SGLang `/get_server_info` (authoritative limits/modalities); manager names link to profiles.

## [1.21.0] - 2026-07-05

### Fixed

- Fixed a DB connection-pool leak in the chat streaming endpoint (conversation id captured pre-commit, session released before final yield).

### Changed

- Connect page config.json includes each model's `limit` and `cost`.
- **BREAKING:** "client" renamed to "project" across the codebase (config, DB migration `c4d5e6f7a8b9`, URLs, API payload).

## [1.20.0] - 2026-07-03

### Added

- Clients can be added to **groups** for model-access resolution.

### Fixed

- Admin coin-pool edits now apply immediately (per-user limits re-synced on reload); changing starting coins resets the balance.
- Config editor no longer returns secrets in plaintext (masked + restored on save).
- UI-created clients are now recorded in `config.yaml`.
- Consecutive leading system messages are merged for providers that reject multiples.

### Changed

- Clients list is server-side paginated with search and a "Show disabled" toggle.

## [1.19.0] - 2026-06-29

### Added

- **Connect your tools** page (`/connect`): generated OpenCode config, curl, and Python examples.
- Thanks to Josh Henry for the idea.

### Fixed

- "Total Users (Cumulative)" graph now shows the actual total user count (seeds the running total with pre-window users).

### Changed

- Models dashboard: "Total Endpoints" column replaced with an "Acknowledgment" pill.
- Explicit group memberships refresh on config reload (rule-based ones still update at login).

## [1.18.1] - 2026-06-26

### Fixed

- The "Require acknowledgement consent for API requests" toggle can now be turned off (writes `consent: false`).

## [1.18.0] - 2026-06-26

### Fixed

- Model detail page renders for blocked/disabled models instead of 404.
- Themed 404/500 pages (API routes still return JSON).
- New clients immediately get their configured coin pool and model-access defaults.
- `input_modalities` migration no longer fails on SQLite.
- Health checker no longer holds a DB transaction open across network probes.

### Changed

- Audio pricing is **per hour** (`audio_cost_per_hour`); legacy per-minute key still accepted with a deprecation warning.
- **Simplified model access/tokens in `config.yaml` new `version: 2` format** (`access`, `needs_ack`, `disabled`, `ack_message`), a `defaults` block, and a `config_editor` flag; graylist is migrated to per-model `needs_ack`.

## [1.17.1] - 2026-06-19

### Fixed

- Long-lived pages refresh the CSRF token (30s timer + on focus) so write actions no longer 400 after an hour.

## [1.17.0] - 2026-06-20

### Added

- Reject OAuth logins with unverified email (new `oauth2.allow_unverified_email` flag).
- `lumen_db_pool_connections` gauge + 80%-capacity warning.
- `/v1/audio/transcriptions` and `/v1/audio/translations` (speech-to-text, billed per minute/`audio_cost_per_minute`).

### Fixed

- API endpoints pass through upstream 4xx with real status; 5xx still generic.
- Model sync no longer sets `max_output_tokens` to `max_model_len`.
- Usage pages no longer 500 on null token totals.
- Client disconnects record a zero-cost `request_logs` entry.
- Invalid JSON/Content-Type on `/v1` returns a JSON error.
- Dev login gated on debug mode (not `remote_addr`).
- Streaming API sends terminating `data: [DONE]` after mid-stream errors.
- Config editor backs up `config.yaml.bak` before saving.
- `subtract_coins` uses a single atomic UPDATE floored at 0.

### Changed

- Shared `best_group_pool_limit` helper; `get_model_access_status` delegates to `bulk_model_access_info`; shared `_complete_and_bill`; one lookup pass per request.
- All models migrated to SQLAlchemy 2.x `Mapped`/`mapped_column`.
- Updated all locked dependencies.
- Centralised UTC handling in `lumen.timeutils.utcnow()`.
- Pure performance cleanups: preload models on sync, single resolve in billing.
- `/metrics` totals exported as counters; cost total renamed to `lumen_model_cost_coins_total` (**breaking**).

## [1.16.3] - 2026-06-16

### Added

- Automatic PostgreSQL connection-pool sizing from `max_connections` (60/20/20 across workers × replicas); pre-ping always on.

### Fixed

- Helm chart synced with the current config schema (`app.database`, `api.*` values).

## [1.16.2] - 2026-06-14

### Changed

- Documentation: consolidated load-testing guide, added `/usage` guide.

### Fixed

- Documentation corrections (API key prefix, config keys, endpoints).
- Load-test script reads the monitor token from `api.monitoring.token`.

## [1.16.1] - 2026-06-14

### Fixed

- Monitor-token API auth and `/metrics` read config from `api.monitoring`/`api.prometheus`.

## [1.16.0] - 2026-06-13

### Added

- New **Usage** page (`/usage`) and a bar-chart per user; renamed "Analytics" nav to "Usage".

### Changed

- Config editor: prometheus/monitoring as sub-cards; `prometheus`/`monitoring` keys moved to the top level of config.

### Fixed

- Group membership rules now require **all** conditions (AND) instead of any one (OR).
- `/metrics` and monitor auth read config from the top-level keys.
- Web chat streaming releases its DB connection before the LLM call.

## [1.15.2] - 2026-06-13

### Fixed

- Config editor writes to a `/tmp` temp file; shows a read-only banner when the config is not writable.

## [1.15.1] - 2026-06-13

### Fixed

- Test imports/expectations updated for the `app.database` config block.

## [1.15.0] - 2026-06-13

### ⚠ Migration Required

- `app.database_url` and `app.db_pool` replaced by a single `app.database` block (app will not start without it).

### Added

- Admin config editor at `/admin/config` with live forms and atomic writes; "Update"/"Update All" model sync.

### Fixed

- Connection-pool exhaustion under load (scalars extracted, `db.session.remove()` before the LLM call).
- Announcement dismiss key hashes the full HTML content.

### Changed

- Config editor sections, ordering, banking of unrecognised fields; self-removal guard.

## [1.14.0] - 2026-06-11

### Added

- `api.consent` flag (exempt API requests from graylist consent); `app.graylist_default_notice` fallback; consent indicators on chat/profile.

## [1.13.0] - 2026-06-06

### Removed

- Conversations are always permanently deleted (`chat.remove` soft-delete removed); Helm migration Job removed.

### Added

- `/healthz`; `wait-for-db` init container; non-root `lumen` user; CI pushes to `ghcr.io` too; `flask-limiter[redis]`; many new Helm chart values (models, config, announcement, emailThemes, logs, oauth2 params).

### Fixed

- Migration idempotency; chart migration-job env/order/security fixes; Chart.yaml version.

### Changed

- Default image repo on Docker Hub; default TimescaleDB `2.27.2-pg17`.

## [1.12.0] - 2026-05-21

### Added

- Dismissable announcement banner (`localStorage`-backed); `app.email_themes` mapping.

## [1.11.2] - 2026-05-17

### Fixed

- Naive-UTC `last_refill_at`; `subtract_coins` zeroes short balances and seeds balance rows; N+1 fixes on `/v1/models`, health, sync; rate limit on `chat_upload`; conversation pagination cursor/lookup hardening; PDF error leak; many smaller robustness/security fixes (see git log).

## [1.11.1] - 2026-05-17

### Fixed

- Help sidebar hides developer-only docs; release link no longer double-prefixes `v`.

## [1.11.0] - 2026-05-17

### Fixed

- Migration uses composite `PRIMARY KEY (id, time)` for TimescaleDB.

### Added

- Helm chart at `chart/` (TimescaleDB+Redis, Ingress/Gateway API, migration Job, optional in-cluster inference); RWX model storage PVCs; `storage.prefetch` hook Job.

## [1.10.0] - 2026-05-17

### Added

- Chat message metadata shows the model name; hidden thinking tokens when zero.

### Changed

- General cleanup: timezone-aware datetime comparisons, shared graylist consent modal, HTTPStatus constants, "Usage" page renamed to "Profile" (`/profile`), decomposed hot-path functions, deferred-import fixes.

### Fixed

- Timezone-aware refill arithmetic; single-head migration test; `with`-managed OpenAI clients; atomic `update_stats` savepoints; bulk N+1 resolutions; SSRF/security hardening on uploads and analytics.

### Database

- Migrations for `NOT NULL` balances/keys, head merge, indexes (`model_endpoints`, `entity_managers`, conversations, messages, FKs).

### Accessibility

- Sortable table semantics, modal labels, heading hierarchy, canvas fallback text, `aria-*` fixes, skip navigation for all themes.

### Security

- Sanitised filenames/dates; generic error messages; refusal to start with `DEV_USER` in production; validation of analytics `period`; `hmac.compare_digest`; `send_from_directory`; security headers; cookie flags; startup warnings for in-memory rate limiting and unauthenticated `/metrics`.

## [1.9.3] - 2026-05-11

### Added

- Version/commit in help sidebar; reasoning/thinking saved to DB and re-shown; token popup splits thinking vs output; announcement banner config.

### Fixed

- vLLM models emitting `delta.reasoning` now capture chain-of-thought.

## [1.9.2] - 2026-05-10

### Added

- Broader negative/else-branch test coverage and a spec-compliant OpenAI model mock.

### Fixed

- `Invalid Date` timestamps (`formatTimestamp` double `Z`); deprecated query patterns removed; `EntityBalance` rows stamped with `last_refill_at` so the refiller picks them up.

### Changed

- Per-user `EntityLimit` always wins over group limits in budget resolution.

## [1.9.1] - 2026-05-09

### Fixed

- Removed the SkipTo.js-only accessibility test check.

## [1.9.0] - 2026-05-09

### Added

- Theme system (`theme.yaml`, partials, per-theme static; built-ins `illinois`, `default`, `uic`, `uis`); "About Illinois Computes"/feedback sections; CSRF via Flask-WTF.

### Changed

- `default` theme is the fallback; all queries modernised to `db.session.execute(select(...))`.

### Fixed

- N+1 query fixes on `/models`, `/chat`, `list_conversations`; `Z`-suffixed datetimes in chat JSON.

## [1.8.0] - 2026-05-09

### Added

- `entity_stats` pre-aggregated table; admin help docs; `LUMEN_SECRET_KEY`; dev-server docs watch; per-user admin usage view; `dbschema.md`; schema comments.

### Changed

- Date columns sort descending; admin users table redesign; model docstrings/comments.

### Removed

- Admin Groups page and admin per-user limits page; top-level `model_access:` config.

## [1.7.2] - 2026-05-04

### Changed

- Help docs navigation restructured around `docs/nav.json`; simplified `/help` slugs; relative docs/image links rewritten.

## [1.7.1] - 2026-05-04

### Added

- Help accessible without login.

### Changed

- Doc image paths made relative.

## [1.7.0] - 2026-05-04

### Added

- Help documentation at `/help`; autocomplete Add Manager dialog; clients (service accounts) with managers, detail pages, config, and tests; `app.dev_user` dict support.

### Changed

- Usage page gains dedicated API Keys and Model Access sections; new clients don't auto-add the creator as manager; `access_type` replaces `allowed`.

## [1.6.1] - 2026-05-02

### Added

- Expanded test suite (218 tests), WCAG accessibility test suite, GitHub Actions CI, `.gitignore` coverage entries, `dorny/test-reporter`.

### Fixed

- Removed `datetime.utcnow()` and `Model.query` legacy usage; label/heading/overflow WCAG fixes.

### Changed

- Model-detail request-count and `/v1/models` rate queries ported to SQLAlchemy for SQLite/dialect compatibility.

## [1.6.0] - 2026-05-02

### Added

- Model detail page, `notice` field, model-name links, endpoint up/down badges, whitelist/blacklist/graylist model access, consent flow.

### Changed

- Removed the admin dashboard chevron rows; HuggingFace README styling; `models:` group key deprecated for `model_access.whitelist`.

## [1.5.1] - 2026-05-01

### Fixed

- Chat streaming crash for non-reasoning models.

### Changed

- Model picker hides models with no healthy endpoints.

## [1.5.0] - 2026-05-01

### Added

- Streaming reasoning "Thinking…" blocks; coin-based budget; reset-token button; model config fields; file attachments (text + image) with server-side validation.

### Changed

- Token budget → **coin** system; `input_modalities` replaces `supports_vision`; 2-decimal price displays.

## [1.4.0] - 2026-03-28

### Added

- Token-by-token streaming; model `description`/`url`; token balance init at login; configurable `app.logs.level`.

### Fixed

- Analytics heatmap shows local timezone.

## [1.3.0] - 2026-03-26

### Added

- Footer links; Prometheus `/metrics`; TimescaleDB `request_logs` + continuous aggregate; Admin Analytics page; `dev.sh` TimescaleDB container.

### Changed

- Unified token pools; model access independent of pool; group config format; default DB to TimescaleDB.

### Fixed

- Admin users page reads stats from `model_stats` (chat + API).

## [1.2.1] - 2026-03-23

### Fixed

- Chat timestamps showed `Invalid Date` with PostgreSQL (`strftime` used instead of `isoformat`).

## [1.2.0] - 2026-03-23

### Added

- LaTeX math rendering (KaTeX); `app.dev_user` bypass; separate admin Users/Groups pages with server-side pagination; model health dashboard; if applicable `app.logs.model`; self-hosted KaTeX/SkipTo.js; full WCAG 2.1 AA compliance.

### Fixed

- Forward `/v1` tool params to upstream; idempotent PK sequences; ON DELETE CASCADE FKs.

## [1.1.0] - 2026-03-21

### Fixed

- `openai.OpenAI` used as a context manager in all call sites (fixes EMFILE); admin nav/links shown via context processor.

### Changed

- All timestamps shown in the user's local timezone.

### Added

- Locust load-testing toolkit; configurable DB pool settings.

### Security

- Per-endpoint rate limiting; default secret keys refused at startup; API keys stored as HMAC hashes; disabled users blocked; admins re-verified per request; refills via background task only.

### Changed

- Package renamed `illm` → `lumen`.

## [1.0.0] - 2026-03-20

### Added

- Initial production release: OpenAI-compatible web chat, CILogon login, token budgets, groups, admin panel, load balancing, conversation history, markdown, API endpoint, model health dashboard, hot-reload, Illinois branding, Docker.

### Contributors

- <img src="https://github.com/robkooper.png?size=20" width="20" height="20" alt=""> [Rob Kooper](https://github.com/robkooper)

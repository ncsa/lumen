# Lumen monitor

A standalone service that watches a Lumen instance. It probes `GET /v1/models`, records
health samples, daily request and token totals, and the daily models.dev, Lumen and hardware
prices in its own database (SQLite or PostgreSQL), and serves a dashboard.

It imports nothing from the main `lumen` package and has its own dependencies, migrations,
tests and Docker image.

It replaces the single-file `monitor/app.py`; see [Migrating from monitor/app.py](#migrating-from-monitorapppy).

> **No login.** Anyone who can reach the dashboard sees every model, its traffic and its
> costs. Serve it on an internal network or behind the reverse proxy (with its own access
> control), never directly on the internet.

## Setup

Requires Python 3.14; 3.15 is experimental (see the CHANGELOG).

```bash
cd scripts/monitor
cp config.yaml.example config.yaml   # then edit
uv sync
uv run monitor migrate               # create or upgrade the schema (to head)
uv run monitor collect --probe       # probe GET /v1/models once: health, response time, samples
uv run monitor collect --price       # record today's Lumen, models.dev and hardware prices once
uv run monitor serve                 # the loops plus the dashboard on :5002 until SIGTERM/SIGINT
uv run monitor start                 # migrate to head, then serve (the image's command)
```

`lumen.url` (Lumen's `http(s)://` address) is required for `collect`, `serve` and `start`, which exit 2 without it.

`uv run monitor migrate [revision]` upgrades the schema to that Alembic revision instead; the
default target is `head`.

A probe writes one `probes` row (success, response time, models listed and up) and, when it
succeeds, one `samples` row per model plus today's availability counters. It asks for
`/v1/models?tokens=true`; Lumen adds the input/output token counts only for its monitoring
token, and an older Lumen ignores the parameter. The monitor stores no combined token count:
tokens are input + output. Each model keeps the status Lumen reports: ok when all its servers
are healthy, degraded when some are, down when none are (or it has none). A successful probe is
down for Lumen when more than `lumen.down_above` percent of its models are down (default 50: 1
of 3 down is degraded, 2 of 3 is down, 2 of 4 is degraded), degraded when at least one is, ok
otherwise. The percentage only applies to Lumen overall: a degraded model counts as up there
and never changes its own status. The Lumen state comes from the last 3 probes: DOWN when all
failed, otherwise the status of the latest one when it succeeded (DOWN / DEGRADED / UP), UP
when it failed but an earlier one succeeded, UNKNOWN before the first probe. The first probe of
each local day deletes probes and samples older than `retention`.

`monitor serve` runs three loops on one scheduler thread: the probe every `refresh.web`, the
models run every `refresh.models` and the price run every `refresh.price` (which also re-reads
`config.yaml`). A loop that fails is logged and tried again on its next turn without
affecting the others. SIGTERM or SIGINT lets the running loop finish, then the service exits.

Each `models:` entry gives the GPU type and count of one Lumen model. The key is the Lumen id,
with dots written as dashes (`deepseek-v4-1-flash` configures `deepseek-v4.1-flash`).
`modelsdev_id` pins the models.dev match, and `lumen_id` pins the Lumen model, so the key can
be any label such as a deployment name:
`deepseek-v4-flash-0731: {gpu: rtx6000, gpus: 4, lumen_id: deepseek-v4-flash}`. A pinned entry
matches only that exact Lumen id (no dot/dash folding, aliases match nothing) and its key is
never compared with Lumen ids. Two entries with the same `lumen_id`, or a `lumen_id` that is
another entry's key, are a config error; a `lumen_id` that matches no Lumen model is logged
on each price run and the entry is unused.

The models run makes no HTTP call: it adds the traffic in the last probe's request and token
windows since each metric's stored watermark to today's lumen row, so a restart never counts the
same time twice. A gap longer than an hour is estimated from Lumen's longer windows, and the
rows it adds are marked `estimated`. Earlier days become `final` once every metric is counted
past their end, normally on the first run after local midnight; a day still waiting for traffic
(as is every later day of a model whose metric stops being reported) closes as `estimated` once
it is 30 days old, and a day's totals are exact only when it is `final` and not `estimated`.
[`monitor/totals.py`](monitor/totals.py) documents the gap, midnight-split and finalisation rules.

## Dashboard

![Overview](docs/overview.png)

`monitor serve` also serves the dashboard (no login) on port 5002 (`--host`, `--port`), in
the same process as the loops so it sees the last probe. Every page, API and static file sits
under `base_path` (restart after changing it). The overview has:

- the Lumen card: UP / DEGRADED / DOWN, last / min / avg / max response time, uptime (a
  degraded Lumen counts as up, a failed probe or one with more than `lumen.down_above` percent
  of models down counts as down) and a response-time strip;
- status cards: active models, healthy / configured instances, requests and tokens in the last
  hour and today (tokens show "—" until Lumen reports them);
- the model table (canonical models only): a status strip, uptime (the share of buckets that
  are ok), instances, our price (input, output, and the cached-input / cache-write rates when
  configured), the models.dev median (p5–p95), hardware $/day and $/M tokens
  (or $/request without token counts), peak req/min and Lumen's 24h requests and tokens.
  Columns sort on click; a row opens the model's detail page. HW $/day is the latest
  day's cost; HW $/M tok covers the selected range.

Across the dashboard:

- **Ranges**: 1h, 12h, 24h, 7d and 30d from the raw probes and samples, bucketed at 1m, 3m,
  5m, 30m and 2h (never below `refresh.web`); a bucket shows its worst status and is "no data"
  when empty. Strips, badges and the Lumen chart draw ok green, degraded yellow and down red;
  strip cells also get shorter (degraded hatched), so the state does not rely on colour.
  Hovering a cell that is not ok (degraded, down or no data) shows when its bucket starts, in
  local time (the day on 1y); a screen reader hears the first 5 such periods. `*` marks values
  that include days which are not yet `final` or are `estimated`; `†` marks a model without a
  `models:` GPU entry; `!` marks a cache price Lumen could not bill because the backend
  reported no count for it in the last day — those tokens were charged at the input price.
- **1y status**: one bucket per local day. For a model: ok at 99% availability or more,
  degraded above 0%, down otherwise. For Lumen, from the probes still kept: ok when 99% or more
  of the day's probes were ok, down when none was up (failed, or more than `lumen.down_above`
  percent of models down), degraded otherwise; its uptime is the share of probes that were up.
- **API**: the page reloads its data every `refresh.page` without a full reload. The JSON
  behind it is `/api/overview?range=&sort=&dir=` and `/api/lumen?range=`.

![Model detail](docs/detail.png)

The model detail page, `/model/<id>?range=` (ids may contain `/`), shows for one model:

- the status, healthy / configured instances, uptime, peak req/min, the description and the
  status strip over the range;
- input, output, cached-input and cache-write price charts: the models.dev p5–p95 band, the
  models.dev median and our price, per bucket below 7d (a stepped line, stepping at local
  midnight when the price changed), one point per local day from 7d up. The cached-input band
  comes from the providers' cache-read prices and the cache-write band from their cache-write
  prices, $0 listings excluded; models no provider lists a cache price for have no band.
  Our cache price history starts when the monitor began storing these prices (migrations 0004
  and 0005), and the cache band history on the first price run after migration 0006; a day
  without a stored price is a gap, not 0, and a chart with no price of ours in the range says so;
- requests and tokens: below 7d the average req/min and tok/min per bucket from the samples,
  from 7d up the daily totals, with estimated or not yet final days drawn lighter; a dashed
  line marks the range average. Tokens show output above a centred zero line and input below
  it, each on its own symmetric scale with its own average line and both labelled on the left
  axis; a point with only a combined count is drawn in grey on the input side;
- cost / benefit: per day the benefit (the day's input and output tokens at our own prices)
  as bars and the hardware cost as a red dashed line, with both totals over the days that
  have token counts; a day still being counted is drawn lighter, with the full day's cost and
  its benefit so far projected to the whole day, while the totals count only its counted part;
- healthy and configured instances per bucket (1y: the daily average).

Its data is `/api/series?model=&range=`, which returns every series for all six ranges.

`--config PATH` (or `MONITOR_CONFIG`) picks another config file. These environment variables
override the file: `MONITOR_DATABASE_URL`, `MONITOR_BASE_PATH`, `MONITOR_LUMEN_API_KEY`.
`config.yaml.example` documents every key.

## Docker

CI publishes the image as `ncsa/lumen-monitor` and `ghcr.io/ncsa/lumen-monitor` (`latest` from main, plus version tags on releases). To build it locally:

```bash
docker build -t lumen-monitor scripts/monitor
docker run -p 5002:5002 -v $PWD/config.yaml:/app/config.yaml lumen-monitor
```

The container runs `monitor start`: it upgrades the schema to head, then serves.

`compose.yaml` is an example with the service and its own PostgreSQL:

```bash
cp scripts/monitor/config.yaml.example scripts/monitor/config.yaml   # then edit
MONITOR_LUMEN_API_KEY=... MONITOR_DB_PASSWORD=... docker compose -f scripts/monitor/compose.yaml up -d --build
```

It publishes the dashboard on `127.0.0.1:5002` only; put the reverse proxy in front of it and
set `MONITOR_BASE_PATH` (or `base_path`) when it is served under a prefix such as `/monitor`.

**Run a single replica.** The loops run inside the web process, so two replicas would both
probe, write two rows per probe and count every request and token twice.

## Backfilling history

`backfill_tokens.py` fills in token counts and history the monitor could not collect itself,
from Lumen's `request_logs`. It needs read access to Lumen's PostgreSQL database.

It fills:

- per-minute samples whose input or output token count is NULL (`samples.input_tokens_last_minute`
  and `samples.output_tokens_last_minute`), with the tokens of the last complete minute before
  the probe; values already set are kept;
- the input and output token totals in the existing lumen `daily_stats` rows of past days (local
  days in the monitor's timezone, before today).

It creates, for every model and past local day with traffic but no lumen row yet (the days
before the monitor started, back to Lumen's first request):

- a `final` lumen row with the exact requests and tokens, priced at the input and output rates
  fitted to what was billed that day (today's Lumen price when the day's traffic cannot tell
  them apart); an existing lumen row that is `estimated` or not yet `final` is replaced the
  same way;
- a hardware row, assuming the model ran all day on its active endpoints, when the model has a
  `models:` GPU entry and `kwh` is set.

models.dev rows and uptime have no history and are not created.

Run it from `scripts/monitor`:

```bash
uv run python backfill_tokens.py --lumen-db postgresql://lumen:PASS@HOST:PORT/lumen --dry-run
```

| Option | Description |
|---|---|
| `--config PATH` | Monitor config file (default `config.yaml`) |
| `--lumen-db URL` | Lumen's PostgreSQL URL; required, or set `LUMEN_DATABASE_URL` |
| `--day YYYY-MM-DD` | Redo only this local day (before today): its lumen and hardware rows; the per-minute samples are skipped |
| `--dry-run` | Compute everything and print the counts, then roll back |

## Migrating from monitor/app.py

The settings move from environment variables to `config.yaml`:

| `monitor/app.py` | `config.yaml` |
|---|---|
| `LUMEN_URL` | `lumen.url`, without `/v1/models` (`https://lumen.example.edu`) |
| `LUMEN_TOKEN` | `lumen.api_key` (or `MONITOR_LUMEN_API_KEY`) |
| `BASE_PATH` | `base_path` (or `MONITOR_BASE_PATH`) |

The poll interval is now `refresh.web` (1m by default, was 30s), and history is kept for
`retention` (31d). Old history in `monitor.db` is not imported: the new service starts empty.
Aliases are no longer listed as separate models.

## Risks and limits

- The models.dev matcher is a copy of Lumen's and can drift from it (see `AGENTS.md`).
- Traffic missed while the service was down is backfilled from Lumen's longer windows, evenly
  spread over the gap; those days are always marked `estimated`.
- Energy cost uses the configured (rated) power per GPU, so it overstates the actual draw.
- The cost / benefit chart shows a benefit only for days with input/output token counts;
  days from before the monitor collected them show the cost line alone.
- An open page can show a DOWN state up to `refresh.page` (5m) late; lower it if that matters.
- Run a single replica (see above).
- History from the old `monitor.db` is not migrated.

## Tests

```bash
uv run pytest
```

PostgreSQL tests are marked `postgres` and skip unless `MONITOR_TEST_POSTGRES_URL` points at
a throwaway database:

```bash
docker run -d --rm --name monitor-test-pg -e POSTGRES_USER=monitor -e POSTGRES_PASSWORD=monitor -e POSTGRES_DB=monitor_ci -p 55434:5432 postgres:17
MONITOR_TEST_POSTGRES_URL=postgresql://monitor:monitor@localhost:55434/monitor_ci uv run pytest -rs
docker stop monitor-test-pg
```

`tests/bench_ranges.py` times the dashboard endpoints on every range over 31d of 1-minute data
and a year of daily rows. It is marked `bench` and is not part of the default run; name the file
to run it (`pytest -m bench` alone collects nothing). `MONITOR_BENCH_MODELS` sets the model count
(default 13) and `MONITOR_BENCH_REPEAT` the requests per endpoint and range (default 3). With
`MONITOR_TEST_POSTGRES_URL` set it also runs on PostgreSQL, and drops every table there on exit:

```bash
uv run pytest tests/bench_ranges.py -m bench -s
```

# Connect Your Tools

Lumen exposes an **OpenAI-compatible API**, so most tools that speak to OpenAI can talk to Lumen by changing two things: the **base URL** and the **API key**. Clients that speak Anthropic's Messages API, such as the Anthropic SDK and Claude Code, can use the same key; see [Anthropic SDK and Claude Code](#anthropic-sdk-and-claude-code).

> **Tip:** The [Connect page](https://lumen.example.com/connect) generates these snippets for you — including ready-to-download OpenCode and GitHub Copilot CLI configs listing every model your account can use, and curl/Python examples for a specific model. Log in first so it can fill in your models.

## CLI login (lumen.sh)

`lumen.sh` (from the Lumen repository) logs you in from the terminal and keeps your OpenCode model list current, and with `--copilot` your GitHub Copilot CLI model list too. You don't need to clone the repository: download and run it straight from GitHub, passing any flags from the table below after `bash -s --`:

```bash
curl -fsSL https://raw.githubusercontent.com/ncsa/lumen/main/lumen.sh | bash -s -- --server https://lumen.example.com

# for example, to request a new key even if one is stored
curl -fsSL https://raw.githubusercontent.com/ncsa/lumen/main/lumen.sh | bash -s -- --server https://lumen.example.com --relogin
```

Each run works like this:

1. It picks the server. `-s` always wins: the opencode config's `baseURL` and the rc block (step 4) are switched to that server, even when no new login is needed. Without `-s`, it uses the server in the opencode config's `baseURL`. If `$LUMEN_BASE_URL` names a different server, the run stops: pass `-s URL` to choose one. A trailing `/v1` is ignored when comparing, so `https://host` and `https://host/v1` are the same server. If the config has no `baseURL` yet, it uses `$LUMEN_BASE_URL`, else production.
2. It uses `$LUMEN_API_KEY` only when it belongs to the target server — that is, when `$LUMEN_BASE_URL` names the same server (or is unset and the default is meant), so a key issued by one Lumen is never sent to another. Otherwise it reuses a key saved for this server in `~/.config/lumen/keys.json`, else a key embedded in the opencode config, but only when the config's `baseURL` is this server; that key is then also saved as in step 4. Without `-s`, a key embedded in the config that differs from `$LUMEN_API_KEY` or `keys.json` stops the run; `--relogin` requests a new key that replaces all of them. A key is reused only when it was issued for what you ask for: with `--project`, the project recorded for this server in `~/.config/lumen/key_projects.json` must be exactly the value you pass; without it, the key must be a personal one. Once a server has a record, it belongs to the key in `keys.json`, so a different `$LUMEN_API_KEY` or embedded key is not used. A server with no record (set up by an older `lumen.sh`) counts as personal. Otherwise a new key is requested. If either file cannot be read, the run stops: fix it, or remove both and log in again.
3. Otherwise it starts a **device login**: it prints a one-time code (like `QKRT-M2BX`) and opens Lumen's approval page. Sign in, check what is being requested, pick how long the key stays valid, and approve — the CLI then receives a fresh API key exactly once and prints when it expires (or that it never expires). With `--project`, the request is for a key of that project, and the approving account must be a member of it; otherwise the login stops with the server's reason, for example that the account is not a member of the project.
4. The key is saved to `~/.config/lumen/keys.json` (mode `600`, keyed by server host) and written into a managed `# >>> lumen >>>` block in your shell's rc file (`~/.zshrc`, `~/.bashrc`, `setenv` for csh), which exports both `LUMEN_API_KEY` and `LUMEN_BASE_URL`. A plain `lumen.sh` therefore targets the server you last logged in to. Pass `--no-shell` to leave the rc file alone. Either way, `base_url` and `api_key` are also written to the `[lumen]` section of `~/.config/lumen/config.ini` (mode `600`), which `scripts/claude.sh` and `examples/rag/rag.py` read; add `chat_model` and `embed_model` there by hand and they use those as their default models. Other lines in the file are kept. The project the key was issued for (empty for a personal key) is saved per server host in `~/.config/lumen/key_projects.json` (mode `600`); `keys.json` keeps one key per host. The directory is `$LUMEN_CONFIG_DIR` when set. With `--embed-key`, the key is also written to the opencode config, for apps that don't read your shell rc. Once a key is embedded, later runs keep it current even without the flag.

   > **Note:** an embedded key is stored in plaintext, so the script sets the config to mode `600`; keep it out of shared or committed dotfiles.
5. Unless you pass `--no-opencode`, the Lumen provider block in your opencode config is refreshed with every active model that accepts text input. Models without text input (for example audio-only models), embedding models and decision models are skipped; models whose input modalities are unknown are still added. The config is `$OPENCODE_CONFIG` if set, else `~/.config/opencode/opencode.json`, else `~/.config/opencode/opencode.jsonc`; if none exists, `opencode.jsonc` is created (mode `600`). Comments in the config are not kept when it is rewritten, so the first time the script rewrites a file with comments it saves the original as `<file>.bak` (mode `600`).
6. With `--copilot`, or when the Copilot CLI config already has a provider named `lumen`, the `lumen` provider and its models in `$COPILOT_HOME/providers.json` (default `~/.copilot/providers.json`) are refreshed the same way, aliases included (see [GitHub Copilot CLI](#github-copilot-cli)). The file is created if missing. Other providers, their models and any other settings in the file are kept. The Copilot CLI cannot read the key from your environment, so the key itself is written into the file, which is set to mode `600`; the file always follows the server and key of the current run. `--no-copilot` leaves the file untouched for that run.

The on/off options you pass (`--shell`/`--no-shell`, `--opencode`/`--no-opencode`, `--copilot`/`--no-copilot`, `--aliases`/`--no-aliases`, `--embed-key`) are remembered in `config.ini` as `shell`, `opencode`, `copilot`, `aliases` and `embed_key` (`true` or `false`) and are the defaults of the next run, so `lumen.sh --no-shell --copilot --embed-key` once is enough. An option on the command line always wins. After one `--no-aliases` run, later runs keep leaving aliases out until you pass `--aliases`. There is no flag to turn `--embed-key` off again; set `embed_key = false` in the file.

Both configs are filled from one `/v1/models` request, and the script prints the models it added and removed. With `--no-opencode` and no Copilot sync, the script only logs in, stores the key and prints `LUMEN_API_KEY=…`.

| Flag | Purpose |
|------|---------|
| `-s`, `--server URL` | Server to log in to, also written to the opencode config and rc block (default: the opencode config's server, else `$LUMEN_BASE_URL`, else production; plain `http` only for localhost dev servers) |
| `-k`, `--keyname NAME` | Name for the requested key (default `opencode`) |
| `-p`, `--project PROJECT` | Request a key for a project, named by its UUID or exact name, instead of a personal key. The approver must be a member of the project, and members with the `user` role can hold only one key in it. A stored key is reused only when it was issued for the same project |
| `--author LABEL` | Label shown to the approver (default `$USER`) |
| `--client-id ID` | `client_id` sent to Lumen (default `lumen-cli`) |
| `--ttl DURATION` | Ask for a key that expires after `DURATION`: `0` (never) or hours, days or weeks such as `12h`, `30d`, `8w` (default: the server's default, `api.keys.default_ttl` lowered to `api.keys.max_ttl`). Pre-selects the approval page's **Expires after** choice, which the approver can change; the server rejects a value above its maximum, and `0` when keys must expire. Only used when a new key is requested |
| `--opencode` | Sync the model catalog into `opencode.json` or `opencode.jsonc` (default) |
| `--no-opencode` | Leave the opencode config untouched; with no Copilot sync either, only log in and store the key |
| `--shell` | Write the key and server into your shell's rc file (default) |
| `--no-shell` | Leave the shell rc file untouched; the key is still saved to `keys.json` and `config.ini` |
| `--copilot` | Also sync the Lumen provider and models into the Copilot CLI config (`$COPILOT_HOME/providers.json`, default `~/.copilot/providers.json`, key embedded, mode `600`). Once the file holds a `lumen` provider, later runs keep it current without this flag |
| `--no-copilot` | Leave the Copilot CLI config untouched this run |
| `--embed-key` | Also write the key itself into the opencode config (`options.apiKey`, mode `600`) instead of `{env:LUMEN_API_KEY}`; can't be combined with `--no-opencode`. The Copilot CLI config always holds the key |
| `--relogin` | Request a new key even if one is stored; the new key always replaces the stored one |
| `--aliases` | Include model aliases when syncing (both configs); the default |
| `--no-aliases` | Leave model aliases out when syncing (both configs) |

When a stored key stops working because it expired or was revoked, `lumen.sh` stops with `key expired or revoked — run lumen.sh --relogin`; run that to request a new key.

The approval page shows the requesting application, the destination it will redirect to (for web apps), and the model-consent table, and it requires an explicit replace confirmation when you already hold a key with the same name. Replacing keeps that key, with its name and usage stats, and gives it a new secret. See [OAuth for client developers](./oauth-clients.md) to implement the same flows in your own tool.

## 1. Create an API key

Create a key on your [Profile](https://lumen.example.com/profile) page. Copy it when it is shown — it is only displayed once.

## 2. Set the `LUMEN_API_KEY` environment variable

Tools read the key from the environment rather than the config file, so the key never has to be written to disk.

```
export LUMEN_API_KEY="sk_…"      # macOS / Linux
setx LUMEN_API_KEY "sk_…"        # Windows (applies to new terminals)
```

The base URL is your Lumen host with `/v1` appended, for example `https://lumen.example.com/v1`.

## Models awaiting acknowledgment

An API key can only use a model after the key's user or project has acknowledged it. Until a model's acknowledgment requirements (its notice, an early-access warning, or both) are accepted, the API treats it as follows:

| Request | Response |
|---------|----------|
| `GET /v1/models` | The model is not listed, unless you add `?include_unacknowledged=true`; it is then listed with its open `tags` and its `notice` |
| `GET /v1/models/<id>` | `200 OK` with the model's acknowledgment fields: `tags` (`needs_ack`, `early_access` or both), `acknowledged_at` (`null`) and the `notice` to read before acknowledging |
| `POST /v1/chat/completions`, `POST /v1/completions`, `POST /v1/embeddings`, `POST /v1/audio/transcriptions`, `POST /v1/audio/translations`, `POST /v1/systemone`, `POST /v1/decisions` | `403 Forbidden` with `code: "consent_required"` and a message naming the acknowledge endpoint |
| `POST /v1/messages` (Anthropic API) | `403 Forbidden` with `error.type: "permission_error"` (the Anthropic error format has no `code`); the message names the acknowledge endpoint (`POST /v1/models/<id>/acknowledge`) |

Acknowledge the model once, either over the API or on the Lumen web pages:

- **API:** `POST /v1/models/<id>/acknowledge` with the key (see [Acknowledge a Model](api-reference.md#acknowledge-a-model)). With a project key, only a key created by the project's owner or a manager can acknowledge, and it counts for every key of the project.
- **Personal keys:** acknowledge the model on your [Profile page](./profile.md#model-access) or on the [model detail page](../models/model-detail.md#access-status).
- **Project keys:** a project manager or the owner acknowledges the model on the [project page](../projects/projects-detail.md#model-access), which enables it for every key of the project.

Once acknowledged, API requests for the model are no longer refused for acknowledgment (they still need coins and a healthy endpoint). If a model later gains a new requirement, for example it becomes early access, API requests are refused again until the new requirement is acknowledged.

## Desktop chat clients

Beyond command-line and coding tools, most **graphical chat clients** that talk to OpenAI can be pointed at Lumen with the same two pieces of information: the **base URL** (`https://lumen.example.com/v1`) and your **API key**. This keeps your chats on your own computer — Lumen is designed not to store or leak your chats and their responses, so your conversation content is not retained. Only usage metadata (request counts, tokens, and cost) is recorded and shown on your [Usage page](https://lumen.example.com/usage); see [Profile](./profile.md) for details on what Lumen retains.

When you configure a new provider in such a client, look for the "OpenAI compatible" (or "OpenAI") option and fill in:

| Field | Value |
|-------|-------|
| **API Base URL** | `https://lumen.example.com/v1` |
| **API Key** | The token from your [Profile](https://lumen.example.com/profile) page |
| **Model** | Choose a model id from the [Model Dashboard](https://lumen.example.com/models) (most clients offer a "Fetch models" button instead) |

The steps below walk through a concrete example using [ChatWise](https://chatwise.app/), but the same settings apply to any OpenAI-compatible desktop client (LM Studio, Msty, Jan, etc.).

1. **Install the client** and launch it.
2. Go to **Settings → Providers** and click the **+** (add provider) button, choosing **OpenAI Compatible**.
3. Fill in the fields:
   - **Provider Name** — anything you like, e.g. `Lumen`.
   - **API Base URL** — `https://lumen.example.com/v1`.
   - **API Key** — paste your [API key](https://lumen.example.com/profile). If the field name is `Api Key`/`Secret Key`, that is the same thing.
4. Click **Fetch Models** (sometimes *List Models* or *Test Connection*). The client will pull the list of models Lumen hosts; pick one from the [Model Dashboard](https://lumen.example.com/models).
5. Back in the client's main window, select a Lumen model and start chatting.

> **Model acknowledgment:** Some models must be acknowledged once before any client can use them. See [Models awaiting acknowledgment](#models-awaiting-acknowledgment).

## OpenCode

[OpenCode](https://opencode.ai) reads the key from `{env:LUMEN_API_KEY}`. Use the **Download config.jsonc** button on the [Connect page](https://lumen.example.com/connect) to get a file pre-filled with every model you can access (except embedding and decision models, which OpenCode cannot chat with), then save it as:

- **macOS / Linux:** `~/.config/opencode/opencode.jsonc`
- **Windows:** `%USERPROFILE%\.config\opencode\opencode.jsonc`
- Or `opencode.jsonc` in a project's root directory for per-project settings.

OpenCode reads `opencode.json` and `opencode.jsonc` alike. The generated file is JSONC because it comments the cache-read price it fills in.

```jsonc
{
  "$schema": "https://opencode.ai/config.json",
  "provider": {
    "lumen": {
      "npm": "@ai-sdk/openai-compatible",
      "name": "Lumen",
      "options": {
        "baseURL": "https://lumen.example.com/v1",
        "apiKey": "{env:LUMEN_API_KEY}"
      },
      "models": {
        "MODEL": {
          "name": "MODEL via Lumen",
          "limit": { "context": 131072, "output": 32768 },
          "cost": {
            "input": 5.0,
            "output": 15.0,
            "cache": {
              // No cache-read rate is configured, so it repeats the input price:
              // Lumen bills an unset cache-read price at the input price; OpenCode
              // charges nothing for a cache price the config does not state.
              "read": 5.0,
              "write": 0
            }
          },
          "modalities": { "input": ["text", "image"], "output": ["text"] },
          "attachment": true
        }
      }
    }
  }
}
```

Each model entry includes `limit` (the context window and max output, in tokens) and `cost` (USD per million input/output tokens), so OpenCode can size the context and track spending. `cost.cache` states both cache rates: `read` is the model's `cached_input_cost_per_million` and `write` its `cache_write_cost_per_million`. An unset read rate is written as the input price, because Lumen bills it that way and OpenCode would otherwise count it as free; an unset write rate is written as 0, because Lumen does not bill cache writes without a rate. Capability fields describe what the model accepts: `modalities` mirrors the model's input/output types, `attachment` marks models that accept images — models that can attach files and images fail with "this model does not support image input" otherwise. `tool_call` is always set (`true`/`false`) because OpenCode assumes tool calling unless told `false`; `reasoning` appears only for reasoning models. Other fields the instance doesn't publish are omitted. The **Download config.jsonc** button fills these in from the model's configured limits and pricing.

To have OpenCode only use Lumen's models — and ignore every other installed provider — add an `enabled_providers` array at the top level of your config:

```json
{
  "enabled_providers": [
    "lumen"
  ]
}
```

OpenCode will then list only Lumen's models when you select a model.

Instead of downloading the config by hand, run `lumen.sh` (straight from GitHub with the `curl` command under [CLI login](#cli-login-lumensh), or as `./lumen.sh` from a checkout): it logs you in, stores the key, and updates the `lumen` provider block in your `opencode.json` (or `opencode.jsonc`) in place, listing added and removed models. If you have neither file, it creates `opencode.jsonc`.

## GitHub Copilot CLI

The [GitHub Copilot CLI](https://github.com/github/copilot-cli) can use Lumen's models as a custom provider. Open the **Copilot CLI** tab on the [Connect page](https://lumen.example.com/connect) and use **Download providers.json** to get a file listing every text model you can access, then save it as:

- **macOS / Linux:** `~/.copilot/providers.json`
- **Windows:** `%USERPROFILE%\.copilot\providers.json`

The file holds the key itself: replace `YOUR_LUMEN_API_KEY` with your [API key](https://lumen.example.com/profile) and keep the file private (for example `chmod 600 ~/.copilot/providers.json`).

```json
{
  "providers": [
    {
      "name": "lumen",
      "type": "openai",
      "baseUrl": "https://lumen.example.com/v1",
      "wireApi": "completions",
      "apiKey": "YOUR_LUMEN_API_KEY"
    }
  ],
  "models": [
    {
      "id": "MODEL",
      "provider": "lumen",
      "name": "MODEL via Lumen",
      "maxPromptTokens": 98304,
      "maxContextWindowTokens": 131072,
      "maxOutputTokens": 32768,
      "capabilities": {
        "supports": {
          "vision": true,
          "toolCalls": true,
          "thinking": true,
          "reasoning_effort": ["low", "medium", "high"]
        }
      }
    }
  ]
}
```

Each model entry is filled in from the model's settings:

- `maxContextWindowTokens` is the context window and `maxOutputTokens` the maximum output; `maxPromptTokens` is what is left for the prompt (context minus output). When a model has no maximum output, `maxPromptTokens` is the whole context window and `maxOutputTokens` is left out.
- `vision` is `true` for models that accept images, and `toolCalls` for models that support function calling.
- `thinking` and `reasoning_effort` appear only for reasoning models, which all offer `low`, `medium` and `high`.
- Models without text input (for example audio-only speech models), embedding models and decision models are left out. Model aliases are not listed.

Instead of editing the file by hand, run `lumen.sh --copilot` (see [CLI login](#cli-login-lumensh)): it writes the same file with your real key, adds model aliases named `<id> via Lumen (alias of <model>)`, keeps your other providers and models, and keeps the Lumen list current on later runs, even without the flag. Add `--no-opencode` if you don't use OpenCode. The script lists the models your key can use now, so a model that is still [awaiting acknowledgment](#models-awaiting-acknowledgment) is on the Connect page's file but not in the script's until you acknowledge it.

Restart the Copilot CLI after the file changes, then pick a Lumen model with `/model`, or start with `copilot --model lumen/<id>`.

## curl

Replace `MODEL` with a model id from the [Model Dashboard](https://lumen.example.com/models).

```
curl https://lumen.example.com/v1/chat/completions \
  -H "Authorization: Bearer $LUMEN_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model": "MODEL", "messages": [{"role": "user", "content": "Hello!"}]}'
```

## Python

Use the official `openai` package pointed at the Lumen base URL.

```python
import os
from openai import OpenAI

client = OpenAI(
    base_url="https://lumen.example.com/v1",
    api_key=os.environ["LUMEN_API_KEY"],
)

resp = client.chat.completions.create(
    model="MODEL",
    messages=[{"role": "user", "content": "Hello!"}],
)
print(resp.choices[0].message.content)
```

## R

Use the [ellmer](https://ellmer.tidyverse.org) package with `chat_openai_compatible()` pointed at the Lumen base URL. The `credentials` function in the snippet below reads your key from the `LUMEN_API_KEY` environment variable.

```r
library(ellmer)

chat <- chat_openai_compatible(
  base_url = "https://lumen.example.com/v1",
  name = "Lumen",
  model = "MODEL",
  credentials = function() Sys.getenv("LUMEN_API_KEY")
)

chat$chat("Hello!")
```

Instead of exporting `LUMEN_API_KEY` in your shell, you can store it in your R environment file: run `usethis::edit_r_environ()`, add a line `LUMEN_API_KEY="sk_…"`, save, and restart R.

For image-capable models, pass an image alongside your prompt with `content_image_url()` (or `content_image_file()` for a local file):

```r
chat$chat(
  "What is in this image?",
  content_image_url("https://example.com/photo.jpg")
)
```

## Anthropic SDK and Claude Code

Lumen also serves `POST /v1/messages`, translated to and from the chat completions endpoint. Point the client at the base URL **without** `/v1` and use your Lumen key:

```bash
export ANTHROPIC_BASE_URL=https://lumen.example.com
export ANTHROPIC_API_KEY=$LUMEN_API_KEY
```

Only a subset of the Anthropic API is available, and Claude Code needs a few more settings. See [Anthropic API](./anthropic.md) for both.

## Images and audio

Models that accept images take standard OpenAI `image_url` content blocks in a chat request.

Audio models accept audio as `input_audio` content in a chat request. Some speech models require an audio placeholder token in the text so the model knows where the audio belongs — for example IBM granite-speech uses `<|audio|>`, followed by your instruction. Check the model's card for the exact token.

Base64-encoded audio is too large to pass as an inline `-d` argument, so build the request body in a file and post it with `-d @file`:

```
# 1) Build the request body, embedding the base64-encoded audio
cat > chat.json << EOF
{
  "model": "MODEL",
  "messages": [{"role": "user", "content": [
    {"type": "text", "text": "<|audio|> can you transcribe the speech into a written format?"},
    {"type": "input_audio", "input_audio": {"data": "$(base64 < audio.mp3 | tr -d '\n')", "format": "mp3"}}
  ]}]
}
EOF

# 2) Send it
curl https://lumen.example.com/v1/chat/completions \
  -H "Authorization: Bearer $LUMEN_API_KEY" \
  -H "Content-Type: application/json" \
  -d @chat.json
```

Speech-to-text models can also be used through the transcription endpoint:

```
curl https://lumen.example.com/v1/audio/transcriptions \
  -H "Authorization: Bearer $LUMEN_API_KEY" \
  -F file=@audio.mp3 \
  -F model=MODEL
```

Select a specific image- or audio-capable model on the [Connect page](https://lumen.example.com/connect) to see tailored examples.

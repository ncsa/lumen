# Lumen examples

Small programs that use a Lumen server. Each folder stands alone: copy it out of
the repository and follow its README.

| Folder | What it is |
|--------|------------|
| [`rag/`](rag/README.md) | `rag.py`: ask questions about your own files (RAG) through `/v1/embeddings` and `/v1/chat/completions` |
| [`auth/`](auth/README.md) | A browser page that gets an API key with the OAuth (PKCE) flow, with a reusable JS module |
| [`python/`](python/README.md) | `lumen_client.py`: list models, show usage and chat (optionally streamed) with only the Python standard library |
| [`openai/`](openai/README.md) | `openai_client.py`: the same commands with the OpenAI Python SDK |
| [`curl/`](curl/README.md) | The raw `curl` request for a streamed chat answer, and `lumen_curl.sh`, which prints just the streamed text |
| [`r/`](r/README.md) | `lumen_client.R`: a streamed chat answer in R with ellmer |

## Settings

The command-line examples read the same settings. Each one is taken from the
environment first, then from the `[lumen]` section of
`$LUMEN_CONFIG_DIR/config.ini` (default `~/.config/lumen/config.ini`):

| Environment variable | `config.ini` key | Default | Purpose |
|---|---|---|---|
| `LUMEN_BASE_URL` | `base_url` | – (required) | Lumen server, e.g. `https://lumen.example.edu` |
| `LUMEN_API_KEY` | `api_key` | – (required) | Your API key |
| `LUMEN_CHAT_MODEL` | `chat_model` | `qwen3.8-27b` | Chat model to use |

Run `./lumen.sh` from the repository root once to log in: it writes `base_url`
and `api_key` to `config.ini` (and exports `LUMEN_BASE_URL` and `LUMEN_API_KEY`
in your shell). Add `chat_model` by hand:

```ini
[lumen]
base_url = https://lumen.example.edu
api_key = sk_...
chat_model = your-chat-model
```

The `curl/` and `r/` examples read only the environment variables, not
`config.ini`. The browser example in `auth/` does not read these settings; it gets its own key
and sets the server at the top of its `app.js`.

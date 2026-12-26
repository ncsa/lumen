# OpenAI SDK client

`openai_client.py` talks to Lumen with the official
[OpenAI Python SDK](https://github.com/openai/openai-python). Lumen's `/v1/`
API is OpenAI-compatible, so the only change from talking to OpenAI is the
`base_url`:

```python
client = OpenAI(base_url=f"{base_url}/v1", api_key=api_key)
```

## Prerequisites

- [uv](https://docs.astral.sh/uv/). The script is a uv inline script, so `uv`
  installs its one dependency (`openai`) on the first run. Without uv, use
  Python 3.11 or newer, `pip install openai` and run it with
  `python3 openai_client.py`.
- A Lumen API key and the server URL, and a chat model you can use on that server.

## Settings

Each setting comes from the environment first, then from the `[lumen]` section of
`$LUMEN_CONFIG_DIR/config.ini` (default `~/.config/lumen/config.ini`).
`./lumen.sh` writes `base_url` and `api_key` there when you log in; add
`chat_model` by hand.

| Environment variable | `config.ini` key | Default |
|---|---|---|
| `LUMEN_BASE_URL` | `base_url` | – (required) |
| `LUMEN_API_KEY` | `api_key` | – (required) |
| `LUMEN_CHAT_MODEL` | `chat_model` | `qwen3.8-27b` |

```bash
export LUMEN_BASE_URL=https://lumen.example.edu
export LUMEN_API_KEY=sk_...
export LUMEN_CHAT_MODEL=your-chat-model
```

## Run it

```bash
./openai_client.py models                      # client.models.list()
./openai_client.py usage                       # GET /v1/usage, printed as JSON
./openai_client.py chat "Say hello"            # client.chat.completions.create(...)
./openai_client.py chat "Say hello" --stream   # same, with stream=True
```

Add `--model <name>` to `chat` to use another model than `LUMEN_CHAT_MODEL`.
From the repository root, use `./examples/openai/openai_client.py` instead of
`./openai_client.py`.

`/v1/usage` is a Lumen-only endpoint, so the SDK has no method for it; the
client calls it with the SDK's generic `client.get("/usage", cast_to=dict)`.
It does not work against OpenAI itself.

Sample output:

```text
$ ./openai_client.py models
qwen3.8-27b
gpt-oss-120b

$ ./openai_client.py chat "Say hello in three words" --stream
Hello there, friend!
```

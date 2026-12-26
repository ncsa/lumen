# Python client (standard library)

`lumen_client.py` talks to Lumen with nothing but the Python standard library
(`urllib`, `json`, `configparser`), so every HTTP request is in plain sight:
the URL, the `Authorization: Bearer` header, the JSON body and the server-sent
events of a streamed answer.

## Prerequisites

- Python 3.11 or newer. No packages to install.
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
python3 lumen_client.py models                      # GET /v1/models, one name per line
python3 lumen_client.py usage                       # GET /v1/usage, printed as JSON
python3 lumen_client.py chat "Say hello"            # POST /v1/chat/completions
python3 lumen_client.py chat "Say hello" --stream   # print tokens as they arrive
```

Add `--model <name>` to `chat` to use another model than `LUMEN_CHAT_MODEL`.
From the repository root, use `examples/python/lumen_client.py` instead of
`lumen_client.py`.

Sample output:

```text
$ python3 lumen_client.py models
qwen3.8-27b
gpt-oss-120b

$ python3 lumen_client.py chat "Say hello in three words" --stream
Hello there, friend!
```

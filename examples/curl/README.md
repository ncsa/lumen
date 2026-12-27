# curl client (bash)

`lumen_curl.sh` talks to Lumen with `curl` and picks fields out of the JSON
answers with `jq`. It is a short bash script, so you can copy any request out of
it and run it by hand.

## Prerequisites

- bash, `curl` 7.76 or newer and [`jq`](https://jqlang.org/download/) (required:
  the script uses it to read every answer and to build the request body).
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
./lumen_curl.sh models                      # GET /v1/models, one name per line
./lumen_curl.sh usage                       # GET /v1/usage, printed as JSON
./lumen_curl.sh chat "Say hello"            # POST /v1/chat/completions
./lumen_curl.sh chat "Say hello" --stream   # print tokens as they arrive
```

Add `--model <name>` to `chat` to use another model than `LUMEN_CHAT_MODEL`.
From the repository root, use `examples/curl/lumen_curl.sh` instead of
`./lumen_curl.sh`.

The same requests by hand:

```bash
curl -sS -H "Authorization: Bearer $LUMEN_API_KEY" "$LUMEN_BASE_URL/v1/models" | jq -r '.data[].id'

curl -sS -N -H "Authorization: Bearer $LUMEN_API_KEY" -H 'Content-Type: application/json' \
  -d '{"model": "your-chat-model", "stream": true, "messages": [{"role": "user", "content": "Say hello"}]}' \
  "$LUMEN_BASE_URL/v1/chat/completions"
```

(The script passes the key to `curl` through a file descriptor instead, so it
does not show up in `ps`.)

Sample output:

```text
$ ./lumen_curl.sh models
qwen3.8-27b
gpt-oss-120b

$ ./lumen_curl.sh chat "Say hello in three words" --stream
Hello there, friend!
```

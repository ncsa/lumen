# curl

How to talk to Lumen with plain `curl`: one streamed chat request to the
OpenAI-compatible `/v1/chat/completions` endpoint.

## Prerequisites

- `curl` 7.76 or newer.
- [`jq`](https://jqlang.org/download/), which `lumen_curl.sh` uses to build the
  request and to pull the text out of each event.
- A Lumen API key and the server URL, and a chat model you can use on that server.

## Settings

The script reads only environment variables. `./lumen.sh` (in the repository
root) exports the first two when you log in.

| Environment variable | Default |
|---|---|
| `LUMEN_BASE_URL` | – (required) |
| `LUMEN_API_KEY` | – (required) |
| `LUMEN_CHAT_MODEL` | `qwen3.8-27b` |

```bash
export LUMEN_BASE_URL=https://lumen.example.edu
export LUMEN_API_KEY=sk_...
export LUMEN_CHAT_MODEL=your-chat-model
```

## The request

```bash
curl -N "$LUMEN_BASE_URL/v1/chat/completions" \
  -H "Authorization: Bearer $LUMEN_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model": "'"$LUMEN_CHAT_MODEL"'", "stream": true,
       "messages": [{"role": "user", "content": "Say hello"}]}'
```

`-N` turns off buffering so each server-sent event prints as it arrives: one
`data: {json}` line per chunk, with the next piece of text in
`choices[0].delta.content`, and `data: [DONE]` at the end. Leave out
`"stream": true` to get the whole answer as one JSON object instead.

## Run the script

`lumen_curl.sh` sends the same request and prints only the text as it streams in:

```bash
./lumen_curl.sh "Say hello in three words"
```

From the repository root, use `examples/curl/lumen_curl.sh`. It exits non-zero
on an HTTP error or when the stream reports an error.

Sample output:

```text
$ ./lumen_curl.sh "Say hello in three words"
Hello there, friend!
```

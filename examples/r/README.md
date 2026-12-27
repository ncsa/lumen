# R client

`lumen_client.R` talks to Lumen from R with
[httr2](https://httr2.r-lib.org/) and [jsonlite](https://cran.r-project.org/package=jsonlite).
Lumen's `/v1/models` and `/v1/chat/completions` are OpenAI-compatible, so
`models` and `chat` work against any OpenAI-style server; `/v1/usage` (the
`usage` command) is Lumen only.

## Prerequisites

- R 4.3 or newer, with httr2 (1.1.0 or newer) and jsonlite:

  ```r
  install.packages(c("httr2", "jsonlite"))
  ```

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
Rscript lumen_client.R models                      # GET /v1/models, one name per line
Rscript lumen_client.R usage                       # GET /v1/usage, printed as JSON
Rscript lumen_client.R chat "Say hello"            # POST /v1/chat/completions
Rscript lumen_client.R chat "Say hello" --stream   # print tokens as they arrive
```

Add `--model <name>` to `chat` to use another model than `LUMEN_CHAT_MODEL`.
From the repository root, use `examples/r/lumen_client.R` instead of
`lumen_client.R`.

The core of a request, to use in your own R code:

```r
library(httr2)
resp <- request("https://lumen.example.edu/v1/chat/completions") |>
  req_auth_bearer_token(Sys.getenv("LUMEN_API_KEY")) |>
  req_body_json(list(model = "your-chat-model",
                     messages = list(list(role = "user", content = "Say hello")))) |>
  req_perform()
resp_body_json(resp)$choices[[1]]$message$content
```

For a streamed answer the script uses `req_perform_connection()` and reads each
server-sent event with `resp_stream_sse()`.

Sample output:

```text
$ Rscript lumen_client.R models
qwen3.8-27b
gpt-oss-120b

$ Rscript lumen_client.R chat "Say hello in three words" --stream
Hello there, friend!
```

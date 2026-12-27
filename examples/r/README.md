# R client (ellmer)

`lumen_client.R` chats with Lumen from R with
[ellmer](https://ellmer.tidyverse.org/). Lumen's `/v1/chat/completions` is
OpenAI-compatible, so ellmer's `chat_openai_compatible()` works with it as is.

## Prerequisites

- R 4.3 or newer, with ellmer 0.4.0 or newer:

  ```r
  install.packages("ellmer")
  ```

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

## Run it

```bash
Rscript lumen_client.R "Say hello in three words"
```

The answer is printed as it streams in. From the repository root, use
`examples/r/lumen_client.R`.

The same in an R session:

```r
library(ellmer)
chat <- chat_openai_compatible(
  base_url = paste0(Sys.getenv("LUMEN_BASE_URL"), "/v1"),
  credentials = function() Sys.getenv("LUMEN_API_KEY"),
  model = Sys.getenv("LUMEN_CHAT_MODEL")
)
chat$chat("Say hello in three words")
chat$chat("Now in French")   # the chat object keeps the conversation
```

Sample output:

```text
$ Rscript lumen_client.R "Say hello in three words"
Hello there, friend!
```

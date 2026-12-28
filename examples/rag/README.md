# RAG helper

`rag.py` answers questions about your own files. It splits them into chunks,
embeds them through Lumen's `/v1/embeddings`, keeps the vectors in a local SQLite
file, and sends the best-matching chunks to a chat model with your question.
Every request is billed to your API key.

The full guide is
[Ask Questions About Your Files](https://ncsa.github.io/lumen/guides/rag/)
(`docs/guides/rag.md` in the repository).

## Prerequisites

- [uv](https://docs.astral.sh/uv/). The script is a uv inline script, so `uv`
  installs its one dependency (`pypdf`) on the first run.
- A Lumen API key and the server URL, and an embedding model and a chat model you
  can use on that server.

## Settings

Each setting comes from the environment first, then from the `[lumen]` section of
`$LUMEN_CONFIG_DIR/config.ini` (default `~/.config/lumen/config.ini`).
`./lumen.sh` writes `base_url` and `api_key` there when you log in; add the
models by hand.

| Environment variable | `config.ini` key | Default |
|---|---|---|
| `LUMEN_BASE_URL` | `base_url` | – (required) |
| `LUMEN_API_KEY` | `api_key` | – (required) |
| `LUMEN_EMBED_MODEL` | `embed_model` | `qwen3-embedding-8b` |
| `LUMEN_CHAT_MODEL` | `chat_model` | `qwen3.8-27b` |

```bash
export LUMEN_BASE_URL=https://lumen.example.edu
export LUMEN_API_KEY=sk_...
export LUMEN_EMBED_MODEL=your-embedding-model
export LUMEN_CHAT_MODEL=your-chat-model
```

## Run it

```bash
./rag.py add report.pdf                       # embed and store a file (.pdf, .txt, .md, ...)
./rag.py query "What were the main findings?" # answer from the stored files
./rag.py list                                 # stored files
./rag.py delete report.pdf                    # also: remove, rm
./rag.py clear                                # delete everything (asks first)
```

From the repository root, use `./examples/rag/rag.py` instead of `./rag.py`.
Add `-f <db>` to use a different store than `store.db` in the config directory,
and `-v` to print each step.

`query` prints the answer followed by the files it used:

```text
The report's main findings were ...

Files used: report.pdf
```

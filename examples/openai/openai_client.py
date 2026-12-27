#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["openai>=3"]
# ///
"""Minimal Lumen client using the OpenAI Python SDK.

Usage (run directly; uv installs openai via the script header):
    ./openai_client.py models
    ./openai_client.py usage
    ./openai_client.py chat "your prompt" [--model M] [--stream]

Configuration: environment variables win over the [lumen] section of
$LUMEN_CONFIG_DIR/config.ini (default ~/.config/lumen/config.ini), which
./lumen.sh writes at login (base_url, api_key); chat_model is added by hand:
    LUMEN_BASE_URL   (base_url)    required, e.g. http://localhost:5001
    LUMEN_API_KEY    (api_key)     required
    LUMEN_CHAT_MODEL (chat_model)  default qwen3.8-27b
"""

import argparse
import configparser
import json
import os
import sys
from pathlib import Path

from openai import APIConnectionError, APIError, APIStatusError, OpenAI

CONFIG_DIR = Path(os.environ.get("LUMEN_CONFIG_DIR") or Path.home() / ".config" / "lumen")
CONFIG_FILE = CONFIG_DIR / "config.ini"
# interpolation=None: a "%" in a key or URL is a literal character.
_config = configparser.ConfigParser(interpolation=None)
try:
    _config.read(CONFIG_FILE, encoding="utf-8")  # a missing file is fine
except (configparser.Error, UnicodeDecodeError):
    # Not the exception text: it can quote a line of the file, i.e. the API key.
    sys.exit(f"Error: cannot read {CONFIG_FILE}: not valid UTF-8 INI with a [lumen] section")


def _setting(env_name, key, default=""):
    """Environment variable first, then [lumen] <key> in config.ini."""
    return os.environ.get(env_name) or _config.get("lumen", key, fallback=default)


BASE_URL = _setting("LUMEN_BASE_URL", "base_url").rstrip("/")
API_KEY = _setting("LUMEN_API_KEY", "api_key")
CHAT_MODEL = _setting("LUMEN_CHAT_MODEL", "chat_model", "qwen3.8-27b")


def chat(client, prompt, model, stream):
    messages = [{"role": "user", "content": prompt}]
    if not stream:
        response = client.chat.completions.create(model=model, messages=messages)
        print(response.choices[0].message.content)
        return
    with client.chat.completions.create(model=model, messages=messages, stream=True) as chunks:
        for chunk in chunks:
            # The SDK raises APIError for a populated {"error": {...}} event but
            # passes an empty one ({} or "") through as a chunk without choices.
            error = getattr(chunk, "error", None)
            if error is not None:
                message = error.get("message") if isinstance(error, dict) else error
                print()
                sys.exit(f"Error: stream failed: {message or 'unknown error'}")
            for choice in chunk.choices or []:
                print(choice.delta.content or "", end="", flush=True)
    print()


def main(argv=None, http_client=None):
    parser = argparse.ArgumentParser(description="Minimal Lumen client (OpenAI SDK).")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("models", help="list the models you can use")
    sub.add_parser("usage", help="show your token and coin usage (Lumen only)")
    p_chat = sub.add_parser("chat", help="send one prompt to a chat model")
    p_chat.add_argument("prompt")
    p_chat.add_argument("--model", default=CHAT_MODEL)
    p_chat.add_argument("--stream", action="store_true", help="print tokens as they arrive")
    args = parser.parse_args(argv)

    if not BASE_URL or not API_KEY:
        sys.exit("Error: LUMEN_BASE_URL and LUMEN_API_KEY must be set (in the environment "
                 f"or in {CONFIG_FILE}). Run ./lumen.sh to log in.")
    # http_client lets the tests swap in a mock transport; normally it is None.
    with OpenAI(base_url=f"{BASE_URL}/v1", api_key=API_KEY, http_client=http_client) as client:
        try:
            if args.command == "models":
                for model in client.models.list():
                    print(model.id)
            elif args.command == "usage":
                # /v1/usage is a Lumen endpoint, so the SDK has no typed method for it.
                print(json.dumps(client.get("/usage", cast_to=dict), indent=2))
            else:
                chat(client, args.prompt, args.model, args.stream)
        except APIStatusError as e:
            sys.exit(f"Error: HTTP {e.status_code}: {e.message}")
        except APIConnectionError as e:
            sys.exit(f"Error: cannot reach {BASE_URL}: {e}")
        except APIError as e:  # e.g. an error event in a stream that started with 200
            print()
            sys.exit(f"Error: stream failed: {e.message}")


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Minimal Lumen client using only the Python standard library.

Usage:
    python3 lumen_client.py models
    python3 lumen_client.py usage
    python3 lumen_client.py chat "your prompt" [--model M] [--stream]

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
import urllib.error
import urllib.request
from pathlib import Path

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


def request(method, path, payload=None):
    """Send one request to {BASE_URL}/v1{path}; return the open response."""
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(f"{BASE_URL}/v1{path}", data=data, method=method, headers={
        "Authorization": f"Bearer {API_KEY}",
        "Content-Type": "application/json",
    })
    try:
        return urllib.request.urlopen(req, timeout=120)
    except urllib.error.HTTPError as e:
        with e:
            sys.exit(f"Error: HTTP {e.code} from {path}: {e.read().decode(errors='replace')[:500]}")
    except urllib.error.URLError as e:
        sys.exit(f"Error: cannot reach {BASE_URL}: {e.reason}")


def get_json(path):
    with request("GET", path) as resp:
        return json.load(resp)


def chat(prompt, model, stream):
    payload = {"model": model, "messages": [{"role": "user", "content": prompt}],
               "stream": stream}
    with request("POST", "/chat/completions", payload) as resp:
        if not stream:
            print(json.load(resp)["choices"][0]["message"]["content"])
            return
        # Server-sent events: one "data: {json}" line per chunk, then "data: [DONE]".
        for raw in resp:
            line = raw.decode().strip()
            if not line.startswith("data:"):
                continue
            data = line[len("data:"):].strip()
            if data == "[DONE]":
                break
            chunk = json.loads(data)
            # Lumen reports a failure after the 200 as an {"error": {...}} event.
            if chunk.get("error") is not None:
                print()
                error = chunk["error"]
                message = error.get("message") if isinstance(error, dict) else error
                sys.exit(f"Error: stream failed: {message or 'unknown error'}")
            for choice in chunk.get("choices") or []:
                print((choice.get("delta") or {}).get("content") or "", end="", flush=True)
        print()


def main(argv=None):
    parser = argparse.ArgumentParser(description="Minimal Lumen client (standard library only).")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("models", help="list the models you can use")
    sub.add_parser("usage", help="show your token and coin usage")
    p_chat = sub.add_parser("chat", help="send one prompt to a chat model")
    p_chat.add_argument("prompt")
    p_chat.add_argument("--model", default=CHAT_MODEL)
    p_chat.add_argument("--stream", action="store_true", help="print tokens as they arrive")
    args = parser.parse_args(argv)

    if not BASE_URL or not API_KEY:
        sys.exit("Error: LUMEN_BASE_URL and LUMEN_API_KEY must be set (in the environment "
                 f"or in {CONFIG_FILE}). Run ./lumen.sh to log in.")
    try:
        if args.command == "models":
            for model in get_json("/models")["data"]:
                print(model["id"])
        elif args.command == "usage":
            print(json.dumps(get_json("/usage"), indent=2))
        else:
            chat(args.prompt, args.model, args.stream)
    except (TimeoutError, ConnectionError) as e:  # while reading the response
        sys.exit(f"Error: connection to {BASE_URL} failed: {e}")


if __name__ == "__main__":
    main()

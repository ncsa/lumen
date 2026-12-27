"""Tests for examples/curl/lumen_curl.sh against a stub HTTP server in a thread."""
import json
import os
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "examples" / "curl" / "lumen_curl.sh"

pytestmark = pytest.mark.skipif(
    not (shutil.which("curl") and shutil.which("jq")), reason="needs curl and jq")

API_KEY = "sk_test1234567890abcd"
MODELS = {"object": "list", "data": [
    {"id": "model-a", "object": "model", "created": 0, "owned_by": "lumen"},
    {"id": "model-b", "object": "model", "created": 0, "owned_by": "lumen"},
]}
USAGE = {"tokens": 42, "coins": 1.5}
COMPLETION = {
    "id": "c1", "object": "chat.completion", "created": 0, "model": "model-a",
    "choices": [{"index": 0, "finish_reason": "stop",
                 "message": {"role": "assistant", "content": "Hello there"}}],
}


def _chunk(content):
    return {"id": "c1", "object": "chat.completion.chunk", "created": 0, "model": "model-a",
            "choices": [{"index": 0, "delta": {"content": content}, "finish_reason": None}]}


# CRLF line ends, a role-only first delta and an empty choices list, as real
# servers send them; "never" after [DONE] must not be printed.
SSE_BODY = (
    'data: {"choices": [{"index": 0, "delta": {"role": "assistant"}}]}\r\n\r\n'
    + "".join(f"data: {json.dumps(_chunk(t))}\r\n\r\n" for t in ("Hel", "lo", " there\n", "friend"))
    + 'data: {"choices": []}\r\n\r\n'
    + "data: [DONE]\r\n\r\n"
    + f"data: {json.dumps(_chunk('never'))}\r\n\r\n"
).encode()


class StubLumen(BaseHTTPRequestHandler):
    """Records each request and answers with canned JSON or SSE."""

    def log_message(self, *args):
        pass

    def _reply(self, status, body, content_type="application/json"):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _handle(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length)) if length else None
        self.server.requests.append({"method": self.command, "path": self.path,
                                     "auth": self.headers.get("Authorization"), "body": body})
        if self.server.status != 200:
            self._reply(self.server.status, b'{"error": {"message": "invalid api key"}}')
        elif self.command == "GET" and self.path == "/v1/models":
            self._reply(200, json.dumps(MODELS).encode())
        elif self.command == "GET" and self.path == "/v1/usage":
            self._reply(200, json.dumps(USAGE).encode())
        elif self.command == "POST" and self.path == "/v1/chat/completions":
            if body.get("stream"):
                self._reply(200, self.server.sse_body, "text/event-stream")
            else:
                self._reply(200, json.dumps(COMPLETION).encode())
        else:
            self._reply(404, b'{"error": "not found"}')

    do_GET = do_POST = _handle


@pytest.fixture()
def server():
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), StubLumen)
    httpd.requests = []
    httpd.status = 200
    httpd.sse_body = SSE_BODY
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield httpd
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def url(server):
    return f"http://127.0.0.1:{server.server_address[1]}"


def run(tmp_path, *args, env=None, ini=None):
    """Run the script with a clean environment and HOME/LUMEN_CONFIG_DIR in tmp_path."""
    config_dir = tmp_path / "config"
    if ini is not None:
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "config.ini").write_text(ini)
    full_env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path / "home"),
                "LUMEN_CONFIG_DIR": str(config_dir)}
    full_env.update(env or {})
    return subprocess.run(["bash", str(SCRIPT), *args], env=full_env,
                          capture_output=True, text=True, timeout=30)


def env_for(server, **extra):
    return {"LUMEN_BASE_URL": url(server) + "/", "LUMEN_API_KEY": API_KEY, **extra}


def test_models(server, tmp_path):
    r = run(tmp_path, "models", env=env_for(server))
    assert r.returncode == 0, r.stderr
    assert r.stdout == "model-a\nmodel-b\n"
    assert server.requests == [{"method": "GET", "path": "/v1/models",
                                "auth": f"Bearer {API_KEY}", "body": None}]


def test_usage(server, tmp_path):
    r = run(tmp_path, "usage", env=env_for(server))
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout) == USAGE
    assert server.requests[0]["path"] == "/v1/usage"
    assert server.requests[0]["auth"] == f"Bearer {API_KEY}"


def test_chat_uses_default_model(server, tmp_path):
    r = run(tmp_path, "chat", 'Say "hi" & $HOME', env=env_for(server))
    assert r.returncode == 0, r.stderr
    assert r.stdout == "Hello there\n"
    req = server.requests[0]
    assert (req["method"], req["path"], req["auth"]) == ("POST", "/v1/chat/completions", f"Bearer {API_KEY}")
    assert req["body"] == {"model": "qwen3.8-27b", "stream": False,
                           "messages": [{"role": "user", "content": 'Say "hi" & $HOME'}]}


def test_chat_model_option_wins(server, tmp_path):
    r = run(tmp_path, "chat", "--model", "model-b", "hi", env=env_for(server, LUMEN_CHAT_MODEL="model-a"))
    assert r.returncode == 0, r.stderr
    assert server.requests[0]["body"]["model"] == "model-b"


def test_chat_stream(server, tmp_path):
    r = run(tmp_path, "chat", "hi", "--stream", env=env_for(server, LUMEN_CHAT_MODEL="model-a"))
    assert r.returncode == 0, r.stderr
    assert r.stdout == "Hello there\nfriend\n"
    assert server.requests[0]["body"] == {"model": "model-a", "stream": True,
                                          "messages": [{"role": "user", "content": "hi"}]}


def test_chat_stream_error_event_fails(server, tmp_path):
    # Lumen reports a failure after the 200 (upstream or billing) as an error
    # event followed by [DONE].
    server.sse_body = (
        f"data: {json.dumps(_chunk('partial'))}\n\n"
        'data: {"error": {"message": "Upstream model failed", "type": "server_error"}}\n\n'
        "data: [DONE]\n\n"
    ).encode()
    r = run(tmp_path, "chat", "hi", "--stream", env=env_for(server))
    assert r.returncode != 0
    assert r.stdout == "partial\n"
    assert r.stderr == "Error: Upstream model failed\n"


def test_config_ini_used_when_env_empty(server, tmp_path):
    ini = f"[other]\napi_key = wrong\n\n[lumen]\n; a comment\nbase_url = {url(server)}\napi_key = {API_KEY}\nchat_model = model-b\n"
    r = run(tmp_path, "chat", "hi", ini=ini, env={"LUMEN_BASE_URL": "", "LUMEN_API_KEY": ""})
    assert r.returncode == 0, r.stderr
    assert server.requests[0]["auth"] == f"Bearer {API_KEY}"
    assert server.requests[0]["body"]["model"] == "model-b"


def test_env_wins_over_config_ini(server, tmp_path):
    ini = "[lumen]\nbase_url = http://127.0.0.1:9\napi_key = sk_from_ini\nchat_model = ini-model\n"
    r = run(tmp_path, "chat", "hi", ini=ini, env=env_for(server, LUMEN_CHAT_MODEL="env-model"))
    assert r.returncode == 0, r.stderr
    assert server.requests[0]["auth"] == f"Bearer {API_KEY}"
    assert server.requests[0]["body"]["model"] == "env-model"


@pytest.mark.parametrize("missing", ["LUMEN_BASE_URL", "LUMEN_API_KEY"])
def test_missing_setting_says_to_run_lumen_sh(server, tmp_path, missing):
    env = env_for(server)
    del env[missing]
    r = run(tmp_path, "models", env=env)
    assert r.returncode != 0
    assert "LUMEN_BASE_URL and LUMEN_API_KEY must be set" in r.stderr
    assert "lumen.sh" in r.stderr
    assert server.requests == []


@pytest.mark.parametrize("args", [("models",), ("chat", "hi"), ("chat", "hi", "--stream")])
def test_http_error_fails_with_status(server, tmp_path, args):
    server.status = 401
    r = run(tmp_path, *args, env=env_for(server))
    assert r.returncode != 0
    assert "invalid api key" in r.stderr
    assert API_KEY not in r.stderr + r.stdout


def test_unreachable_server_fails(tmp_path):
    r = run(tmp_path, "models", env={"LUMEN_BASE_URL": "http://127.0.0.1:9", "LUMEN_API_KEY": API_KEY})
    assert r.returncode != 0
    assert "cannot reach http://127.0.0.1:9" in r.stderr


@pytest.mark.parametrize("args", [(), ("bogus",), ("chat",), ("models", "extra")])
def test_bad_arguments_print_usage(tmp_path, args):
    r = run(tmp_path, *args)
    assert r.returncode != 0
    assert "Usage:" in r.stdout + r.stderr

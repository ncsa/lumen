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
).encode()


class StubLumen(BaseHTTPRequestHandler):
    """Records each request and answers with canned SSE (or an error)."""

    def log_message(self, *args):
        pass

    def _reply(self, status, body, content_type):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        self.server.requests.append({"path": self.path, "auth": self.headers.get("Authorization"),
                                     "body": json.loads(self.rfile.read(length))})
        if self.server.status != 200:
            self._reply(self.server.status, b'{\n  "error": {"message": "invalid api key"}\n}\n',
                        "application/json")
        else:
            self._reply(200, self.server.sse_body, "text/event-stream")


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


def run(server, *args, **env):
    """Run the script with a clean environment pointing at the stub."""
    full_env = {"PATH": os.environ["PATH"], "HOME": "/nonexistent",
                "LUMEN_BASE_URL": f"http://127.0.0.1:{server.server_address[1]}/",
                "LUMEN_API_KEY": API_KEY}
    full_env.update(env)
    full_env = {k: v for k, v in full_env.items() if v is not None}
    return subprocess.run(["bash", str(SCRIPT), *args], env=full_env,
                          capture_output=True, text=True, timeout=30)


def test_streams_answer(server):
    r = run(server, 'Say "hi" & $HOME')
    assert r.returncode == 0, r.stderr
    assert r.stdout == "Hello there\nfriend\n"
    assert server.requests == [{
        "path": "/v1/chat/completions",
        "auth": f"Bearer {API_KEY}",
        "body": {"model": "qwen3.8-27b", "stream": True,
                 "messages": [{"role": "user", "content": 'Say "hi" & $HOME'}]},
    }]


def test_model_from_environment_and_default_prompt(server):
    r = run(server, LUMEN_CHAT_MODEL="model-b")
    assert r.returncode == 0, r.stderr
    body = server.requests[0]["body"]
    assert body["model"] == "model-b"
    assert body["messages"][0]["content"] == "Say hello in three words"


def test_error_event_fails(server):
    # Lumen reports a failure after the 200 (upstream or billing) as an error
    # event followed by [DONE].
    server.sse_body = (
        f"data: {json.dumps(_chunk('partial'))}\n\n"
        'data: {"error": {"message": "Upstream model failed", "type": "server_error"}}\n\n'
        "data: [DONE]\n\n"
    ).encode()
    r = run(server, "hi")
    assert r.returncode != 0
    assert r.stdout == "partial\n"
    assert r.stderr == "Error: Upstream model failed\n"


def test_http_error_fails(server):
    server.status = 401
    r = run(server, "hi")
    assert r.returncode != 0
    assert r.stdout == ""
    assert "invalid api key" in r.stderr
    assert API_KEY not in r.stderr


@pytest.mark.parametrize("missing", ["LUMEN_BASE_URL", "LUMEN_API_KEY"])
def test_missing_setting_says_to_run_lumen_sh(server, missing):
    r = run(server, "hi", **{missing: None})
    assert r.returncode != 0
    assert missing in r.stderr and "lumen.sh" in r.stderr
    assert server.requests == []

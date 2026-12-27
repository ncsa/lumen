"""Tests for examples/python/lumen_client.py and examples/openai/openai_client.py,
loaded by path."""
import importlib.util
import io
import json
import urllib.error
from pathlib import Path

import httpx2
import pytest

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
SCRIPTS = {
    "python": EXAMPLES / "python" / "lumen_client.py",
    "openai": EXAMPLES / "openai" / "openai_client.py",
}
ENV_NAMES = ("LUMEN_BASE_URL", "LUMEN_API_KEY", "LUMEN_CHAT_MODEL")
TEST_ENV = {"LUMEN_BASE_URL": "http://lumen.test/", "LUMEN_API_KEY": "sk_test"}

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


# A stream that fails after the 200: one token, then Lumen's error event, then [DONE].
SSE_ERROR_BODY = (
    f"data: {json.dumps(_chunk('Hel'))}\n\n"
    'data: {"error": {"message": "upstream went away", "type": "api_error"}}\n\n'
    "data: [DONE]\n\n"
).encode()

def _error_body(error):
    """One token, then a chunk whose top-level error is `error`, then [DONE]."""
    return (f"data: {json.dumps(_chunk('Hel'))}\n\n"
            f"data: {json.dumps({'error': error})}\n\n"
            "data: [DONE]\n\n").encode()


# A chunk with "error": null is an ordinary chunk.
SSE_NULL_ERROR_BODY = (
    f"data: {json.dumps(_chunk('Hel'))}\n\n"
    f"data: {json.dumps({**_chunk('lo'), 'error': None})}\n\n"
    "data: [DONE]\n\n"
).encode()

SSE_BODY = (
    'data: {"id": "c1", "object": "chat.completion.chunk", "created": 0, "model": "model-a", '
    '"choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": null}]}\n\n'
    + "".join(f"data: {json.dumps(_chunk(t))}\n\n" for t in ("Hel", "lo", " there"))
    + 'data: {"id": "c1", "object": "chat.completion.chunk", "created": 0, '
      '"model": "model-a", "choices": []}\n\n'
    + "data: [DONE]\n\n"
).encode()


def load(name, monkeypatch, config_dir, ini=None, env=None):
    """Import a fresh copy of one client with LUMEN_CONFIG_DIR pointing at config_dir."""
    for var in ENV_NAMES:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("LUMEN_CONFIG_DIR", str(config_dir))
    for var, value in (env or {}).items():
        monkeypatch.setenv(var, value)
    if ini is not None:
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "config.ini").write_text(ini)
    spec = importlib.util.spec_from_file_location(f"{name}_client_under_test", SCRIPTS[name])
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# --- settings (both clients) ------------------------------------------------------

@pytest.mark.parametrize("name", SCRIPTS)
def test_environment_wins_over_config_ini(name, monkeypatch, tmp_path):
    m = load(name, monkeypatch, tmp_path, ini=(
        "[lumen]\nbase_url = http://ini.test\napi_key = sk_ini\nchat_model = chat-ini\n"),
        env={"LUMEN_BASE_URL": "http://env.test/", "LUMEN_API_KEY": "sk_env",
             "LUMEN_CHAT_MODEL": "chat-env"})
    assert (m.BASE_URL, m.API_KEY, m.CHAT_MODEL) == ("http://env.test", "sk_env", "chat-env")


@pytest.mark.parametrize("name", SCRIPTS)
def test_config_ini_used_when_environment_empty(name, monkeypatch, tmp_path):
    m = load(name, monkeypatch, tmp_path, ini=(
        "[lumen]\nbase_url = http://ini.test/\napi_key = sk_ini%x\nchat_model = chat-ini\n"),
        env={"LUMEN_BASE_URL": "", "LUMEN_API_KEY": ""})
    # interpolation=None: the "%" stays a literal character.
    assert (m.BASE_URL, m.API_KEY, m.CHAT_MODEL) == ("http://ini.test", "sk_ini%x", "chat-ini")


@pytest.mark.parametrize("name", SCRIPTS)
def test_default_chat_model(name, monkeypatch, tmp_path):
    m = load(name, monkeypatch, tmp_path, env=TEST_ENV)
    assert m.CHAT_MODEL == "qwen3.8-27b"


@pytest.mark.parametrize("name", SCRIPTS)
@pytest.mark.parametrize("missing", ["LUMEN_BASE_URL", "LUMEN_API_KEY"])
def test_missing_url_or_key_exits_with_message(name, missing, monkeypatch, tmp_path):
    env = {k: v for k, v in TEST_ENV.items() if k != missing}
    m = load(name, monkeypatch, tmp_path, env=env)
    with pytest.raises(SystemExit) as exc:
        m.main(["models"])
    assert "LUMEN_BASE_URL and LUMEN_API_KEY must be set" in str(exc.value)
    assert "lumen.sh" in str(exc.value)


@pytest.mark.parametrize("name", SCRIPTS)
def test_unreadable_config_ini_exits(name, monkeypatch, tmp_path):
    with pytest.raises(SystemExit) as exc:
        load(name, monkeypatch, tmp_path, ini="not an ini file\n")
    assert "cannot read" in str(exc.value)


@pytest.mark.parametrize("name", SCRIPTS)
def test_config_ini_without_section_header_does_not_print_key(name, monkeypatch, tmp_path, capsys):
    with pytest.raises(SystemExit) as exc:
        load(name, monkeypatch, tmp_path, ini="api_key = sk_synthetic_example\n")
    message = str(exc.value)
    assert f"cannot read {tmp_path / 'config.ini'}" in message
    assert "[lumen] section" in message
    captured = capsys.readouterr()
    assert "sk_synthetic_example" not in message + captured.out + captured.err


# --- plain Python client ----------------------------------------------------------

@pytest.fixture()
def py_client(monkeypatch, tmp_path):
    """The stdlib client with urlopen replaced; returns (module, list of requests)."""
    m = load("python", monkeypatch, tmp_path, env=TEST_ENV)
    calls = []
    responses = {}

    def fake_urlopen(req, timeout):
        calls.append(req)
        return io.BytesIO(responses[(req.get_method(), req.full_url)])

    monkeypatch.setattr(m.urllib.request, "urlopen", fake_urlopen)
    return m, calls, responses


def _check_request(req, method, path, body=None):
    assert req.get_method() == method
    assert req.full_url == f"http://lumen.test/v1{path}"
    assert req.get_header("Authorization") == "Bearer sk_test"
    assert (json.loads(req.data) if req.data else None) == body


def test_python_models(py_client, capsys):
    m, calls, responses = py_client
    responses[("GET", "http://lumen.test/v1/models")] = json.dumps(MODELS).encode()
    m.main(["models"])
    _check_request(calls[0], "GET", "/models")
    assert capsys.readouterr().out == "model-a\nmodel-b\n"


def test_python_usage(py_client, capsys):
    m, calls, responses = py_client
    responses[("GET", "http://lumen.test/v1/usage")] = json.dumps(USAGE).encode()
    m.main(["usage"])
    _check_request(calls[0], "GET", "/usage")
    assert json.loads(capsys.readouterr().out) == USAGE


def test_python_chat(py_client, capsys):
    m, calls, responses = py_client
    responses[("POST", "http://lumen.test/v1/chat/completions")] = json.dumps(COMPLETION).encode()
    m.main(["chat", "hi", "--model", "model-a"])
    _check_request(calls[0], "POST", "/chat/completions", {
        "model": "model-a", "messages": [{"role": "user", "content": "hi"}], "stream": False})
    assert capsys.readouterr().out == "Hello there\n"


def test_python_chat_stream(py_client, capsys):
    m, calls, responses = py_client
    responses[("POST", "http://lumen.test/v1/chat/completions")] = SSE_BODY
    m.main(["chat", "hi", "--stream"])
    _check_request(calls[0], "POST", "/chat/completions", {
        "model": "qwen3.8-27b", "messages": [{"role": "user", "content": "hi"}], "stream": True})
    assert capsys.readouterr().out == "Hello there\n"


def test_python_chat_stream_error_event_exits(py_client, capsys):
    m, _, responses = py_client
    responses[("POST", "http://lumen.test/v1/chat/completions")] = SSE_ERROR_BODY
    with pytest.raises(SystemExit) as exc:
        m.main(["chat", "hi", "--stream"])
    assert exc.value.code == "Error: stream failed: upstream went away"
    assert capsys.readouterr().out == "Hel\n"


@pytest.mark.parametrize("error", [{}, ""])
def test_python_chat_stream_empty_error_exits(error, py_client, capsys):
    m, _, responses = py_client
    responses[("POST", "http://lumen.test/v1/chat/completions")] = _error_body(error)
    with pytest.raises(SystemExit) as exc:
        m.main(["chat", "hi", "--stream"])
    assert exc.value.code == "Error: stream failed: unknown error"
    assert capsys.readouterr().out == "Hel\n"


def test_python_chat_stream_null_error_is_not_an_error(py_client, capsys):
    m, _, responses = py_client
    responses[("POST", "http://lumen.test/v1/chat/completions")] = SSE_NULL_ERROR_BODY
    m.main(["chat", "hi", "--stream"])
    assert capsys.readouterr().out == "Hello\n"


def test_python_http_error_exits(py_client, monkeypatch):
    m, _, _ = py_client

    def fail(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {},
                                     io.BytesIO(b'{"error": "bad key"}'))

    monkeypatch.setattr(m.urllib.request, "urlopen", fail)
    with pytest.raises(SystemExit) as exc:
        m.main(["models"])
    assert "HTTP 401" in str(exc.value) and "bad key" in str(exc.value)


def test_python_connection_error_exits(py_client, monkeypatch):
    m, _, _ = py_client

    def fail(req, timeout):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(m.urllib.request, "urlopen", fail)
    with pytest.raises(SystemExit) as exc:
        m.main(["models"])
    assert "cannot reach http://lumen.test" in str(exc.value)


def test_python_http_error_body_is_capped(py_client, monkeypatch):
    m, _, _ = py_client

    def fail(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 502, "Bad Gateway", {},
                                     io.BytesIO(b"x" * 2000))

    monkeypatch.setattr(m.urllib.request, "urlopen", fail)
    with pytest.raises(SystemExit) as exc:
        m.main(["models"])
    assert "x" * 500 in str(exc.value) and "x" * 501 not in str(exc.value)


def test_python_read_timeout_exits(py_client, monkeypatch):
    m, _, _ = py_client

    class SlowBody(io.BytesIO):
        def read(self, *args):
            raise TimeoutError("timed out")

    monkeypatch.setattr(m.urllib.request, "urlopen", lambda req, timeout: SlowBody())
    with pytest.raises(SystemExit) as exc:
        m.main(["models"])
    assert "connection to http://lumen.test failed: timed out" in str(exc.value)


# --- OpenAI SDK client ------------------------------------------------------------

@pytest.fixture()
def oa_client(monkeypatch, tmp_path):
    """The OpenAI client plus a mock transport; returns (run, list of requests, routes)."""
    m = load("openai", monkeypatch, tmp_path, env=TEST_ENV)
    calls = []
    routes = {}

    def handler(request):
        calls.append(request)
        status, headers, body = routes[(request.method, request.url.path)]
        return httpx2.Response(status, headers=headers, content=body)

    def run(*argv):
        with httpx2.Client(transport=httpx2.MockTransport(handler)) as http_client:
            m.main(list(argv), http_client=http_client)

    return run, calls, routes


JSON_HEADERS = {"content-type": "application/json"}


def _check_oa_request(req, method, path, body=None):
    assert req.method == method
    assert str(req.url) == f"http://lumen.test/v1{path}"
    assert req.headers["authorization"] == "Bearer sk_test"
    assert (json.loads(req.content) if req.content else None) == body


def test_openai_models(oa_client, capsys):
    run, calls, routes = oa_client
    routes[("GET", "/v1/models")] = (200, JSON_HEADERS, json.dumps(MODELS).encode())
    run("models")
    _check_oa_request(calls[0], "GET", "/models")
    assert capsys.readouterr().out == "model-a\nmodel-b\n"


def test_openai_usage(oa_client, capsys):
    run, calls, routes = oa_client
    routes[("GET", "/v1/usage")] = (200, JSON_HEADERS, json.dumps(USAGE).encode())
    run("usage")
    _check_oa_request(calls[0], "GET", "/usage")
    assert json.loads(capsys.readouterr().out) == USAGE


def test_openai_chat(oa_client, capsys):
    run, calls, routes = oa_client
    routes[("POST", "/v1/chat/completions")] = (200, JSON_HEADERS, json.dumps(COMPLETION).encode())
    run("chat", "hi", "--model", "model-a")
    _check_oa_request(calls[0], "POST", "/chat/completions", {
        "model": "model-a", "messages": [{"role": "user", "content": "hi"}]})
    assert capsys.readouterr().out == "Hello there\n"


def test_openai_chat_stream(oa_client, capsys):
    run, calls, routes = oa_client
    routes[("POST", "/v1/chat/completions")] = (
        200, {"content-type": "text/event-stream"}, SSE_BODY)
    run("chat", "hi", "--stream")
    _check_oa_request(calls[0], "POST", "/chat/completions", {
        "model": "qwen3.8-27b", "messages": [{"role": "user", "content": "hi"}],
        "stream": True})
    assert capsys.readouterr().out == "Hello there\n"


def test_openai_chat_stream_error_event_exits(oa_client, capsys):
    run, _, routes = oa_client
    routes[("POST", "/v1/chat/completions")] = (
        200, {"content-type": "text/event-stream"}, SSE_ERROR_BODY)
    with pytest.raises(SystemExit) as exc:
        run("chat", "hi", "--stream")
    assert exc.value.code == "Error: stream failed: upstream went away"
    assert capsys.readouterr().out == "Hel\n"


@pytest.mark.parametrize("error", [{}, ""])
def test_openai_chat_stream_empty_error_exits(error, oa_client, capsys):
    run, _, routes = oa_client
    routes[("POST", "/v1/chat/completions")] = (
        200, {"content-type": "text/event-stream"}, _error_body(error))
    with pytest.raises(SystemExit) as exc:
        run("chat", "hi", "--stream")
    assert exc.value.code == "Error: stream failed: unknown error"
    assert capsys.readouterr().out == "Hel\n"


def test_openai_chat_stream_null_error_is_not_an_error(oa_client, capsys):
    run, _, routes = oa_client
    routes[("POST", "/v1/chat/completions")] = (
        200, {"content-type": "text/event-stream"}, SSE_NULL_ERROR_BODY)
    run("chat", "hi", "--stream")
    assert capsys.readouterr().out == "Hello\n"


def test_openai_http_error_exits(oa_client):
    run, _, routes = oa_client
    routes[("GET", "/v1/models")] = (401, JSON_HEADERS, b'{"error": {"message": "bad key"}}')
    with pytest.raises(SystemExit) as exc:
        run("models")
    assert "HTTP 401" in str(exc.value) and "bad key" in str(exc.value)

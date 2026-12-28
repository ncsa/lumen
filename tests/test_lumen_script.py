"""End-to-end tests for lumen.sh against a fake Lumen server."""
import json
import os
import shutil
import stat
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

import pytest

SCRIPT = "lumen.sh"
TEST_KEY = "sk_test1234567890abcd"

MODELS = {
    "object": "list",
    "data": [
        {
            "id": "gpt-demo", "max_model_len": 4000, "max_output_tokens": 500,
            "input_cost_per_million": 1.0, "output_cost_per_million": 2.0,
            "input_modalities": ["text", "image"],
            "output_modalities": ["text"],
            "supports_function_calling": True,
            "supports_reasoning": True,
        },
        {
            "id": "gpt-alias", "max_model_len": 4000,
            "input_cost_per_million": 1.0, "output_cost_per_million": 2.0,
            "parent": "gpt-demo",
            "output_modalities": ["text"],
        },
        {
            "id": "whisper-demo", "max_model_len": 4000,
            "input_cost_per_million": 1.0, "output_cost_per_million": 2.0,
            "input_modalities": ["audio"],
            "output_modalities": ["text"],
        },
    ],
}


class FakeLumen(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _json(self, code, obj, extra_headers=None):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _route(self):
        """The request path below the server's mount prefix, or None."""
        prefix = self.server.prefix
        return self.path[len(prefix):] if self.path.startswith(prefix + "/") else None

    def do_POST(self):
        form = parse_qs(self.rfile.read(int(self.headers.get("Content-Length", 0))).decode())
        s = self.server
        s.hits[self.path] = s.hits.get(self.path, 0) + 1
        path = self._route()
        if path == "/oauth/device_authorization":
            assert form.get("client_id") and form.get("name")
            s.auth_forms.append(form)
            self._json(200, {
                "device_code": "devcode-1", "user_code": "QQQQ-QQQQ",
                "verification_uri": "http://127.0.0.1:1/device",
                "interval": 1, "expires_in": 30,
                **s.auth_extra,
            })
        elif path == "/oauth/token":
            assert form["grant_type"][0] == "urn:ietf:params:oauth:grant-type:device_code"
            code, obj, *headers = s.token_queue.pop(0) if s.token_queue else (400, {"error": "expired_token"})
            self._json(code, obj, *headers)
        else:
            self._json(404, {"error": "not_found"})

    def do_GET(self):
        if self._route() == "/v1/models":
            auth = self.headers.get("Authorization", "")
            self.server.auths.append(auth)
            if not auth.startswith("Bearer sk_") or self.server.models_status == 401:
                self._json(401, {"error": {"message": "Invalid, revoked, or expired API key"}})
                return
            self.server.hits["/v1/models"] = self.server.hits.get("/v1/models", 0) + 1
            self._json(200, MODELS)
        else:
            self._json(404, {"error": "not_found"})


@pytest.fixture()
def lumen_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeLumen)
    server.hits = {}
    server.token_queue = []
    server.auth_extra = {}
    server.auth_forms = []
    server.auths = []
    server.prefix = ""
    server.models_status = 200
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture()
def home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".config" / "opencode").mkdir(parents=True)
    (home / ".config" / "opencode" / "opencode.json").write_text("{}\n")
    return home


@pytest.fixture()
def bare_home(tmp_path):
    """A home without any opencode config; pass opencode_env=False to
    run_script so lumen.sh has to find (or create) the config itself."""
    home = tmp_path / "home"
    home.mkdir()
    return home


# Directory holding a no-op `sleep`, first on run_script's default PATH so the
# device flow's poll interval costs nothing. Tests that check the sleeps pass
# their own PATH via fake_bin.
NO_SLEEP_BIN = None


@pytest.fixture(scope="module", autouse=True)
def _no_sleep_bin(tmp_path_factory):
    global NO_SLEEP_BIN
    NO_SLEEP_BIN = tmp_path_factory.mktemp("no_sleep")
    (NO_SLEEP_BIN / "sleep").write_text("#!/bin/sh\n")
    (NO_SLEEP_BIN / "sleep").chmod(0o755)


def run_script(home, server_port_or_url=None, args=(), env_extra=None, input=b"", timeout=30,
               opencode_env=True):
    env = {
        "PATH": f"{NO_SLEEP_BIN}:/usr/local/bin:/usr/bin:/bin:/opt/homebrew/bin",
        "SHELL": "/bin/bash",
    }
    if home is not None:
        env["HOME"] = str(home)
    if home is not None and opencode_env:
        env["OPENCODE_CONFIG"] = str(home / ".config" / "opencode" / "opencode.json")
    if server_port_or_url:
        url = server_port_or_url if "://" in str(server_port_or_url) else f"http://127.0.0.1:{server_port_or_url}"
        env["LUMEN_BASE_URL"] = url
    env.update(env_extra or {})
    return subprocess.run(
        ["bash", SCRIPT, *args], env=env, input=input,
        capture_output=True, timeout=timeout,
    )


def host_key(port):
    return f"127.0.0.1:{port}"


# --- server URL validation -------------------------------------------------

def test_http_rejected_for_non_local_server():
    r = run_script(None, "http://lumen.example.edu", args=["--no-opencode"])
    assert r.returncode != 0
    assert b"https" in r.stderr


def test_traversal_path_rejected(lumen_server):
    port = lumen_server.server_address[1]
    r = run_script(None, f"http://127.0.0.1:{port}/../evil", args=["--no-opencode"])
    assert r.returncode != 0
    assert b"'..'" in r.stderr


def test_empty_host_rejected_before_whitelist():
    r = run_script(None, "https:///x", args=["--no-opencode"])
    assert r.returncode != 0
    assert b"invalid server URL" in r.stderr


def test_empty_path_segment_rejected():
    r = run_script(None, "https://x.example.edu//api", args=["--no-opencode"])
    assert r.returncode != 0
    assert b"empty segments" in r.stderr


@pytest.mark.parametrize("url", [
    "https://x.example.edu/a b",
    "https://x.example.edu/$(id)",
    "https://x.example.edu/api?x=1",
    "https://user@x.example.edu",
    "https://x.example.edu/\x1b[31m",
])
def test_server_url_character_whitelist(url):
    r = run_script(None, url, args=["--no-opencode"])
    assert r.returncode != 0
    assert b"invalid characters" in r.stderr
    assert b"\x1b" not in r.stderr


def test_server_url_whitelist_allows_bracketed_ipv6(home):
    r = run_script(home, "http://[::1]:9/api", args=["--no-opencode"],
                   env_extra={"LUMEN_API_KEY": "sk_ipv6_key_000000"})
    assert r.returncode == 0, r.stderr
    assert b"LUMEN_API_KEY=sk_ipv6_key_000000" in r.stdout


def test_bad_server_url_echoed_without_control_characters():
    r = run_script(None, "http://evil\x1b[31mx", args=["--no-opencode"])
    assert r.returncode != 0
    assert b"\x1b" not in r.stderr


# --- device flow ------------------------------------------------------------

def test_device_flow_stores_key_and_rc_block(home, lumen_server, tmp_path):
    port = lumen_server.server_address[1]
    env, sleeps = fake_bin(tmp_path)
    lumen_server.token_queue = [
        (400, {"error": "authorization_pending"}),
        (200, {"access_token": TEST_KEY, "token_type": "Bearer",
               "approved_by": "alice@example.edu"}),
    ]
    r = run_script(home, port, args=["--no-opencode"], env_extra=env)
    assert r.returncode == 0, r.stderr
    assert logged_sleeps(sleeps) == [1, 0, 1]
    assert b"QQQQ-QQQQ" in r.stdout
    assert b"alice@example.edu" in r.stdout
    keys = json.loads((home / ".config" / "lumen" / "keys.json").read_text())
    assert keys[host_key(port)] == TEST_KEY
    bashrc = (home / ".bashrc").read_text()
    assert "# >>> lumen >>>" in bashrc
    assert f"export LUMEN_API_KEY='{TEST_KEY}'" in bashrc
    assert f"export LUMEN_BASE_URL='http://127.0.0.1:{port}'" in bashrc
    import stat
    mode = stat.S_IMODE((home / ".config" / "lumen" / "keys.json").stat().st_mode)
    assert mode == 0o600
    assert f"LUMEN_API_KEY={TEST_KEY}" in r.stdout.decode()


def test_login_writes_config_ini_and_keeps_other_lines(home, lumen_server, tmp_path):
    port = lumen_server.server_address[1]
    env, _ = fake_bin(tmp_path)
    ini = home / ".config" / "lumen" / "config.ini"
    ini.parent.mkdir(parents=True)
    ini.write_text("# mine\n[lumen]\nchat_model = m1\napi_key = old\n\n[other]\nx = 1\n")
    ini.chmod(0o644)
    lumen_server.token_queue = [(200, {"access_token": TEST_KEY, "token_type": "Bearer"})]
    r = run_script(home, port, args=["--no-opencode", "--relogin"], env_extra=env)
    assert r.returncode == 0, r.stderr
    assert ini.read_text() == (
        f"# mine\n[lumen]\nchat_model = m1\napi_key = {TEST_KEY}\n"
        f"base_url = http://127.0.0.1:{port}\nopencode = false\n\n[other]\nx = 1\n")
    assert stat.S_IMODE(ini.stat().st_mode) == 0o600


def test_login_creates_config_ini(home, lumen_server, tmp_path):
    port = lumen_server.server_address[1]
    env, _ = fake_bin(tmp_path)
    lumen_server.token_queue = [(200, {"access_token": TEST_KEY, "token_type": "Bearer"})]
    r = run_script(home, port, args=["--no-opencode"], env_extra=env)
    assert r.returncode == 0, r.stderr
    ini = home / ".config" / "lumen" / "config.ini"
    assert ini.read_text() == (
        f"[lumen]\nbase_url = http://127.0.0.1:{port}\napi_key = {TEST_KEY}\n"
        "opencode = false\n")
    assert stat.S_IMODE(ini.stat().st_mode) == 0o600


def _ini(home):
    return home / ".config" / "lumen" / "config.ini"


def _models_fetched(server):
    return any(path.endswith("/v1/models") for path in server.hits)


def test_no_shell_leaves_rc_untouched_and_is_remembered(home, lumen_server, tmp_path):
    port = lumen_server.server_address[1]
    env, _ = fake_bin(tmp_path)
    lumen_server.token_queue = [(200, {"access_token": TEST_KEY, "token_type": "Bearer"})]
    r = run_script(home, port, args=["--no-shell", "--no-opencode"], env_extra=env)
    assert r.returncode == 0, r.stderr
    assert not (home / ".bashrc").exists()
    keys = json.loads((home / ".config" / "lumen" / "keys.json").read_text())
    assert keys[host_key(port)] == TEST_KEY
    assert _ini(home).read_text() == (
        f"[lumen]\nbase_url = http://127.0.0.1:{port}\napi_key = {TEST_KEY}\n"
        "shell = false\nopencode = false\n")


def test_remembered_options_are_the_next_defaults_and_flags_win(home, lumen_server, tmp_path):
    port = lumen_server.server_address[1]
    env, _ = fake_bin(tmp_path)
    lumen_server.token_queue = [(200, {"access_token": TEST_KEY, "token_type": "Bearer"})]
    r = run_script(home, port, args=["--no-shell", "--no-opencode"], env_extra=env)
    assert r.returncode == 0, r.stderr
    # No flags: opencode=false is remembered, so there is no catalog sync.
    r = run_script(home, port, env_extra=env)
    assert r.returncode == 0, r.stderr
    assert not _models_fetched(lumen_server)
    assert not (home / ".bashrc").exists()
    # Flags win over the remembered values and are remembered in turn.
    lumen_server.token_queue = [(200, {"access_token": TEST_KEY, "token_type": "Bearer"})]
    r = run_script(home, port, args=["--opencode", "--shell", "--relogin"], env_extra=env)
    assert r.returncode == 0, r.stderr
    assert _models_fetched(lumen_server)
    assert f"export LUMEN_API_KEY='{TEST_KEY}'" in (home / ".bashrc").read_text()
    ini = _ini(home).read_text()
    assert "opencode = true" in ini and "shell = true" in ini and "false" not in ini
    # Remembered again: a plain run now syncs the catalog.
    lumen_server.hits.clear()
    r = run_script(home, port, env_extra=env)
    assert r.returncode == 0, r.stderr
    assert _models_fetched(lumen_server)


def test_remembered_embed_key_does_not_conflict_with_no_opencode(home, lumen_server):
    port = lumen_server.server_address[1]
    keys = home / ".config" / "lumen" / "keys.json"
    keys.parent.mkdir(parents=True)
    keys.write_text(json.dumps({host_key(port): TEST_KEY}))
    _ini(home).write_text("[lumen]\nembed_key = true\n")
    r = run_script(home, port, args=["--no-opencode"])
    assert r.returncode == 0, r.stderr
    # Given on the command line the same pair is still an error.
    r = run_script(home, port, args=["--no-opencode", "--embed-key"])
    assert r.returncode != 0
    assert b"--embed-key needs the opencode config" in r.stderr


def test_second_run_reuses_stored_key(home, lumen_server):
    port = lumen_server.server_address[1]
    keys = home / ".config" / "lumen" / "keys.json"
    keys.parent.mkdir(parents=True)
    keys.write_text(json.dumps({host_key(port): "sk_stored_key_000"}))
    r = run_script(home, port, args=["--no-opencode"])
    assert r.returncode == 0, r.stderr
    assert "sk_stored_key_000" in r.stdout.decode()
    assert "/oauth/device_authorization" not in lumen_server.hits


def test_env_key_wins_over_store(home, lumen_server):
    port = lumen_server.server_address[1]
    r = run_script(home, port, args=["--no-opencode"],
                   env_extra={"LUMEN_API_KEY": "sk_from_env_00000"})
    assert r.returncode == 0, r.stderr
    assert "sk_from_env_00000" in r.stdout.decode()
    # Nothing about the key is stored; only the remembered option is.
    assert not (home / ".config" / "lumen" / "keys.json").exists()
    assert _ini(home).read_text() == "[lumen]\nopencode = false\n"


def test_relogin_replaces_stored_key_without_prompt(home, lumen_server):
    port = lumen_server.server_address[1]
    keys = home / ".config" / "lumen" / "keys.json"
    keys.parent.mkdir(parents=True)
    keys.write_text(json.dumps({host_key(port): "sk_old_key_0000000"}))
    lumen_server.token_queue = [
        (200, {"access_token": TEST_KEY, "token_type": "Bearer", "approved_by": "a@b"}),
    ]
    r = run_script(home, port, args=["--no-opencode", "--relogin"], input=b"")
    assert r.returncode == 0, r.stderr
    assert json.loads(keys.read_text())[host_key(port)] == TEST_KEY
    bashrc = (home / ".bashrc").read_text()
    assert bashrc.count("# >>> lumen >>>") == 1
    assert f"export LUMEN_API_KEY='{TEST_KEY}'" in bashrc
    assert "sk_old_key" not in bashrc


@pytest.mark.parametrize("shell_name,rc_file,line_fmt", [
    ("zsh", ".zshrc", "export LUMEN_{k}='{v}'"),
    ("csh", ".cshrc", "setenv LUMEN_{k} '{v}'"),
    ("fish", ".config/fish/config.fish", "set -gx LUMEN_{k} '{v}'"),
])
def test_rc_block_pairs_key_and_server_per_shell(home, lumen_server, shell_name, rc_file, line_fmt):
    port = lumen_server.server_address[1]
    (home / ".config" / "fish").mkdir(parents=True, exist_ok=True)
    lumen_server.token_queue = [
        (200, {"access_token": TEST_KEY, "token_type": "Bearer", "approved_by": "a@b"}),
    ]
    r = run_script(home, port, args=["--no-opencode"],
                   env_extra={"SHELL": f"/bin/{shell_name}"})
    assert r.returncode == 0, r.stderr
    rc = (home / rc_file).read_text()
    assert line_fmt.format(k="API_KEY", v=TEST_KEY) in rc
    assert line_fmt.format(k="BASE_URL", v=f"http://127.0.0.1:{port}") in rc


@pytest.mark.parametrize("existing_mode", [None, 0o644, 0o600])
def test_rc_file_restricted_to_owner(home, lumen_server, existing_mode):
    port = lumen_server.server_address[1]
    bashrc = home / ".bashrc"
    if existing_mode is not None:
        bashrc.write_text("alias ll='ls -l'\n")
        bashrc.chmod(existing_mode)
    lumen_server.token_queue = [
        (200, {"access_token": TEST_KEY, "token_type": "Bearer", "approved_by": "a@b"}),
    ]
    # A permissive umask, so a newly created rc file would default to 644.
    old_umask = os.umask(0o022)
    try:
        r = run_script(home, port, args=["--no-opencode"])
    finally:
        os.umask(old_umask)
    assert r.returncode == 0, r.stderr
    assert stat.S_IMODE(bashrc.stat().st_mode) == 0o600
    assert f"export LUMEN_API_KEY='{TEST_KEY}'" in bashrc.read_text()
    assert (b"readable by other users" in r.stderr) == (existing_mode == 0o644)


@pytest.mark.parametrize("field", ["interval", "expires_in"])
def test_non_numeric_timing_values_are_not_evaluated(home, lumen_server, tmp_path, field):
    port = lumen_server.server_address[1]
    marker = tmp_path / "INJECTED"
    lumen_server.auth_extra = {field: f"BASH_VERSINFO[$(touch {marker})]"}
    lumen_server.token_queue = [
        (400, {"error": "slow_down"}),
        (200, {"access_token": TEST_KEY, "token_type": "Bearer", "approved_by": "a@b"}),
    ] if field == "expires_in" else [
        (200, {"access_token": TEST_KEY, "token_type": "Bearer", "approved_by": "a@b"}),
    ]
    env, sleeps = fake_bin(tmp_path)
    r = run_script(home, port, args=["--no-opencode"], env_extra=env)
    assert r.returncode == 0, r.stderr
    assert not marker.exists()
    # interval falls back to the default of 5; slow_down raises 1 to 6.
    assert logged_sleeps(sleeps) == ([5] if field == "interval" else [1, 6, 6])


@pytest.mark.parametrize("token", ['sk_x"; touch INJECTED; "', "sk_$(id)", "not_sk_token"])
def test_malformed_access_token_rejected(home, lumen_server, token):
    port = lumen_server.server_address[1]
    lumen_server.token_queue = [
        (200, {"access_token": token, "token_type": "Bearer", "approved_by": "a@b"}),
    ]
    r = run_script(home, port, args=["--no-opencode"])
    assert r.returncode != 0
    assert b"unexpected token response" in r.stderr
    assert not (home / ".bashrc").exists()
    assert not (home / ".config" / "lumen" / "keys.json").exists()


def test_rc_block_values_are_literal_when_sourced(home, lumen_server):
    port = lumen_server.server_address[1]
    lumen_server.token_queue = [
        (200, {"access_token": TEST_KEY, "token_type": "Bearer", "approved_by": "a@b"}),
    ]
    r = run_script(home, port, args=["--no-opencode"])
    assert r.returncode == 0, r.stderr
    out = subprocess.run(
        ["bash", "-c", 'source "$1"; printf "%s\\n%s" "$LUMEN_API_KEY" "$LUMEN_BASE_URL"',
         "_", str(home / ".bashrc")],
        capture_output=True, check=True, env={"PATH": "/usr/bin:/bin"},
    ).stdout.decode()
    assert out == f"{TEST_KEY}\nhttp://127.0.0.1:{port}"


def rc_quote(value, shell):
    """Runs lumen.sh's rc_quote on its own, without the rest of the script."""
    prog = 'eval "$(sed -n "/^rc_quote()/,/^}/p" "$0")"; rc_quote "$1" "$2"'
    return subprocess.run(
        ["bash", "-c", prog, SCRIPT, value, shell],
        capture_output=True, check=True, env={"PATH": "/usr/bin:/bin"},
    ).stdout.decode()


@pytest.mark.parametrize("shell,value,expected", [
    ("bash", "https://h/a'b", "'https://h/a'\\''b'"),
    ("csh", "https://h/a'b", "'https://h/a'\\''b'"),
    ("bash", "https://h/a\\", "'https://h/a\\'"),
    ("fish", "https://h/a'b", "'https://h/a\\'b'"),
    ("fish", "https://h/a\\", "'https://h/a\\\\'"),
])
def test_rc_quote_emitted_bytes(shell, value, expected):
    assert rc_quote(value, shell) == expected


@pytest.mark.parametrize("value", ["a'b", "it's $(id) `id` \\ %s", "trailing\\", "''"])
def test_rc_quote_round_trips_in_bash(value):
    out = subprocess.run(
        ["bash", "-c", f"v={rc_quote(value, 'bash')}; printf %s \"$v\""],
        capture_output=True, check=True, env={"PATH": "/usr/bin:/bin"},
    ).stdout.decode()
    assert out == value


@pytest.mark.parametrize("uri,opened", [
    ("file:///etc/passwd", False),
    ("https://evil.example/device?code=Q", False),
    ("{server}/device?code=Q", True),
])
def test_verification_uri_complete_opened_only_on_server(home, lumen_server, tmp_path, uri, opened):
    port = lumen_server.server_address[1]
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "opened"
    for name in ("open", "xdg-open"):
        fake = bindir / name
        fake.write_text(f'#!/bin/sh\nprintf "%s\\n" "$1" >> {log}\n')
        fake.chmod(0o755)
    lumen_server.auth_extra = {
        "verification_uri_complete": uri.format(server=f"http://127.0.0.1:{port}"),
    }
    lumen_server.token_queue = [
        (200, {"access_token": TEST_KEY, "token_type": "Bearer", "approved_by": "a@b"}),
    ]
    r = run_script(home, port, args=["--no-opencode"],
                   env_extra={"PATH": f"{bindir}:{NO_SLEEP_BIN}:/usr/local/bin:/usr/bin:/bin:/opt/homebrew/bin"})
    assert r.returncode == 0, r.stderr
    assert log.exists() == opened


def test_env_key_not_sent_to_different_server(home, lumen_server):
    """A key issued by server A must not leak when -s names server B: the
    mismatch forces a fresh login instead."""
    port = lumen_server.server_address[1]
    lumen_server.token_queue = [
        (200, {"access_token": TEST_KEY, "token_type": "Bearer", "approved_by": "a@b"}),
    ]
    r = run_script(home, port, args=["--no-opencode", "-s", f"http://127.0.0.1:{port}"],
                   env_extra={"LUMEN_API_KEY": "sk_from_server_A_0000",
                              "LUMEN_BASE_URL": "https://lumen.example.edu"})
    # A login round trip against server B happened...
    assert r.returncode == 0, r.stderr
    assert lumen_server.hits.get("/oauth/device_authorization") == 1
    assert TEST_KEY in r.stdout.decode()
    # ...and server A's key was never used.
    assert "sk_from_server_A_0000" not in r.stdout.decode() + r.stderr.decode()


def test_env_key_with_default_server_still_works(home, lumen_server):
    """Hand-exported keys (LUMEN_BASE_URL unset) keep working: the :-fallback
    matches them against the default server."""
    r = run_script(home, None, args=["--no-opencode"],
                   env_extra={"LUMEN_API_KEY": "sk_hand_exported_0000"})
    assert r.returncode == 0, r.stderr
    assert "sk_hand_exported_0000" in r.stdout.decode()
    assert r.stdout.decode().count("sk_hand_exported_0000") == 1  # echoed, not refetched


# --- model sync --------------------------------------------------------------

def test_env_key_with_trailing_slash_base_url_matches(home, lumen_server):
    port = lumen_server.server_address[1]
    r = run_script(home, port, args=["--no-opencode"],
                   env_extra={"LUMEN_API_KEY": "sk_slash_ok_000000",
                              "LUMEN_BASE_URL": f"http://127.0.0.1:{port}/"})
    assert r.returncode == 0, r.stderr
    assert "/oauth/device_authorization" not in lumen_server.hits
    assert "sk_slash_ok_000000" in r.stdout.decode()


def test_sync_writes_provider_block(home, lumen_server):
    port = lumen_server.server_address[1]
    keys = home / ".config" / "lumen" / "keys.json"
    keys.parent.mkdir(parents=True)
    keys.write_text(json.dumps({host_key(port): "sk_stored_key_000"}))
    r = run_script(home, port)
    assert r.returncode == 0, r.stderr
    cfg = json.loads((home / ".config" / "opencode" / "opencode.json").read_text())
    lumen = cfg["provider"]["lumen"]
    assert lumen["options"]["baseURL"] == f"http://127.0.0.1:{port}/v1"
    assert lumen["options"]["apiKey"] == "{env:LUMEN_API_KEY}"
    assert set(lumen["models"]) == {"gpt-demo", "gpt-alias"}
    assert "alias of gpt-demo" in lumen["models"]["gpt-alias"]["name"]
    assert cfg["enabled_providers"] == ["lumen"]
    assert b"Updated 2 models" in r.stdout


def store_test_key(home, port):
    keys = home / ".config" / "lumen" / "keys.json"
    keys.parent.mkdir(parents=True)
    keys.write_text(json.dumps({host_key(port): "sk_stored_key_000"}))


def test_sync_creates_jsonc_when_no_config(bare_home, lumen_server):
    port = lumen_server.server_address[1]
    store_test_key(bare_home, port)
    r = run_script(bare_home, port, opencode_env=False)
    assert r.returncode == 0, r.stderr
    oc = bare_home / ".config" / "opencode"
    assert not (oc / "opencode.json").exists()
    cfg_path = oc / "opencode.jsonc"
    assert stat.S_IMODE(cfg_path.stat().st_mode) == 0o600
    cfg = json.loads(cfg_path.read_text())
    assert cfg["$schema"] == "https://opencode.ai/config.json"
    assert set(cfg["provider"]["lumen"]["models"]) == {"gpt-demo", "gpt-alias"}
    assert b"warning" not in r.stderr
    assert not (oc / "opencode.jsonc.bak").exists()


JSONC_WITH_COMMENTS = """\
{
  // line comment with "quotes"
  "$schema": "https://opencode.ai/config.json", /* block comment */
  "theme": "a//b /* not a comment */",
  "note": "say \\"//hi\\", ok",
  /* comment
     over two lines */
  "provider": {
    "other": {"options": {"baseURL": "https://example.com/v1",}, "list": [1, 2, ],},
  },
}
"""


def test_sync_reads_jsonc_with_comments(bare_home, lumen_server):
    port = lumen_server.server_address[1]
    store_test_key(bare_home, port)
    oc = bare_home / ".config" / "opencode"
    oc.mkdir(parents=True)
    (oc / "opencode.jsonc").write_text(JSONC_WITH_COMMENTS)
    r = run_script(bare_home, port, opencode_env=False)
    assert r.returncode == 0, r.stderr
    assert not (oc / "opencode.json").exists()
    cfg = json.loads((oc / "opencode.jsonc").read_text())
    assert cfg["theme"] == "a//b /* not a comment */"
    assert cfg["note"] == 'say "//hi", ok'
    assert cfg["provider"]["other"] == {"options": {"baseURL": "https://example.com/v1"}, "list": [1, 2]}
    assert set(cfg["provider"]["lumen"]["models"]) == {"gpt-demo", "gpt-alias"}
    assert b"warning: comments in" in r.stderr
    assert (oc / "opencode.jsonc.bak").read_text() == JSONC_WITH_COMMENTS
    # The .bak is one-time: a later run keeps the first original.
    (oc / "opencode.jsonc").write_text("// newer\n" + JSONC_WITH_COMMENTS)
    r = run_script(bare_home, port, opencode_env=False)
    assert r.returncode == 0, r.stderr
    assert (oc / "opencode.jsonc.bak").read_text() == JSONC_WITH_COMMENTS


def test_sync_jsonc_with_trailing_commas_only_has_no_warning(bare_home, lumen_server):
    port = lumen_server.server_address[1]
    store_test_key(bare_home, port)
    oc = bare_home / ".config" / "opencode"
    oc.mkdir(parents=True)
    (oc / "opencode.jsonc").write_text('{"theme": "x",}\n')
    r = run_script(bare_home, port, opencode_env=False)
    assert r.returncode == 0, r.stderr
    assert json.loads((oc / "opencode.jsonc").read_text())["theme"] == "x"
    assert b"warning" not in r.stderr
    assert not (oc / "opencode.jsonc.bak").exists()


def test_sync_prefers_json_over_jsonc(bare_home, lumen_server):
    port = lumen_server.server_address[1]
    store_test_key(bare_home, port)
    oc = bare_home / ".config" / "opencode"
    oc.mkdir(parents=True)
    (oc / "opencode.json").write_text("{}\n")
    (oc / "opencode.jsonc").write_text(JSONC_WITH_COMMENTS)
    r = run_script(bare_home, port, opencode_env=False)
    assert r.returncode == 0, r.stderr
    cfg = json.loads((oc / "opencode.json").read_text())
    assert set(cfg["provider"]["lumen"]["models"]) == {"gpt-demo", "gpt-alias"}
    assert (oc / "opencode.jsonc").read_text() == JSONC_WITH_COMMENTS
    assert not (oc / "opencode.jsonc.bak").exists()


def test_sync_creates_missing_opencode_config_env_path(bare_home, lumen_server):
    port = lumen_server.server_address[1]
    store_test_key(bare_home, port)
    target = bare_home / "elsewhere" / "custom.json"
    r = run_script(bare_home, port, opencode_env=False,
                   env_extra={"OPENCODE_CONFIG": str(target)})
    assert r.returncode == 0, r.stderr
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    cfg = json.loads(target.read_text())
    assert set(cfg["provider"]["lumen"]["models"]) == {"gpt-demo", "gpt-alias"}
    assert not (bare_home / ".config" / "opencode").exists()


def lumen_block(base_url, api_key):
    return {"provider": {"lumen": {
        "npm": "@ai-sdk/openai-compatible", "name": "Lumen",
        "options": {"baseURL": base_url, "apiKey": api_key},
        "models": {"old-model": {"name": "old-model via Lumen"}},
    }}}


@pytest.mark.parametrize("existing_mode", [0o644, 0o600])
def test_embed_key_writes_literal_key_rc_and_keys(home, lumen_server, existing_mode):
    port = lumen_server.server_address[1]
    config = home / ".config" / "opencode" / "opencode.json"
    config.chmod(existing_mode)
    lumen_server.token_queue = [
        (200, {"access_token": TEST_KEY, "token_type": "Bearer", "approved_by": "a@b"}),
    ]
    r = run_script(home, port, args=["--embed-key"])
    assert r.returncode == 0, r.stderr
    keys = json.loads((home / ".config" / "lumen" / "keys.json").read_text())
    assert keys[host_key(port)] == TEST_KEY
    assert f"export LUMEN_API_KEY='{TEST_KEY}'" in (home / ".bashrc").read_text()
    cfg = json.loads(config.read_text())
    assert cfg["provider"]["lumen"]["options"] == {
        "baseURL": f"http://127.0.0.1:{port}/v1", "apiKey": TEST_KEY,
    }
    assert stat.S_IMODE(config.stat().st_mode) == 0o600
    assert (f"{config} was readable by other users".encode() in r.stderr) == (existing_mode == 0o644)
    assert b"The key is embedded in" in r.stdout


def test_embed_key_creates_jsonc_with_literal_key(bare_home, lumen_server):
    port = lumen_server.server_address[1]
    store_test_key(bare_home, port)
    r = run_script(bare_home, port, args=["--embed-key"], opencode_env=False)
    assert r.returncode == 0, r.stderr
    config = bare_home / ".config" / "opencode" / "opencode.jsonc"
    assert json.loads(config.read_text())["provider"]["lumen"]["options"]["apiKey"] == "sk_stored_key_000"
    assert stat.S_IMODE(config.stat().st_mode) == 0o600


@pytest.mark.parametrize("embed", [True, False])
def test_env_block_switched_to_literal_key_only_with_flag(home, lumen_server, embed):
    port = lumen_server.server_address[1]
    store_test_key(home, port)
    config = home / ".config" / "opencode" / "opencode.json"
    config.write_text(json.dumps(lumen_block(f"http://127.0.0.1:{port}/v1", "{env:LUMEN_API_KEY}")))
    r = run_script(home, port, args=["--embed-key"] if embed else [])
    assert r.returncode == 0, r.stderr
    lumen = json.loads(config.read_text())["provider"]["lumen"]
    assert lumen["options"]["apiKey"] == ("sk_stored_key_000" if embed else "{env:LUMEN_API_KEY}")
    assert lumen["options"]["baseURL"] == f"http://127.0.0.1:{port}/v1"
    assert set(lumen["models"]) == {"gpt-demo", "gpt-alias"}
    assert (b"The key is embedded in" in r.stdout) == embed


def test_embedded_key_is_sticky_without_flag(home, lumen_server):
    port = lumen_server.server_address[1]
    store_test_key(home, port)
    config = home / ".config" / "opencode" / "opencode.json"
    config.write_text(json.dumps(lumen_block(f"http://127.0.0.1:{port}/v1", "sk_old_embedded_000")))
    config.chmod(0o644)
    # With -s the stored key wins over the differing embedded one.
    r = run_script(home, port, args=["-s", f"http://127.0.0.1:{port}"])
    assert r.returncode == 0, r.stderr
    assert json.loads(config.read_text())["provider"]["lumen"]["options"]["apiKey"] == "sk_stored_key_000"
    assert stat.S_IMODE(config.stat().st_mode) == 0o600
    assert b"readable by other users" in r.stderr


def test_malformed_embedded_key_is_not_sticky(home, lumen_server):
    port = lumen_server.server_address[1]
    store_test_key(home, port)
    config = home / ".config" / "opencode" / "opencode.json"
    config.write_text(json.dumps(lumen_block(f"http://127.0.0.1:{port}/v1", "not a key")))
    r = run_script(home, port)
    assert r.returncode == 0, r.stderr
    assert json.loads(config.read_text())["provider"]["lumen"]["options"]["apiKey"] == "not a key"


def commented_config(base_url, api_key):
    return "// my opencode config\n" + json.dumps(lumen_block(base_url, api_key), indent=2) + "\n"


@pytest.mark.parametrize("args", [[], ["--embed-key"]])
def test_backup_of_commented_literal_key_config_is_owner_only(home, lumen_server, args):
    port = lumen_server.server_address[1]
    store_test_key(home, port)
    config = home / ".config" / "opencode" / "opencode.json"
    original = commented_config(f"http://127.0.0.1:{port}/v1", "sk_old_embedded_000")
    config.write_text(original)
    config.chmod(0o644)
    r = run_script(home, port, args=["-s", f"http://127.0.0.1:{port}", *args])
    assert r.returncode == 0, r.stderr
    bak = config.with_name("opencode.json.bak")
    assert bak.read_text() == original
    assert stat.S_IMODE(bak.stat().st_mode) == 0o600
    assert stat.S_IMODE(config.stat().st_mode) == 0o600
    assert json.loads(config.read_text())["provider"]["lumen"]["options"]["apiKey"] == "sk_stored_key_000"
    assert b"sk_" not in r.stdout + r.stderr


@pytest.mark.parametrize("args", [[], ["--embed-key"]])
def test_existing_backup_restricted_when_key_embedded(home, lumen_server, args):
    port = lumen_server.server_address[1]
    store_test_key(home, port)
    config = home / ".config" / "opencode" / "opencode.json"
    config.write_text(commented_config(f"http://127.0.0.1:{port}/v1", "sk_old_embedded_000"))
    bak = config.with_name("opencode.json.bak")
    earlier = commented_config(f"http://127.0.0.1:{port}/v1", "sk_older_embedded_0")
    bak.write_text(earlier)
    bak.chmod(0o644)
    r = run_script(home, port, args=["-s", f"http://127.0.0.1:{port}", *args])
    assert r.returncode == 0, r.stderr
    assert bak.read_text() == earlier
    assert stat.S_IMODE(bak.stat().st_mode) == 0o600
    assert f"{bak} was readable by other users".encode() in r.stderr
    assert b"sk_" not in r.stdout + r.stderr


def test_backup_of_commented_env_config_is_owner_only(home, lumen_server):
    port = lumen_server.server_address[1]
    store_test_key(home, port)
    config = home / ".config" / "opencode" / "opencode.json"
    original = commented_config(f"http://127.0.0.1:{port}/v1", "{env:LUMEN_API_KEY}")
    config.write_text(original)
    config.chmod(0o644)
    r = run_script(home, port, args=["--embed-key"])
    assert r.returncode == 0, r.stderr
    bak = config.with_name("opencode.json.bak")
    assert bak.read_text() == original
    assert stat.S_IMODE(bak.stat().st_mode) == 0o600


# --- choosing the server and key ----------------------------------------------

# Server A: nothing listens there, so a run that contacts it fails.
SERVER_A = "http://127.0.0.1:9"
KEY_A = "sk_key_for_A_000000"
EMBEDDED_KEY = "sk_embedded_key_000"
LOGIN = (200, {"access_token": TEST_KEY, "token_type": "Bearer", "approved_by": "a@b"})


def write_config(home, base_url, api_key):
    config = home / ".config" / "opencode" / "opencode.json"
    config.write_text(json.dumps(lumen_block(base_url, api_key)))
    return config


def lumen_options(config):
    return json.loads(config.read_text())["provider"]["lumen"]["options"]


def keys_json(home):
    return home / ".config" / "lumen" / "keys.json"


def oauth_hits(server):
    return {p: n for p, n in server.hits.items() if p.startswith("/oauth")}


@pytest.mark.parametrize("env", [{}, {"LUMEN_BASE_URL": SERVER_A, "LUMEN_API_KEY": KEY_A}])
def test_explicit_server_wins_over_config_and_env(home, lumen_server, env):
    port = lumen_server.server_address[1]
    server_b = f"http://127.0.0.1:{port}"
    store_test_key(home, port)
    stored = keys_json(home).read_bytes()
    config = write_config(home, f"{SERVER_A}/v1", "{env:LUMEN_API_KEY}")
    r = run_script(home, None, args=["-s", server_b], env_extra=env)
    assert r.returncode == 0, r.stderr
    assert lumen_options(config) == {"baseURL": f"{server_b}/v1", "apiKey": "{env:LUMEN_API_KEY}"}
    bashrc = (home / ".bashrc").read_text()
    assert "export LUMEN_API_KEY='sk_stored_key_000'" in bashrc
    assert f"export LUMEN_BASE_URL='{server_b}'" in bashrc
    assert keys_json(home).read_bytes() == stored
    assert lumen_server.auths == ["Bearer sk_stored_key_000"]
    assert not oauth_hits(lumen_server)


def test_explicit_server_never_gets_other_servers_embedded_key(home, lumen_server):
    port = lumen_server.server_address[1]
    server_b = f"http://127.0.0.1:{port}"
    config = write_config(home, f"{SERVER_A}/v1", KEY_A)
    lumen_server.token_queue = [LOGIN]
    r = run_script(home, None, args=["-s", server_b])
    assert r.returncode == 0, r.stderr
    assert lumen_server.hits.get("/oauth/device_authorization") == 1
    assert lumen_server.auths == [f"Bearer {TEST_KEY}"]
    assert lumen_options(config) == {"baseURL": f"{server_b}/v1", "apiKey": TEST_KEY}


def test_explicit_server_reuses_embedded_key_for_same_server(home, lumen_server):
    port = lumen_server.server_address[1]
    server_b = f"http://127.0.0.1:{port}"
    config = write_config(home, f"{server_b}/v1", EMBEDDED_KEY)
    r = run_script(home, None, args=["-s", server_b])
    assert r.returncode == 0, r.stderr
    assert not oauth_hits(lumen_server)
    assert lumen_server.auths == [f"Bearer {EMBEDDED_KEY}"]
    assert json.loads(keys_json(home).read_text()) == {host_key(port): EMBEDDED_KEY}
    bashrc = (home / ".bashrc").read_text()
    assert f"export LUMEN_API_KEY='{EMBEDDED_KEY}'" in bashrc
    assert f"export LUMEN_BASE_URL='{server_b}'" in bashrc
    assert lumen_options(config)["apiKey"] == EMBEDDED_KEY


@pytest.mark.parametrize("args", [[], ["--relogin"]])
def test_dotfile_url_differing_from_config_aborts(home, lumen_server, args):
    port = lumen_server.server_address[1]
    config = write_config(home, f"http://127.0.0.1:{port}/v1", "{env:LUMEN_API_KEY}")
    before = config.read_bytes()
    (home / ".bashrc").write_text("# mine\n")
    lumen_server.token_queue = [LOGIN]
    r = run_script(home, SERVER_A, args=args)
    assert r.returncode != 0
    assert f"$LUMEN_BASE_URL is {SERVER_A} but".encode() in r.stderr
    assert f"uses http://127.0.0.1:{port}".encode() in r.stderr
    assert b"pass -s URL to choose one" in r.stderr
    assert config.read_bytes() == before
    assert (home / ".bashrc").read_text() == "# mine\n"
    assert not lumen_server.hits


@pytest.mark.parametrize("base_url", ["{s}/v1", "{s}/v1/", "{s}"])
def test_config_url_adopted_without_base_url(home, lumen_server, base_url):
    port = lumen_server.server_address[1]
    store_test_key(home, port)
    config = write_config(home, base_url.format(s=f"http://127.0.0.1:{port}"), "{env:LUMEN_API_KEY}")
    r = run_script(home, None)
    assert r.returncode == 0, r.stderr
    assert lumen_server.auths == ["Bearer sk_stored_key_000"]
    assert lumen_options(config)["baseURL"] == f"http://127.0.0.1:{port}/v1"


@pytest.mark.parametrize("via", ["-s", "env"])
def test_no_opencode_keeps_v1_mounted_server(home, lumen_server, via):
    """--no-opencode logs in to a Lumen mounted at a path ending in /v1 as
    before: the /v1 normalization only applies with the opencode config."""
    port = lumen_server.server_address[1]
    mounted = f"http://127.0.0.1:{port}/v1"
    lumen_server.prefix = "/v1"
    lumen_server.token_queue = [LOGIN]
    args = ["--no-opencode", "--relogin"]
    env = {}
    if via == "-s":
        args += ["-s", mounted]
    else:
        env["LUMEN_BASE_URL"] = f"{mounted}/"
    r = run_script(home, None, args=args, env_extra=env)
    assert r.returncode == 0, r.stderr
    assert lumen_server.hits.get("/v1/oauth/device_authorization") == 1
    assert lumen_server.hits.get("/v1/oauth/token") == 1
    assert "/oauth/device_authorization" not in lumen_server.hits
    assert json.loads(keys_json(home).read_text()) == {host_key(port): TEST_KEY}
    assert f"export LUMEN_BASE_URL='{mounted}'" in (home / ".bashrc").read_text()


def test_no_opencode_env_key_matches_v1_mounted_server(home, lumen_server):
    port = lumen_server.server_address[1]
    mounted = f"http://127.0.0.1:{port}/v1"
    r = run_script(home, None, args=["--no-opencode", "-s", mounted],
                   env_extra={"LUMEN_BASE_URL": f"{mounted}/", "LUMEN_API_KEY": "sk_mounted_key_0000"})
    assert r.returncode == 0, r.stderr
    assert b"LUMEN_API_KEY=sk_mounted_key_0000" in r.stdout
    assert not lumen_server.hits


@pytest.mark.parametrize("source", ["keys", "env"])
def test_base_url_with_v1_matches_config_url(home, lumen_server, source):
    """$LUMEN_BASE_URL in the opencode baseURL form (with /v1) names the same
    server as the config: no abort, and the env key still counts."""
    port = lumen_server.server_address[1]
    server_v1 = f"http://127.0.0.1:{port}/v1"
    env = {"LUMEN_BASE_URL": f"{server_v1}/"}
    if source == "keys":
        store_test_key(home, port)
    else:
        env["LUMEN_API_KEY"] = "sk_stored_key_000"
    config = write_config(home, server_v1, "sk_stored_key_000")
    r = run_script(home, None, env_extra=env)
    assert r.returncode == 0, r.stderr
    assert not oauth_hits(lumen_server)
    assert lumen_server.auths == ["Bearer sk_stored_key_000"]
    assert lumen_options(config)["baseURL"] == server_v1


def test_explicit_server_with_v1(home, lumen_server):
    port = lumen_server.server_address[1]
    server_b = f"http://127.0.0.1:{port}"
    store_test_key(home, port)
    config = write_config(home, f"{SERVER_A}/v1", "{env:LUMEN_API_KEY}")
    r = run_script(home, None, args=["-s", f"{server_b}/v1"])
    assert r.returncode == 0, r.stderr
    assert lumen_server.hits.get("/v1/models") == 1
    assert lumen_options(config)["baseURL"] == f"{server_b}/v1"
    assert f"export LUMEN_BASE_URL='{server_b}'" in (home / ".bashrc").read_text()


@pytest.mark.parametrize("source", ["keys", "env"])
def test_embedded_key_differing_from_dotfile_key_aborts(home, lumen_server, source):
    port = lumen_server.server_address[1]
    env = {}
    if source == "keys":
        store_test_key(home, port)
    else:
        env = {"LUMEN_API_KEY": "sk_stored_key_000"}
    config = write_config(home, f"http://127.0.0.1:{port}/v1", EMBEDDED_KEY)
    before = config.read_bytes()
    r = run_script(home, port, env_extra=env)
    assert r.returncode != 0
    assert b"opencode.json differs from" in r.stderr
    assert b"--relogin" in r.stderr
    assert f"pass -s http://127.0.0.1:{port} to keep".encode() in r.stderr
    assert config.read_bytes() == before
    assert not lumen_server.hits
    assert b"sk_" not in r.stdout + r.stderr


def test_relogin_replaces_mismatching_embedded_key(home, lumen_server):
    port = lumen_server.server_address[1]
    store_test_key(home, port)
    config = write_config(home, f"http://127.0.0.1:{port}/v1", EMBEDDED_KEY)
    lumen_server.token_queue = [LOGIN]
    r = run_script(home, port, args=["--relogin"])
    assert r.returncode == 0, r.stderr
    assert json.loads(keys_json(home).read_text())[host_key(port)] == TEST_KEY
    assert f"export LUMEN_API_KEY='{TEST_KEY}'" in (home / ".bashrc").read_text()
    assert lumen_options(config)["apiKey"] == TEST_KEY


@pytest.mark.parametrize("base_url_env", [True, False])
def test_embedded_key_reused_without_dotfile_key(home, lumen_server, base_url_env):
    port = lumen_server.server_address[1]
    server_b = f"http://127.0.0.1:{port}"
    config = write_config(home, f"{server_b}/v1", EMBEDDED_KEY)
    r = run_script(home, port if base_url_env else None)
    assert r.returncode == 0, r.stderr
    assert not oauth_hits(lumen_server)
    assert lumen_server.auths == [f"Bearer {EMBEDDED_KEY}"]
    assert json.loads(keys_json(home).read_text()) == {host_key(port): EMBEDDED_KEY}
    bashrc = (home / ".bashrc").read_text()
    assert f"export LUMEN_API_KEY='{EMBEDDED_KEY}'" in bashrc
    assert f"export LUMEN_BASE_URL='{server_b}'" in bashrc
    assert lumen_options(config) == {"baseURL": f"{server_b}/v1", "apiKey": EMBEDDED_KEY}


def test_rejected_embedded_key_is_not_stored(home, lumen_server):
    port = lumen_server.server_address[1]
    write_config(home, f"http://127.0.0.1:{port}/v1", EMBEDDED_KEY)
    lumen_server.models_status = 401
    r = run_script(home, port)
    assert r.returncode != 0
    assert b"key expired or revoked" in r.stderr
    assert not keys_json(home).exists()
    assert not (home / ".bashrc").exists()


def test_matching_key_and_url_sync(home, lumen_server):
    port = lumen_server.server_address[1]
    store_test_key(home, port)
    stored = keys_json(home).read_bytes()
    config = write_config(home, f"http://127.0.0.1:{port}/v1", "sk_stored_key_000")
    r = run_script(home, port)
    assert r.returncode == 0, r.stderr
    assert not oauth_hits(lumen_server)
    lumen = json.loads(config.read_text())["provider"]["lumen"]
    assert lumen["options"] == {"baseURL": f"http://127.0.0.1:{port}/v1", "apiKey": "sk_stored_key_000"}
    assert set(lumen["models"]) == {"gpt-demo", "gpt-alias"}
    assert keys_json(home).read_bytes() == stored
    assert not (home / ".bashrc").exists()


def test_embedded_key_without_base_url_is_not_trusted(home, lumen_server):
    """A key without a baseURL is not paired with any server: it is neither
    checked nor reused, and the sync adds the baseURL."""
    port = lumen_server.server_address[1]
    store_test_key(home, port)
    config = home / ".config" / "opencode" / "opencode.json"
    config.write_text(json.dumps({"provider": {"lumen": {"options": {"apiKey": EMBEDDED_KEY}}}}))
    r = run_script(home, port)
    assert r.returncode == 0, r.stderr
    assert lumen_server.auths == ["Bearer sk_stored_key_000"]
    assert lumen_options(config) == {
        "baseURL": f"http://127.0.0.1:{port}/v1", "apiKey": "sk_stored_key_000",
    }


@pytest.mark.parametrize("base_url,message", [
    ("http://evil.example.edu/v1", b"refusing plain http"),
    ("https://evil.example.edu/$(id)/v1", b"invalid characters"),
    ("https://evil.example.edu/../v1", b"'..'"),
    ("javascript:alert(1)", b"invalid server URL"),
])
def test_malicious_config_url_rejected(home, lumen_server, base_url, message):
    config = write_config(home, base_url, "{env:LUMEN_API_KEY}")
    before = config.read_bytes()
    r = run_script(home, None, env_extra={"LUMEN_API_KEY": "sk_hand_exported_0000"})
    assert r.returncode != 0
    assert message in r.stderr
    assert config.read_bytes() == before
    assert not (home / ".config" / "lumen").exists()


def test_config_url_rederives_keys_host(home, lumen_server):
    port = lumen_server.server_address[1]
    keys_json(home).parent.mkdir(parents=True)
    keys_json(home).write_text(json.dumps({"lumen.ncsa.illinois.edu": "sk_default_host_00"}))
    write_config(home, f"http://127.0.0.1:{port}/v1", "{env:LUMEN_API_KEY}")
    lumen_server.token_queue = [LOGIN]
    r = run_script(home, None)
    assert r.returncode == 0, r.stderr
    assert lumen_server.hits.get("/oauth/device_authorization") == 1
    assert lumen_server.auths == [f"Bearer {TEST_KEY}"]
    assert json.loads(keys_json(home).read_text()) == {
        "lumen.ncsa.illinois.edu": "sk_default_host_00", host_key(port): TEST_KEY,
    }


def test_no_opencode_ignores_mismatching_config(home, lumen_server):
    port = lumen_server.server_address[1]
    store_test_key(home, port)
    config = write_config(home, f"{SERVER_A}/v1", KEY_A)
    before = config.read_bytes()
    (home / ".bashrc").write_text("# mine\n")
    r = run_script(home, port, args=["--no-opencode"])
    assert r.returncode == 0, r.stderr
    assert b"LUMEN_API_KEY=sk_stored_key_000" in r.stdout
    assert config.read_bytes() == before
    assert (home / ".bashrc").read_text() == "# mine\n"
    assert not lumen_server.hits


@pytest.mark.parametrize("args", [["--embed-key", "--no-opencode"], ["--no-opencode", "--embed-key"]])
def test_embed_key_with_no_opencode_rejected(home, lumen_server, args):
    port = lumen_server.server_address[1]
    r = run_script(home, port, args=args)
    assert r.returncode != 0
    assert b"--embed-key" in r.stderr
    assert not lumen_server.hits
    assert not (home / ".bashrc").exists()


def test_sync_no_aliases_flag(home, lumen_server):
    port = lumen_server.server_address[1]
    keys = home / ".config" / "lumen" / "keys.json"
    keys.parent.mkdir(parents=True)
    keys.write_text(json.dumps({host_key(port): "sk_stored_key_000"}))
    r = run_script(home, port, args=["--no-aliases"])
    assert r.returncode == 0, r.stderr
    cfg = json.loads((home / ".config" / "opencode" / "opencode.json").read_text())
    assert set(cfg["provider"]["lumen"]["models"]) == {"gpt-demo"}


@pytest.mark.parametrize("args, expected", [
    (["--aliases"], {"gpt-demo", "gpt-alias"}),
    (["--no-aliases", "--aliases"], {"gpt-demo", "gpt-alias"}),
    (["--aliases", "--no-aliases"], {"gpt-demo"}),
])
def test_sync_aliases_flag_last_wins(home, lumen_server, args, expected):
    port = lumen_server.server_address[1]
    store_test_key(home, port)
    r = run_script(home, port, args=args)
    assert r.returncode == 0, r.stderr
    cfg = json.loads((home / ".config" / "opencode" / "opencode.json").read_text())
    assert set(cfg["provider"]["lumen"]["models"]) == expected


@pytest.mark.parametrize("flag", ["--aliasses", "--no-aliasses"])
def test_misspelled_aliases_flag_rejected(home, lumen_server, flag):
    port = lumen_server.server_address[1]
    r = run_script(home, port, args=[flag])
    assert r.returncode != 0
    assert f"unknown argument: {flag}".encode() in r.stderr
    assert not lumen_server.hits


def test_help_lists_aliases_flags(home, lumen_server):
    port = lumen_server.server_address[1]
    r = run_script(home, port, args=["--help"])
    assert r.returncode == 0, r.stderr
    assert b"[--aliases | --no-aliases]" in r.stdout
    assert b"--aliases        Include alias entries" in r.stdout
    assert b"--no-aliases     Skip alias entries" in r.stdout


def test_help_says_ttl_defaults_to_the_servers_default(home, lumen_server):
    port = lumen_server.server_address[1]
    r = run_script(home, port, args=["--help"])
    assert r.returncode == 0, r.stderr
    assert b"8w (default: the server's default)." in r.stdout
    assert b"server's maximum" not in r.stdout


def _opencode_models(home):
    cfg = json.loads((home / ".config" / "opencode" / "opencode.json").read_text())
    return set(cfg["provider"]["lumen"]["models"])


def test_no_aliases_is_remembered_until_aliases(home, lumen_server):
    port = lumen_server.server_address[1]
    store_test_key(home, port)
    r = run_script(home, port, args=["--no-aliases"])
    assert r.returncode == 0, r.stderr
    assert "aliases = false\n" in _ini(home).read_text()
    # No flag: the saved choice still leaves the alias out.
    r = run_script(home, port)
    assert r.returncode == 0, r.stderr
    assert _opencode_models(home) == {"gpt-demo"}
    r = run_script(home, port, args=["--aliases"])
    assert r.returncode == 0, r.stderr
    assert _opencode_models(home) == {"gpt-demo", "gpt-alias"}
    ini = _ini(home).read_text()
    assert "aliases = true\n" in ini and "aliases = false" not in ini


def test_saved_aliases_false_applies_to_both_configs(home, lumen_server):
    port = lumen_server.server_address[1]
    store_test_key(home, port)
    _ini(home).write_text("[lumen]\naliases = false\n")
    r = run_script(home, port, args=["--copilot"])
    assert r.returncode == 0, r.stderr
    assert _opencode_models(home) == {"gpt-demo"}
    _, models = copilot_lumen(json.loads(copilot_file(home).read_text()))
    assert set(models) == {"gpt-demo"}


def test_aliases_flag_wins_over_saved_value(home, lumen_server):
    port = lumen_server.server_address[1]
    store_test_key(home, port)
    _ini(home).write_text("[lumen]\naliases = false\n")
    r = run_script(home, port, args=["--aliases"])
    assert r.returncode == 0, r.stderr
    assert _opencode_models(home) == {"gpt-demo", "gpt-alias"}
    _ini(home).write_text("[lumen]\naliases = true\n")
    r = run_script(home, port, args=["--no-aliases"])
    assert r.returncode == 0, r.stderr
    assert _opencode_models(home) == {"gpt-demo"}
    assert "aliases = false\n" in _ini(home).read_text()


def test_no_aliases_saved_on_login_only_run(home, lumen_server):
    port = lumen_server.server_address[1]
    store_test_key(home, port)
    r = run_script(home, port, args=["--no-aliases", "--no-opencode", "--no-copilot"])
    assert r.returncode == 0, r.stderr
    assert not _models_fetched(lumen_server)
    assert "aliases = false\n" in _ini(home).read_text()


def test_repeated_aliases_flags_write_one_line(home, lumen_server):
    port = lumen_server.server_address[1]
    store_test_key(home, port)
    r = run_script(home, port, args=["--aliases", "--no-aliases"])
    assert r.returncode == 0, r.stderr
    ini = _ini(home).read_text()
    assert ini.count("aliases = ") == 1 and "aliases = false\n" in ini


def test_sync_writes_capability_flags(home, lumen_server):
    """Capability fields from /v1/models land in the config as OpenCode's
    modalities/attachment/tool_call/reasoning flags; models without the data
    get only tool_call: false, since OpenCode assumes tool calling unless
    told false (issue #79)."""
    port = lumen_server.server_address[1]
    keys = home / ".config" / "lumen" / "keys.json"
    keys.parent.mkdir(parents=True)
    keys.write_text(json.dumps({host_key(port): "sk_stored_key_000"}))
    r = run_script(home, port)
    assert r.returncode == 0, r.stderr
    models = json.loads(
        (home / ".config" / "opencode" / "opencode.json").read_text()
    )["provider"]["lumen"]["models"]
    demo = models["gpt-demo"]
    assert demo["modalities"] == {"input": ["text", "image"], "output": ["text"]}
    assert demo["attachment"] is True
    assert demo["tool_call"] is True
    assert demo["reasoning"] is True
    alias = models["gpt-alias"]
    assert alias["modalities"] == {"output": ["text"]}
    assert "attachment" not in alias
    assert alias["tool_call"] is False
    assert "reasoning" not in alias


def test_sync_writes_cache_cost_rates(home, lumen_server, monkeypatch):
    """The catalog states cache-read/write rates, which OpenCode prices.

    OpenCode charges nothing for a cache read when ``cost.cache.read`` is
    absent, while Lumen bills an unset cached-input rate at the ordinary input
    rate, so every entry must carry one (issue #66). An unset cache-write rate
    is billed at 0, so it is written as 0 (issue #678).
    """
    port = lumen_server.server_address[1]
    keys = home / ".config" / "lumen" / "keys.json"
    keys.parent.mkdir(parents=True)
    keys.write_text(json.dumps({host_key(port): "sk_stored_key_000"}))
    monkeypatch.setitem(MODELS, "data", MODELS["data"] + [
        {"id": "cache-demo", "max_model_len": 4000,
         "input_cost_per_million": 3.0, "output_cost_per_million": 9.0,
         "cached_input_cost_per_million": 0.3,
         "cache_write_cost_per_million": 0.75,
         "input_modalities": ["text"], "output_modalities": ["text"]},
    ])
    r = run_script(home, port)
    assert r.returncode == 0, r.stderr
    models = json.loads(
        (home / ".config" / "opencode" / "opencode.json").read_text()
    )["provider"]["lumen"]["models"]
    assert models["cache-demo"]["cost"] == {
        "input": 3.0, "output": 9.0, "cache": {"read": 0.3, "write": 0.75},
    }
    # No configured cache rates: cached reads cost the input rate, writes 0.
    assert models["gpt-demo"]["cost"]["cache"] == {"read": 1.0, "write": 0}


def test_sync_reports_added_and_removed(home, lumen_server):
    port = lumen_server.server_address[1]
    keys = home / ".config" / "lumen" / "keys.json"
    keys.parent.mkdir(parents=True)
    keys.write_text(json.dumps({host_key(port): "sk_stored_key_000"}))
    cfg_path = home / ".config" / "opencode" / "opencode.json"
    cfg_path.write_text(json.dumps({"provider": {"lumen": {"models": {"gone-model": {}}}}}))
    r = run_script(home, port)
    assert r.returncode == 0, r.stderr
    assert b"+ gpt-demo" in r.stdout
    assert b"- gone-model" in r.stdout


def test_sync_skips_models_without_text_input(home, lumen_server, monkeypatch):
    """Models whose input_modalities lack text (e.g. audio-only) are not
    written; text+audio and unknown modalities are kept, a previously synced
    model that is now skipped is reported as removed, and if nothing is left
    the config stays untouched."""
    port = lumen_server.server_address[1]
    keys = home / ".config" / "lumen" / "keys.json"
    keys.parent.mkdir(parents=True)
    keys.write_text(json.dumps({host_key(port): "sk_stored_key_000"}))
    cfg_path = home / ".config" / "opencode" / "opencode.json"
    cfg_path.write_text(json.dumps({"provider": {"lumen": {"models": {"whisper-demo": {}}}}}))
    monkeypatch.setitem(MODELS, "data", MODELS["data"] + [
        {"id": "omni-demo", "max_model_len": 4000,
         "input_cost_per_million": 1.0, "output_cost_per_million": 2.0,
         "input_modalities": ["text", "audio"]},
    ])
    r = run_script(home, port)
    assert r.returncode == 0, r.stderr
    models = json.loads(cfg_path.read_text())["provider"]["lumen"]["models"]
    assert set(models) == {"gpt-demo", "gpt-alias", "omni-demo"}
    assert b"- whisper-demo" in r.stdout
    assert b"Updated 3 models" in r.stdout

    before = cfg_path.read_text()
    monkeypatch.setitem(MODELS, "data", [m for m in MODELS["data"] if m["id"] == "whisper-demo"])
    r = run_script(home, port)
    assert r.returncode != 0
    assert b"no models" in r.stderr
    assert cfg_path.read_text() == before


def test_sync_skips_embedding_models(home, lumen_server, monkeypatch):
    """Embedding and decision models (output_modalities ["embedding"] or
    ["decision"]) cannot chat, so they are not written to the OpenCode config;
    chat models are, including one whose output_modalities is a stored scalar,
    which is not the marker and must not break the refresh."""
    port = lumen_server.server_address[1]
    keys = home / ".config" / "lumen" / "keys.json"
    keys.parent.mkdir(parents=True)
    keys.write_text(json.dumps({host_key(port): "sk_stored_key_000"}))
    monkeypatch.setitem(MODELS, "data", MODELS["data"] + [
        {"id": "embed-demo", "max_model_len": 8192,
         "input_cost_per_million": 0.1, "output_cost_per_million": 0.0,
         "input_modalities": ["text"], "output_modalities": ["embedding"]},
        {"id": "judge-demo", "max_model_len": 16384,
         "input_cost_per_million": 0.1, "output_cost_per_million": 0.0,
         "input_modalities": ["text", "image"], "output_modalities": ["decision"]},
        {"id": "scalar-chat", "max_model_len": 4000,
         "input_cost_per_million": 1.0, "output_cost_per_million": 2.0,
         "input_modalities": ["text"], "output_modalities": 1},
    ])
    r = run_script(home, port)
    assert r.returncode == 0, r.stderr
    cfg_path = home / ".config" / "opencode" / "opencode.json"
    models = json.loads(cfg_path.read_text())["provider"]["lumen"]["models"]
    assert set(models) == {"gpt-demo", "gpt-alias", "scalar-chat"}


# --- hostile server values ----------------------------------------------------

def fake_bin(tmp_path, start=1_000_000, step=0):
    """Fake sleep (logs its argument, returns at once) and date (returns
    start, then advances by step on every later call) on a PATH prefix."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    sleeps = tmp_path / "sleeps"
    clock = tmp_path / "clock"
    (bindir / "sleep").write_text(f'#!/bin/sh\nprintf "%s\\n" "$1" >> {sleeps}\n')
    (bindir / "date").write_text(
        f'#!/bin/sh\nt=$(cat {clock} 2>/dev/null || echo {start - step})\n'
        f't=$((t + {step}))\necho $t > {clock}\necho $t\n'
    )
    for f in bindir.iterdir():
        f.chmod(0o755)
    env = {"PATH": f"{bindir}:/usr/local/bin:/usr/bin:/bin:/opt/homebrew/bin"}
    return env, sleeps


def logged_sleeps(sleeps):
    return [int(x) for x in sleeps.read_text().split()]


def test_interval_clamped(home, lumen_server, tmp_path):
    port = lumen_server.server_address[1]
    env, sleeps = fake_bin(tmp_path)
    lumen_server.auth_extra = {"interval": 999999999}
    lumen_server.token_queue = [
        (400, {"error": "slow_down"}),
        (200, {"access_token": TEST_KEY, "token_type": "Bearer", "approved_by": "a@b"}),
    ]
    r = run_script(home, port, args=["--no-opencode"], env_extra=env)
    assert r.returncode == 0, r.stderr
    assert max(logged_sleeps(sleeps)) == 60


def test_expires_in_clamped(home, lumen_server, tmp_path):
    """With expires_in clamped to 1800 s, a clock that jumps 1801 s per poll
    times out on the first poll instead of waiting out the server's value."""
    port = lumen_server.server_address[1]
    env, _ = fake_bin(tmp_path, step=1801)
    lumen_server.auth_extra = {"expires_in": 999999999}
    lumen_server.token_queue = [
        (200, {"access_token": TEST_KEY, "token_type": "Bearer", "approved_by": "a@b"}),
    ]
    r = run_script(home, port, args=["--no-opencode"], env_extra=env)
    assert r.returncode != 0
    assert b"timed out" in r.stderr
    assert "/oauth/token" not in lumen_server.hits


@pytest.mark.parametrize("retry_after,expected", [
    ("999999", 60),
    ("30", 30),
    ("Wed, 21 Oct 2026 07:28:00 GMT", 6),  # not a number: interval + 5
    ("$(id)", 6),
])
def test_retry_after_validated_and_clamped(home, lumen_server, tmp_path, retry_after, expected):
    port = lumen_server.server_address[1]
    env, sleeps = fake_bin(tmp_path)
    lumen_server.token_queue = [
        (429, {"error": "rate_limited"}, {"Retry-After": retry_after}),
        (200, {"access_token": TEST_KEY, "token_type": "Bearer", "approved_by": "a@b"}),
    ]
    r = run_script(home, port, args=["--no-opencode"], env_extra=env)
    assert r.returncode == 0, r.stderr
    assert expected in logged_sleeps(sleeps)
    assert max(logged_sleeps(sleeps)) <= 60


def test_server_text_control_characters_stripped(home, lumen_server):
    port = lumen_server.server_address[1]
    lumen_server.auth_extra = {
        "user_code": "QQQQ\x1b[2J-QQQQ",
        "verification_uri": "http://127.0.0.1:1/device\x1b]0;pwned\x07",
    }
    lumen_server.token_queue = [
        (200, {"access_token": TEST_KEY, "token_type": "Bearer",
               "approved_by": "alice\x1b[31m@example.edu\r\n"}),
    ]
    r = run_script(home, port, args=["--no-opencode"])
    assert r.returncode == 0, r.stderr
    out = r.stdout.decode()
    assert "\x1b" not in out and "\x07" not in out and "\r" not in out
    assert "Approved by alice[31m@example.edu." in out
    assert "enter code QQQQ[2J-QQQQ" in out


def test_malformed_stored_key_ignored(home, lumen_server):
    port = lumen_server.server_address[1]
    keys = home / ".config" / "lumen" / "keys.json"
    keys.parent.mkdir(parents=True)
    keys.write_text(json.dumps({host_key(port): "sk_bad$(id)"}))
    lumen_server.token_queue = [
        (200, {"access_token": TEST_KEY, "token_type": "Bearer", "approved_by": "a@b"}),
    ]
    r = run_script(home, port, args=["--no-opencode"])
    assert r.returncode == 0, r.stderr
    assert b"ignoring malformed key" in r.stderr
    assert lumen_server.hits.get("/oauth/device_authorization") == 1
    assert json.loads(keys.read_text())[host_key(port)] == TEST_KEY
    assert "sk_bad" not in r.stdout.decode()


def test_malformed_env_key_ignored(home, lumen_server):
    port = lumen_server.server_address[1]
    keys = home / ".config" / "lumen" / "keys.json"
    keys.parent.mkdir(parents=True)
    keys.write_text(json.dumps({host_key(port): "sk_stored_key_000"}))
    r = run_script(home, port, args=["--no-opencode"],
                   env_extra={"LUMEN_API_KEY": "not a key"})
    assert r.returncode == 0, r.stderr
    assert b"ignoring malformed LUMEN_API_KEY" in r.stderr
    assert "LUMEN_API_KEY=sk_stored_key_000" in r.stdout.decode()


# --- key TTL ------------------------------------------------------------------

@pytest.mark.parametrize("ttl, seconds", [("12h", 43200), ("2d", 172800), ("8w", 4838400), ("0", 0)])
def test_ttl_forwarded_and_expiry_printed(home, lumen_server, ttl, seconds):
    port = lumen_server.server_address[1]
    expires = "2026-11-01T12:00:00Z" if seconds else None
    lumen_server.token_queue = [
        (200, {"access_token": TEST_KEY, "token_type": "Bearer",
               "approved_by": "alice@example.edu", "expires_at": expires}),
    ]
    r = run_script(home, port, args=["--no-opencode", "--ttl", ttl], timeout=25)
    assert r.returncode == 0, r.stderr
    assert lumen_server.auth_forms[0]["ttl"] == [str(seconds)]
    if expires:
        assert b"The key expires at 2026-11-01T12:00:00Z." in r.stdout
    else:
        assert b"The key never expires." in r.stdout


def test_no_ttl_sends_none_and_old_server_prints_no_expiry(home, lumen_server):
    port = lumen_server.server_address[1]
    lumen_server.token_queue = [
        (200, {"access_token": TEST_KEY, "token_type": "Bearer", "approved_by": "alice@example.edu"}),
    ]
    r = run_script(home, port, args=["--no-opencode"], timeout=25)
    assert r.returncode == 0, r.stderr
    assert "ttl" not in lumen_server.auth_forms[0]
    assert b"expire" not in r.stdout


def test_expiry_printed_without_control_characters(home, lumen_server):
    port = lumen_server.server_address[1]
    lumen_server.token_queue = [
        (200, {"access_token": TEST_KEY, "token_type": "Bearer", "expires_at": "2026\u001b[31m-11-01"}),
    ]
    r = run_script(home, port, args=["--no-opencode", "--ttl", "1d"], timeout=25)
    assert r.returncode == 0, r.stderr
    assert b"\x1b" not in r.stdout
    assert b"The key expires at 2026[31m-11-01." in r.stdout


@pytest.mark.parametrize("ttl", ["5m", "-1", "abc", "1.5d", "1d2h", "01d", "9999999d", "$(id)"])
def test_invalid_ttl_rejected_before_any_request(home, lumen_server, ttl):
    port = lumen_server.server_address[1]
    r = run_script(home, port, args=["--no-opencode", "--relogin", "--ttl", ttl])
    assert r.returncode != 0
    assert b"invalid --ttl" in r.stderr
    assert lumen_server.hits == {}


def test_ttl_ignored_when_key_already_stored(home, lumen_server):
    port = lumen_server.server_address[1]
    r = run_script(home, port, args=["--no-opencode", "--ttl", "8w"],
                   env_extra={"LUMEN_API_KEY": "sk_unused_0000000"})
    assert r.returncode == 0, r.stderr
    assert "/oauth/device_authorization" not in lumen_server.hits


def test_401_on_stored_key_shows_relogin_hint(home, lumen_server):
    port = lumen_server.server_address[1]
    keys = home / ".config" / "lumen" / "keys.json"
    keys.parent.mkdir(parents=True)
    keys.write_text(json.dumps({host_key(port): "sk_expired_key_000"}))
    lumen_server.models_status = 401
    r = run_script(home, port)
    assert r.returncode != 0
    assert "key expired or revoked — run lumen.sh --relogin" in r.stderr.decode()
    assert json.loads((home / ".config" / "opencode" / "opencode.json").read_text()) == {}


# --- GitHub Copilot CLI (providers.json) -------------------------------------

def copilot_file(home):
    return home / ".copilot" / "providers.json"


def copilot_lumen(cfg):
    """The lumen provider block and the lumen models, by id."""
    provider = [p for p in cfg["providers"] if p["name"] == "lumen"]
    assert len(provider) == 1
    return provider[0], {m["id"]: m for m in cfg["models"] if m["provider"] == "lumen"}


def write_copilot(home, base_url, api_key, extra_providers=(), extra_models=(), **top):
    path = copilot_file(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        **top,
        "providers": [*extra_providers, {"name": "lumen", "type": "openai", "baseUrl": base_url,
                                         "wireApi": "completions", "apiKey": api_key}],
        "models": [*extra_models, {"id": "gone-model", "provider": "lumen", "name": "gone-model via Lumen"}],
    }))
    return path


def test_copilot_creates_file_with_snippet_shape(home, lumen_server):
    port = lumen_server.server_address[1]
    store_test_key(home, port)
    r = run_script(home, port, args=["--copilot"])
    assert r.returncode == 0, r.stderr
    path = copilot_file(home)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    cfg = json.loads(path.read_text())
    assert list(cfg) == ["providers", "models"]
    assert cfg["providers"] == [{
        "name": "lumen", "type": "openai", "baseUrl": f"http://127.0.0.1:{port}/v1",
        "wireApi": "completions", "apiKey": "sk_stored_key_000",
    }]
    # Same key order as the snippet; reasoning model with default efforts and
    # vision; an alias without output cap, tools or reasoning; no audio-only model.
    assert cfg["models"] == [
        {"id": "gpt-demo", "provider": "lumen", "name": "gpt-demo via Lumen",
         "maxPromptTokens": 3500, "maxContextWindowTokens": 4000, "maxOutputTokens": 500,
         "capabilities": {"supports": {"vision": True, "toolCalls": True, "thinking": True,
                                       "reasoning_effort": ["low", "medium", "high"]}}},
        {"id": "gpt-alias", "provider": "lumen", "name": "gpt-alias via Lumen (alias of gpt-demo)",
         "maxPromptTokens": 4000, "maxContextWindowTokens": 4000,
         "capabilities": {"supports": {"vision": False, "toolCalls": False}}},
    ]
    assert list(cfg["models"][0]) == ["id", "provider", "name", "maxPromptTokens",
                                      "maxContextWindowTokens", "maxOutputTokens", "capabilities"]
    out = r.stdout.decode()
    assert f"Created {copilot_file(home)}" in out
    assert "+ gpt-demo" in out and "+ gpt-alias" in out
    assert f"Updated 2 models in {copilot_file(home)}" in out
    # The opencode sync still runs alongside, from the same single fetch.
    assert set(json.loads((home / ".config" / "opencode" / "opencode.json").read_text())
               ["provider"]["lumen"]["models"]) == {"gpt-demo", "gpt-alias"}
    assert lumen_server.hits["/v1/models"] == 1


def test_copilot_skips_decision_models(home, lumen_server, monkeypatch):
    """Embedding and decision models cannot chat, so they stay out of providers.json too."""
    port = lumen_server.server_address[1]
    store_test_key(home, port)
    monkeypatch.setitem(MODELS, "data", MODELS["data"] + [
        {"id": "embed-demo", "max_model_len": 8192,
         "input_cost_per_million": 0.1, "output_cost_per_million": 0.0,
         "input_modalities": ["text"], "output_modalities": ["embedding"]},
        {"id": "judge-demo", "max_model_len": 16384,
         "input_cost_per_million": 0.1, "output_cost_per_million": 0.0,
         "input_modalities": ["text", "image"], "output_modalities": ["decision"]},
    ])
    r = run_script(home, port, args=["--copilot"])
    assert r.returncode == 0, r.stderr
    models = json.loads(copilot_file(home).read_text())["models"]
    assert [m["id"] for m in models] == ["gpt-demo", "gpt-alias"]


def test_copilot_honours_copilot_home(home, lumen_server, tmp_path):
    port = lumen_server.server_address[1]
    store_test_key(home, port)
    r = run_script(home, port, args=["--copilot"], env_extra={"COPILOT_HOME": str(tmp_path / "cp")})
    assert r.returncode == 0, r.stderr
    assert (tmp_path / "cp" / "providers.json").exists()
    assert not copilot_file(home).exists()


def test_copilot_keeps_other_providers_models_and_keys(home, lumen_server):
    port = lumen_server.server_address[1]
    store_test_key(home, port)
    other_provider = {"name": "mine", "type": "anthropic", "baseUrl": "https://x.example", "custom": 1}
    other_model = {"id": "my-model", "provider": "mine", "name": "mine", "extra": [1, 2]}
    path = write_copilot(home, f"http://127.0.0.1:{port}/v1", "sk_old_key_0000000",
                         extra_providers=[other_provider], extra_models=[other_model],
                         unknownKey={"keep": True})
    path.chmod(0o644)
    r = run_script(home, port)  # sticky: no --copilot needed
    assert r.returncode == 0, r.stderr
    cfg = json.loads(path.read_text())
    assert cfg["unknownKey"] == {"keep": True}
    assert cfg["providers"][0] == other_provider
    assert other_model in cfg["models"]
    provider, models = copilot_lumen(cfg)
    assert provider["apiKey"] == "sk_stored_key_000"
    assert set(models) == {"gpt-demo", "gpt-alias"}
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert b"readable by other users" in r.stderr
    out = r.stdout.decode()
    assert "- gone-model" in out
    assert "+ gpt-demo" in out


def test_copilot_no_aliases(home, lumen_server):
    port = lumen_server.server_address[1]
    store_test_key(home, port)
    r = run_script(home, port, args=["--copilot", "--no-aliases"])
    assert r.returncode == 0, r.stderr
    _, models = copilot_lumen(json.loads(copilot_file(home).read_text()))
    assert set(models) == {"gpt-demo"}
    assert not any("alias of" in m["name"] for m in models.values())


def test_copilot_aliases_flag(home, lumen_server):
    port = lumen_server.server_address[1]
    store_test_key(home, port)
    r = run_script(home, port, args=["--copilot", "--no-aliases", "--aliases"])
    assert r.returncode == 0, r.stderr
    _, models = copilot_lumen(json.loads(copilot_file(home).read_text()))
    assert set(models) == {"gpt-demo", "gpt-alias"}
    assert models["gpt-alias"]["name"].endswith("(alias of gpt-demo)")


def test_copilot_sticky_with_no_opencode(home, lumen_server):
    port = lumen_server.server_address[1]
    store_test_key(home, port)
    path = write_copilot(home, f"http://127.0.0.1:{port}/v1", "sk_stored_key_000")
    oc = home / ".config" / "opencode" / "opencode.json"
    before = oc.read_bytes()
    r = run_script(home, port, args=["--no-opencode"])
    assert r.returncode == 0, r.stderr
    _, models = copilot_lumen(json.loads(path.read_text()))
    assert set(models) == {"gpt-demo", "gpt-alias"}
    assert oc.read_bytes() == before
    assert b"LUMEN_API_KEY=" not in r.stdout


def test_copilot_flag_with_no_opencode_writes_only_copilot(home, lumen_server):
    port = lumen_server.server_address[1]
    store_test_key(home, port)
    oc = home / ".config" / "opencode" / "opencode.json"
    before = oc.read_bytes()
    r = run_script(home, port, args=["--copilot", "--no-opencode"])
    assert r.returncode == 0, r.stderr
    assert copilot_file(home).exists()
    assert oc.read_bytes() == before
    assert b"LUMEN_API_KEY=" not in r.stdout


def test_no_opencode_without_copilot_provider_only_prints_key(home, lumen_server):
    port = lumen_server.server_address[1]
    store_test_key(home, port)
    # A providers.json without a lumen provider is not sticky.
    path = copilot_file(home)
    path.parent.mkdir()
    path.write_text(json.dumps({"providers": [{"name": "mine"}], "models": []}))
    before = path.read_bytes()
    r = run_script(home, port, args=["--no-opencode"])
    assert r.returncode == 0, r.stderr
    assert b"LUMEN_API_KEY=sk_stored_key_000" in r.stdout
    assert path.read_bytes() == before
    assert not lumen_server.hits


@pytest.mark.parametrize("args", [["--no-copilot"], ["--no-copilot", "--no-opencode"]])
def test_no_copilot_leaves_sticky_file_unchanged(home, lumen_server, args):
    port = lumen_server.server_address[1]
    store_test_key(home, port)
    path = write_copilot(home, f"{SERVER_A}/v1", KEY_A)
    path.chmod(0o644)
    before = path.read_bytes()
    r = run_script(home, port, args=args)
    assert r.returncode == 0, r.stderr
    assert path.read_bytes() == before
    assert stat.S_IMODE(path.stat().st_mode) == 0o644


def test_copilot_explicit_server_switches_base_url_and_key(home, lumen_server):
    port = lumen_server.server_address[1]
    server_b = f"http://127.0.0.1:{port}"
    store_test_key(home, port)
    path = write_copilot(home, f"{SERVER_A}/v1", KEY_A)
    r = run_script(home, None, args=["-s", server_b, "--no-opencode"])
    assert r.returncode == 0, r.stderr
    provider, _ = copilot_lumen(json.loads(path.read_text()))
    assert provider["baseUrl"] == f"{server_b}/v1"
    assert provider["apiKey"] == "sk_stored_key_000"
    # The old key was never sent anywhere.
    assert lumen_server.auths == ["Bearer sk_stored_key_000"]


def test_copilot_401_leaves_file_untouched(home, lumen_server):
    port = lumen_server.server_address[1]
    store_test_key(home, port)
    path = write_copilot(home, f"http://127.0.0.1:{port}/v1", "sk_stored_key_000")
    before = path.read_bytes()
    lumen_server.models_status = 401
    r = run_script(home, port)
    assert r.returncode != 0
    assert "key expired or revoked" in r.stderr.decode()
    assert path.read_bytes() == before


def test_copilot_unparseable_file_rejected(home, lumen_server):
    port = lumen_server.server_address[1]
    store_test_key(home, port)
    path = copilot_file(home)
    path.parent.mkdir()
    path.write_text("not json")
    r = run_script(home, port, args=["--copilot", "--no-opencode"])
    assert r.returncode != 0
    assert b"cannot parse" in r.stderr
    assert path.read_text() == "not json"


def test_copilot_keeps_non_object_entries(home, lumen_server):
    """Entries that are not objects are not lumen's, so a rewrite keeps them
    in place in both arrays instead of dropping them."""
    port = lumen_server.server_address[1]
    store_test_key(home, port)
    path = copilot_file(home)
    path.parent.mkdir()
    path.write_text(json.dumps({
        "providers": ["keep-provider", None, {"name": "lumen", "apiKey": "sk_old_key_0000000"}, 3],
        "models": [7, "keep-model", [1], {"id": "old", "provider": "lumen"}],
    }))
    r = run_script(home, port, args=["--no-opencode"])
    assert r.returncode == 0, r.stderr
    cfg = json.loads(path.read_text())
    assert cfg["providers"][:3] == ["keep-provider", None, 3]
    assert cfg["providers"][3]["apiKey"] == "sk_stored_key_000"
    assert cfg["models"][:3] == [7, "keep-model", [1]]
    assert [m["id"] for m in cfg["models"][3:]] == ["gpt-demo", "gpt-alias"]
    assert b"- old" in r.stdout


@pytest.mark.parametrize("content", [
    {"providers": {"name": "lumen"}, "models": []},
    {"providers": [{"name": "lumen"}], "models": {"x": {"provider": "lumen"}}},
    {"providers": [{"name": "lumen"}], "models": "none"},
])
def test_copilot_unsupported_shape_left_untouched(home, lumen_server, content):
    port = lumen_server.server_address[1]
    store_test_key(home, port)
    path = copilot_file(home)
    path.parent.mkdir()
    path.write_text(json.dumps(content))
    path.chmod(0o644)
    before = path.read_bytes()
    r = run_script(home, port, args=["--copilot", "--no-opencode"])
    assert r.returncode != 0
    assert b"cannot parse" in r.stderr
    assert path.read_bytes() == before
    assert stat.S_IMODE(path.stat().st_mode) == 0o644


def test_copilot_limit_fields_when_partly_or_not_known(home, lumen_server, monkeypatch):
    """Output cap only: just maxOutputTokens. No limits at all: no limit
    fields (Copilot then uses its defaults)."""
    port = lumen_server.server_address[1]
    store_test_key(home, port)
    monkeypatch.setitem(MODELS, "data", [
        {"id": "out-only", "max_output_tokens": 800, "input_modalities": ["text"]},
        {"id": "no-limits", "input_modalities": ["text"]},
    ])
    r = run_script(home, port, args=["--copilot", "--no-opencode"])
    assert r.returncode == 0, r.stderr
    _, models = copilot_lumen(json.loads(copilot_file(home).read_text()))
    assert models["out-only"] == {
        "id": "out-only", "provider": "lumen", "name": "out-only via Lumen", "maxOutputTokens": 800,
        "capabilities": {"supports": {"vision": False, "toolCalls": False}}}
    assert models["no-limits"] == {
        "id": "no-limits", "provider": "lumen", "name": "no-limits via Lumen",
        "capabilities": {"supports": {"vision": False, "toolCalls": False}}}


def test_copilot_without_home_is_reported(lumen_server):
    port = lumen_server.server_address[1]
    r = run_script(None, port, args=["--copilot", "--no-opencode"],
                   env_extra={"LUMEN_API_KEY": "sk_stored_key_000"})
    assert r.returncode != 0
    assert b"--copilot needs $HOME or $COPILOT_HOME" in r.stderr
    assert not lumen_server.hits


@pytest.mark.parametrize("args", [["--embed-key"], ["--copilot"]])
def test_key_never_on_jq_command_line(home, lumen_server, tmp_path, args):
    """The key is read by jq from the environment, so it never shows in ps."""
    port = lumen_server.server_address[1]
    store_test_key(home, port)
    real_jq = shutil.which("jq")
    bindir = tmp_path / "jqbin"
    bindir.mkdir()
    log = tmp_path / "jq-argv"
    wrapper = bindir / "jq"
    wrapper.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" >> {log}\nexec {real_jq} "$@"\n')
    wrapper.chmod(0o755)
    r = run_script(home, port, args=args,
                   env_extra={"PATH": f"{bindir}:{NO_SLEEP_BIN}:/usr/local/bin:/usr/bin:/bin:/opt/homebrew/bin"})
    assert r.returncode == 0, r.stderr
    assert log.exists()
    assert "sk_stored_key_000" not in log.read_text()
    if args == ["--copilot"]:
        assert copilot_lumen(json.loads(copilot_file(home).read_text()))[0]["apiKey"] == "sk_stored_key_000"
    else:
        config = json.loads((home / ".config" / "opencode" / "opencode.json").read_text())
        assert config["provider"]["lumen"]["options"]["apiKey"] == "sk_stored_key_000"


# --- --project ----------------------------------------------------------------

PROJECT_UUID = "0b9e2c1e-6a4f-4f3e-9d63-0e1c3a7b5d21"


def key_projects(home):
    return home / ".config" / "lumen" / "key_projects.json"


def grant(key=TEST_KEY):
    return (200, {"access_token": key, "token_type": "Bearer", "approved_by": "a@b"})


@pytest.mark.parametrize("flag", ["--project", "-p"])
def test_project_sent_and_recorded(home, lumen_server, flag):
    port = lumen_server.server_address[1]
    lumen_server.token_queue = [grant()]
    r = run_script(home, port, args=["--no-opencode", flag, PROJECT_UUID])
    assert r.returncode == 0, r.stderr
    assert lumen_server.auth_forms[0]["project"] == [PROJECT_UUID]
    assert f"for project {PROJECT_UUID}:" in r.stdout.decode()
    assert json.loads(key_projects(home).read_text()) == {host_key(port): PROJECT_UUID}
    assert stat.S_IMODE(key_projects(home).stat().st_mode) == 0o600
    # keys.json keeps its {host: key} format.
    assert json.loads(keys_json(home).read_text()) == {host_key(port): TEST_KEY}
    assert not list(keys_json(home).parent.glob(".keys.tmp.*"))


def test_project_record_per_host_and_reused(home, lumen_server):
    port = lumen_server.server_address[1]
    server_b = ThreadingHTTPServer(("127.0.0.1", 0), FakeLumen)
    server_b.hits, server_b.auth_forms, server_b.auth_extra = {}, [], {}
    server_b.prefix, server_b.token_queue = "", [grant("sk_host_b_key_00000")]
    thread = threading.Thread(target=server_b.serve_forever, daemon=True)
    thread.start()
    try:
        port_b = server_b.server_address[1]
        lumen_server.token_queue = [grant()]
        r = run_script(home, port, args=["--no-opencode", "--project", "Team A"])
        assert r.returncode == 0, r.stderr
        r = run_script(home, port_b, args=["--no-opencode"])
        assert r.returncode == 0, r.stderr
        assert "project" not in server_b.auth_forms[0]
    finally:
        server_b.shutdown()
        server_b.server_close()
    assert json.loads(key_projects(home).read_text()) == {
        host_key(port): "Team A", host_key(port_b): ""}
    assert json.loads(keys_json(home).read_text()) == {
        host_key(port): TEST_KEY, host_key(port_b): "sk_host_b_key_00000"}
    r = run_script(home, port, args=["--no-opencode", "--project", "Team A"])
    assert r.returncode == 0, r.stderr
    assert f"LUMEN_API_KEY={TEST_KEY}" in r.stdout.decode()
    assert lumen_server.hits["/oauth/device_authorization"] == 1


@pytest.mark.parametrize("recorded", ["no file", "no entry", "other", "", "Mine"])
def test_project_requested_with_other_or_no_record_logs_in(home, lumen_server, recorded):
    """Only the exact project string recorded for the host is reused."""
    port = lumen_server.server_address[1]
    store_test_key(home, port)
    if recorded != "no file":
        key_projects(home).write_text(json.dumps({} if recorded == "no entry" else {host_key(port): recorded}))
    lumen_server.token_queue = [grant()]
    r = run_script(home, port, args=["--no-opencode", "--project", "mine"])
    assert r.returncode == 0, r.stderr
    assert lumen_server.auth_forms[0]["project"] == ["mine"]
    assert json.loads(keys_json(home).read_text())[host_key(port)] == TEST_KEY
    assert json.loads(key_projects(home).read_text())[host_key(port)] == "mine"


def test_project_requested_ignores_inherited_and_embedded_keys(home, lumen_server):
    port = lumen_server.server_address[1]
    base = f"http://127.0.0.1:{port}"
    write_config(home, base, "sk_embedded_key_000")
    lumen_server.token_queue = [grant()]
    r = run_script(home, port, args=["--project", "mine"],
                   env_extra={"LUMEN_API_KEY": "sk_from_env_00000"})
    assert r.returncode == 0, r.stderr
    assert lumen_server.hits["/oauth/device_authorization"] == 1
    assert lumen_options(home / ".config" / "opencode" / "opencode.json")["apiKey"] == TEST_KEY


def test_personal_run_after_project_login_logs_in_again(home, lumen_server):
    port = lumen_server.server_address[1]
    store_test_key(home, port)
    key_projects(home).write_text(json.dumps({host_key(port): "Team A"}))
    lumen_server.token_queue = [grant()]
    r = run_script(home, port, args=["--no-opencode"])
    assert r.returncode == 0, r.stderr
    assert "project" not in lumen_server.auth_forms[0]
    assert "for project" not in r.stdout.decode()
    assert json.loads(key_projects(home).read_text()) == {host_key(port): ""}
    assert json.loads(keys_json(home).read_text())[host_key(port)] == TEST_KEY


@pytest.mark.parametrize("record", [None, ""])
def test_personal_run_reuses_personal_or_unrecorded_key(home, lumen_server, record):
    port = lumen_server.server_address[1]
    store_test_key(home, port)
    if record is not None:
        key_projects(home).write_text(json.dumps({host_key(port): record}))
    r = run_script(home, port, args=["--no-opencode"])
    assert r.returncode == 0, r.stderr
    assert "sk_stored_key_000" in r.stdout.decode()
    assert "/oauth/device_authorization" not in lumen_server.hits


def test_access_denied_prints_description(home, lumen_server):
    port = lumen_server.server_address[1]
    reason = "the approving account is not a member of project 'x', or the project does not exist or is inactive"
    lumen_server.token_queue = [(400, {"error": "access_denied", "error_description": reason + "\u001b[31m"})]
    r = run_script(home, port, args=["--no-opencode", "--project", "x"])
    assert r.returncode != 0
    assert f"authorization denied: {reason}[31m".encode() in r.stderr
    assert b"\x1b" not in r.stderr
    assert not keys_json(home).exists()


def test_access_denied_without_description(home, lumen_server):
    port = lumen_server.server_address[1]
    lumen_server.token_queue = [(400, {"error": "access_denied"})]
    r = run_script(home, port, args=["--no-opencode"])
    assert r.returncode != 0
    assert r.stderr.decode().strip().endswith("authorization denied")


def test_help_lists_project(home, lumen_server):
    r = run_script(home, args=["--help"])
    assert r.returncode == 0
    assert b"-p, --project PROJECT" in r.stdout


def bearers(server):
    return [a.removeprefix("Bearer ") for a in server.auths]


def test_project_runs_with_inherited_personal_key_use_the_project_key(home, lumen_server):
    """The calling shell keeps its personal key exported; every --project run
    must still send the saved project key, not the inherited one."""
    port = lumen_server.server_address[1]
    env = {"LUMEN_API_KEY": "sk_personal_env_00"}
    lumen_server.token_queue = [grant()]
    for _ in range(2):
        r = run_script(home, port, args=["--project", "mine"], env_extra=env)
        assert r.returncode == 0, r.stderr
    assert lumen_server.hits["/oauth/device_authorization"] == 1
    assert bearers(lumen_server) == [TEST_KEY, TEST_KEY]
    assert not (home / ".config" / "lumen" / ".keys.lock").exists()


def test_personal_runs_with_inherited_project_key_use_the_personal_key(home, lumen_server):
    """The reverse switch: the shell still exports the project key after a
    personal login, and later personal runs must not send it."""
    port = lumen_server.server_address[1]
    keys = keys_json(home)
    keys.parent.mkdir(parents=True)
    keys.write_text(json.dumps({host_key(port): "sk_project_key_000"}))
    key_projects(home).write_text(json.dumps({host_key(port): "mine"}))
    env = {"LUMEN_API_KEY": "sk_project_key_000"}
    lumen_server.token_queue = [grant()]
    for _ in range(2):
        r = run_script(home, port, env_extra=env)
        assert r.returncode == 0, r.stderr
    assert lumen_server.hits["/oauth/device_authorization"] == 1
    assert "project" not in lumen_server.auth_forms[0]
    assert bearers(lumen_server) == [TEST_KEY, TEST_KEY]
    # Back to the project: the saved key is personal now, so a new login runs.
    lumen_server.token_queue = [grant("sk_project_key_111")]
    r = run_script(home, port, args=["--project", "mine"], env_extra=env)
    assert r.returncode == 0, r.stderr
    assert lumen_server.hits["/oauth/device_authorization"] == 2
    assert bearers(lumen_server)[-1] == "sk_project_key_111"


def test_project_names_differing_by_trailing_newline_are_distinct(home, lumen_server):
    port = lumen_server.server_address[1]
    lumen_server.token_queue = [grant(), grant("sk_second_key_0000")]
    for project in ("x\n", "x"):
        r = run_script(home, port, args=["--no-opencode", "--project", project])
        assert r.returncode == 0, r.stderr
    assert [f["project"] for f in lumen_server.auth_forms] == [["x\n"], ["x"]]
    assert json.loads(key_projects(home).read_text()) == {host_key(port): "x"}


@pytest.mark.parametrize("content", ['{"127.0.0.1:1": "a"', "[]", '{"h": 1}', ""])
@pytest.mark.parametrize("args", [[], ["--project", "mine"], ["--relogin"]])
def test_invalid_key_projects_stops_before_any_request(home, lumen_server, content, args):
    port = lumen_server.server_address[1]
    store_test_key(home, port)
    key_projects(home).write_text(content)
    r = run_script(home, port, args=args)
    assert r.returncode != 0
    assert b"cannot read" in r.stderr and b"key_projects.json" in r.stderr
    assert lumen_server.hits == {}
    assert json.loads(keys_json(home).read_text()) == {host_key(port): "sk_stored_key_000"}
    assert not (home / ".config" / "lumen" / ".keys.lock").exists()


def test_failed_record_write_saves_neither_file(home, lumen_server, tmp_path):
    """If key_projects.json cannot be written, keys.json keeps the old key, so
    the next personal run does not send the new project key."""
    port = lumen_server.server_address[1]
    store_test_key(home, port)
    key_projects(home).write_text("{}")
    real_jq = shutil.which("jq")
    bindir = tmp_path / "jqbin"
    bindir.mkdir()
    (bindir / "jq").write_text(
        "#!/bin/sh\n"
        'case "$*" in *key_projects.json*) case "$*" in *\'$v\'*) exit 5 ;; esac ;; esac\n'
        f'exec {real_jq} "$@"\n')
    (bindir / "jq").chmod(0o755)
    lumen_server.token_queue = [grant()]
    r = run_script(home, port, args=["--project", "mine"],
                   env_extra={"PATH": f"{bindir}:{NO_SLEEP_BIN}:/usr/local/bin:/usr/bin:/bin:/opt/homebrew/bin"})
    assert r.returncode != 0
    assert b"the new key was not saved" in r.stderr
    assert TEST_KEY.encode() not in r.stderr
    assert json.loads(keys_json(home).read_text()) == {host_key(port): "sk_stored_key_000"}
    assert json.loads(key_projects(home).read_text()) == {}
    lumen_dir = home / ".config" / "lumen"
    assert not list(lumen_dir.glob(".keys.tmp.*"))
    assert not (lumen_dir / ".keys.lock").exists()
    r = run_script(home, port)
    assert r.returncode == 0, r.stderr
    assert bearers(lumen_server) == ["sk_stored_key_000"]


def test_held_lock_stops_run(home, lumen_server):
    port = lumen_server.server_address[1]
    store_test_key(home, port)
    (home / ".config" / "lumen" / ".keys.lock").mkdir()
    r = run_script(home, port, args=["--project", "mine"])
    assert r.returncode != 0
    assert b".keys.lock is held by another lumen.sh run" in r.stderr
    assert lumen_server.hits == {}


def test_failed_second_rename_refuses_reuse_until_a_new_login(home, lumen_server, tmp_path):
    """keys.json is replaced but key_projects.json is not: the half-saved
    project key must never be sent as a personal key, and the next run logs
    in again and saves a consistent pair."""
    port = lumen_server.server_address[1]
    store_test_key(home, port)
    key_projects(home).write_text("{}")
    real_mv = shutil.which("mv")
    bindir = tmp_path / "mvbin"
    bindir.mkdir()
    (bindir / "mv").write_text(
        '#!/bin/sh\nfor last; do :; done\n'
        'case "$last" in *key_projects.json) exit 1 ;; esac\n'
        f'exec {real_mv} "$@"\n')
    (bindir / "mv").chmod(0o755)
    lumen_server.token_queue = [grant()]
    r = run_script(home, port, args=["--project", "mine"],
                   env_extra={"PATH": f"{bindir}:{NO_SLEEP_BIN}:/usr/local/bin:/usr/bin:/bin:/opt/homebrew/bin"})
    assert r.returncode != 0
    assert b"was not fully saved" in r.stderr
    lumen_dir = home / ".config" / "lumen"
    # The swap happened: keys.json holds the project key, the record is old.
    assert json.loads(keys_json(home).read_text()) == {host_key(port): TEST_KEY}
    assert json.loads(key_projects(home).read_text()) == {}
    assert (lumen_dir / ".keys.pending" / host_key(port)).exists()
    assert not (lumen_dir / ".keys.lock").exists()
    assert not list(lumen_dir.glob(".keys.tmp.*"))
    # Recovery: a plain run refuses the half-saved key and logs in again.
    lumen_server.token_queue = [grant("sk_personal_new_00")]
    r = run_script(home, port)
    assert r.returncode == 0, r.stderr
    assert b"did not finish saving" in r.stderr
    assert lumen_server.hits["/oauth/device_authorization"] == 2
    assert "project" not in lumen_server.auth_forms[1]
    assert bearers(lumen_server) == ["sk_personal_new_00"]
    assert not (lumen_dir / ".keys.pending" / host_key(port)).exists()
    assert json.loads(key_projects(home).read_text()) == {host_key(port): ""}
    # The repaired pair is reused as usual.
    r = run_script(home, port)
    assert r.returncode == 0, r.stderr
    assert lumen_server.hits["/oauth/device_authorization"] == 2
    assert bearers(lumen_server) == ["sk_personal_new_00", "sk_personal_new_00"]


def test_held_lock_message_is_safe_to_follow(home, lumen_server):
    """Removing a stale lock after a half-finished save still refuses reuse."""
    port = lumen_server.server_address[1]
    store_test_key(home, port)
    lumen_dir = home / ".config" / "lumen"
    (lumen_dir / ".keys.lock").mkdir()
    (lumen_dir / ".keys.pending").mkdir()
    (lumen_dir / ".keys.pending" / host_key(port)).write_text("")
    r = run_script(home, port)
    assert r.returncode != 0
    assert b"wait for it to finish" in r.stderr
    (lumen_dir / ".keys.lock").rmdir()
    lumen_server.token_queue = [grant()]
    r = run_script(home, port)
    assert r.returncode == 0, r.stderr
    assert bearers(lumen_server) == [TEST_KEY]


@pytest.mark.parametrize("content", ["", "\n  \n"])
def test_blank_keys_json_still_saves_the_key(home, lumen_server, content):
    port = lumen_server.server_address[1]
    keys = keys_json(home)
    keys.parent.mkdir(parents=True)
    keys.write_text(content)
    lumen_server.token_queue = [grant()]
    r = run_script(home, port, args=["--project", "mine"])
    assert r.returncode == 0, r.stderr
    assert json.loads(keys.read_text()) == {host_key(port): TEST_KEY}
    assert json.loads(key_projects(home).read_text()) == {host_key(port): "mine"}
    r = run_script(home, port, args=["--project", "mine"])
    assert r.returncode == 0, r.stderr
    assert lumen_server.hits["/oauth/device_authorization"] == 1
    assert bearers(lumen_server) == [TEST_KEY, TEST_KEY]


@pytest.mark.parametrize("content", ['{"a": ', "[]", '{} {}', '"x"'])
def test_invalid_keys_json_stops_before_any_request(home, lumen_server, content):
    port = lumen_server.server_address[1]
    keys = keys_json(home)
    keys.parent.mkdir(parents=True)
    keys.write_text(content)
    r = run_script(home, port, args=["--project", "mine"])
    assert r.returncode != 0
    assert b"cannot read" in r.stderr and b"keys.json" in r.stderr
    assert lumen_server.hits == {}
    assert keys.read_text() == content


def test_json_with_rejects_anything_but_one_object(tmp_path):
    """The staging helper never yields an empty or multi-document file."""
    with open(SCRIPT) as f:
        script = f.read()
    end = script.index("one_object() {")
    funcs = script[script.index("json_with() {"):script.index("\n", end) + 1]
    for content, ok in [("", True), ("{}", True), ('{"a":"b"}', True), ("{} {}", False), ("[]", False), ("{", False)]:
        f = tmp_path / "f.json"
        f.write_text(content)
        r = subprocess.run(["bash", "-c", funcs + 'json_with "$1" h v > "$2" && one_object "$2"', "_", str(f), str(tmp_path / "out")],
                           capture_output=True)
        assert (r.returncode == 0) == ok, (content, r.stderr)
        if ok:
            assert json.loads((tmp_path / "out").read_text())["h"] == "v"


def fail_key_projects_mv(tmp_path):
    """PATH whose mv fails only the rename onto key_projects.json."""
    real_mv = shutil.which("mv")
    bindir = tmp_path / "mvbin"
    bindir.mkdir(exist_ok=True)
    (bindir / "mv").write_text(
        '#!/bin/sh\nfor last; do :; done\n'
        'case "$last" in *key_projects.json) exit 1 ;; esac\n'
        f'exec {real_mv} "$@"\n')
    (bindir / "mv").chmod(0o755)
    return {"PATH": f"{bindir}:{NO_SLEEP_BIN}:/usr/local/bin:/usr/bin:/bin:/opt/homebrew/bin"}


def second_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeLumen)
    server.hits, server.auth_forms, server.auth_extra, server.auths = {}, [], {}, []
    server.prefix, server.token_queue, server.models_status = "", [], 200
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_save_on_other_host_keeps_damaged_host_pending(home, lumen_server, tmp_path):
    """A -> B -> A: a half-saved project key on A stays refused after a
    normal login on B clears only B's state; A then logs in afresh, sends
    only the new personal key, and B's pair stays valid."""
    port_a = lumen_server.server_address[1]
    server_b = second_server()
    try:
        port_b = server_b.server_address[1]
        store_test_key(home, port_a)
        key_projects(home).write_text("{}")
        pending = home / ".config" / "lumen" / ".keys.pending"
        # A: project login whose second rename fails.
        lumen_server.token_queue = [grant()]
        r = run_script(home, port_a, args=["--project", "mine"], env_extra=fail_key_projects_mv(tmp_path))
        assert r.returncode != 0
        assert json.loads(keys_json(home).read_text())[host_key(port_a)] == TEST_KEY
        assert (pending / host_key(port_a)).exists()
        # B: a normal login saves B's pair and leaves A's mark alone.
        server_b.token_queue = [grant("sk_host_b_key_00000")]
        r = run_script(home, port_b, args=["--no-opencode"])
        assert r.returncode == 0, r.stderr
        assert (pending / host_key(port_a)).exists()
        assert not (pending / host_key(port_b)).exists()
        # A again, personal: a fresh login, and only its key is sent.
        # (--opencode: B's --no-opencode was remembered in config.ini.)
        lumen_server.token_queue = [grant("sk_personal_new_00")]
        r = run_script(home, port_a, args=["--opencode"])
        assert r.returncode == 0, r.stderr
        assert lumen_server.hits["/oauth/device_authorization"] == 2
        assert "project" not in lumen_server.auth_forms[1]
        assert bearers(lumen_server) == ["sk_personal_new_00"]
        assert not (pending / host_key(port_a)).exists()
        assert json.loads(keys_json(home).read_text()) == {
            host_key(port_a): "sk_personal_new_00", host_key(port_b): "sk_host_b_key_00000"}
        assert json.loads(key_projects(home).read_text()) == {host_key(port_a): "", host_key(port_b): ""}
        # B's pair is still valid: reused with no further login.
        r = run_script(home, port_b, args=["--opencode", "-s", f"http://127.0.0.1:{port_b}"])
        assert r.returncode == 0, r.stderr
        assert server_b.hits["/oauth/device_authorization"] == 1
        assert [a.removeprefix("Bearer ") for a in server_b.auths] == ["sk_host_b_key_00000"]
    finally:
        server_b.shutdown()
        server_b.server_close()


def test_several_hosts_can_be_pending_at_once(home, lumen_server, tmp_path):
    port_a = lumen_server.server_address[1]
    server_b = second_server()
    try:
        port_b = server_b.server_address[1]
        key_projects(home).parent.mkdir(parents=True)
        key_projects(home).write_text("{}")
        env = fail_key_projects_mv(tmp_path)
        lumen_server.token_queue = [grant()]
        server_b.token_queue = [grant("sk_host_b_key_00000")]
        assert run_script(home, port_a, args=["--no-opencode", "--project", "p"], env_extra=env).returncode != 0
        assert run_script(home, port_b, args=["--no-opencode", "--project", "p"], env_extra=env).returncode != 0
        pending = home / ".config" / "lumen" / ".keys.pending"
        assert sorted(f.name for f in pending.iterdir()) == sorted([host_key(port_a), host_key(port_b)])
        # Repairing A clears only A.
        lumen_server.token_queue = [grant("sk_repaired_a_0000")]
        r = run_script(home, port_a, args=["--no-opencode", "--project", "p"])
        assert r.returncode == 0, r.stderr
        assert lumen_server.hits["/oauth/device_authorization"] == 2
        assert [f.name for f in pending.iterdir()] == [host_key(port_b)]
    finally:
        server_b.shutdown()
        server_b.server_close()

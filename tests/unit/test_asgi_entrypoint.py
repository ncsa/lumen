"""Guard against serving Lumen without its ASGI bridge.

`asgi.py` is the only place `DisconnectAwareWSGIMiddleware` is installed, and that
bridge is the sole source of the `lumen.t0_monotonic` / `lumen.started_at` /
`lumen.send_blocked` environ marks. Serve the bare Flask app instead — which is what
`uvicorn run:app --interface wsgi` does, since uvicorn then wraps it in its own
deprecated `_WSGIMiddleware` — and four things break silently at once:

* `request_logs.queue_wait`, `preflight`, `started_at` and `send_blocked` all store
  NULL, so the one number that separates "we are under-provisioned" from "the model
  is slow" is unavailable;
* client disconnects are never detected, so an abandoned request keeps generating
  upstream and keeps its worker thread;
* `LUMEN_WSGI_SEND_TIMEOUT` is not enforced, so a half-open socket pins a thread;
* the thread-pool size is uvicorn's hard-coded 10 per process, ignoring
  `LUMEN_WSGI_WORKERS`.

This is not hypothetical: `loadtesting/run_loadtest.sh` predated `asgi.py` and was
never revisited when the bridge landed, so a 500-user load test measured a 40-slot
ceiling (4 processes x uvicorn's 10 threads) and recorded NULL for every queue
column. See lumen/services/wsgi_disconnect.py.
"""
import importlib
import logging
import os
import re
import runpy
import subprocess
import sys
from pathlib import Path

import dotenv
import pytest
from flask import Flask

import lumen
from lumen import entrypoint
from lumen.services import db_pool, wsgi_disconnect

REPO = Path(__file__).resolve().parents[2]

#: Files that invoke or document a server command. Kept explicit rather than
#: globbed so a new deployment surface has to be added here deliberately.
_SERVING_FILES = (
    "lumen/entrypoint.py",
    "Dockerfile",
    "docker-compose.yml",
    "docker-compose.override.yml",
    "loadtesting/run_loadtest.sh",
    "loadtesting/README.md",
    "chart/templates/deployment.yaml",
    "README.md",
)

#: `--interface wsgi` makes uvicorn wrap the app in its own WSGI adapter, which is
#: mutually exclusive with the bridge no matter which module is served.
_INTERFACE_FLAG = re.compile(r"--interface[=\s]+wsgi")

#: A server pointed at `run:app`, whose `app` is the bare Flask object. Note
#: `flask --app run db upgrade` and the `lumen` console script legitimately import
#: run.py -- only handing it to a server is the bug, hence _SERVER_BINARY below.
_BARE_APP = re.compile(r"\brun:app\b")

_SERVER_BINARY = re.compile(r"\b(uvicorn|gunicorn|hypercorn)\b")


def _logical_lines(rel: str, text: str):
    """Yield (first_lineno, joined_text) for each shell/YAML *logical* line.

    Two things this has to get right, both of which a naive per-line scan gets
    wrong in opposite directions:

    * A server invocation is routinely split across backslash continuations -- the
      original `--interface wsgi` bug lived on a continuation line with no
      `uvicorn` token on it. Continuations are joined so the flag and the binary
      land in the same logical line.
    * Comments and prose *explaining* the ban must not trip it (this file's own
      docstring, and the warnings in run_loadtest.sh and the READMEs). Comments are
      stripped, and in Markdown only fenced code blocks are considered at all.
    """
    is_markdown = rel.endswith(".md")
    in_fence = False
    pending, start = "", None

    for lineno, raw in enumerate(text.splitlines(), start=1):
        if is_markdown:
            if raw.lstrip().startswith("```"):
                in_fence = not in_fence
                continue
            if not in_fence:
                continue
        else:
            # Strip whole-line and trailing comments; a '#' inside the commands we
            # care about only ever starts a comment in these files.
            raw = raw.split("#", 1)[0]

        stripped = raw.rstrip()
        if stripped.endswith("\\"):
            pending += stripped[:-1] + " "
            start = start or lineno
            continue

        pending += stripped
        if pending.strip():
            yield (start or lineno), pending.strip()
        pending, start = "", None

    if pending.strip():
        yield (start or 0), pending.strip()


def _serving_invocations():
    """Every logical line in a shipped file that actually runs an ASGI/WSGI server."""
    for rel in _SERVING_FILES:
        path = REPO / rel
        if not path.exists():
            continue
        for lineno, line in _logical_lines(rel, path.read_text()):
            if _SERVER_BINARY.search(line):
                yield rel, lineno, line


def test_no_uvicorn_interface_wsgi_flag():
    offenders = [
        f"{rel}:{lineno}: {line}"
        for rel, lineno, line in _serving_invocations()
        if _INTERFACE_FLAG.search(line)
    ]
    assert not offenders, (
        "`--interface wsgi` bypasses DisconnectAwareWSGIMiddleware entirely. Serve "
        "`asgi:app` with no --interface flag.\n" + "\n".join(offenders)
    )


def test_no_server_serves_the_bare_flask_app():
    offenders = [
        f"{rel}:{lineno}: {line}"
        for rel, lineno, line in _serving_invocations()
        if _BARE_APP.search(line)
    ]
    assert not offenders, (
        "`run:app` is the bare Flask WSGI app, so serving it skips the ASGI bridge "
        "and every timing mark it publishes. Serve `asgi:app` instead.\n"
        + "\n".join(offenders)
    )


def test_the_guard_detects_the_original_regression():
    """The guard must catch the exact shape of the bug it exists to prevent.

    A guard that has never been observed to fail is not known to work, and this one
    has a real failure mode: the offending flag sat on a backslash continuation with
    no `uvicorn` token of its own.
    """
    regressed = (
        'CONFIG_YAML="$CONFIG_YAML" uv run uvicorn run:app \\\n'
        '    --host "$LUMEN_HOST" --port "$LUMEN_PORT" \\\n'
        '    --workers "$WORKERS" --interface wsgi \\\n'
        "    --log-level warning &\n"
    )
    joined = [line for _, line in _logical_lines("run_loadtest.sh", regressed)]
    assert len(joined) == 1, f"continuations were not joined: {joined}"
    assert _SERVER_BINARY.search(joined[0])
    assert _INTERFACE_FLAG.search(joined[0])
    assert _BARE_APP.search(joined[0])


def test_prose_explaining_the_ban_is_not_flagged():
    """Comments and non-fenced Markdown must not trip the guard."""
    shell_comment = "# Serve asgi:app, NOT run:app --interface wsgi. asgi.py installs the bridge.\n"
    assert not list(_logical_lines("run_loadtest.sh", shell_comment))

    prose = "Serve `asgi:app`, never `uvicorn run:app --interface wsgi`, because reasons.\n"
    assert not list(_logical_lines("README.md", prose))


def test_asgi_module_installs_the_bridge():
    """The positive half: asgi.py must actually wrap the app, not just exist."""
    source = (REPO / "asgi.py").read_text()
    assert "DisconnectAwareWSGIMiddleware" in source
    # The thread-pool size must stay operator-controllable rather than hard-coded.
    assert "resolve_wsgi_workers" in source


@pytest.fixture
def import_asgi(monkeypatch):
    """Import asgi.py against a stub app, returning (module, workers the bridge got)."""
    flask_app = Flask("asgi")
    flask_app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {"pool_size": 60, "max_overflow": 20}
    flask_app.logger.setLevel(logging.INFO)
    bridge_workers = []

    def fake_bridge(app, *, workers, **kwargs):
        bridge_workers.append(workers)
        return app

    monkeypatch.setattr(dotenv, "load_dotenv", lambda *a, **k: None)
    monkeypatch.setattr(lumen, "create_app", lambda: flask_app)
    monkeypatch.setattr(wsgi_disconnect, "DisconnectAwareWSGIMiddleware", fake_bridge)
    monkeypatch.setattr(db_pool, "_warned_invalid_wsgi_workers", False)
    monkeypatch.delitem(sys.modules, "asgi", raising=False)

    def _import():
        module = importlib.import_module("asgi")
        return module, bridge_workers

    yield _import
    sys.modules.pop("asgi", None)


@pytest.mark.parametrize(
    ("setting", "workers", "shown"),
    [(None, 160, "unset"), ("auto", 160, "auto"), ("32", 32, "32")],
)
def test_asgi_logs_resolved_thread_pool_once(import_asgi, monkeypatch, caplog, setting, workers, shown):
    """asgi.py logs the resolved count once at startup, and hands the bridge that count."""
    if setting is None:
        monkeypatch.delenv("LUMEN_WSGI_WORKERS", raising=False)
    else:
        monkeypatch.setenv("LUMEN_WSGI_WORKERS", setting)

    with caplog.at_level(logging.INFO):
        module, bridge_workers = import_asgi()

    records = [r for r in caplog.records if "WSGI thread pool" in r.getMessage()]
    assert len(records) == 1
    assert records[0].getMessage() == f"WSGI thread pool: workers={workers} (LUMEN_WSGI_WORKERS={shown})"
    assert bridge_workers == [workers]
    assert module.wsgi_workers == workers


# --------------------------------------------------------------------------- #
# lumen/entrypoint.py modes, with os.execvp and the gate's subprocess stubbed. #
# --------------------------------------------------------------------------- #


class _Exec(Exception):
    """Raised by the os.execvp stub: a real exec never returns either."""


@pytest.fixture
def run_entrypoint(monkeypatch):
    """Run the image entrypoint with ``args``; returns the calls it made.

    Each call is ``(argv, PGCONNECT_TIMEOUT it ran with)``. ``gate_exit`` is the
    wait-for-migrations gate's exit status. Returns ``(exit status, calls)``, where
    the exit status is None when the entrypoint exec'd its last call.
    """
    def _run(*args, gate_exit=0, **env):
        monkeypatch.delenv("PGCONNECT_TIMEOUT", raising=False)
        monkeypatch.delenv("PROMETHEUS_MULTIPROC_DIR", raising=False)
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        calls = []

        def fake_execvp(file, argv):
            assert file == argv[0]
            calls.append((argv, os.environ.get("PGCONNECT_TIMEOUT", "unset")))
            raise _Exec

        def fake_run(argv, env):
            calls.append((argv, env.get("PGCONNECT_TIMEOUT", "unset")))
            return subprocess.CompletedProcess(argv, gate_exit)

        monkeypatch.setattr(entrypoint.os, "execvp", fake_execvp)
        monkeypatch.setattr(entrypoint.subprocess, "run", fake_run)
        try:
            entrypoint.main(list(args))
        except _Exec:
            return None, calls
        except SystemExit as exc:
            return exc.code, calls
        raise AssertionError("the entrypoint returned without exec or exit")

    return _run


_GATE = ["flask", "--app", "run", "wait-for-migrations"]
_SERVE = ["uvicorn", "asgi:app", "--host", "0.0.0.0", "--port", "5001"]


def test_entrypoint_upgrade_runs_only_flask_upgrade(run_entrypoint):
    status, calls = run_entrypoint("upgrade")
    assert status is None
    assert calls == [(["flask", "--app", "run", "upgrade"], "10")]


def test_entrypoint_wait_for_migrations_runs_only_the_gate(run_entrypoint):
    """The gate mode is exec'd, so its exit status reaches the container."""
    status, calls = run_entrypoint("wait-for-migrations", "--timeout", "30")
    assert status is None
    assert calls == [([*_GATE, "--timeout", "30"], "10")]


def test_entrypoint_one_shot_modes_keep_an_operator_connect_timeout(run_entrypoint):
    _, calls = run_entrypoint("upgrade", PGCONNECT_TIMEOUT="45")
    assert calls == [(["flask", "--app", "run", "upgrade"], "45")]
    _, calls = run_entrypoint("wait-for-migrations", PGCONNECT_TIMEOUT="45")
    assert calls == [(_GATE, "45")]


def test_entrypoint_empty_connect_timeout_counts_as_unset(run_entrypoint):
    _, calls = run_entrypoint("upgrade", PGCONNECT_TIMEOUT="")
    assert calls == [(["flask", "--app", "run", "upgrade"], "10")]


def test_entrypoint_default_mode_gates_then_serves_with_workers(run_entrypoint):
    """Serving never migrates: it waits at the gate, then hands --workers to uvicorn."""
    status, calls = run_entrypoint("--workers", "4")
    assert status is None
    assert calls == [(_GATE, "10"), ([*_SERVE, "--workers", "4"], "unset")]
    assert not any("upgrade" in argv for argv, _ in calls)


@pytest.mark.parametrize("args", [(), ("",)])
def test_entrypoint_no_argument_serves(run_entrypoint, args):
    """An explicit empty argument serves too, and never reaches uvicorn, which rejects it."""
    status, calls = run_entrypoint(*args)
    assert status is None
    assert calls == [(_GATE, "10"), (_SERVE, "unset")]


def test_entrypoint_empty_first_argument_keeps_later_options(run_entrypoint):
    status, calls = run_entrypoint("", "--workers", "4")
    assert status is None
    assert calls == [(_GATE, "10"), ([*_SERVE, "--workers", "4"], "unset")]


def test_entrypoint_default_mode_keeps_an_operator_connect_timeout(run_entrypoint):
    _, calls = run_entrypoint(PGCONNECT_TIMEOUT="45")
    assert calls == [(_GATE, "45"), (_SERVE, "45")]


@pytest.mark.parametrize("gate_exit, status", [(1, 1), (-15, 143)])
def test_entrypoint_default_mode_does_not_serve_when_the_gate_fails(run_entrypoint, gate_exit, status):
    """A database migrated by a newer image fails the gate; the container must exit."""
    got, calls = run_entrypoint("--workers", "4", gate_exit=gate_exit)
    assert got == status
    assert calls == [(_GATE, "10")]


def test_entrypoint_default_mode_clears_stale_multiproc_files(run_entrypoint, tmp_path):
    (tmp_path / "counter_1.db").write_text("")
    (tmp_path / "gauge_2.db").write_text("")
    (tmp_path / "keep.txt").write_text("")
    _, calls = run_entrypoint(PROMETHEUS_MULTIPROC_DIR=str(tmp_path))
    assert calls[-1] == (_SERVE, "unset")
    assert sorted(p.name for p in tmp_path.iterdir()) == ["keep.txt"]


def test_entrypoint_multiproc_dir_path_is_not_a_pattern(run_entrypoint, tmp_path):
    """`metrics[1]` must clean only itself, never a sibling `metrics1` it matches as a glob."""
    configured, sibling = tmp_path / "metrics[1]", tmp_path / "metrics1"
    for directory in (configured, sibling):
        directory.mkdir()
        (directory / "counter.db").write_text("")
    _, calls = run_entrypoint(PROMETHEUS_MULTIPROC_DIR=str(configured))
    assert calls[-1] == (_SERVE, "unset")
    assert list(configured.iterdir()) == []
    assert [p.name for p in sibling.iterdir()] == ["counter.db"]


def test_entrypoint_default_mode_tolerates_a_missing_multiproc_dir(run_entrypoint, tmp_path):
    _, calls = run_entrypoint(PROMETHEUS_MULTIPROC_DIR=str(tmp_path / "missing"))
    assert calls == [(_GATE, "10"), (_SERVE, "unset")]


def test_entrypoint_multiproc_files_survive_a_failed_gate(run_entrypoint, tmp_path):
    (tmp_path / "counter_1.db").write_text("")
    run_entrypoint(PROMETHEUS_MULTIPROC_DIR=str(tmp_path), gate_exit=1)
    assert (tmp_path / "counter_1.db").exists()


def test_entrypoint_has_no_shell_mode(run_entrypoint):
    """The `bash` mode is gone (published images have no shell): `bash` is just an
    unknown flask command, which flask rejects, never a shell."""
    status, calls = run_entrypoint("bash")
    assert status is None
    assert calls == [(["flask", "--app", "run", "bash"], "10")]


@pytest.mark.parametrize(
    "args",
    [("check-stats", "--fix"), ("erase-entity", "42", "--yes"), ("db", "current")],
)
def test_entrypoint_runs_any_flask_command(run_entrypoint, args):
    status, calls = run_entrypoint(*args)
    assert status is None
    assert calls == [(["flask", "--app", "run", *args], "10")]


def test_entrypoint_command_keeps_an_operator_connect_timeout(run_entrypoint):
    _, calls = run_entrypoint("check-stats", PGCONNECT_TIMEOUT="45")
    assert calls == [(["flask", "--app", "run", "check-stats"], "45")]


def test_entrypoint_runs_as_a_module(monkeypatch):
    """`python -m lumen.entrypoint <args>` (the image ENTRYPOINT) reaches main()."""
    calls = []

    def fake_execvp(file, argv):
        calls.append(argv)
        raise _Exec

    monkeypatch.delenv("PGCONNECT_TIMEOUT", raising=False)
    monkeypatch.setattr(sys, "argv", ["entrypoint", "check-aggregate"])
    monkeypatch.setattr(os, "execvp", fake_execvp)
    # runpy re-executes the module as __main__; a cached copy would make it warn.
    monkeypatch.delitem(sys.modules, "lumen.entrypoint")
    with pytest.raises(_Exec):
        runpy.run_module("lumen.entrypoint", run_name="__main__")
    assert calls == [["flask", "--app", "run", "check-aggregate"]]


def test_dockerfile_uses_the_python_entrypoint():
    dockerfile = (REPO / "Dockerfile").read_text()
    assert 'ENTRYPOINT ["python", "-m", "lumen.entrypoint"]' in dockerfile


def test_dockerfile_runs_as_uid_gid_65532():
    """The runtime stage runs as the numeric `nonroot` identity of Docker Hardened
    Images, with no passwd entry and no leftover UID 1000. `docker inspect
    --format '{{.Config.User}}'` reports the final `USER` line."""
    dockerfile = (REPO / "Dockerfile").read_text()
    # Comments may name 1000 as the documented `--user 1000:1000` escape hatch.
    instructions = "\n".join(
        line for line in dockerfile.splitlines() if not line.lstrip().startswith("#")
    )
    runtime = instructions.rsplit("\nFROM ", 1)[1]
    (user,) = re.findall(r"^USER\s+(\S+)\s*$", runtime, re.MULTILINE)
    assert user == "65532:65532"
    assert "COPY --from=builder --chown=65532:65532 /app /app" in runtime
    assert re.search(r"^\s*HOME=/tmp\b", runtime, re.MULTILINE)
    assert "useradd" not in instructions
    assert not re.search(r"(?<!\d)1000(?!\d)", instructions)


def test_dockerfile_bases_are_build_args_with_slim_defaults():
    """Local builds default to python:<ver>-slim; CI passes the hardened pair. The
    runtime stage has no RUN (the hardened runtime image has no shell) and the
    builder never lets uv download its own Python, so the venv links to the base
    image's interpreter."""
    dockerfile = (REPO / "Dockerfile").read_text()
    instructions = "\n".join(
        line for line in dockerfile.splitlines() if not line.lstrip().startswith("#")
    )
    defaults = dict(re.findall(r"^ARG\s+(BUILD_BASE|RUNTIME_BASE)=(\S+)\s*$", instructions, re.MULTILINE))
    assert defaults == {"BUILD_BASE": "python:3.14-slim", "RUNTIME_BASE": "python:3.14-slim"}
    assert re.findall(r"^FROM\s+(.+?)\s*$", instructions, re.MULTILINE) == [
        "${BUILD_BASE} AS builder",
        "${RUNTIME_BASE}",
    ]
    builder, runtime = instructions.split("\nFROM ", 2)[1:]
    assert re.search(r"^\s*UV_PYTHON_DOWNLOADS=never\b", builder, re.MULTILINE)
    assert not re.search(r"^RUN\b", runtime, re.MULTILINE)

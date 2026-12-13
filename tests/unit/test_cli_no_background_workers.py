"""Background workers must not start when a CLI command loads the app.

Every `flask` command runs create_app() to get the config and db binding, but
those processes never serve requests. For `flask db upgrade` it is actively
harmful: the workers query the database with the current models while the
schema is still on the previous revision, so a migration that adds a column
races a burst of "column ... does not exist" tracebacks.

`flask run` is the one command that does serve, so it keeps its workers.
"""
import subprocess
import sys
import textwrap
from pathlib import Path

import click
import pytest

from lumen import _loaded_by_non_serving_cli

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_simulated_contexts_carry_an_info_name():
    """click.Context defaults info_name to None, which would make the
    simulated-context tests below vacuous."""
    with click.Context(click.Command("upgrade"), info_name="upgrade") as ctx:
        assert ctx.info_name == "upgrade"


def test_no_click_context_is_a_serving_process():
    """`uv run lumen` and the tests import the app with no click context."""
    assert _loaded_by_non_serving_cli() is False


def test_uvicorn_launch_is_a_serving_process(monkeypatch):
    """uvicorn's console script is itself a click command, so asgi.py's
    create_app() runs inside a live click context named "uvicorn". Only
    Flask's CLI sets FLASK_RUN_FROM_CLI, so without it the context must be
    ignored — otherwise every production replica silently loses its
    background workers (confirmed empirically under `uvicorn asgi:app`)."""
    monkeypatch.delenv("FLASK_RUN_FROM_CLI", raising=False)
    with click.Context(click.Command("uvicorn"), info_name="uvicorn"):
        assert _loaded_by_non_serving_cli() is False


@pytest.mark.parametrize("command", ["upgrade", "db", "init-db", "reassign-model", "erase-entity", "routes", "shell", "wait-for-migrations"])
def test_cli_commands_are_non_serving(command, monkeypatch):
    monkeypatch.setenv("FLASK_RUN_FROM_CLI", "true")
    with click.Context(click.Command(command), info_name=command):
        assert _loaded_by_non_serving_cli() is True


def test_flask_run_keeps_its_workers(monkeypatch):
    """`flask run` serves requests, so it must not be caught by the guard."""
    monkeypatch.setenv("FLASK_RUN_FROM_CLI", "true")
    with click.Context(click.Command("run"), info_name="run"):
        assert _loaded_by_non_serving_cli() is False


def test_real_cli_invocation_starts_no_threads(tmp_path):
    """End to end through the actual flask CLI, not a simulated context.

    Guards the detection mechanism itself: the app module in this repo is named
    "run" ("flask --app run db upgrade"), so an argv-based check would see the
    word "run" and wrongly treat a migration as a serving process.
    """
    probe = tmp_path / "probe_app.py"
    probe.write_text(textwrap.dedent("""
        import threading, time, click
        from lumen import create_app

        @click.command("probe")
        def probe():
            time.sleep(0.4)
            live = [t for t in threading.enumerate() if t is not threading.main_thread()]
            click.echo(f"THREADS={len(live)}")

        app = create_app()
        app.cli.add_command(probe)
    """))
    env = {
        "PATH": __import__("os").environ["PATH"],
        "HOME": __import__("os").environ.get("HOME", ""),
        "CONFIG_YAML": str(REPO_ROOT / "tests" / "fixtures" / "test_config.yaml"),
        "PYTHONPATH": f"{tmp_path}{__import__('os').pathsep}{REPO_ROOT}",
        # deliberately NOT setting BACKGROUND_WORKER: the guard must stand alone
    }
    result = subprocess.run(
        [sys.executable, "-m", "flask", "--app", "probe_app", "probe"],
        capture_output=True, text=True, timeout=120, cwd=tmp_path, env=env,
    )
    assert "THREADS=0" in result.stdout, (
        f"a flask CLI command started background threads.\n"
        f"stdout: {result.stdout}\nstderr: {result.stderr[-2000:]}"
    )


_EXPIRER_PROBE = textwrap.dedent("""
    import click
    import lumen.services.key_expiry as key_expiry

    started = []
    key_expiry.start_key_expirer = lambda app: started.append(app)

    from lumen import create_app

    @click.command("probe")
    def probe():
        click.echo(f"EXPIRER={len(started)}")

    app = create_app()
    app.cli.add_command(probe)
    if __name__ == "__main__":
        print(f"EXPIRER={len(started)}")
""")


def _run_expirer_probe(tmp_path, args):
    (tmp_path / "expirer_probe.py").write_text(_EXPIRER_PROBE)
    env = {
        "PATH": __import__("os").environ["PATH"],
        "HOME": __import__("os").environ.get("HOME", ""),
        "CONFIG_YAML": str(REPO_ROOT / "tests" / "fixtures" / "test_config.yaml"),
        "PYTHONPATH": f"{tmp_path}{__import__('os').pathsep}{REPO_ROOT}",
    }
    return subprocess.run(
        [sys.executable, *args], capture_output=True, text=True, timeout=120, cwd=tmp_path, env=env,
    )


def test_cli_invocation_does_not_start_key_expirer(tmp_path):
    result = _run_expirer_probe(tmp_path, ["-m", "flask", "--app", "expirer_probe", "probe"])
    assert "EXPIRER=0" in result.stdout, (
        f"a flask CLI command started the key expirer.\n"
        f"stdout: {result.stdout}\nstderr: {result.stderr[-2000:]}"
    )


def test_serving_process_starts_key_expirer(tmp_path):
    """Control for the test above: the same probe, loaded with no click context, starts it."""
    result = _run_expirer_probe(tmp_path, ["expirer_probe.py"])
    assert "EXPIRER=1" in result.stdout, (
        f"stdout: {result.stdout}\nstderr: {result.stderr[-2000:]}"
    )


_FOLD_PROBE = textwrap.dedent("""
    import click
    import lumen.services.stats_fold as stats_fold

    started = []
    stats_fold.start_fold_thread = lambda app: started.append(app)

    from lumen import create_app

    @click.command("probe")
    def probe():
        click.echo(f"FOLD={len(started)}")

    app = create_app()
    app.cli.add_command(probe)
    if __name__ == "__main__":
        print(f"FOLD={len(started)}")
""")


def _run_fold_probe(tmp_path, args, **extra_env):
    (tmp_path / "fold_probe.py").write_text(_FOLD_PROBE)
    env = {
        "PATH": __import__("os").environ["PATH"],
        "HOME": __import__("os").environ.get("HOME", ""),
        "CONFIG_YAML": str(REPO_ROOT / "tests" / "fixtures" / "test_config.yaml"),
        "PYTHONPATH": f"{tmp_path}{__import__('os').pathsep}{REPO_ROOT}",
        **extra_env,
    }
    return subprocess.run(
        [sys.executable, *args], capture_output=True, text=True, timeout=120, cwd=tmp_path, env=env,
    )


def test_cli_invocation_does_not_start_stats_fold(tmp_path):
    result = _run_fold_probe(tmp_path, ["-m", "flask", "--app", "fold_probe", "probe"])
    assert "FOLD=0" in result.stdout, (
        f"a flask CLI command started the stats fold thread.\n"
        f"stdout: {result.stdout}\nstderr: {result.stderr[-2000:]}"
    )


def test_serving_process_starts_stats_fold(tmp_path):
    """Control for the test above: the same probe, loaded with no click context, starts it."""
    result = _run_fold_probe(tmp_path, ["fold_probe.py"])
    assert "FOLD=1" in result.stdout, (
        f"stdout: {result.stdout}\nstderr: {result.stderr[-2000:]}"
    )


def test_background_worker_false_does_not_start_stats_fold(tmp_path):
    """The test suite's switch: BACKGROUND_WORKER=false keeps the fold off."""
    result = _run_fold_probe(tmp_path, ["fold_probe.py"], BACKGROUND_WORKER="false")
    assert "FOLD=0" in result.stdout, (
        f"stdout: {result.stdout}\nstderr: {result.stderr[-2000:]}"
    )


_SCHED_PROBE = textwrap.dedent("""
    import click
    import lumen.services.scheduling_store as scheduling_store

    started = []
    scheduling_store.start_health_thread = lambda app: started.append(app)

    from lumen import create_app

    @click.command("probe")
    def probe():
        click.echo(f"SCHED={len(started)}")

    app = create_app()
    app.cli.add_command(probe)
    if __name__ == "__main__":
        print(f"SCHED={len(started)}")
""")


def _run_sched_probe(tmp_path, args, **extra_env):
    (tmp_path / "sched_probe.py").write_text(_SCHED_PROBE)
    env = {
        "PATH": __import__("os").environ["PATH"],
        "HOME": __import__("os").environ.get("HOME", ""),
        "CONFIG_YAML": str(REPO_ROOT / "tests" / "fixtures" / "test_config.yaml"),
        "PYTHONPATH": f"{tmp_path}{__import__('os').pathsep}{REPO_ROOT}",
        **extra_env,
    }
    return subprocess.run(
        [sys.executable, *args], capture_output=True, text=True, timeout=120, cwd=tmp_path, env=env,
    )


def test_cli_invocation_does_not_start_scheduling_health_thread(tmp_path):
    result = _run_sched_probe(tmp_path, ["-m", "flask", "--app", "sched_probe", "probe"])
    assert "SCHED=0" in result.stdout, (
        f"a flask CLI command started the scheduling store health thread.\n"
        f"stdout: {result.stdout}\nstderr: {result.stderr[-2000:]}"
    )


def test_serving_process_starts_scheduling_health_thread_even_without_background_workers(tmp_path):
    """Per process, like the metrics snapshot: BACKGROUND_WORKER=false must not hide the gauge."""
    result = _run_sched_probe(tmp_path, ["sched_probe.py"], BACKGROUND_WORKER="false")
    assert "SCHED=1" in result.stdout, (
        f"stdout: {result.stdout}\nstderr: {result.stderr[-2000:]}"
    )

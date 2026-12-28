import logging

import pytest
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import inspect

from monitor import cli
from monitor.cli import main
from monitor.db import make_engine
from monitor.migrate import alembic_config


def test_migrate_creates_schema(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'monitor.db'}"
    monkeypatch.setenv("MONITOR_DATABASE_URL", url)
    assert main(["--config", str(tmp_path / "missing.yaml"), "migrate"]) == 0
    engine = make_engine(url)
    assert {"daily_stats", "probes", "samples"} <= set(inspect(engine).get_table_names())
    engine.dispose()


def test_bad_config_exits_2(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("refresh: {timeout: 5m}\n")
    assert main(["--config", str(path), "migrate"]) == 2


@pytest.mark.parametrize("command", [["serve"], ["start"], ["collect", "--probe"], ["collect", "--price"]])
def test_commands_require_lumen_url(tmp_path, monkeypatch, caplog, command):
    monkeypatch.setenv("MONITOR_DATABASE_URL", f"sqlite:///{tmp_path / 'monitor.db'}")
    path = tmp_path / "config.yaml"
    path.write_text("timezone: UTC\n")
    with caplog.at_level(logging.ERROR, logger="monitor.cli"):
        assert main(["--config", str(path), *command]) == 2
    assert "lumen.url is required" in caplog.text
    assert not (tmp_path / "monitor.db").exists()


def test_start_migrates_to_head_then_serves(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'monitor.db'}"
    monkeypatch.setenv("MONITOR_DATABASE_URL", url)
    path = tmp_path / "config.yaml"
    path.write_text("lumen: {url: 'http://lumen.test'}\n")
    servers, heads = [], []

    def make_server(host, port, app, threaded):
        servers.append((host, port, threaded))
        return "server"

    def serve(scheduler, server):
        # The schema is at the package's head before the loops and the dashboard start.
        engine = make_engine(url)
        with engine.connect() as connection:
            heads.extend(MigrationContext.configure(connection).get_current_heads())
        engine.dispose()
        return True

    monkeypatch.setattr(cli, "make_server", make_server)
    monkeypatch.setattr(cli, "serve", serve)

    assert main(["--config", str(path), "start", "--host", "127.0.0.1", "--port", "5099"]) == 0
    assert servers == [("127.0.0.1", 5099, True)]
    assert heads and sorted(heads) == sorted(ScriptDirectory.from_config(alembic_config(url)).get_heads())


def test_collect_needs_a_collector(tmp_path, capsys):
    with pytest.raises(SystemExit) as exc:
        main(["--config", str(tmp_path / "missing.yaml"), "collect"])
    assert exc.value.code == 2
    assert "choose a collector" in capsys.readouterr().err

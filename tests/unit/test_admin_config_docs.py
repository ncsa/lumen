"""docs/admin/config.md hot-reload and restart tables agree with RESTART_REQUIRED."""
import re
from pathlib import Path

from lumen.services.config_watcher import RESTART_REQUIRED

CONFIG_MD = Path(__file__).resolve().parents[2] / "docs" / "admin" / "config.md"


def _table_keys(heading):
    """Dotted config keys named in the first column of the table under ``heading``.

    Shorthand like ``rate_limiting.chat`` / ``embedding`` is expanded with the
    parent of the previous dotted key in the same cell.
    """
    section = CONFIG_MD.read_text().split(f"## {heading}\n", 1)[1].split("\n## ", 1)[0]
    rows = []
    for line in section.splitlines():
        if not line.startswith("|") or set(line) <= {"|", "-", " "}:
            continue
        cell = line.split("|")[1]
        keys, parent = [], ""
        for token in re.findall(r"`([^`]+)`", cell):
            if "." in token:
                parent = token.rsplit(".", 1)[0]
                keys.append(token)
            else:
                keys.append(f"{parent}.{token}" if parent else token)
        rows.append(keys)
    assert rows[0] == [], "first row should be the header"
    return [k for row in rows[1:] for k in row]


def _overlaps(key, path):
    """True when ``key`` names ``path``, a part of it, or a section containing it."""
    parts = key.replace("[*]", "").split(".")
    n = min(len(parts), len(path))
    return tuple(parts[:n]) == tuple(path[:n])


def test_every_restart_required_key_is_in_the_restart_table():
    restart_keys = set(_table_keys("Changes That Require a Restart"))
    missing = [".".join(p) for p in RESTART_REQUIRED if ".".join(p) not in restart_keys]
    assert missing == []


def test_no_hot_reload_row_names_a_restart_required_key():
    hot_keys = _table_keys("Hot Reload")
    assert "app.announcement" in hot_keys  # the parser sees the table
    clashes = [(k, ".".join(p)) for k in hot_keys for p in RESTART_REQUIRED if _overlaps(k, p)]
    assert clashes == []

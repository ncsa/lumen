"""Sanity checks on the Alembic migration graph."""
import ast
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory


def _script_dir():
    cfg = Config("migrations/alembic.ini")
    cfg.set_main_option("script_location", "migrations")
    return ScriptDirectory.from_config(cfg)


def test_single_migration_head():
    heads = _script_dir().get_heads()
    assert len(heads) == 1, f"Expected 1 migration head, got {len(heads)}: {heads}"


def test_migration_revision_ids_are_unique():
    """Alembic silently keeps one of two files sharing a revision id; catch it here."""
    versions = Path(__file__).resolve().parents[2] / "migrations" / "versions"
    paths = sorted(versions.glob("*.py"))
    assert paths, f"no migrations found in {versions}"
    revisions = {}
    for path in paths:
        for node in ast.parse(path.read_text()).body:
            if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == "revision" for t in node.targets):
                revisions.setdefault(node.value.value, []).append(path.name)
    duplicates = {rev: files for rev, files in revisions.items() if len(files) > 1}
    assert not duplicates, f"Duplicate migration revision ids: {duplicates}"

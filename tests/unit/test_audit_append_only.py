"""Guard: audit_logs is append-only.

No app path may update or delete an audit row: the log is only worth something
if nothing can rewrite it. The single exception is lumen/services/erasure.py,
where erase-entity removes every trace of an erased user (see docs/dbschema.md,
"audit_logs"). This scans lumen/ for the ways a row could change and fails on
any of them outside that file.
"""
import re
from pathlib import Path

LUMEN_DIR = Path(__file__).resolve().parents[2] / "lumen"
ALLOWED = {LUMEN_DIR / "services" / "erasure.py"}

_PATTERNS = [
    # update(AuditLog) / delete(AuditLog), however they are spelled
    re.compile(r"\b(update|delete)\(\s*AuditLog\b"),
    # session.delete(audit_row) / session.delete(row) on an audit query
    re.compile(r"session\.delete\([^)]*audit", re.IGNORECASE),
    # AuditLog.message = ... (class-level assignment)
    re.compile(r"\bAuditLog\.\w+\s*=(?!=)"),
    # audit_row.message = ..., entry.audit.actor_entity_id = ...
    re.compile(r"\baudit\w*\.\w+\s*=(?!=)", re.IGNORECASE),
    # Query-level writes on an audit select
    re.compile(r"select\(\s*AuditLog\b.*\.(update|delete)\("),
]


def offenders(text, name="<text>"):
    """Lines of ``text`` that could change or delete an audit row."""
    found = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        code = line.split("#", 1)[0]
        if any(p.search(code) for p in _PATTERNS):
            found.append(f"{name}:{lineno}: {line.strip()}")
    return found


def test_audit_logs_is_append_only_outside_erasure():
    found = []
    for path in sorted(LUMEN_DIR.rglob("*.py")):
        if path not in ALLOWED:
            found += offenders(path.read_text(), str(path.relative_to(LUMEN_DIR.parent)))
    assert not found, (
        "audit_logs is append-only: only lumen/services/erasure.py may update or delete its rows. Found:\n"
        + "\n".join(found)
    )


def test_erasure_is_the_one_file_that_writes_to_existing_rows():
    """The exception is real (so the guard is not vacuous) and limited to one file."""
    assert ALLOWED == {LUMEN_DIR / "services" / "erasure.py"}
    assert offenders((LUMEN_DIR / "services" / "erasure.py").read_text())


def test_guard_catches_planted_writes():
    planted = [
        "db.session.execute(delete(AuditLog).where(AuditLog.id == 1))",
        "db.session.execute(update(AuditLog).values(message='x'))",
        "db.session.delete(audit_row)",
        "audit_row.message = 'rewritten'",
        "AuditLog.message = None",
        "db.session.execute(select(AuditLog).where(x)).delete()",
    ]
    for line in planted:
        assert offenders(line), line


def test_guard_ignores_reads_inserts_and_comments():
    clean = [
        "db.session.add(AuditLog(category='user', message='joined'))",
        "rows = db.session.execute(select(AuditLog).order_by(AuditLog.id)).scalars().all()",
        "if audit_row.message == 'joined':",
        "# never delete(AuditLog) outside erasure",
        "record_audit('user', 'joined', actor=entity, target=entity)",
    ]
    for line in clean:
        assert not offenders(line), line

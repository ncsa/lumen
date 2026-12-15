"""Guard: audit_logs is append-only.

No app path may update or delete an audit row: the log is only worth something
if nothing can rewrite it. The single exception is lumen/services/erasure.py,
where erase-entity removes every trace of an erased user (see docs/dbschema.md,
"audit_logs"). This parses every file in lumen/ and fails on any way a row could
change outside that file:

- ``update(AuditLog…)`` / ``delete(AuditLog…)`` statements, however they are
  wrapped across lines;
- ``.update(…)`` / ``.delete(…)`` on a query built from ``AuditLog``;
- for an ORM instance (any name bound from an expression that mentions
  ``AuditLog``, or from one of those names, e.g. ``row = db.session.get(AuditLog, 1)``
  or ``for row in rows``): assigning or deleting one of its attributes, ``setattr``
  on it, or ``session.delete`` / ``session.merge`` of it;
- assignment to a class attribute ``AuditLog.x``.

Inserting (``db.session.add(AuditLog(...))``) and reading are fine.
"""
import ast
from pathlib import Path

LUMEN_DIR = Path(__file__).resolve().parents[2] / "lumen"
ALLOWED = {LUMEN_DIR / "services" / "erasure.py"}
MODEL = "AuditLog"


def _names(node):
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}


def _target_names(target):
    return {n.id for n in ast.walk(target) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}


def _audit_names(tree):
    """Names bound, anywhere in the module, to something derived from AuditLog (to a fixed point)."""
    bindings = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)) and node.value is not None:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            bindings += [(t, node.value) for t in targets]
        elif isinstance(node, ast.NamedExpr):
            bindings.append((node.target, node.value))
        elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)):
            bindings.append((node.target, node.iter))
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            bindings += [(i.optional_vars, i.context_expr) for i in node.items if i.optional_vars]
    names = set()
    while True:
        known = names | {MODEL}
        grown = set(names)
        for target, value in bindings:
            if _names(value) & known:
                grown |= _target_names(target)
        if grown == names:
            return names
        names = grown


def _is_audit(node, audit):
    return bool(_names(node) & (audit | {MODEL}))


def offenders(source, name="<text>"):
    """``name:line: reason`` for every place in ``source`` that could change or delete an audit row."""
    tree = ast.parse(source)
    audit = _audit_names(tree)
    found = []

    def flag(node, reason):
        found.append(f"{name}:{node.lineno}: {reason}")

    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            fname = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None
            if fname in ("update", "delete") and node.args and _is_audit(node.args[0], audit):
                flag(node, f"{fname}() of an audit row")
            elif fname in ("update", "delete") and isinstance(func, ast.Attribute) \
                    and not node.args and _is_audit(func.value, audit):
                flag(node, f".{fname}() on an audit query")
            elif fname == "merge" and node.args and _is_audit(node.args[0], audit):
                flag(node, "session.merge() of an audit row")
            elif fname in ("setattr", "delattr") and node.args and _is_audit(node.args[0], audit):
                flag(node, f"{fname}() on an audit row")
        elif isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign, ast.Delete)):
            targets = node.targets if isinstance(node, (ast.Assign, ast.Delete)) else [node.target]
            for target in targets:
                for sub in ast.walk(target):
                    if isinstance(sub, (ast.Attribute, ast.Subscript)) and _is_audit(sub.value, audit):
                        flag(node, "write to an audit row's attribute")
    return sorted(set(found))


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


PLANTED = {
    "delete statement": "db.session.execute(delete(AuditLog).where(AuditLog.id == 1))",
    "update statement": "db.session.execute(update(AuditLog).values(message='x'))",
    "qualified delete": "db.session.execute(sa.delete(AuditLog))",
    "multiline delete": "db.session.execute(\n    delete(\n        AuditLog\n    ).where(AuditLog.id == 1)\n)",
    "table delete": "db.session.execute(AuditLog.__table__.delete())",
    "query delete": "db.session.execute(select(AuditLog).where(x)).delete()",
    "instance attribute": "row = db.session.get(AuditLog, 1)\nrow.message = 'edited'",
    "instance delete": "row = db.session.get(AuditLog, 1)\ndb.session.delete(row)",
    "instance merge": "row = AuditLog(message='x')\ndb.session.merge(row)",
    "loop variable": "rows = db.session.execute(select(AuditLog)).scalars()\nfor r in rows:\n    r.actor_entity_id = 2",
    "derived name": "q = select(AuditLog)\nrows = db.session.scalars(q).all()\nrows[0].message = 'x'",
    "augmented": "entry = db.session.get(AuditLog, 1)\nentry.message += '!'",
    "setattr": "entry = db.session.get(AuditLog, 1)\nsetattr(entry, 'message', 'x')",
    "attribute delete": "entry = db.session.get(AuditLog, 1)\ndel entry.message",
    "class attribute": "AuditLog.message = None",
}


def test_guard_catches_planted_writes():
    for label, source in PLANTED.items():
        assert offenders(source), label


CLEAN = {
    "insert": "db.session.add(AuditLog(category='user', message='joined'))",
    "read": "rows = db.session.execute(select(AuditLog).order_by(AuditLog.id)).scalars().all()\nn = len(rows)",
    "compare": "row = db.session.get(AuditLog, 1)\nok = row.message == 'joined'",
    "comment": "# never delete(AuditLog) outside erasure\nx = 1",
    "helper": "record_audit('user', 'joined', actor=entity, target=entity)",
    "other model": "user = db.session.get(Entity, 1)\nuser.name = 'x'\ndb.session.delete(user)",
}


def test_guard_ignores_reads_inserts_and_other_models():
    for label, source in CLEAN.items():
        assert not offenders(source), label

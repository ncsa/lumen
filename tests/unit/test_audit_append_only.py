"""Guard: audit_logs is append-only.

No app path may update or delete an audit row: the log is only worth something
if nothing can rewrite it. The single exception is lumen/services/erasure.py,
where erase-entity removes every trace of an erased user (see docs/dbschema.md,
"audit_logs"). This parses every file in lumen/ and fails on any way a row could
change outside that file:

- ``update(AuditLog…)`` / ``delete(AuditLog…)`` statements, however they are
  wrapped across lines;
- ``.update(…)`` / ``.delete(…)`` on a query built from ``AuditLog``, with or
  without arguments;
- for an ORM instance (any name bound, in the same function, from an expression
  that mentions ``AuditLog``, or from one of those names, e.g.
  ``row = db.session.get(AuditLog, 1)`` or ``for row in rows``): assigning or
  deleting one of its attributes, ``setattr`` on it, or ``session.delete`` /
  ``session.merge`` of it;
- assignment to a class attribute ``AuditLog.x``;
- raw SQL that runs ``DELETE FROM`` / ``UPDATE`` / ``TRUNCATE`` on ``audit_logs``.

``AuditLog`` counts under any name it is imported as (``import … AuditLog as AL``)
and as an attribute (``audit_log.AuditLog``).

Inserting (``db.session.add(AuditLog(...))``) and reading are fine.
"""
import ast
import re
from pathlib import Path

LUMEN_DIR = Path(__file__).resolve().parents[2] / "lumen"
ALLOWED = {LUMEN_DIR / "services" / "erasure.py"}
MODEL = "AuditLog"


# Raw SQL that rewrites audit rows; uppercase only, so prose in a docstring does not count.
RAW_WRITE = re.compile(r'\b(DELETE\s+FROM|UPDATE|TRUNCATE(\s+TABLE)?)\s+"?audit_logs\b')
SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)


def _model_aliases(tree):
    """The names AuditLog is known by in this module."""
    return {MODEL} | {a.asname for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)
                      for a in n.names if a.name == MODEL and a.asname}


def _names(node, models=frozenset({MODEL})):
    """Names in ``node``; ``x.AuditLog`` counts as AuditLog."""
    found = set()
    for n in ast.walk(node):
        if isinstance(n, ast.Name):
            found.add(n.id)
        elif isinstance(n, ast.Attribute) and n.attr in models:
            found.add(MODEL)
    return found


def _target_names(target):
    return {n.id for n in ast.walk(target) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}


def _own_nodes(scope):
    """The nodes of ``scope`` outside any function or class nested in it (those are scopes of their own)."""
    stack = list(ast.iter_child_nodes(scope))
    while stack:
        node = stack.pop()
        yield node
        if not isinstance(node, SCOPES):
            stack.extend(ast.iter_child_nodes(node))


def _audit_names(nodes, known):
    """Names bound in ``nodes`` to something derived from ``known`` names (to a fixed point)."""
    bindings = []
    for node in nodes:
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)) and node.value is not None:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            bindings += [(t, node.value) for t in targets]
        elif isinstance(node, ast.NamedExpr):
            bindings.append((node.target, node.value))
        elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)):
            bindings.append((node.target, node.iter))
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            bindings += [(i.optional_vars, i.context_expr) for i in node.items if i.optional_vars]
    names = set(known)
    while True:
        grown = set(names)
        for target, value in bindings:
            if _names(value) & names:
                grown |= _target_names(target)
        if grown == names:
            return names
        names = grown


def offenders(source, name="<text>"):
    """``name:line: reason`` for every place in ``source`` that could change or delete an audit row."""
    tree = ast.parse(source)
    models = _model_aliases(tree)
    found = []

    def flag(node, reason):
        found.append(f"{name}:{node.lineno}: {reason}")

    def is_audit(node, audit):
        return bool(_names(node, models) & audit)

    def check(node, audit):
        if isinstance(node, ast.Call):
            func = node.func
            fname = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None
            if fname in ("update", "delete") and node.args and is_audit(node.args[0], audit):
                flag(node, f"{fname}() of an audit row")
            elif fname in ("update", "delete") and isinstance(func, ast.Attribute) and is_audit(func.value, audit):
                flag(node, f".{fname}() on an audit query")
            elif fname == "merge" and node.args and is_audit(node.args[0], audit):
                flag(node, "session.merge() of an audit row")
            elif fname in ("setattr", "delattr") and node.args and is_audit(node.args[0], audit):
                flag(node, f"{fname}() on an audit row")
        elif isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign, ast.Delete)):
            targets = node.targets if isinstance(node, (ast.Assign, ast.Delete)) else [node.target]
            for target in targets:
                for sub in ast.walk(target):
                    if isinstance(sub, (ast.Attribute, ast.Subscript)) and is_audit(sub.value, audit):
                        flag(node, "write to an audit row's attribute")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and RAW_WRITE.search(node.value):
            flag(node, "raw SQL that rewrites audit_logs")

    def visit(scope, inherited):
        nodes = list(_own_nodes(scope))
        audit = _audit_names(nodes, inherited)
        for node in nodes:
            check(node, audit)
            if isinstance(node, SCOPES):
                visit(node, audit)

    visit(tree, models | {MODEL})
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
    "update statement": "db.session.execute(update(AuditLog).values(note='x'))",
    "qualified delete": "db.session.execute(sa.delete(AuditLog))",
    "multiline delete": "db.session.execute(\n    delete(\n        AuditLog\n    ).where(AuditLog.id == 1)\n)",
    "table delete": "db.session.execute(AuditLog.__table__.delete())",
    "query delete": "db.session.execute(select(AuditLog).where(x)).delete()",
    "instance attribute": "row = db.session.get(AuditLog, 1)\nrow.new_value = 'edited'",
    "instance delete": "row = db.session.get(AuditLog, 1)\ndb.session.delete(row)",
    "instance merge": "row = AuditLog(note='x')\ndb.session.merge(row)",
    "loop variable": "rows = db.session.execute(select(AuditLog)).scalars()\nfor r in rows:\n    r.actor_entity_id = 2",
    "derived name": "q = select(AuditLog)\nrows = db.session.scalars(q).all()\nrows[0].new_value = 'x'",
    "augmented": "entry = db.session.get(AuditLog, 1)\nentry.new_value += '!'",
    "setattr": "entry = db.session.get(AuditLog, 1)\nsetattr(entry, 'note', 'x')",
    "attribute delete": "entry = db.session.get(AuditLog, 1)\ndel entry.new_value",
    "class attribute": "AuditLog.new_value = None",
    "query update with values": "db.session.execute(select(AuditLog)).update({'note': 'x'})",
    "raw delete": "db.session.execute(text('DELETE FROM audit_logs WHERE id = 1'))",
    "raw update": "db.session.execute(text('UPDATE audit_logs SET note = NULL'))",
    "raw truncate": "db.session.execute(text('TRUNCATE TABLE audit_logs'))",
    "import alias": "from lumen.models.audit_log import AuditLog as AL\nrow = db.session.get(AL, 1)\nrow.note = 'x'",
    "module attribute": "row = db.session.get(audit_log.AuditLog, 1)\ndb.session.delete(row)",
    "inner function": "def f():\n    row = db.session.get(AuditLog, 1)\n    def g():\n        row.note = 'x'",
}


def test_guard_catches_planted_writes():
    for label, source in PLANTED.items():
        assert offenders(source), label


CLEAN = {
    "insert": "db.session.add(AuditLog(target='user', key='signup'))",
    "read": "rows = db.session.execute(select(AuditLog).order_by(AuditLog.id)).scalars().all()\nn = len(rows)",
    "compare": "row = db.session.get(AuditLog, 1)\nok = row.key == 'signup'",
    "comment": "# never delete(AuditLog) outside erasure\nx = 1",
    "helper": "record_audit('user', 'joined', actor=entity, target=entity)",
    "other model": "user = db.session.get(Entity, 1)\nuser.name = 'x'\ndb.session.delete(user)",
    "same name in another function": ("def a():\n    row = db.session.get(AuditLog, 1)\n    return row.key\n"
                                      "def b():\n    row = db.session.get(Entity, 1)\n    row.name = 'x'"),
    "dict update": "fields = {'key': 'x'}\nfields.update(note='y')\ndb.session.add(AuditLog(**fields))",
    "docstring prose": "def f():\n    \"\"\"Never update audit_logs rows outside erasure.\"\"\"",
}


def test_guard_ignores_reads_inserts_and_other_models():
    for label, source in CLEAN.items():
        assert not offenders(source), label

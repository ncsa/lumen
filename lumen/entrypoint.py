"""The Lumen image entrypoint: ``python -m lumen.entrypoint [args]``.

The first argument picks the mode:

* ``bash`` opens a shell, with no database wait.
* Any other first argument that is not an option runs that flask command, e.g.
  ``upgrade``, ``wait-for-migrations --timeout 30``, ``check-stats --fix`` or
  ``db current``.
* No arguments, or a leading option such as ``--workers N``, serves.

Every mode replaces this process (``os.execvp``), so the command's exit status and
signals reach the container directly.
"""
import glob
import os
import subprocess
import sys
from pathlib import Path

#: A database host that accepts connections but never answers must not hang a
#: command: bound every libpq connection attempt unless the operator already did.
DEFAULT_PGCONNECT_TIMEOUT = "10"


def _connect_timeout() -> str:
    # Like the shell's ${PGCONNECT_TIMEOUT:-10}: an empty value counts as unset.
    return os.environ.get("PGCONNECT_TIMEOUT") or DEFAULT_PGCONNECT_TIMEOUT


def main(argv: list[str]) -> None:
    if argv[:1] == ["bash"]:
        os.execvp("bash", ["bash"])

    if argv and argv[0] and not argv[0].startswith("-"):
        os.environ["PGCONNECT_TIMEOUT"] = _connect_timeout()
        os.execvp("flask", ["flask", "--app", "run", *argv])

    # Serve. Never migrates: the upgrade step (`upgrade` mode, the Compose
    # lumen-upgrade service or the Helm migration Job) does that. Wait until the
    # database is at the migration head this image expects; the connect timeout
    # covers the gate only.
    gate = subprocess.run(
        ["flask", "--app", "run", "wait-for-migrations"],
        env={**os.environ, "PGCONNECT_TIMEOUT": _connect_timeout()},
    )
    if gate.returncode != 0:
        # A gate killed by a signal reports -N; exit as a shell would, with 128+N.
        sys.exit(gate.returncode if gate.returncode > 0 else 128 - gate.returncode)

    multiproc_dir = os.environ.get("PROMETHEUS_MULTIPROC_DIR")
    if multiproc_dir and os.path.isdir(multiproc_dir):
        # root_dir keeps the directory path literal: only the basename is a pattern.
        for name in glob.glob("*.db", root_dir=multiproc_dir):
            Path(multiproc_dir, name).unlink(missing_ok=True)

    # The shell's unquoted $@ dropped empty arguments (`docker run <image> ""`);
    # uvicorn rejects them, so drop them too.
    options = [arg for arg in argv if arg]
    os.execvp("uvicorn", ["uvicorn", "asgi:app", "--host", "0.0.0.0", "--port", "5001", *options])


if __name__ == "__main__":
    main(sys.argv[1:])

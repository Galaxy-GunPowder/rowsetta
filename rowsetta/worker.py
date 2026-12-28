"""How one part of this app starts another, the same way from source and from the frozen exe.

Rowsetta is one process that serves a page (`gate.py`, then `viewer.py`) and spawns a child for
each long pass — a translation or an enrichment. The passes are children because a crash
in one must not take the server down and quitting the server must not corrupt a half-written file.
The server itself no longer is: there used to be a launcher window above it, and the window is
gone, so the thing the user double-clicks and the thing that answers requests are the same process.

Spawning them is where a frozen build differs from a source checkout, and the difference is easy
to get wrong: under PyInstaller `sys.executable` is *rowsetta.exe*, not python.exe, so the obvious
`[sys.executable, "-m", "rowsetta.columns", ...]` runs the launcher again — the exe
opens a second copy of itself instead of translating. The fix is that the exe re-invokes itself
with a `--worker` argument it recognises at startup, before any UI is built.

    worker.command("translate", "--file", path)
    # source: [python, "<abs path>/rowsetta/worker.py", "translate", "--file", path]
    # frozen: [rowsetta.exe, "--worker", "translate", "--file", path]

So callers never branch on `sys.frozen`; they ask for a command and get one that works.

THE SOURCE FORM NAMES A FILE, NOT A MODULE, and that is the second thing that was easy to get
wrong. It used to be `-m rowsetta.worker`, which asks the CHILD to resolve the name `rowsetta`
from its own `sys.path` — the parent's working directory plus whatever `PYTHONPATH` it happened to
inherit. Run the app from an IDE that injects its own content roots and that name can resolve to
something that is not this package at all: measured from PyCharm as

    ModuleNotFoundError: __path__ attribute not found on 'rowsetta'
                         while trying to find 'rowsetta.worker'
    [viewer exited with 1]

— the launcher window opened, the viewer died instantly, and nothing in the message points at the
working directory. An absolute path cannot be shadowed. The `__main__` block below then puts THIS
checkout's root first on `sys.path`, so `from rowsetta import ...` means this package no matter
what else the environment had in mind.
"""
from __future__ import annotations

import sys
import traceback
from pathlib import Path

#: The argument the frozen exe looks for in its own argv to decide it is a worker, not a launcher.
WORKER_FLAG = "--worker"

ROOT = Path(__file__).resolve().parent.parent


def frozen() -> bool:
    return getattr(sys, "frozen", False)


def command(name: str, *args: str) -> list[str]:
    """The argv that runs worker `name` as a child of this process."""
    if frozen():
        return [sys.executable, WORKER_FLAG, name, *args]
    return [sys.executable, str(Path(__file__).resolve()), name, *args]


def dispatch(argv: list[str]) -> int:
    """Run the worker named by `argv[0]`, or report the ones that exist.

    Imports are deliberately inside each branch. The translation worker pulls in the CDP browser
    stack and the viewer pulls in pandas; importing both to run one would roughly double a cold
    start that the user is watching a window for.
    """
    if not argv:
        print(f"usage: worker <{'|'.join(WORKERS)}> [args]", file=sys.stderr)
        return 2
    name, rest = argv[0], argv[1:]
    runner = WORKERS.get(name)
    if runner is None:
        from rowsetta import extensions
        runner = extensions.worker(name)
    if runner is None:
        print(f"unknown worker {name!r} — expected one of {', '.join(WORKERS)}", file=sys.stderr)
        return 2
    try:
        return runner(rest)
    except Exception:  # noqa: BLE001 — the traceback is the report, and the exit code is the end
        # Left to escape in the windowed build, this opens PyInstaller's error dialog and the
        # process waits behind it, so the page reads "Starting Chrome…" for ever.
        traceback.print_exc()
        return 1


def _translate(args: list[str]) -> int:
    from rowsetta import columns
    return columns.main(args)


def _enrich(args: list[str]) -> int:
    """Fill columns the user invented, with the local model. Separate from `translate` because
    it loads a 1 GB model instead of a browser."""
    from rowsetta import enrich
    return enrich.main(args)


def _viewer(args: list[str]) -> int:
    """Serve the app without opening a browser, to watch its output from a terminal."""
    from rowsetta import gate

    return gate.serve(int(args[0]) if args else None)


WORKERS = {"translate": _translate, "enrich": _enrich, "viewer": _viewer}


if __name__ == "__main__":
    if __package__ in (None, ""):
        # Running a file by path puts that file's OWN directory on `sys.path[0]` — here, the
        # package directory. Left there it shadows the standard library with this package's
        # modules: `rowsetta/profile.py` would answer `import profile`, and the module that
        # happens to break is decided by whatever pandas imports today. Dropped, and replaced
        # with the checkout root, which is the one entry this process actually needs.
        _here = str(Path(__file__).resolve().parent)
        sys.path[:] = [p for p in sys.path if p != _here]
        sys.path.insert(0, str(ROOT))
    raise SystemExit(dispatch(sys.argv[1:]))

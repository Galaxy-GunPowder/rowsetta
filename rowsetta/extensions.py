"""Optional add-ins, loaded from the `extensions` folder in Rowsetta's data directory.

Each is a folder with an `__init__.py`. It runs with the same rights as Rowsetta, so only add ones
you trust. Everything an extension can offer is optional, read as a module attribute:

    WORKERS                  {name: fn(args) -> int}, run as `--worker name`
    SCRIPT                   a .js file in the folder, loaded by the page
    handle(action, body)     answers `/api/ext/<folder>/<action>` with a dict
    databases()              paths to list in the file picker
    ensure_schema(path)      maintain a database it owns, after columns were added
    view(conn)               (name, sql) for a view to rebuild over a working copy, or None
"""
from __future__ import annotations

import importlib.util
import sys
import threading
import traceback

from rowsetta import paths

_LOCK = threading.Lock()
_LOADED: dict | None = None


def folder():
    return paths.root() / "extensions"


def loaded() -> dict:
    """Folder name to module. One that fails to import is reported and left out."""
    global _LOADED
    with _LOCK:
        if _LOADED is None:
            _LOADED = {}
            for init in sorted(folder().glob("*/__init__.py")):
                name = init.parent.name
                module = f"rowsetta_ext_{name}"
                try:
                    spec = importlib.util.spec_from_file_location(
                        module, init, submodule_search_locations=[str(init.parent)])
                    sys.modules[module] = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(sys.modules[module])
                    _LOADED[name] = sys.modules[module]
                except Exception:  # noqa: BLE001 — a broken extension must not stop the app
                    sys.modules.pop(module, None)
                    traceback.print_exc()
        return _LOADED


def worker(name: str):
    for module in loaded().values():
        if name in getattr(module, "WORKERS", {}):
            return module.WORKERS[name]
    return None


def scripts() -> list[str]:
    return [name for name, module in loaded().items() if getattr(module, "SCRIPT", "")]


def script(name: str) -> bytes | None:
    module = loaded().get(name)
    if module is None or not getattr(module, "SCRIPT", ""):
        return None
    return (folder() / name / module.SCRIPT).read_bytes()


def handle(name: str, action: str, body: dict) -> dict | None:
    call = getattr(loaded().get(name), "handle", None)
    return call(action, body) if call else None


def databases() -> list:
    return [path for module in loaded().values()
            for path in getattr(module, "databases", list)()]


def ensure_schema(path) -> None:
    for module in loaded().values():
        getattr(module, "ensure_schema", lambda _path: None)(path)


def view(conn):
    for module in loaded().values():
        found = getattr(module, "view", lambda _conn: None)(conn)
        if found:
            return found
    return None

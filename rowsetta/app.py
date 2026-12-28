"""Rowsetta — the thing the user double-clicks: dispatch a worker, or start the server and open it.

The page opens in whatever browser the system has registered. The Chrome that translates is a
separate one, driven headless by the translation worker (`engine.py`).
"""
from __future__ import annotations

import sys
import webbrowser
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from rowsetta import worker

APP_NAME = "Rowsetta"


def _fatal(message: str) -> None:
    """Say something when there is no page to say it on.

    The one job the window did that nothing else can. If the port cannot be bound or the server
    dies before it serves anything, an app with no window is a double-click that appears to do
    nothing at all. `MessageBoxW` is the whole of the dependency — no Tk, no import that costs
    anything at start-up, and it is only ever reached on the way out.
    """
    print(f"[rowsetta] {message}", file=sys.stderr, flush=True)
    if sys.platform != "win32":
        return
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, message, APP_NAME, 0x10)   # MB_ICONERROR
    except Exception:  # noqa: BLE001 — a failed error dialog must not replace the error
        pass


def _log_to_file() -> None:
    """Give the frozen build somewhere to print.

    The window had a Details pane, and the viewer was a child process whose stdout it piped into
    it. Both are gone, and the exe is built windowed — with no console PyInstaller leaves
    `sys.stdout` as None, which makes every `print` in this package a silent no-op. That is fine
    until somebody's translation pass dies and there is nothing anywhere to say why.

    Only when there is genuinely no stream. Run from a checkout, or from a terminal, output goes
    where the operator is already looking.
    """
    if sys.stdout is not None and sys.stderr is not None:
        return
    try:
        from rowsetta import paths
        log = paths.root() / "rowsetta.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        handle = open(log, "a", encoding="utf-8", errors="replace", buffering=1)
    except OSError:
        return
    if sys.stdout is None:
        sys.stdout = handle
    if sys.stderr is None:
        sys.stderr = handle
    print(f"\n--- {APP_NAME} started ---", flush=True)


def launch() -> int:
    _log_to_file()
    from rowsetta import gate

    # A second double-click should find the first copy, not start a rival one with its own Chrome
    # download and its own port. Checked before binding, because binding is what makes us the copy
    # everybody else finds.
    running = gate.running_elsewhere()
    if running:
        print(f"[rowsetta] already running — opening {running.split('?')[0]}", flush=True)
        webbrowser.open(running)
        return 0

    try:
        return gate.serve(open_browser=True)
    except OSError as e:
        _fatal(f"Rowsetta could not start its local server.\n\n{e}")
        return 1


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    # Worker dispatch first, before anything else is imported: in the frozen build this same
    # executable IS the viewer and the translator.
    if argv and argv[0] == worker.WORKER_FLAG:
        return worker.dispatch(argv[1:])
    return launch()


if __name__ == "__main__":
    raise SystemExit(main())

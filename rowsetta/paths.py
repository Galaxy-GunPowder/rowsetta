"""Where Rowsetta keeps its own files on the user's machine.

A shipped desktop app cannot write beside its executable. On Windows that is usually
`C:\\Program Files\\...`, which is not writable without elevation, and under PyInstaller it is a
temporary unpack directory that is *deleted on exit* — a Chrome profile written there would be
thrown away on every run, re-downloading a ~95 MB translation model each time.

So everything mutable lives under one per-user directory:

    %LOCALAPPDATA%\\Rowsetta\\        (Windows)
    ~/.local/share/Rowsetta/        (Linux)
    ~/Library/Application Support/Rowsetta/   (macOS)

        profile/         the Chrome profile, and with it the downloaded language models
        imports/         files the user opened, so they are still listed next run
        settings.json    what the user turned on (see settings.py)
        addons/          optional payloads too big to ship — models, and the runtime that
                         loads them (see addons.py)
        extensions/      optional add-ins (see extensions.py)
        groups/          databases an extension made
        workspaces/      a working copy per dataset a pass has written to, so the file the
                         user opened is never the file that gets changed (see workspace.py)

A program that embeds this package can override the root, so its data stays where it already is.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

APP_NAME = "Rowsetta"

_override: Path | None = None


def set_root(path: str | Path | None) -> None:
    """Point every path below somewhere else. Call before anything reads them.

    This exists for the embedding case: a program that composes this package into a repo that
    already has a `data/` directory, and silently relocating its Chrome profile to AppData would
    orphan the models and logins already there.
    """
    global _override
    _override = Path(path).expanduser().resolve() if path else None


def root() -> Path:
    if _override is not None:
        return _override
    if sys.platform.startswith("win"):
        base = os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local"
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share"
    return Path(base) / APP_NAME


def _sub(name: str) -> Path:
    path = root() / name
    path.mkdir(parents=True, exist_ok=True)
    return path


def profile_dir() -> Path:
    """The Chrome profile Rowsetta drives.

    Its own, never the user's everyday profile: driving that one would fight a browser the user
    has open, and Chrome refuses a second launch against a profile already in use
    (RESULT_CODE_PROFILE_IN_USE). The downloaded translation models live inside it, which is why
    this must be a stable location rather than a temporary directory.
    """
    return _sub("profile")


def chrome_dir() -> Path:
    """Where a provisioned browser is unpacked, when the machine had none to borrow."""
    return _sub("chrome")


def imports_dir() -> Path:
    """Files the user has opened, kept so they are still listed on the next run."""
    return _sub("imports")


def addons_dir() -> Path:
    """Optional payloads fetched after install: model weights, and the runtime that loads them.

    Deliberately NOT inside the bundle. The exe is signed and its unpack directory is deleted on
    exit, so anything downloaded has to live somewhere the user owns and that survives a restart —
    and a 1 GB model has no business inside an installer either way.
    """
    return _sub("addons")


def workspaces_dir() -> Path:
    """One directory per dataset a pass has written to — see `workspace.py`.

    Under `root()` rather than beside the user's file, because the file may live on a read-only
    share, in a synced folder, or in a directory Rowsetta has no business writing to. A working
    copy is Rowsetta's own bookkeeping until the user asks for it to be saved somewhere.
    """
    return _sub("workspaces")


_groups_override: Path | None = None


def set_groups_dir(path: str | Path | None) -> None:
    """Point every group's database somewhere other than the default `groups/` under `root()`.

    Kept separate from `set_root`, which relocates the *whole* app — Chrome profile, downloaded
    translation models. Those are large, machine-specific, and painful to
    re-fetch, so `set_root` is meant to be called once, at process start. A group's databases are
    the one thing worth pointing at a bigger or different drive on their own, without dragging a
    re-downloaded Chrome profile along for the move — which is exactly what `settings.data_root`
    does through this function, and why it does not go through `set_root` instead.

    `None` (or the falsy string `settings.py` treats the same way) restores the default location
    under `root()`.
    """
    global _groups_override
    _groups_override = Path(path).expanduser().resolve() if path else None


def groups_dir() -> Path:
    """One database file per collected database, each named for the group it holds.

    Wherever `set_groups_dir` last pointed this, or the default under `root()` if it never has.
    """
    path = _groups_override if _groups_override is not None else root() / "groups"
    path.mkdir(parents=True, exist_ok=True)
    return path


def ingested_dir() -> Path:
    """Where a big flat file's derived database is cached — see `ingest.py`.

    UNDER `groups_dir()`, so it follows `settings.data_root` for the same reason the groups do: the
    cache for a gigabyte-sized CSV is itself a gigabyte, and someone who moved their data off the
    system drive did not mean "except for the copies". Left where it was, a single opened export
    doubled its own size onto `%LOCALAPPDATA%`.

    A subdirectory rather than a sibling because `data_root` names the groups folder itself, and a
    sibling of a path the user typed is a directory they did not choose. Nothing that reads the group
    store looks inside a subdirectory of it — `store` globs `*.db` files and its legacy migration
    wants a `listings.db` in the folder it is offered — so a folder here is invisible to the picker.
    """
    path = groups_dir() / "ingested"
    path.mkdir(parents=True, exist_ok=True)
    return path


def settings_file() -> Path:
    """What the user turned on. Absent until something is changed — see `settings.py`."""
    return root() / "settings.json"

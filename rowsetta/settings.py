"""What the user chose, in one JSON file under Rowsetta's data directory.

An extension adds its own keys with `register`, so its settings live in the same file.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from rowsetta import paths

_DEFAULTS: dict[str, Any] = {
    # First-run setup is over, so do not offer the AI models again.
    "setup_done": False,
    # Where an extension keeps databases it made. Empty means the default under `paths.root()`.
    "data_root": "",
    # Extra folders to look for `.gguf` model weights in, separated by `;` or newlines. Rowsetta's
    # own download folder is always searched first and is not listed here. This exists because the
    # weights are not Rowsetta's to own: a user who already has Qwen or Mistral on disk for LM
    # Studio, Ollama or llama.cpp should point at that folder rather than wait for a second copy of
    # a 1 GB file. Read-only folders are fine — nothing here writes to them.
    "model_dirs": "",
}


def register(defaults: dict[str, Any]) -> None:
    """Let an extension add settings of its own. Call before `load`."""
    _DEFAULTS.update(defaults)


def defaults() -> dict[str, Any]:
    """A fresh copy, so a caller mutating the result cannot corrupt the defaults."""
    return json.loads(json.dumps(_DEFAULTS))


def load() -> dict[str, Any]:
    """Current settings: the defaults, with whatever the file overrides laid on top.

    Unreadable or corrupt files fall back to the defaults rather than raising. A settings file is
    not worth failing to start over, and the user can always change the value again.
    """
    values = defaults()
    path = paths.settings_file()
    if not path.exists():
        return values
    try:
        stored = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return values
    if isinstance(stored, dict):
        values.update({k: v for k, v in stored.items() if k in values})
    return values


def save(values: dict[str, Any]) -> None:
    """Write the whole settings dict, keeping only keys we have a default for.

    Dropping unknown keys keeps a file written by a newer build from carrying settings this one
    would never read but would faithfully write back.
    """
    known = {k: v for k, v in values.items() if k in _DEFAULTS}
    path = paths.settings_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(known, ensure_ascii=False, indent=2), encoding="utf-8")


def update(**changes: Any) -> dict[str, Any]:
    """Change some settings and return the full result. The read-modify-write callers want."""
    values = load()
    values.update(changes)
    save(values)
    return values


def resolve_data_root(value: str) -> Path | None:
    """Turn a `data_root` string into a usable directory, or raise.

    Used at the moment the setting is SAVED, so a bad path — an unmounted drive, a location with
    no write permission — is reported to whoever just typed it, rather than surfacing later as a
    run that silently stores nothing. `None` back means "use the default"; anything
    else is a directory that exists and is writable by the time this returns.
    """
    text = (value or "").strip()
    if not text:
        return None
    path = Path(text).expanduser().resolve()
    path.mkdir(parents=True, exist_ok=True)
    probe = path / ".rowsetta-write-check"
    probe.write_text("", encoding="utf-8")
    probe.unlink(missing_ok=True)
    return path


def apply_data_root(values: dict[str, Any] | None = None) -> Path:
    """Point `paths.groups_dir()` at whatever `data_root` currently says, for THIS process.

    Each process that touches those databases calls this once, near startup.

    Tolerant on FAILURE, unlike `resolve_data_root`: a drive that was unplugged since the setting
    was saved should not stop Rowsetta from starting at all — it should fall back to the default
    and say so, the same trade `load()` makes for a corrupt settings file.
    """
    values = values or load()
    try:
        resolved = resolve_data_root(values.get("data_root") or "")
    except OSError as e:
        print(f"[settings] data_root {values.get('data_root')!r} is not usable ({e}) — "
              f"falling back to the default location", flush=True)
        resolved = None
    paths.set_groups_dir(resolved)
    return paths.groups_dir()

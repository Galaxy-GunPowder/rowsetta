"""The file a pass writes to is never the file the user opened.

Rowsetta's two writing passes — the translator (`columns.py`) and the AI pass (`enrich.py`) — add
columns to a table. They are careful about it: they only ever create a NEW column and they flush as
they go. But careful is not the same as reversible, and the file they were pointed at is someone's
own data, which may equally be a 40 MB export they can regenerate or the only copy of a year's
survey responses.

So a pass never opens the original. `begin()` hands back a WORKING COPY, every column the pass
writes lands there, and the original is not written to at all — not even by the timestamped sibling
backup `columns.Table.backup_once` used to leave beside it, which `is_inside` now suppresses because
the whole point of a working copy is that the original already IS the backup.

TWO KINDS OF WORKING COPY, AND WHY. A CSV has to be rewritten in full to gain a column, so for the
flat formats the copy is a copy: bytes duplicated once, cheap at the sizes those files come in.

A database does not work that way, and treating it as if it did was the expensive mistake this
module used to make. Adding `description__en` to an 827 MB group meant duplicating 827 MB before the
first cell was translated — minutes of disk, a second copy of every byte of `raw_json`, and all of
it to hold one new column of text. So a database's working copy is a SIDECAR: a small database of
its own that holds ONLY the added columns, keyed by the origin's `rowid`, with the origin attached
read-only beside it and a view per table joining the two:

    workspaces/<stem>-<hash of the origin path>/
        origin.json          {"origin": …, "created": …, "mode": "sidecar" | "copy"}
        <the original filename>       the sidecar: one __added__<table> per table written to

    CREATE TEMP VIEW "posts" AS SELECT o.*, a."description__en"
                                FROM origin."posts" o
                                LEFT JOIN main."__added__posts" a ON a."rid" = o.rowid

Everything that reads a source goes through `connect()`, which attaches the origin when the file it
is handed is a sidecar and builds those views on the connection, so a sidecar reads EXACTLY like a
full copy would: the same tables, the same views, the same columns in the same order, the origin's
columns first and the pass's after them. The reader cannot tell, and nothing above this module has a
branch for it.

The views are TEMPORARY and rebuilt per connection, which is not an implementation detail worth
hiding: SQLite refuses to store a view in one database that reads from another, and a temp view is
the documented exception. It also means there is no stored schema to keep in step — the connection a
pass writes through rebuilds its own views when it adds a column (`mount`), and every later
connection assembles them from whatever the sidecar holds by then.

WHAT AUTOSAVE MEANS HERE. There is no save step during a run and never was: both passes commit
every `_FLUSH_ROWS` rows and again on the way out of an interrupt, so a stopped or crashed pass
keeps what it did. Copy-on-write does not change that — it changes WHERE it lands. The work is
continuously saved, into the working copy. `save()` is the separate, explicit act of deciding where
that result should end up: back over the original, or beside it as a file of its own. Saving a
sidecar over its origin is an `ALTER TABLE` and one `UPDATE` per added column — the file is not
rewritten, so the save costs what the new columns weigh instead of what the database does.

WHY UNDER `paths.root()` AND NOT BESIDE THE FILE. The user's file may sit on a read-only share, in
a Dropbox folder that would sync every intermediate flush, or in a directory the app has no
business writing to. A working copy is Rowsetta's own bookkeeping until the user asks for it to
become a file in their world.

The hash in the directory name is of the path, not of the contents: two files called `data.csv` in
different folders are different datasets, and re-hashing a gigabyte to answer "have I copied this
before" is not a question worth that.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import time
from pathlib import Path

from . import paths

#: What each working-copy directory carries beside the data, saying where the data came from.
MANIFEST = "origin.json"

#: The schema name the origin database is attached under, inside a sidecar's connection.
ORIGIN = "origin"

#: Prefix of the sidecar's own tables — one per origin table, holding the added columns. Hidden from
#: every list of readable tables (`sources.sqlite_tables`), for the same reason `sqlite_%` is: it is
#: this module's bookkeeping, not a table anybody asked to read.
ADDED_PREFIX = "__added__"

#: The column in an `__added__` table holding the origin row's `rowid`. Declared INTEGER PRIMARY KEY
#: so it IS that table's rowid — the join below is then a primary-key lookup, not a scan.
ROWID_COLUMN = "rid"

_SQLITE_SUFFIXES = {".db", ".sqlite", ".sqlite3"}


def _slot(origin: Path) -> Path:
    """The directory a given origin's working copy lives in. Same origin, same slot, always."""
    digest = hashlib.sha1(str(origin).casefold().encode("utf-8")).hexdigest()[:8]
    return paths.workspaces_dir() / f"{origin.stem}-{digest}"


def is_inside(path: Path | str) -> bool:
    """Whether `path` is (in) a working copy rather than a file of the user's own.

    Asked by `columns.Table.backup_once`, which must not scatter timestamped backups inside a
    directory that exists precisely so the original never needs one.
    """
    return info(Path(path)) is not None


def info(path: Path | str) -> dict | None:
    """`{"origin", "copy", "created", "mode"}` when `path` is a working copy, else None.

    Reads the manifest rather than parsing the directory name: the name carries a hash, which is
    one-way, and the origin path is the thing every caller actually wants.

    `mode` is "sidecar" or "copy". A manifest written before sidecars existed names no mode and is
    a full copy, which is what it has always been — nothing has to be migrated.
    """
    path = Path(path)
    manifest = path.parent / MANIFEST
    try:
        # Manifest first: this is asked of every source on every refresh, and for a file that is
        # not a working copy one `stat` answers it without touching the workspaces directory.
        if not manifest.is_file() or path.parent.parent != paths.workspaces_dir():
            return None
        payload = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    origin = payload.get("origin")
    if not origin:
        return None
    return {"origin": origin, "copy": str(path), "created": payload.get("created", ""),
            "mode": payload.get("mode", "copy")}


def is_sidecar(path: Path | str) -> bool:
    detail = info(path)
    return bool(detail and detail["mode"] == "sidecar")


def origin_of(path: Path | str) -> Path | None:
    """The file a working copy was made from, or None for a file of the user's own."""
    detail = info(path)
    return Path(detail["origin"]) if detail else None


def find(origin: Path | str) -> Path | None:
    """The existing working copy for `origin`, if one has already been made."""
    origin = Path(origin).expanduser().resolve()
    candidate = _slot(origin) / origin.name
    return candidate if candidate.is_file() else None


def list_copies() -> list[Path]:
    """Every working copy, newest first. What `sources.py` offers alongside real files.

    A directory with no manifest is not a working copy — it is the remains of one whose delete
    could not finish, which on Windows means a file that was still open at the time. It is swept
    here rather than skipped: this runs on every source refresh, so the retry costs nothing and
    happens the moment the lock is gone. Left alone it would be a multi-gigabyte database in the
    user's AppData that nothing ever names again.
    """
    root = paths.workspaces_dir()
    found: list[tuple[float, Path]] = []
    for folder in sorted(root.iterdir()) if root.exists() else []:
        if not folder.is_dir():
            continue
        if not (folder / MANIFEST).is_file():
            shutil.rmtree(folder, ignore_errors=True)
            continue
        for item in folder.iterdir():
            if item.is_file() and item.name != MANIFEST and not item.name.endswith(
                    (".part", ".tmp", "-wal", "-shm")):
                found.append((item.stat().st_mtime, item))
    return [path for _stamp, path in sorted(found, reverse=True)]


def _cache_files(path: Path) -> list[Path]:
    """Every file whose change makes a read of `path` out of date.

    The `-wal` sibling is in the list and has to be: under WAL journalling a commit lands there and
    the main database's own mtime does not move, so a group being filled by a running pass looks
    unchanged for as long as the checkpoint takes.

    A sidecar holds only the added columns; its rows come from the origin, which something else may
    still be writing — another program filling the table this pass is translating. A cache keyed on the
    sidecar alone would go on serving the rows that existed when the copy was made.
    """
    files = [path, path.with_name(path.name + "-wal")]
    origin = origin_of(path) if is_sidecar(path) else None
    if origin is not None:
        files += [origin, origin.with_name(origin.name + "-wal")]
    return files


def mtime(path: Path | str) -> float:
    """When a working copy last changed, counting the origin it reads through."""
    newest = 0.0
    for candidate in _cache_files(Path(path)):
        try:
            newest = max(newest, candidate.stat().st_mtime)
        except OSError:
            pass
    return newest


def fingerprint(path: Path | str) -> tuple:
    """A value that changes whenever anything a read of `path` depends on changes.

    Size AND mtime, per file, because mtime alone has a resolution a fast write fits inside: two
    commits in the same second are one timestamp, and a cache that trusted it would serve the first
    one's answer about the second one's rows. Missing files are recorded as missing rather than
    skipped, so a `-wal` that appears or is checkpointed away is itself a change.
    """
    stamps = []
    for candidate in _cache_files(Path(path)):
        try:
            stat = candidate.stat()
            stamps.append((stat.st_size, stat.st_mtime_ns))
        except OSError:
            stamps.append(None)
    return tuple(stamps)


# ── opening a working copy ──────────────────────────────────────────────────────────────

def connect(path: Path | str, *, write: bool = False) -> sqlite3.Connection:
    """A connection to a database, with the origin attached when the database is a sidecar.

    THE ONE PLACE THE SIDECAR IS ASSEMBLED. Every reader in this package opens a `.db` through here
    — `sqlread`, `sources`, `columns` — so "a sidecar reads like a full copy" is a property of this
    function rather than a rule each of them has to remember. Handed anything else, this is a plain
    `sqlite3.connect`, read-only unless asked otherwise.

    The ORIGIN IS ALWAYS ATTACHED READ-ONLY, even when the sidecar itself is open for writing. A
    pass writes columns into the sidecar; there is no code path in this product that can write
    through it to the user's file, and that is enforced here rather than trusted to callers.
    """
    path = Path(path)
    detail = info(path)
    sidecar = bool(detail and detail["mode"] == "sidecar")
    if not write and not sidecar:
        return sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    if not sidecar:
        return sqlite3.connect(path)

    # A URI even when opening for writing, because `ATTACH` only accepts a URI filename on a
    # connection that was itself opened with one — and the origin has to be attached READ-ONLY.
    conn = sqlite3.connect(f"file:{path}" + ("" if write else "?mode=ro"), uri=True)
    conn.execute(f"ATTACH DATABASE ? AS {ORIGIN}", (f"file:{Path(detail['origin'])}?mode=ro",))
    _mount(conn)
    return conn


def added_table(table: str) -> str:
    """The name of the sidecar table holding the columns a pass added to `table`."""
    return f"{ADDED_PREFIX}{table}"


def is_bookkeeping(name: str) -> bool:
    """Whether a table name belongs to this module rather than to the dataset."""
    return name.startswith(ADDED_PREFIX)


def added_columns(conn: sqlite3.Connection, table: str) -> list[str]:
    """The columns a pass has already added to `table` in this sidecar, in the order added."""
    try:
        rows = list(conn.execute(f'PRAGMA table_info("{added_table(table)}")'))
    except sqlite3.Error:
        return []
    return [r[1] for r in rows if r[1] != ROWID_COLUMN]


def origin_objects(conn: sqlite3.Connection) -> list[tuple[str, str, str]]:
    """`(name, type, sql)` for every table and view in the attached origin, tables first."""
    rows = list(conn.execute(
        f"SELECT name, type, sql FROM {ORIGIN}.sqlite_master "
        f"WHERE type IN ('table','view') AND name NOT LIKE 'sqlite_%'"))
    tables = [(n, t, s) for n, t, s in rows if t == "table" and '"' not in n]
    views = [(n, t, s) for n, t, s in rows if t == "view" and '"' not in n]
    return tables + views


def objects(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    """`(name, type)` for everything readable on this connection, whichever kind of database it is.

    For a sidecar that is the ORIGIN's tables and views — what the reader can read — and never the
    `__added__` holders, which are this module's bookkeeping. Callers listing tables for a picker
    (`sources.sqlite_tables`, `columns.list_tables`) ask this rather than `sqlite_master`, because on
    a sidecar `main.sqlite_master` holds the holders and nothing else.
    """
    if _is_mounted(conn):
        return [(n, k) for n, k, _sql in origin_objects(conn)]
    return [(n, k) for n, k in conn.execute(
        "SELECT name, type FROM sqlite_master WHERE type IN ('table','view') "
        "AND name NOT LIKE 'sqlite_%'") if not is_bookkeeping(n)]


def _is_mounted(conn: sqlite3.Connection) -> bool:
    """Whether this connection is a sidecar's — that is, whether the origin is attached to it."""
    return any(row[1] == ORIGIN for row in conn.execute("PRAGMA database_list"))


#: Matches the `CREATE VIEW` a database stores for one of its own views, so it can be recreated as a
#: TEMP one. Tolerates `IF NOT EXISTS` and an existing TEMP, which is what the same text looks like
#: after a round trip through here.
_CREATE_VIEW = re.compile(r"^\s*CREATE\s+(?:TEMP\s+|TEMPORARY\s+)?VIEW\s+(?:IF\s+NOT\s+EXISTS\s+)?",
                          re.IGNORECASE)


def mount(conn: sqlite3.Connection) -> None:
    """Rebuild this connection's mirror views — after a pass adds a column, so the connection it is
    writing through can see what it just added. `connect` does this for every new connection."""
    _mount(conn)


def _mount(conn: sqlite3.Connection) -> None:
    """Build the mirror views this connection reads the sidecar through.

    TEMP VIEWS, AND THEY HAVE TO BE. SQLite refuses to store a view in one database that references
    another — "view posts cannot reference objects in database origin" — and a temporary view is the
    documented exception: it may reach across every schema attached to the connection it belongs to.
    So the mirrors are built per connection rather than written into the sidecar file, which is also
    why nothing has to be rebuilt when a pass adds a column: the next connection assembles the views
    from what the sidecar holds at that moment.

    Temp objects are resolved before `main` and before anything attached, so `SELECT * FROM posts`
    finds this mirror and not the origin's table — every reader gets the origin's rows with the
    pass's columns beside them, in that order, without knowing any of this happened.

    ORIGIN VIEWS ARE MIRRORED BY THEIR OWN TEXT, unqualified names and all, for the same reason: the
    names inside them resolve to the mirrors created just above. A schema that declares
    `posts_with_listings AS SELECT … FROM posts JOIN listings` therefore gets the joined view it
    meant, reading through the mirrors, and `_own_view` gives ours back the columns a pass added.
    """
    for name, kind, sql in origin_objects(conn):
        conn.execute(f'DROP VIEW IF EXISTS temp."{name}"')
        if kind == "table":
            added = added_columns(conn, name)
            selected = ", ".join(['o.*'] + [f'a."{c}"' for c in added])
            join = (f' LEFT JOIN main."{added_table(name)}" a '
                    f'ON a."{ROWID_COLUMN}" = o.rowid') if added else ""
            conn.execute(f'CREATE TEMP VIEW "{name}" AS SELECT {selected} '
                         f'FROM {ORIGIN}."{name}" o{join}')
        elif sql:
            try:
                conn.execute(_CREATE_VIEW.sub("CREATE TEMP VIEW ", sql, count=1))
            except sqlite3.Error:
                # A view whose text cannot be recreated here — one naming a schema by hand, say.
                # Losing one view is a source with one fewer thing to read; raising would be a
                # working copy that cannot be opened at all.
                pass
    _own_view(conn)


def _own_view(conn: sqlite3.Connection) -> None:
    """Rebuild an extension's own view over the mirrors, if this database is one it made.

    Its column list is explicit text, so a column a pass added is invisible in it until the text is
    regenerated. The extension owns the SQL; this decides where it lives, which for a sidecar is
    `temp`.
    """
    from . import extensions      # late: this module is imported early
    try:
        found = extensions.view(conn)
        if found:
            name, sql = found
            conn.execute(f'DROP VIEW IF EXISTS temp."{name}"')
            conn.execute(_CREATE_VIEW.sub("CREATE TEMP VIEW ", sql, count=1))
    except sqlite3.Error:
        pass


# ── making one ──────────────────────────────────────────────────────────────────────────

def begin(original: Path | str) -> Path:
    """The file a pass may write to: a working copy of `original`, made now if there isn't one.

    Idempotent in both directions, which is what lets every caller front its work with this line
    and stop thinking about it. Handed a file that is already a working copy it returns it
    unchanged — a second pass continues in the same copy rather than copying a copy. Handed an
    original it has seen before, it returns the copy that already holds the earlier pass's columns
    instead of starting again from the untouched file and throwing that work away.

    A database gets a sidecar and everything else gets a copy of its bytes; see the module docstring
    for why, and `_begin_sidecar` for the one case a database falls back to a full copy.
    """
    original = Path(original).expanduser()
    if is_inside(original):
        return original
    original = original.resolve()
    slot = _slot(original)
    target = slot / original.name
    if target.is_file():
        return target

    slot.mkdir(parents=True, exist_ok=True)
    mode = "copy"
    if original.suffix.lower() in _SQLITE_SUFFIXES:
        mode = _begin_sidecar(original, target)
    if mode == "copy":
        _copy(original, target)
    # The manifest last: `connect` reads it to decide whether this file is a sidecar, so until it is
    # written the copy is an ordinary — and, for a sidecar, empty — database.
    (slot / MANIFEST).write_text(
        json.dumps({"origin": str(original), "mode": mode,
                    "created": time.strftime("%Y-%m-%d %H:%M:%S")}, ensure_ascii=False),
        encoding="utf-8")
    return target


def _begin_sidecar(original: Path, target: Path) -> str:
    """Try to make `target` a sidecar for `original`. Returns the mode that was achieved.

    Falls back to "copy" — and says so, rather than half-working — when the origin has a table with
    no usable `rowid`. A `WITHOUT ROWID` table has nothing stable to key added columns on, and
    inventing a key would mean deciding which of the user's columns identifies a row. Copying the
    file is slow; guessing at a row's identity is wrong.
    """
    target.unlink(missing_ok=True)
    conn = sqlite3.connect(f"file:{target}", uri=True)     # URI, so the probe can attach one
    mode = "copy"
    try:
        conn.execute("ATTACH DATABASE ? AS probe", (f"file:{original}?mode=ro",))
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM probe.sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%'")]
        # No tables at all: nothing a pass could add a column to, so a copy is the honest answer.
        mode = "sidecar" if tables else "copy"
        for name in tables:
            if '"' in name:
                mode = "copy"                  # cannot be quoted safely — columns._assert_identifier
                break
            # `rowid` is not selectable on a WITHOUT ROWID table, and asking is the only way to know:
            # sqlite_master's text would have to be parsed for the clause otherwise.
            try:
                conn.execute(f'SELECT rowid FROM probe."{name}" LIMIT 1').fetchone()
            except sqlite3.Error:
                mode = "copy"
                break
    except sqlite3.Error:
        mode = "copy"
    finally:
        conn.close()
    if mode == "copy":
        target.unlink(missing_ok=True)          # leave no empty database for `_copy` to write into
    return mode


# ── saving one out ──────────────────────────────────────────────────────────────────────

def save(copy: Path | str, target: Path | str | None = None) -> Path:
    """Write a working copy out for real, and retire it. Returns where it landed.

    `target` None means back over the original the copy was made from — the "yes, apply this to my
    file" answer. Any other path is "keep my file as it was and give me this as a new one".

    For a sidecar, the first of those is the cheap one: the origin grows the columns the pass wrote
    and nothing else is touched, so saving an 827 MB group costs what one text column weighs. The
    second cannot be — a file of their own has to BE a file, so the origin is duplicated once and
    the columns applied to the duplicate.

    The working copy is DELETED either way, and that is the point rather than an economy: once its
    result is a file in the user's world, a lingering copy is a second, diverging version of the
    same dataset that the source picker would offer beside the real one. The next pass over the
    saved file makes a fresh copy from what was actually saved.
    """
    copy = Path(copy)
    detail = info(copy)
    if detail is None:
        raise ValueError(f"{copy.name} is not a working copy — there is nothing to save.")
    destination = Path(target).expanduser() if target else Path(detail["origin"])
    destination = destination if destination.is_absolute() else destination.resolve()
    if not destination.parent.is_dir():
        raise ValueError(f"There is no folder at {destination.parent}.")
    if destination.suffix.lower() != copy.suffix.lower():
        raise ValueError(f"Save it as a {copy.suffix} file — {destination.name} would not be "
                         f"readable as the same kind of data.")

    if detail["mode"] == "sidecar":
        origin = Path(detail["origin"])
        if destination != origin:
            _copy(origin, destination)
        _apply_sidecar(copy, destination)
    else:
        _copy(copy, destination)
        _refresh_own_view(destination)
    discard(copy)
    return destination


def _refresh_own_view(destination: Path) -> None:
    """Let Rowsetta's own schema catch up with the columns a pass added, in the saved file.

    A pass adds columns with `ALTER TABLE`, which knows nothing about the joined view a group's
    schema declares — so the file lands with a column the table has and the view does not. The
    viewer repairs that on the next read anyway (`ensure_schema`); doing it here means the
    file the user asked for is consistent the moment it is written, whoever opens it next.
    """
    try:
        from . import extensions
        extensions.ensure_schema(destination)
    except Exception:  # noqa: BLE001 — a view that could not be refreshed is not a failed save
        pass


def _apply_sidecar(copy: Path, destination: Path) -> None:
    """Write a sidecar's added columns into a real database, as real columns.

    One `ALTER TABLE` per new column and one `UPDATE` per column, from a primary-key lookup in the
    sidecar. Rows the pass never wrote keep their NULL: `UPDATE` only touches the rowids the sidecar
    holds, so a run stopped half way saves as half a column rather than as a column that overwrote
    the untouched half with blanks.

    In one transaction. A save that failed part way through used to be impossible — it was a file
    copy — and it must not become a database with three of four columns applied and no sign of it.
    """
    conn = sqlite3.connect(destination)
    try:
        conn.execute("ATTACH DATABASE ? AS side", (str(copy),))
        conn.execute("BEGIN")
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM side.sqlite_master WHERE type='table' AND name LIKE ?",
            (f"{ADDED_PREFIX}%",))]
        for holder in tables:
            table = holder[len(ADDED_PREFIX):]
            existing = {r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')}
            if not existing:
                continue                       # the origin lost the table under us; nothing to add
            columns = [r[1] for r in conn.execute(f'PRAGMA side.table_info("{holder}")')
                       if r[1] != ROWID_COLUMN]
            for column in columns:
                if column not in existing:
                    conn.execute(f'ALTER TABLE "{table}" ADD COLUMN "{column}" TEXT')
                conn.execute(
                    f'UPDATE "{table}" SET "{column}" = '
                    f'(SELECT a."{column}" FROM side."{holder}" a '
                    f'WHERE a."{ROWID_COLUMN}" = "{table}".rowid) '
                    f'WHERE rowid IN (SELECT "{ROWID_COLUMN}" FROM side."{holder}")')
        conn.commit()
    except sqlite3.Error:
        conn.rollback()
        raise
    finally:
        conn.close()
    # The saved file is a database of its own again, so whatever maintains its schema gets its turn:
    # our own group view lists its columns explicitly and has just gained some.
    _refresh_own_view(destination)


def discard(copy: Path | str) -> None:
    """Throw a working copy away, along with everything the pass wrote into it.

    The manifest goes FIRST and on its own. Removing the whole directory in one call can stop
    part-way — a data file still open somewhere is undeletable on Windows — and whether the
    manifest survived that would then decide whether the leftovers read as a live working copy or
    as rubbish. Dropping the manifest up front settles it: from that instant nothing offers this
    directory as a source, and `list_copies` sweeps whatever is left on a later refresh.
    """
    copy = Path(copy)
    if info(copy) is None:
        return
    (copy.parent / MANIFEST).unlink(missing_ok=True)
    shutil.rmtree(copy.parent, ignore_errors=True)


def _copy(source: Path, destination: Path) -> None:
    """Duplicate one dataset file, by whatever means that format's copy is honest.

    SQLite goes through the backup API rather than `shutil.copy2`, and that is not fussiness. Under
    WAL journalling the most recent commits live in a `-wal` sibling that has not been folded back
    into the main file yet, so copying `listings.db` alone silently produces a database missing the
    rows written most recently — which, for a copy taken to write to, is exactly the wrong rows.
    `backup()` reads through the journal and writes one consistent file.

    Everything else is bytes, and is copied via a temporary name so an interrupted write can never
    leave a half a file where the user asked for their result.
    """
    if source.suffix.lower() in _SQLITE_SUFFIXES:
        src = sqlite3.connect(f"file:{source}?mode=ro", uri=True)
        try:
            dst = sqlite3.connect(destination)
            try:
                src.backup(dst)
            finally:
                dst.close()
        finally:
            src.close()
        return
    staged = destination.with_name(destination.name + ".tmp")
    shutil.copy2(source, staged)
    os.replace(staged, destination)

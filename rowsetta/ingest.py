"""Turning a big flat file into a database, so one read path serves every format.

`sqlread` made a gigabyte-sized SQLite file readable without loading it. A gigabyte-sized CSV has
exactly the same problem and none of the same options: there is no `WHERE` to push into a text file,
no `COUNT(*)` that does not read every byte, and no way to fetch the last two thousand rows without
walking the first million. Chunked aggregation in pandas would answer some of it, but it would be a
second analytics implementation living beside `profile.py` — the thing `sqlread` was written to
avoid.

So the file is read ONCE, in chunks, into a SQLite database under the group store — wherever
`settings.data_root` points it, because a cache of a gigabyte weighs a gigabyte and belongs on the
drive the user chose for their data — and from then on it is answered by the same code that answers a
collected database. The directory is held to `MAX_CACHE_BYTES`, least recently used evicted first. Filters become SQL, the
grid becomes a page, and the memory ceiling stops depending on the format someone happened to export.

WHEN. Only above `MIN_BYTES`, because for a 300 KB export the ingest is pure overhead: loading it
whole costs a few megabytes and answers instantly, and a cache would be a file to invalidate for
nothing. The threshold is the point where reading twice is cheaper than holding it all.

STALENESS is decided by size and mtime, never by content: re-hashing a gigabyte to find out whether
a gigabyte changed is the cost the cache exists to avoid. The manifest beside each database records
both, so an edited file is ingested again and an untouched one is opened.

WHAT IT IS NOT. Not a conversion, and not a thing the reader has to know about: the cache is derived,
disposable, and never what `save` writes back. Delete the directory and the next open rebuilds it.
The user's file is opened read-only and is never modified — this module has no write path to it.

TYPES ARE THE WHOLE DIFFICULTY, and there is one rule: whatever a column would BE in the frame, it
must be in the database, because `sqlread` reads its kind back from what it finds there. Two cases
need help — a nested value, which SQLite cannot store at all, and a boolean, which it has no type for
— and `_storable` is both of them. Everything else pandas has already typed, and the first chunk's
types are imposed on the rest (`_recast`) so a column cannot be INTEGER for the first fifty thousand
rows and TEXT thereafter.
"""
from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import time
from pathlib import Path

import pandas as pd

from rowsetta import paths, sources

#: Below this, load the file whole — see WHEN above. 64 MB of CSV is roughly a 200 MB frame, which is
#: large enough to be worth avoiding and small enough that ingesting it would be the slower answer.
MIN_BYTES = 64 * 1024 * 1024

#: Rows per chunk. Big enough that the per-chunk overhead disappears, small enough that this is what
#: bounds memory during the ingest itself — the whole point is never to hold the file.
CHUNK_ROWS = 50_000

#: The one table every ingested file gets. A flat file has no table names to preserve, and calling it
#: after the file would put a user-chosen string into every query this module builds.
TABLE = "data"

MANIFEST = "ingest.json"

#: How much disk the whole cache may hold. Every entry is a full second copy of somebody's file, so
#: without a ceiling opening a handful of large exports quietly costs several gigabytes that nothing
#: ever asks about — a derived, rebuildable directory is the wrong thing to be the biggest one on the
#: drive. Generous enough that the working set of a session survives: four gigabyte-sized files.
MAX_CACHE_BYTES = 4 * 1024 * 1024 * 1024


def cache_dir() -> Path:
    """Where the derived databases live — under the group store, so it follows `data_root`.

    See `paths.ingested_dir`. This used to be `paths.root() / "ingested"`, which meant a user who had
    moved their data onto another drive still paid for every cache on the system one.
    """
    return paths.ingested_dir()


def _slot(path: Path) -> Path:
    """One directory per origin path, named for it. Same file, same slot, always — so a second open
    reuses the database rather than building a third."""
    digest = hashlib.sha1(str(path.resolve()).casefold().encode("utf-8")).hexdigest()[:8]
    return cache_dir() / f"{path.stem}-{digest}"


def _stamp(path: Path) -> dict:
    stat = path.stat()
    return {"origin": str(path), "size": stat.st_size, "mtime": int(stat.st_mtime)}


def worth_ingesting(path: Path) -> bool:
    """Whether this file is big enough, and flat enough, to be worth a database."""
    suffix = path.suffix.lower()
    if suffix not in sources._TABULAR | sources._JSON:
        return False                  # already a database, or not a format anything here can read
    try:
        return path.stat().st_size >= MIN_BYTES
    except OSError:
        return False


def cached(path: Path) -> Path | None:
    """The database for `path` if one is already built and still current, else None."""
    slot = _slot(path)
    manifest, db = slot / MANIFEST, slot / f"{TABLE}.db"
    if not (manifest.is_file() and db.is_file()):
        return None
    try:
        stored = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    current = _stamp(path)
    if (stored.get("size"), stored.get("mtime")) != (current["size"], current["mtime"]):
        return None                                    # edited since — see STALENESS above
    _mark_used(slot)
    return db


def _mark_used(slot: Path) -> None:
    """Record that this cache entry was just opened, by touching its manifest.

    The manifest's OWN mtime is free to mean this: staleness is decided by the origin's size and
    mtime, which are values stored INSIDE the file, so nothing reads the timestamp on it. That makes
    it the natural place to keep a last-used time, and a last-used time is what lets `sweep` evict
    the caches nobody has opened in weeks rather than whichever it happens to iterate last.
    """
    try:
        (slot / MANIFEST).touch()
    except OSError:
        pass                            # a read-only or vanished cache is not worth failing a read


def _slot_size(slot: Path) -> int:
    return sum(f.stat().st_size for f in slot.rglob("*") if f.is_file())


def sweep(budget: int | None = None) -> list[Path]:
    """Drop the caches that are no longer worth keeping. Returns what was deleted.

    TWO REASONS TO GO, and the first is not optional: a gigabyte-sized CSV leaves a gigabyte-sized
    database behind it, and a derived one, so nothing would ever name it again once the file it came
    from was moved, renamed or deleted.

    The second is the BUDGET (`MAX_CACHE_BYTES`). Every entry is a second full copy of a file the user
    still has, and there is no reason for the twentieth one to still be on the drive: least recently
    used goes first, until what is left fits. Approximate on purpose — the database `ensure` is about
    to build is not in the total yet, so the ceiling is where eviction starts rather than a limit the
    directory can never exceed. Precision here would mean predicting the size of a database from the
    size of a CSV.

    Called from `ensure`, so the tidying happens when a new one is about to be built and never on the
    read path. A directory Windows will not let go of (a database still open in another process) is
    left alone rather than half-deleted; the next sweep gets it.
    """
    budget = MAX_CACHE_BYTES if budget is None else budget
    dropped = []
    root = cache_dir()
    live: list[tuple[float, int, Path]] = []
    for slot in sorted(root.iterdir()) if root.exists() else []:
        if not slot.is_dir():
            continue
        manifest = slot / MANIFEST
        try:
            origin = json.loads(manifest.read_text(encoding="utf-8")).get("origin")
            used = manifest.stat().st_mtime
        except (OSError, ValueError):
            # No manifest, or an unreadable one: the remains of an ingest that could not finish, and
            # nothing can say which file it belonged to. That is exactly what should be swept.
            shutil.rmtree(slot, ignore_errors=True)
            dropped.append(slot)
            continue
        if origin and not Path(origin).exists():
            shutil.rmtree(slot, ignore_errors=True)
            dropped.append(slot)
            continue
        try:
            live.append((used, _slot_size(slot), slot))
        except OSError:
            continue

    kept = 0
    for used, size, slot in sorted(live, reverse=True):        # most recently used first
        kept += size
        if kept > budget:
            shutil.rmtree(slot, ignore_errors=True)
            if not slot.exists():
                dropped.append(slot)
                kept -= size
    return dropped


def ensure(path: Path, progress=None) -> Path:
    """The database for `path`, building it if it is missing or stale. Returns the file's path.

    Written to a temporary name and renamed at the end, so an ingest interrupted half way leaves no
    database that looks complete. A partial cache would be worse than none: it would answer queries,
    with a number that is a fraction of the truth and no sign that it is.
    """
    existing = cached(path)
    if existing is not None:
        return existing

    sweep()
    slot = _slot(path)
    slot.mkdir(parents=True, exist_ok=True)
    final, temp = slot / f"{TABLE}.db", slot / f"{TABLE}.building.db"
    temp.unlink(missing_ok=True)

    rows = 0
    conn = sqlite3.connect(temp)
    try:
        # Journal off and a big page cache: this database is derived and rebuilt from a file that is
        # still on disk, so durability during the build buys nothing and costs most of the time.
        conn.execute("PRAGMA journal_mode = OFF")
        conn.execute("PRAGMA synchronous = OFF")
        for chunk in _chunks(path):
            chunk.to_sql(TABLE, conn, if_exists="append", index=False)
            rows += len(chunk)
            if progress:
                progress(rows)
        conn.commit()
    except Exception:
        conn.close()
        temp.unlink(missing_ok=True)
        raise
    conn.close()

    final.unlink(missing_ok=True)
    temp.replace(final)
    (slot / MANIFEST).write_text(
        json.dumps({**_stamp(path), "rows": rows, "built": int(time.time())}, indent=2),
        encoding="utf-8")
    return final


def _chunks(path: Path):
    """The file as a sequence of frames, never as one.

    Typing is NOT done here. `sources._normalize` reads types from the frame it is given, and it is
    applied by `sqlread.load` on the way out of the database — so a column is typed once, by the one
    function that decides that, rather than differently per chunk. A chunk that guessed `posted_at`
    was a timestamp while the next guessed text would write two different SQLite types into one
    column, which is exactly the sort of quiet disagreement this keeps out.
    """
    suffix = path.suffix.lower()
    if suffix in sources._TABULAR:
        separator = "\t" if suffix == ".tsv" else ","
        last: Exception | None = None
        for encoding in ("utf-8-sig", "utf-16", "cp1252", "latin-1"):
            try:
                reader = pd.read_csv(path, sep=separator, encoding=encoding,
                                     chunksize=CHUNK_ROWS, low_memory=False,
                                     **sources.csv_shape(path, separator, encoding))
                # THE FIRST CHUNK DECIDES THE TYPES, and every later one is cast to match. Reading
                # the file as text would have been simpler and would have cost every number its
                # type: `_normalize` coerces timestamps and `price_amount`, not columns in general,
                # so an ingested CSV would arrive with no numeric column, no range slider and no
                # measure to average. Letting each chunk infer for itself is the other failure —
                # SQLite would take INTEGER from one chunk and TEXT from the next for one column,
                # and `sqlread` would then read the column as text because that is what it now is.
                types: dict | None = None
                for chunk in reader:
                    if types is None:
                        types = {c: t for c, t in chunk.dtypes.items()}
                    else:
                        chunk = _recast(chunk, types)
                    yield _storable(chunk)
                return
            except (UnicodeDecodeError, UnicodeError) as e:
                last = e                               # same ladder as `sources._read_tabular`
        raise ValueError(f"could not decode {path.name} as text") from last
    if suffix in {".jsonl", ".ndjson"}:
        # Read by hand rather than with `read_json(lines=True)`, so the records go through
        # `sources._flatten` — the fan-out that turns one post carrying five listings into five rows,
        # and a `contact` object into columns. Without it a nested export would arrive here as a
        # column of serialised JSON while the frame path fanned it out, which is not a difference in
        # presentation: it is a different number of rows.
        batch: list = []
        with path.open("r", encoding="utf-8-sig", errors="replace") as fh:
            for line in fh:
                if not line.strip():
                    continue
                batch.append(json.loads(line))
                if len(batch) >= CHUNK_ROWS:
                    yield _records(batch)
                    batch = []
        if batch:
            yield _records(batch)
        return
    if suffix == ".json":
        # A single JSON document has no line structure to chunk on: it has to be parsed whole, and a
        # file big enough to matter here is one someone should be handing us as JSONL. Read once and
        # hand it over in slices so at least the database write stays bounded.
        frame = _storable(sources._read_json(path))
        for start in range(0, len(frame), CHUNK_ROWS):
            yield frame.iloc[start:start + CHUNK_ROWS]
        return
    raise ValueError(f"unsupported file type '{suffix}'")


def _records(batch: list) -> pd.DataFrame:
    """One batch of JSON records as a storable frame, fanned out exactly as the frame path does."""
    return _storable(pd.DataFrame(sources._flatten(batch)))


def _recast(chunk: pd.DataFrame, types: dict) -> pd.DataFrame:
    """Later chunks, typed like the first one — column by column, so one that cannot be cast is left
    as it came rather than taking the whole chunk down with it.

    The alternative, `astype(types, errors="ignore")`, is deprecated in pandas and all-or-nothing
    anyway: one column of `n/a` in chunk 40 would silently leave the other 59 columns untyped too,
    and SQLite would take its column types from whichever chunk happened to be first.
    """
    for column, dtype in types.items():
        if column in chunk.columns and chunk[column].dtype != dtype:
            try:
                chunk[column] = chunk[column].astype(dtype)
            except (TypeError, ValueError):
                pass
    return chunk


def _storable(frame: pd.DataFrame) -> pd.DataFrame:
    """Make a frame something SQLite can hold, without changing what it says.

    Two kinds of cell need it, and only two:

    NESTED VALUES. JSON routinely nests, and `to_sql` raises `InterfaceError` on the first object it
    cannot bind. Serialising them keeps the column readable, and for the one nested column Rowsetta
    produces itself — `attrs` — it is the form the reader already expects: `sources._normalize`
    parses that JSON back and expands it into `attr_*` columns, so a collected database read through the
    ingest has exactly the columns it has read through a frame.

    BOOLEANS, written as the text `True`/`False` — `str(bool)`, which is also what the frame path
    puts in a cell and on a bar label. SQLite has no boolean type; stored as 0 and 1 the column would
    come back as a number, gaining a meaningless range slider and losing its true/false checklist.
    `sqlread._looks_boolean` recognises this text as the boolean it is, so both paths describe the
    column the same way.
    """
    out = frame.copy()
    for column in out.columns:
        values = out[column]
        if values.dtype == bool or (values.dtype == object
                                    and values.map(lambda v: isinstance(v, bool)).any()):
            out[column] = values.map(lambda v: str(v) if isinstance(v, bool) else v)
            continue
        if values.dtype == object and values.map(lambda v: isinstance(v, (dict, list))).any():
            out[column] = values.map(
                lambda v: json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v)
    return out

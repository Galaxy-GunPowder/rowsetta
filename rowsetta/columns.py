"""Translate any column of any table — CSV, TSV, JSON, JSONL or SQLite — in place.

Nothing here knows what your table holds: you name a file, name the columns holding text, name the languages, and
each one grows a sibling column beside it.

    python -m rowsetta.columns --file reviews.csv --columns body --to ja
    python -m rowsetta.columns --file data.db --table tickets \\
        --columns subject,body --from auto --to en,vi --limit 500

The engine is Chrome's built-in on-device Translator API (see `engine.py` for how it is driven).
That is what makes this worth shipping: no API key, no per-character bill, no GPU, and the text
never leaves the machine.

Three rules the write path follows, each learned from a way this could destroy someone's data:

*Never overwrite the original.* A translation of `body` lands in `body__ja`, and a second target
in `body__en`. Chrome's translation is lossy in ways that matter — on a real post "Giá 8tr5/tháng"
came back as "Price 8 million/month", quietly dropping 500,000 VND — so the source text has to stay
readable next to it, and anything parsed for meaning must be parsed from the original.

*Never reformat what you did not translate.* CSVs are read as raw strings, not parsed values, so a
zip code of `01234`, a 20-digit account number and a date the reader would have "helpfully"
normalised all survive the round trip byte for byte.

*Never lose a long run.* Progress is flushed to disk every `_FLUSH_ROWS` rows and on the way out of
an interrupt, so stopping a 40-minute pass over 10,000 rows keeps everything already translated —
and re-running skips it, because a cell that already holds a translation is not translated twice.
"""
from __future__ import annotations

import argparse
import asyncio
import copy
import json
import os
import shutil
import sqlite3
import sys
import time
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from . import browser, engine

#: The name this pass answers to when something asks it to stop — see `engine.request_stop`.
STOP_JOB = "translate"

#: Separator between a column and the language it was translated into. Two underscores, so a
#: column that genuinely is called `title_en` is never mistaken for a translation of `title`.
LANG_SEP = "__"

#: How often a long run is written back to disk. Every row would rewrite a 10 MB CSV per cell;
#: never would lose the whole pass to one Ctrl+C. SQLite commits per row regardless — that is
#: cheap there and costs nothing to be safe about.
_FLUSH_ROWS = 200

#: Chrome's Translator API takes a while on very long strings and the useful signal is at the top
#: anyway. Matches translate.py's own cap.
_MAX_CHARS = 5000


def translated_name(column: str, lang: str) -> str:
    return f"{column}{LANG_SEP}{lang}"


# --------------------------------------------------------------------------------------------
# Tables — one interface over the four storage formats
# --------------------------------------------------------------------------------------------

class Table:
    """A rectangle of text that can be read, added to, and written back where it came from.

    Rows are plain dicts of `str -> str`. Everything is a string on purpose: this class must be
    able to put a file back the way it found it, and the moment a value is parsed into an int or a
    date, the way it was written is gone.
    """

    def __init__(self, path: Path):
        self.path = path
        self.rows: list[dict] = []
        self.columns: list[str] = []
        self._backed_up = False

    # -- reading ---------------------------------------------------------------------------
    def load(self) -> "Table":
        raise NotImplementedError

    # THREE WAYS TO READ, AND THE REASON THERE ARE THREE. A pass needs the row COUNT before it
    # starts (the progress bar is denominated in cells), a SAMPLE to guess which columns hold prose
    # and to detect a language, and then the rows THEMSELVES, once, in order. Only the third is
    # proportional to the file, and separating them is what lets a database answer the first two
    # without reading it: `self.rows` is the whole table in memory, which for a flat file is
    # unavoidable — it is rewritten wholesale to gain a column — and for an 800 MB database was
    # simply a second way to run out of memory after the working copy stopped being one.

    def row_count(self, limit: int | None = None) -> int:
        return min(len(self.rows), limit) if limit else len(self.rows)

    def iter_rows(self, limit: int | None = None):
        """Every row, in file order, as a dict of `str -> str`. Read once; do not re-iterate."""
        return iter(self.rows[:limit] if limit else self.rows)

    def sample(self, count: int) -> list[dict]:
        """The first `count` rows, for the guesses that only need a taste of the data."""
        return self.rows[:count]

    # -- writing ---------------------------------------------------------------------------
    def add_column(self, name: str) -> None:
        if name not in self.columns:
            self.columns.append(name)

    def flush(self) -> None:
        raise NotImplementedError

    def backup_once(self) -> Path | None:
        """Copy the original beside itself, the first time anything is about to change it.

        Once per run, not once per flush, and never for a run that translates nothing. The stamp
        in the name means a second run a week later does not overwrite the week-old original.

        Skipped entirely inside a working copy. When the viewer runs a pass it hands over a copy
        (`workspace.begin`) and the user's own file is already untouched, so a sibling here would
        be a second full copy of a file that is itself a full copy — a 2 GB database duplicated
        twice for one run. The CLI, which is pointed straight at somebody's file, still gets one.
        """
        if self._backed_up:
            return None
        self._backed_up = True
        from . import workspace       # late: workspace imports paths, this module is a CLI entry
        if workspace.is_inside(self.path):
            return None
        target = self.path.with_name(
            f"{self.path.stem}.backup-{time.strftime('%Y%m%d-%H%M%S')}{self.path.suffix}")
        shutil.copy2(self.path, target)
        return target


def with_extras(header: list[str], extra: int) -> list[str]:
    """The header, plus a name for each value a row holds beyond it.

    A row longer than its header is usually an unquoted comma. Its last values have no name, and
    without one they were dropped here while pandas shifted every column to make room for them.
    """
    names = list(header)
    for i in range(1, extra + 1):
        name = f"extra_{i}"
        while name in names:
            name += "_"
        names.append(name)
    return names


class _DelimitedTable(Table):
    """CSV/TSV, read and written as raw text.

    csv rather than pandas here, precisely because pandas is good at inferring types and this code
    must not: `read_csv` would turn `01234` into 1234 and `1/2` into a date, and writing that back
    would corrupt columns nobody asked to touch.
    """

    def __init__(self, path: Path):
        super().__init__(path)
        self.delimiter = "\t" if path.suffix.lower() == ".tsv" else ","
        self.encoding = "utf-8"

    def load(self) -> "Table":
        import csv
        import io
        text, self.encoding = _read_text(self.path)
        # StringIO, never text.splitlines(): a quoted field may legitimately contain newlines, and
        # the description columns this tool exists to translate are exactly where that happens.
        # Splitting first tears one such row into several malformed ones.
        reader = csv.DictReader(io.StringIO(text, newline=""), delimiter=self.delimiter)
        header = list(reader.fieldnames or [])
        self.rows, widest = [], 0
        for row in reader:
            extra = row.pop(None, None) or []
            while extra and not extra[-1].strip():     # a trailing comma is not a value
                extra.pop()
            widest = max(widest, len(extra))
            clean = {k: (v if v is not None else "") for k, v in row.items()}
            clean.update(zip(with_extras(header, len(extra))[len(header):], extra))
            self.rows.append(clean)
        self.columns = with_extras(header, widest)
        return self

    def flush(self) -> None:
        import csv
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        # newline="" per the csv module's contract; without it Windows writes \r\r\n and every
        # other row of the resulting file is blank.
        with tmp.open("w", encoding="utf-8", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=self.columns, delimiter=self.delimiter,
                                    extrasaction="ignore")
            writer.writeheader()
            for row in self.rows:
                writer.writerow({c: row.get(c, "") for c in self.columns})
        os.replace(tmp, self.path)


class _JsonTable(Table):
    """JSON array / JSONL / our own `{"listings": [...]}` wrapper.

    The wrapper is remembered so it can be put back: a file that arrived as an object with
    provenance fields beside its array must not come back as a bare array, or whatever reads it
    next breaks.
    """

    def __init__(self, path: Path):
        super().__init__(path)
        self.lines = path.suffix.lower() in {".jsonl", ".ndjson"}
        self._wrapper: dict | None = None
        self._key: str | None = None

    def load(self) -> "Table":
        text, _encoding = _read_text(self.path)
        text = text.strip()
        if self.lines:
            records = [json.loads(line) for line in text.splitlines() if line.strip()]
        else:
            payload = json.loads(text) if text else []
            if isinstance(payload, list):
                records = payload
            elif isinstance(payload, dict):
                for key in ("listings", "posts", "records", "rows", "data", "items"):
                    if isinstance(payload.get(key), list):
                        self._wrapper, self._key, records = payload, key, payload[key]
                        break
                else:
                    records = [payload]
            else:
                raise ValueError(f"{self.path.name} is not JSON records")

        self.rows = [r if isinstance(r, dict) else {"value": r} for r in records]
        seen: dict[str, None] = {}
        for row in self.rows:
            for key in row:
                seen.setdefault(key, None)
        self.columns = list(seen)
        return self

    def flush(self) -> None:
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        if self.lines:
            with tmp.open("w", encoding="utf-8") as fh:
                for row in self.rows:
                    fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        else:
            if self._wrapper is not None and self._key is not None:
                self._wrapper[self._key] = self.rows
                payload = self._wrapper
            else:
                payload = self.rows
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)


class _SqliteTable(Table):
    """One table of a SQLite database, updated in place and never held in memory.

    Unlike the file formats there is no rewrite: new columns are real columns and each row is
    UPDATEd by rowid, so a 2 GB database costs one ALTER and N small writes rather than a full
    copy per flush.

    NOR IS IT READ IN FULL. This class used to `fetchall()` the table into `self.rows` as strings
    before the first cell was translated, which on a group whose rows carry their whole original
    payload is a gigabyte-and-then-some of Python strings to translate one column of titles. Rows
    are streamed instead, on a connection of their own so that the UPDATEs a pass issues cannot
    disturb the cursor walking the table. `self.rows` stays empty here, and nothing reads it.

    A SIDECAR WORKING COPY is written the same way from the caller's side. Where a plain database
    grows a column with ALTER TABLE, a sidecar grows one in its own `__added__<table>` holder and
    the row is UPSERTed there by the origin's rowid — see `workspace`. Both are "one small write per
    cell"; only the destination differs, and it is decided once, in `load`.
    """

    def __init__(self, path: Path, table: str | None = None):
        super().__init__(path)
        self.table = table
        self.conn: sqlite3.Connection | None = None
        self._reader: sqlite3.Connection | None = None
        self._pending: list[tuple] = []
        self._sidecar = False
        self._added: list[str] = []

    # -- opening -------------------------------------------------------------------------
    def load(self) -> "Table":
        from . import workspace       # late: workspace imports paths, this module is a CLI entry
        self._sidecar = workspace.is_sidecar(self.path)
        self.conn = workspace.connect(self.path, write=True)
        self.conn.row_factory = sqlite3.Row
        self.table = self.table or _largest_table(self.conn)
        if not self.table:
            raise ValueError(f"{self.path.name} has no tables to translate")
        _assert_identifier(self.table)
        if self._sidecar:
            self._added = workspace.added_columns(self.conn, self.table)
        # The columns as the READER sees them: the origin's, then whatever earlier passes added. In a
        # sidecar that is the mirror view, which is the same list a full copy's table would give.
        self.columns = [r[1] for r in self.conn.execute(f'PRAGMA table_info("{self.table}")')]
        if not self.columns:
            raise ValueError(f"{self.path.name} has no table named {self.table!r}")
        return self

    # -- reading -------------------------------------------------------------------------
    def _select(self) -> str:
        """The query the row stream runs.

        For a sidecar this reads the origin's table and the holder side by side rather than the
        mirror view, because the write path needs the origin's `rowid` and a VIEW has none to give.
        The columns and their order are the view's all the same, so a pass sees the same row either
        way.
        """
        from . import workspace
        if not self._sidecar:
            return f'SELECT rowid AS _rowid, * FROM "{self.table}"'
        holder = workspace.added_table(self.table)
        selected = ", ".join(["o.rowid AS _rowid", "o.*"]
                             + [f'a."{c}"' for c in self._added])
        join = (f' LEFT JOIN "{holder}" a ON a."{workspace.ROWID_COLUMN}" = o.rowid'
                if self._added else "")
        return (f'SELECT {selected} FROM {workspace.ORIGIN}."{self.table}" o{join}')

    def row_count(self, limit: int | None = None) -> int:
        from . import workspace
        # Counted on the origin's own table in a sidecar, not through the mirror view: the answer is
        # the same and it does not run the join to arrive at it.
        target = f'{workspace.ORIGIN}."{self.table}"' if self._sidecar else f'"{self.table}"'
        total = int(self.conn.execute(f'SELECT COUNT(*) FROM {target}').fetchone()[0])
        return min(total, limit) if limit else total

    def iter_rows(self, limit: int | None = None):
        """The table, streamed. One row in memory at a time, plus whatever sqlite3 buffers.

        A SECOND CONNECTION reads it. SQLite gives no promise about a SELECT whose table is being
        written by the same connection part-way through the scan, and this pass writes every few
        hundred rows by design — so the reader is its own connection, opened read-only, and the
        writer never touches what it is walking.
        """
        from . import workspace
        self._reader = workspace.connect(self.path)
        self._reader.row_factory = sqlite3.Row
        sql = self._select()
        if limit:
            sql += f" LIMIT {int(limit)}"
        cursor = self._reader.execute(sql)
        try:
            for row in cursor:
                yield {k: ("" if row[k] is None else str(row[k])) for k in row.keys()}
        finally:
            cursor.close()
            self._reader.close()
            self._reader = None

    def sample(self, count: int) -> list[dict]:
        rows = self.conn.execute(f"{self._select()} LIMIT {int(count)}").fetchall()
        return [{k: ("" if row[k] is None else str(row[k])) for k in row.keys()} for row in rows]

    # -- writing -------------------------------------------------------------------------
    def add_column(self, name: str) -> None:
        super().add_column(name)
        _assert_identifier(name)
        from . import workspace
        if self._sidecar:
            return self._add_sidecar_column(name, workspace)
        existing = {r[1] for r in self.conn.execute(f'PRAGMA table_info("{self.table}")')}
        if name not in existing:
            self.backup_once()
            self.conn.execute(f'ALTER TABLE "{self.table}" ADD COLUMN "{name}" TEXT')
            self.conn.commit()

    def _add_sidecar_column(self, name: str, workspace) -> None:
        """Make room for a new column in the sidecar, and rebuild the views that show it."""
        holder = workspace.added_table(self.table)
        self.conn.execute(
            f'CREATE TABLE IF NOT EXISTS "{holder}" '
            f'("{workspace.ROWID_COLUMN}" INTEGER PRIMARY KEY)')
        if name not in workspace.added_columns(self.conn, self.table):
            self.conn.execute(f'ALTER TABLE "{holder}" ADD COLUMN "{name}" TEXT')
        self.conn.commit()
        self._added = workspace.added_columns(self.conn, self.table)
        # The mirror views name their columns one by one, so a column added after they were built is
        # invisible until they are rebuilt — including in the joined view a group's schema declares.
        workspace.mount(self.conn)

    def stage(self, row: dict, column: str, value: str) -> None:
        self._pending.append((value, row["_rowid"], column))

    def flush(self) -> None:
        if not self.conn:
            return
        from . import workspace
        holder = workspace.added_table(self.table) if self._sidecar else None
        for value, rowid, column in self._pending:
            if self._sidecar:
                # One statement, so a row the pass reaches for the first time and a row it is adding
                # a second column to are the same case. The rowid is the origin's, and the holder's
                # primary key, so this is an insert or a one-row update and never a scan.
                self.conn.execute(
                    f'INSERT INTO "{holder}" ("{workspace.ROWID_COLUMN}", "{column}") '
                    f'VALUES (?, ?) ON CONFLICT("{workspace.ROWID_COLUMN}") '
                    f'DO UPDATE SET "{column}" = excluded."{column}"', (rowid, value))
            else:
                self.conn.execute(
                    f'UPDATE "{self.table}" SET "{column}" = ? WHERE rowid = ?', (value, rowid))
        self._pending.clear()
        self.conn.commit()

    def close(self) -> None:
        if self.conn:
            self.conn.close()
            self.conn = None


def _writable_table_names(conn: sqlite3.Connection) -> list[str]:
    """The tables a pass may add a column to, whichever kind of database this connection is on.

    In a sidecar working copy the real tables belong to the ORIGIN, attached beside it: `main` holds
    only the `__added__` holders and the mirror views. Asking `main.sqlite_master` there would offer
    a translation of `__added__posts`, a table of one rowid and one column.
    """
    from . import workspace
    return [name for name, kind in workspace.objects(conn) if kind == "table"]


def _largest_table(conn: sqlite3.Connection) -> str | None:
    """The table with the most rows — the sensible default when the user did not say.

    Guessing at all is a judgement call, but a one-table database is the common case and making
    everyone pass --table for it is friction for nothing. Ties break on name for determinism.
    """
    names = _writable_table_names(conn)
    best, best_count = None, -1
    for name in sorted(names):
        _assert_identifier(name)
        try:
            count = conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
        except sqlite3.Error:
            continue
        if count > best_count:
            best, best_count = name, count
    return best


def list_tables(path: Path) -> list[str]:
    """Every user table in a SQLite file, largest first; empty for the flat formats.

    The UI needs this because "most rows" is a bad default for a database whose prose lives in a
    smaller table than its numbers — collected data puts text in `posts` and one row per item in
    the larger `listings`, so the guess lands on the table with nothing to translate.
    """
    if path.suffix.lower() not in {".db", ".sqlite", ".sqlite3"}:
        return []
    from . import workspace       # late: workspace imports paths, this module is a CLI entry
    conn = workspace.connect(path)
    try:
        names = _writable_table_names(conn)
        counted = []
        for name in names:
            try:
                _assert_identifier(name)
                counted.append((conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0],
                                name))
            except (sqlite3.Error, ValueError):
                continue
        return [name for _count, name in sorted(counted, reverse=True)]
    finally:
        conn.close()


def _assert_identifier(name: str) -> None:
    """Refuse a table/column name that could break out of its quotes.

    These names come from a file the user opened, not from us, and they are interpolated into DDL
    that cannot be parameterised. A double quote is the only character that escapes a quoted
    identifier, so rejecting it (and NULs) is sufficient and keeps legitimate names with spaces,
    dots and unicode working.
    """
    if '"' in name or "\x00" in name:
        raise ValueError(f"unsupported name {name!r}: double quotes and NULs are not allowed")


def _read_text(path: Path) -> tuple[str, str]:
    """File contents as text, and the encoding that worked.

    Spreadsheet exports are routinely UTF-8 with a BOM (utf-8-sig strips it; plain utf-8 leaves it
    glued to the first header, so `id` silently becomes `\\ufeffid`) or, on Windows, cp1252.
    """
    for encoding in ("utf-8-sig", "utf-16", "cp1252", "latin-1"):
        try:
            return path.read_text(encoding=encoding), encoding
        except (UnicodeDecodeError, UnicodeError):
            continue
    raise ValueError(f"could not decode {path.name} as text")


def open_table(path: Path, table: str | None = None) -> Table:
    """The right Table for this file, loaded and ready."""
    suffix = path.suffix.lower()
    if suffix in {".db", ".sqlite", ".sqlite3"}:
        return _SqliteTable(path, table).load()
    if suffix in {".csv", ".tsv"}:
        return _DelimitedTable(path).load()
    if suffix in {".json", ".jsonl", ".ndjson"}:
        return _JsonTable(path).load()
    raise ValueError(f"unsupported file type '{suffix}'")


#: `(path, table) -> (fingerprint, description)`. One entry per open source and its tables, which is
#: all any reader has — this is here to serve the same file repeatedly, not to remember every file.
_DESCRIBED: dict[tuple, tuple] = {}
_DESCRIBED_MAX = 8


def describe(path: Path, table: str | None = None) -> dict:
    """Columns, row count and which columns look like prose — for the UI's column pickers.

    MEMOIZED on `workspace.fingerprint`, for the same reason `sqlread.describe` is: this is a full
    read for every format but SQLite. `open_table` on a CSV parses the whole file to count its rows,
    and the panel asks on open, again on every table change, and once more when a run starts — where
    the row count is what prices the run (`pace`). Paying for a second parse of an 800 MB CSV to learn
    a number the panel was shown a moment ago is the cost this removes. The fingerprint is size and
    mtime, so a file edited underneath us is described again without anything having to say so.

    "Looks like prose" is a heuristic, and it only ever pre-ticks a checkbox: a column of 40-char
    average text is almost certainly worth translating and a column of ISO dates is not, but the
    user can always override. Getting it right most of the time saves picking through 60 columns.

    `suggested` is ordered MOST PROSE FIRST, not in column order. The enrich panel pre-ticks the
    first one as the column its model should read, and in column order that was `group_name` — a
    column holding the same eleven words on every row — while the post's actual text sat six
    places down.

    SERIALIZED JSON IS NOT PROSE, and excluding it is not a nicety. a collected row keeps its whole
    original payload in `raw_json`: by average length it is the longest text in the table by far,
    so every "longest is likeliest" rule puts it first. Pre-ticked, it is a request to spend an
    hour translating megabytes of machine-readable punctuation — or to hand a 1.5B model a wall of
    JSON and ask what city it mentions. Detected by what the values ARE, not by the column's name.
    """
    from . import workspace       # late: workspace imports paths, this module is a CLI entry
    key = (str(Path(path).resolve()).casefold(), table)
    stamp = workspace.fingerprint(path)
    hit = _DESCRIBED.get(key)
    if hit is not None and hit[0] == stamp:
        # A copy, because callers hand this dict onwards — `viewer._enrich` reads `columns` out of it
        # and the endpoints serialise it — and one that mutated the entry would change what every
        # later reader sees.
        return copy.deepcopy(hit[1])

    opened = open_table(path, table)
    try:
        sample = opened.sample(200)
        scored = []
        for column in opened.columns:
            if column.startswith("_rowid") or LANG_SEP in column:
                continue
            values = [str(r.get(column) or "") for r in sample]
            filled = [v for v in values if v.strip()]
            if not filled:
                continue
            average = sum(len(v) for v in filled) / len(filled)
            has_letters = any(any(ch.isalpha() for ch in v) for v in filled)
            if average >= 12 and has_letters and not _is_serialized(filled):
                scored.append((average, column))
        described = {"table": getattr(opened, "table", None),
                     "columns": [c for c in opened.columns if not c.startswith("_rowid")],
                     "rows": opened.row_count(),
                     "suggested": [c for _average, c in sorted(scored, reverse=True)]}
        if len(_DESCRIBED) >= _DESCRIBED_MAX:
            _DESCRIBED.clear()      # a reader works on one dataset; a plain reset is enough here
        _DESCRIBED[key] = (stamp, described)
        return copy.deepcopy(described)
    finally:
        if isinstance(opened, _SqliteTable):
            opened.close()


def _is_serialized(values: list[str]) -> bool:
    """Whether a column holds JSON documents rather than text somebody wrote.

    A cheap check on purpose — the first character and one parse, over a handful of values. A
    column of prose that happens to start with a brace is vanishingly rare; a column of payloads
    that does is the norm.
    """
    candidates = [v.strip() for v in values[:20] if v.strip()]
    if not candidates:
        return False
    hits = 0
    for value in candidates:
        if value[0] not in "{[":
            continue
        try:
            json.loads(value)
        except ValueError:
            continue
        hits += 1
    return hits >= max(1, len(candidates) // 2)


# --------------------------------------------------------------------------------------------
# The pass itself
# --------------------------------------------------------------------------------------------

async def translate_table(opened: Table, columns: list[str], source: str, targets: list[str],
                          driver, retranslate: bool = False, limit: int | None = None) -> dict:
    """Fill `<column>__<lang>` for every requested column and language.

    Returns a summary dict. Cells that already hold a translation are skipped unless
    `retranslate`, which is what makes a re-run after an interrupt cheap rather than a restart.
    """
    missing = [c for c in columns if c not in opened.columns]
    if missing:
        raise ValueError(f"no such column(s): {', '.join(missing)} — "
                         f"file has {', '.join(opened.columns)}")

    # The count first, the rows later. The progress bar needs a denominator before the first cell,
    # and a database can answer that without being read — see `Table.iter_rows`.
    row_total = opened.row_count(limit)
    for column in columns:
        for lang in targets:
            opened.add_column(translated_name(column, lang))

    translator = engine.BrowserTranslator(driver, source)
    ok, err = await translator.start()
    if not ok:
        raise RuntimeError(f"Chrome's translator is unavailable: {err}")

    # Download each model up front. Doing it inline on the first cell stalls one Runtime.evaluate
    # for the whole ~80s fetch and can fail silently — the bug that left an entire vi->th run with
    # nothing translated.
    concrete = source
    if concrete == engine.AUTO:
        concrete = await _detect(translator, opened.sample(200), columns)
    for lang in targets:
        if concrete and concrete != engine.AUTO and concrete != lang:
            ok, err = await translator.download(
                concrete, lang, progress_cb=lambda f: print(f"@@DL {f:.4f}", flush=True))
            if ok:
                engine.mark_downloaded(concrete, lang)
            else:
                print(f"@@DL error {err}", flush=True)
    await translator.forget_pairs()
    print("@@DL done", flush=True)

    total = row_total * len(columns) * len(targets)
    engine.emit_progress(0, total)

    # Repeated strings are the norm in exported data (a category, a boilerplate footer, a
    # duplicated listing), and a cache turns each repeat from a ~200ms round trip into a lookup.
    cache: dict[tuple[str, str], str] = {}
    done = filled = skipped = failed = 0
    last_error = None
    since_flush = 0

    try:
        for row in opened.iter_rows(limit):
            for column in columns:
                text = (row.get(column) or "").strip()
                for lang in targets:
                    # Between cells is the only safe place to stop — the KeyboardInterrupt unwinds
                    # into the `finally` below, which flushes everything translated so far.
                    if engine.stop_requested(STOP_JOB):
                        raise KeyboardInterrupt
                    done += 1
                    name = translated_name(column, lang)
                    if not text:
                        skipped += 1
                        engine.emit_progress(done, total)
                        continue
                    if not retranslate and (row.get(name) or "").strip():
                        skipped += 1
                        engine.emit_progress(done, total)
                        continue

                    key = (text, lang)
                    if key in cache:
                        out = cache[key]
                    else:
                        try:
                            out, _detected, error = await translator.translate(
                                text[:_MAX_CHARS], lang)
                        except Exception as e:  # noqa: BLE001 — one bad cell must not end the run
                            out, error = None, f"{type(e).__name__}: {e}"
                        if error:
                            failed += 1
                            last_error = f"{lang}: {error}"
                            engine.emit_progress(done, total)
                            continue
                        # A None output means the text was already in the target language, which
                        # is a legitimate answer: store the original so the column is complete and
                        # the row is not retried on the next run.
                        out = out if out is not None else text
                        cache[key] = out

                    opened.backup_once()
                    row[name] = out
                    if isinstance(opened, _SqliteTable):
                        opened.stage(row, name, out)
                    filled += 1
                    since_flush += 1
                    engine.emit_progress(done, total)

            if since_flush >= _FLUSH_ROWS:
                opened.flush()
                since_flush = 0
    finally:
        # Runs on the way out of an interrupt too — that is the whole point of the try.
        if filled:
            opened.flush()
        # The flag belongs to the run that consumed it; left behind it would abort the next one.
        engine.clear_stop(STOP_JOB)

    return {"translated": filled, "skipped": skipped, "failed": failed, "error": last_error,
            "rows": row_total, "columns": columns, "targets": targets,
            "source": concrete or source}


async def _detect(translator, rows: list[dict], columns: list[str]) -> str:
    """Detect the source language from the first cell that has any text in it."""
    for row in rows:
        for column in columns:
            text = (row.get(column) or "").strip()
            if not text:
                continue
            _out, detected, _err = await translator.translate(text[:_MAX_CHARS], None)
            if detected and detected not in (engine.AUTO, "und"):
                return detected
            return engine.AUTO
    return engine.AUTO


# --------------------------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------------------------

async def translate_path(path: Path, table: str | None, columns: list[str], source: str,
                         targets: list[str], retranslate: bool = False,
                         limit: int | None = None) -> dict:
    """Open a file, translate the named columns, close it. The whole pass, without a CLI.

    Factored out of `_run` so a caller that is not a person at a terminal — `capture.py`, which
    must translate before the AI pass can read anything — gets exactly the same browser setup and
    the same summary, rather than a second implementation that drifts from this one.
    """
    opened = open_table(path, table)
    try:
        # Headless and attaching to a running Chrome when there is one, so this can run alongside
        # anything else driving the browser without fighting over the profile or the debug port.
        async with browser.translator_browser(headless=True) as (driver, _attached):
            return await translate_table(opened, columns, source, targets, driver,
                                         retranslate=retranslate, limit=limit)
    finally:
        if isinstance(opened, _SqliteTable):
            opened.close()


def translate_sync(path: Path, table: str | None, columns: list[str], targets: list[str],
                   source: str = engine.AUTO, retranslate: bool = False,
                   limit: int | None = None) -> dict:
    """`translate_path` for a caller that is not already running an event loop."""
    return asyncio.run(translate_path(path, table, columns, source, targets,
                                      retranslate=retranslate, limit=limit))


async def _run(path: Path, table: str | None, columns: list[str], source: str,
               targets: list[str], retranslate: bool, limit: int | None) -> int:
    try:
        summary = await translate_path(path, table, columns, source, targets,
                                       retranslate=retranslate, limit=limit)
    except KeyboardInterrupt:
        print("\n[stopped — everything translated so far has been saved]")
        return 130

    print(f"\n{path.name}: {summary['translated']} translated · "
          f"{summary['skipped']} needed none · {summary['failed']} failed")
    if summary["error"]:
        print(f"  last error: {summary['error']}")
    print(f"  new columns: "
          f"{', '.join(translated_name(c, l) for c in columns for l in targets)}")
    return 0


def main(argv=None) -> int:
    engine.install_stop_handlers()
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--file", required=True, help="CSV, TSV, JSON, JSONL or SQLite file")
    parser.add_argument("--table", help="which SQLite table (default: the one with most rows)")
    parser.add_argument("--columns", help="comma-separated columns holding the text")
    parser.add_argument("--from", dest="source", default=engine.AUTO,
                        help="source language code, or 'auto' to detect")
    parser.add_argument("--to", dest="targets",
                        help="comma-separated target language codes, e.g. en,ja")
    parser.add_argument("--retranslate", action="store_true",
                        help="redo cells that already have a translation")
    parser.add_argument("--limit", type=int, help="only the first N rows (for a trial run)")
    parser.add_argument("--describe", action="store_true",
                        help="print the file's columns and row count as JSON, then exit")
    args = parser.parse_args(argv)

    path = Path(args.file).expanduser()
    if not path.is_file():
        print(f"no such file: {path}", file=sys.stderr)
        return 2

    if args.describe:
        print(json.dumps(describe(path, args.table), ensure_ascii=False, indent=2))
        return 0

    if not args.columns or not args.targets:
        print("--columns and --to are required (or use --describe to see what is available)",
              file=sys.stderr)
        return 2

    columns = [c.strip() for c in args.columns.split(",") if c.strip()]
    targets = [t.strip() for t in args.targets.split(",") if t.strip()]
    try:
        return asyncio.run(_run(path, args.table, columns, args.source, targets,
                                args.retranslate, args.limit))
    except KeyboardInterrupt:
        return 130
    except (ValueError, RuntimeError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

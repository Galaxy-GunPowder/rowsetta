"""Reading a SQLite source without materialising it — the path a gigabyte-sized database takes.

`sources.load_file` answers "give me this table as a frame", and for a 40 MB export that is the
right answer. For a 3 GB database it is fatal: `SELECT *` into pandas holds every value as a
Python object, so the bytes on disk become two to four times that in RAM, and one wide text column can be most of those bytes. A viewer
showing sixty rows and a bar chart would try to build a ten-gigabyte frame first.

WHAT IS PUSHED DOWN, AND WHAT DELIBERATELY IS NOT. The filters, the row counts, the distinct
values behind every checklist and the min/max behind every slider are computed by SQLite, from
disk, in constant memory. The aggregations — the tiles and the breakdown — are still computed by
pandas in `profile.py`, over a frame this module NARROWS first.

That split is on purpose. Mirroring `profile.py` in SQL would mean mirroring `sources._normalize`
too — its datetime inference, its `price_amount` coercion, its expansion of the `attrs` JSON column
into `attr_*` columns — and every one of those is a place where a hand-written SQL version would
quietly disagree with the pandas one and change a number on somebody's screen. The memory was never
in the arithmetic; it was in the columns. So the columns are what this narrows:

    analysis reads  the datetime, numeric and low-cardinality columns — never prose, never JSON
    grid reads      every column, but only `_TABLE_ROW_CAP` rows of it
    meta reads      nothing at all, in the sense that matters: SQL answers it in aggregate

AND `describe` IS MEMOIZED, keyed on the file's size and mtime. It is the expensive read of the
three — the aggregate one, over every column — and the front end asks for it again on every filter
click and every keystroke of a search, for an answer that cannot have changed unless the file did.

A collected database with a million rows narrows to `posted_ts`, `category`, `price_amount` and a
handful of others — tens of megabytes, whatever the file weighs — and `profile.py` gets exactly the
values it would have got before, so the tiles and charts are unchanged.

TYPES STILL COME FROM `_normalize`. Whatever this module loads is handed through it, so there is one
answer to "is this column a timestamp" and this file is not a second opinion. Two consequences worth
naming: the inference runs over the rows loaded rather than the whole table (a column that parses as
dates in 95% of a sample and 50% of the table could be typed differently than before — the gate is
90%, so it takes a genuinely mixed column to matter), and `SQL` classification here uses a CAPPED
distinct count, which is all `profile.CAT_MAX` needs to separate a category from prose.
"""
from __future__ import annotations

import copy
import sqlite3
import threading
from collections import OrderedDict
from pathlib import Path

import pandas as pd

from rowsetta import profile, sources, workspace

#: Enough distinct values to answer "is this a category or is it prose". Counting past the point
#: where the answer stops changing is a full scan of a text column for nothing: `COUNT(DISTINCT
#: description)` over a million posts to learn what `LIMIT 51` already proved.
_DISTINCT_PROBE = profile.CAT_MAX + 1

#: Rows sampled when deciding whether a text column holds timestamps. `_normalize` looks at 200 for
#: the same decision, so this matches it rather than inventing a second number.
_TYPE_SAMPLE = 200


def is_sqlite(path: Path | None) -> bool:
    return path is not None and path.suffix.lower() in sources._SQLITE


def connect(path: Path) -> sqlite3.Connection:
    """Read-only, so looking at someone's database can never modify it, and so a database another
    process is writing to still opens.

    Through `workspace`, which is what makes a working copy readable here: a database's working copy
    is a sidecar holding only the columns a pass added, and that function attaches the origin beside
    it so the tables read exactly as a full copy's would. Nothing in this file knows the difference.
    """
    return workspace.connect(path)


def _quote(name: str) -> str:
    """A quoted identifier, or a refusal. Mirrors `columns._assert_identifier`: a name carrying a
    double quote cannot be quoted safely and no query is built from it."""
    if '"' in name:
        raise ValueError(f"unusable column name: {name!r}")
    return f'"{name}"'


# ── describing the table, in aggregate ──────────────────────────────────────────────────

#: `(path, table) -> (fingerprint, description)`. Small on purpose: the entries are what a handful of
#: open sources need, and a reader works on one dataset at a time — this exists to serve the same
#: table over and over, not to remember every file ever opened.
_DESCRIBED: "OrderedDict[tuple[str, str], tuple[tuple, dict]]" = OrderedDict()
_DESCRIBED_MAX = 8
_DESCRIBED_LOCK = threading.Lock()


def describe(path: Path, table: str) -> dict:
    """Everything the filters and pickers need, computed by SQLite rather than by loading rows.

    Returns `{"rows": int, "columns": {name: {kind, nunique, nonnull, min, max, options}}}` where
    `kind` uses `profile`'s vocabulary — datetime / numeric / bool / categorical / text / empty — so
    the caller can hand it straight to the meta builder.

    MEMOIZED, and that is not an optimisation so much as the thing that makes the SQL path usable.
    Every `/api/query` calls this — a filter ticked, a chart's dimension changed, each debounced
    keystroke in the search box — and the answer cannot change unless the file does: these are the
    column kinds, the slider bounds and the checklist options, not the rows. Measured on an 842 MB
    group it is 15 seconds, and on an ingested 792 MB CSV 31, because what is left after the cheap
    probes is still one bounded scan for the min/max of every numeric and datetime column and one
    `GROUP BY` per categorical one. Paying that per interaction made a dataset this path can open a
    dataset nobody would sit through filtering.

    The key is the file's `workspace.fingerprint`, so a translation that adds a column, a capture
    that appends rows, or an edit to the user's own file all invalidate it on the next read without
    anything having to remember to say so. A COPY is returned: callers hand this dict to
    `build_meta`, and one that mutated a cached entry would change what every later reader sees.
    """
    key = (str(Path(path).resolve()).casefold(), table)
    stamp = workspace.fingerprint(path)
    with _DESCRIBED_LOCK:
        hit = _DESCRIBED.get(key)
        if hit is not None and hit[0] == stamp:
            _DESCRIBED.move_to_end(key)
            return copy.deepcopy(hit[1])

    desc = _describe(path, table)

    with _DESCRIBED_LOCK:
        _DESCRIBED[key] = (stamp, desc)
        _DESCRIBED.move_to_end(key)
        while len(_DESCRIBED) > _DESCRIBED_MAX:
            _DESCRIBED.popitem(last=False)
    return copy.deepcopy(desc)


def forget(path: Path | None = None) -> None:
    """Drop what `describe` remembers — everything, or one file's entries.

    The fingerprint already covers every way the DATA changes. This is for the ways the FILE does:
    a working copy saved over its origin or discarded leaves a path meaning a different dataset than
    it did a moment ago, and on Windows a copy may land with the mtime it was copied from.
    """
    target = str(Path(path).resolve()).casefold() if path is not None else None
    with _DESCRIBED_LOCK:
        for key in [k for k in _DESCRIBED if target is None or k[0] == target]:
            _DESCRIBED.pop(key, None)


def _describe(path: Path, table: str) -> dict:
    """`describe` without the memo — the queries themselves."""
    conn = connect(path)
    try:
        names = [r[1] for r in conn.execute(f"PRAGMA table_info({_quote(table)})")]
        if not names:
            # A view reports nothing through PRAGMA table_info on older SQLite; ask the query itself.
            cursor = conn.execute(f"SELECT * FROM {_quote(table)} LIMIT 0")
            names = [d[0] for d in cursor.description or []]
        names = [n for n in names if '"' not in n]

        total = int(conn.execute(f"SELECT COUNT(*) FROM {_quote(table)}").fetchone()[0])

        # KIND FIRST, from probes that stop early, and only then the aggregates. On a wide table
        # every full scan reads whole rows, `raw_json` included: the first version of this asked one
        # question per column with a scan of its own and took 33 seconds on an 827 MB group. Nothing
        # that decides a column's KIND needs more than a bounded number of rows to answer.
        info: dict[str, dict] = {name: _probe_column(conn, table, name) for name in names}

        # ONE scan for every bound the filters need: a slider's ends, a date range's ends.
        bounded = [n for n, i in info.items() if i["kind"] in ("numeric", "datetime")]
        if bounded:
            parts = ", ".join(f"MIN({_quote(n)}), MAX({_quote(n)})" for n in bounded)
            row = conn.execute(f"SELECT {parts} FROM {_quote(table)}").fetchone()
            for i, name in enumerate(bounded):
                lo, hi = row[i * 2], row[i * 2 + 1]
                if info[name]["kind"] == "numeric":
                    info[name]["min"] = None if lo is None else float(lo)
                    info[name]["max"] = None if hi is None else float(hi)
                else:
                    info[name]["min"], info[name]["max"] = _iso(lo), _iso(hi)

        # The checklists. One GROUP BY per categorical column, and by definition there are few of
        # them — a column with more distinct values than `CAT_MAX` is never one.
        for name, i in info.items():
            if i["kind"] != "categorical":
                continue
            col = _quote(name)
            # Most common first, which is the order someone scanning a filter for "the big ones"
            # expects. Ties break on the value, matching `profile._options` — see the note there.
            i["options"] = [str(v) for v, _n in conn.execute(
                f"SELECT {col}, COUNT(*) FROM {_quote(table)} WHERE {col} IS NOT NULL "
                f"GROUP BY {col} ORDER BY COUNT(*) DESC, {col} ASC LIMIT {profile.MULTI_MAX}")]
        return {"rows": total, "columns": info}
    finally:
        conn.close()


def _probe_column(conn, table: str, name: str) -> dict:
    """A column's kind and its capped cardinality, from queries that stop as soon as they can.

    `nonnull` is deliberately NOT counted. It cost a full scan per column, `profile` never reads it,
    and the one thing this file used it for — is the column entirely empty — the distinct probe
    answers on the way past.
    """
    col = _quote(name)
    out = {"kind": "empty", "nunique": 0, "nonnull": None, "min": None, "max": None,
           "options": []}

    # Capped distinct count — see `_DISTINCT_PROBE`. Exact up to CAT_MAX and reported as CAT_MAX+1
    # beyond it, which is the only thing any caller compares it against. The LIMIT is what makes
    # this cheap over a million distinct post bodies: it stops at fifty-one.
    nunique = int(conn.execute(
        f"SELECT COUNT(*) FROM (SELECT DISTINCT {col} FROM {_quote(table)} "
        f"WHERE {col} IS NOT NULL LIMIT {_DISTINCT_PROBE})").fetchone()[0])
    out["nunique"] = nunique
    if not nunique:
        return out                                  # nothing but NULLs — `kind` stays "empty"

    kinds = [r[0] for r in conn.execute(
        f"SELECT DISTINCT typeof({col}) FROM {_quote(table)} WHERE {col} IS NOT NULL LIMIT 5")]
    if kinds and set(kinds) <= {"integer", "real"}:
        out["kind"] = "numeric"
    elif _looks_boolean(conn, table, name, nunique):
        out["kind"] = "bool"
    elif _looks_temporal(conn, table, name):
        # The order `_normalize` asks in: does it hold timestamps, and failing that, is it a
        # category or is it prose.
        out["kind"] = "datetime"
    elif nunique <= profile.CAT_MAX and not _is_long_text(conn, table, name):
        out["kind"] = "categorical"
    else:
        out["kind"] = "text"
    return out


def _is_long_text(conn, table: str, name: str) -> bool:
    """Whether the values are too long to be a category — `profile.is_long_text`, asked in SQL.

    The same rule and the same sample size as the frame path, because a column that is a checklist in
    one engine and prose in the other is a difference the reader sees. It also pays for itself here:
    the `GROUP BY` that builds a checklist scans the whole column, so declining to build one over
    900-character values is most of what `describe` used to spend on a table with a long text column
    that happened to repeat itself.
    """
    col = _quote(name)
    sample = [r[0] for r in conn.execute(
        f"SELECT {col} FROM {_quote(table)} WHERE {col} IS NOT NULL LIMIT {_TYPE_SAMPLE}")]
    return profile.is_long_text([str(v) for v in sample])


#: What a boolean looks like once SQLite has it. There is no boolean type there, so a column pandas
#: would have typed `bool` arrives as this text (`ingest._storable` writes `str(bool)`) — and a column
#: holding only these words is a boolean whoever wrote it.
_BOOLEAN_WORDS = {"true", "false"}


def _looks_boolean(conn, table: str, name: str, nunique: int) -> bool:
    """Whether this column holds true/false and nothing else.

    Asked so the two read paths describe such a column the same way: `profile._kind` reports `bool`
    for it, which is a true/false checklist and a breakdown axis and NOT a measure — `SUM` of a
    boolean is a number about nothing. Read as a plain low-cardinality text column it would have
    become one, and the checklist would have listed whichever spelling the file used first.
    """
    if nunique > len(_BOOLEAN_WORDS):
        return False
    col = _quote(name)
    values = {str(r[0]).strip().lower() for r in conn.execute(
        f"SELECT DISTINCT {col} FROM {_quote(table)} WHERE {col} IS NOT NULL "
        f"LIMIT {len(_BOOLEAN_WORDS) + 1}")}
    return bool(values) and values <= _BOOLEAN_WORDS


def _looks_temporal(conn, table: str, name: str) -> bool:
    """The same two-part test `sources._normalize` applies, asked of a sample instead of a frame:
    the name hints at time OR the values look like timestamps, and then most of them actually parse.
    """
    col = _quote(name)
    sample = [r[0] for r in conn.execute(
        f"SELECT {col} FROM {_quote(table)} WHERE {col} IS NOT NULL LIMIT {_TYPE_SAMPLE}")]
    if not sample:
        return False
    series = pd.Series([str(v) for v in sample])
    hinted = any(h in sources._norm(name) for h in sources._TEMPORAL_HINTS)
    looks = series.str.contains(r"[-:/T]").mean() > 0.8
    if not (hinted or looks):
        return False
    return bool(sources._to_datetime(series).notna().mean() >= 0.9)


def _iso(value) -> str | None:
    """A date bound, parsed by the SAME function that types the frame path's columns.

    Not `pd.to_datetime` with this file's own arguments: `sources._to_datetime` decides whether these
    timestamps are tz-aware, and calling it keeps that decision in one place. Parsing it here instead
    produced naive bounds — `2026-07-01T08:30:00` where the frame path gives
    `2026-07-01T08:30:00+00:00` — so the date filter's ends moved by the reader's UTC offset
    depending on which engine had answered.
    """
    if value is None:
        return None
    stamp = sources._to_datetime(pd.Series([value])).iloc[0]
    return None if pd.isna(stamp) else pd.Timestamp(stamp).isoformat()


# ── meta, from the description rather than from a frame ─────────────────────────────────

#: Rowsetta's own JSON column. It is never a filter or a dimension in its own right: `_normalize`
#: expands it into `attr_*` columns and drops it, so offering the raw JSON as a checklist would
#: propose eighteen serialised objects as filter options while the columns the reader can actually
#: see are missing. `attrs_meta` supplies those instead.
_JSON_COLUMN = "attrs"


def attrs_meta(path: Path, table: str, desc: dict) -> dict | None:
    """Filters and dimensions for the `attr_*` columns, or None when the table has no `attrs`.

    Read as two columns over the whole table rather than as part of the analysis frame, because meta
    describes the WHOLE dataset — a slider's bounds must not shrink when the reader narrows the
    selection — while the analysis frame is filtered. Two columns of JSON is a real cost on a huge
    table and still a fraction of the row: the alternative is mirroring `frame._expand_attrs`'
    share-of-priced-listings rule in SQL, which would be a second implementation of the one thing
    that decides which attributes a dataset has.
    """
    if _JSON_COLUMN not in desc["columns"]:
        return None
    wanted = [_JSON_COLUMN]
    # `_expand_attrs` promotes a key by its share of PRICED listings, so the price column has to
    # come along or the rule is applied to a frame that has no prices and promotes nothing.
    for helper in ("price_amount", "price_currency"):
        if helper in desc["columns"]:
            wanted.append(helper)
    frame = load(path, table, wanted)
    if frame.empty:
        return None
    meta = profile.build_meta(frame)["profile"]
    return {
        "filters": [f for f in meta["filters"] if f["column"].startswith("attr_")],
        "dimensions": [d for d in meta["dimensions"] if d["column"].startswith("attr_")],
        "measures": [m for m in meta["measures"] if m["column"].startswith("attr_")],
    }


def build_meta(desc: dict, attrs: dict | None = None) -> dict:
    """`profile.build_meta`'s payload, built from SQL aggregates.

    Kept in step with that function deliberately — same shapes, same knobs, same order of columns —
    because the front end cannot tell which engine answered and must not have to.

    `attrs` is what `attrs_meta` returned, merged in where the JSON column sat so the `attr_*`
    columns appear in the reader's list in the position their source column occupied.
    """
    columns = desc["columns"]
    filters: list[dict] = []
    searchable: list[str] = []
    dimensions: list[dict] = []
    measures: list[dict] = []

    for col, info in columns.items():
        kind, nun = info["kind"], info["nunique"]
        label = profile._label(col)
        if col == _JSON_COLUMN:
            # Its expansions are added after this loop, not here. `_expand_attrs` APPENDS the
            # `attr_*` columns to the frame, so in the frame path they always sort after the table's
            # own columns — and each of these lists is a picker the reader reads in order.
            if attrs:
                filters.extend(attrs["filters"])
            continue
        if kind == "datetime":
            lo, hi = info["min"], info["max"]
            if lo and hi and lo < hi:
                filters.append({"column": col, "label": label, "kind": "date", "lo": lo, "hi": hi})
            dimensions.append({"column": col, "label": label, "kind": "datetime"})
        elif kind == "bool":
            # The same two options `profile.build_meta` offers, in the same order, spelled the same
            # way — and unconditionally, because a boolean column has two values whether or not both
            # of them turned up. `where_sql` matches them case-insensitively for that reason.
            filters.append({"column": col, "label": label, "kind": "multi",
                            "options": ["true", "false"]})
            dimensions.append({"column": col, "label": label, "kind": "bool"})
        elif kind == "categorical":
            if len(info["options"]) > 1:
                filters.append({"column": col, "label": label, "kind": "multi",
                                "options": info["options"]})
            if 1 < nun <= profile.CAT_MAX:
                dimensions.append({"column": col, "label": label, "kind": "categorical"})
        elif kind == "numeric":
            lo, hi = info["min"], info["max"]
            if (nun > profile.NUM_RANGE_MIN_DISTINCT and lo is not None and hi is not None
                    and lo < hi):
                filters.append({"column": col, "label": label, "kind": "range",
                                "min": lo, "max": hi})
            measures.append({"column": col, "label": label, "numeric": True})
            if 1 < nun <= profile.NUM_AS_DIM_MAX:
                dimensions.append({"column": col, "label": label, "kind": "categorical"})
        elif kind == "text":
            searchable.append(col)

    if attrs:
        dimensions.extend(attrs["dimensions"])
        # The NUMERIC expansions belong here, with the other numeric measures: the frame path
        # collects every numeric column in one pass before it falls back to text ones, so an
        # `attr_bedrooms` lands among the numbers and not after `post_id`.
        measures.extend(m for m in attrs["measures"] if m["numeric"])

    have = {m["column"] for m in measures}
    for col, info in columns.items():
        if (col not in have and col != _JSON_COLUMN
                and info["kind"] in ("text", "categorical", "datetime")
                and info["nunique"] > 1):
            measures.append({"column": col, "label": profile._label(col), "numeric": False})
    if attrs:
        measures.extend(m for m in attrs["measures"]
                        if not m["numeric"] and m["column"] not in have)

    cls = {c: {"kind": i["kind"], "nunique": i["nunique"]} for c, i in columns.items()
           if c != _JSON_COLUMN}
    return {"profile": {
        "filters": filters,
        "searchable": searchable,
        "dimensions": dimensions,
        "measures": measures,
        "aggs": profile._AGGS,
        "defaults": {"dim": profile._default_dim(cls), "agg": "count", "measure": None},
    }}


# ── filters, as SQL ─────────────────────────────────────────────────────────────────────

def where_sql(desc: dict, f: dict | None) -> tuple[str, list]:
    """The front end's filter state as a WHERE clause. Mirrors `profile.apply_filters` row for row.

    A column the current source does not have is skipped rather than refused: the page may still be
    holding the previous source's filter keys, which is the same tolerance the pandas path has.
    """
    columns = desc["columns"]
    clauses: list[str] = []
    params: list = []

    for col, vals in ((f or {}).get("multi") or {}).items():
        if col not in columns or not vals:
            continue
        wanted = [str(v) for v in vals]
        holes = ", ".join("?" for _ in wanted)
        if columns[col]["kind"] == "bool":
            # A boolean is matched case-insensitively, and it has to be: the checklist offers `true`
            # and `false` (as the frame path's does) while the value stored may be `True` — there is
            # only one boolean and every spelling of it means the same thing. The pandas path reaches
            # the same place by mapping the option strings onto real booleans.
            clauses.append(f"LOWER(CAST({_quote(col)} AS TEXT)) IN ({holes})")
            params.extend(v.lower() for v in wanted)
            continue
        # Compared as text, exactly as the pandas path does (`s.astype(str).isin(...)`), so a
        # numeric-looking category matches whichever way it is stored.
        clauses.append(f"CAST({_quote(col)} AS TEXT) IN ({holes})")
        params.extend(wanted)

    for col, rng in ((f or {}).get("range") or {}).items():
        if col not in columns or not rng:
            continue
        # NULLs are KEPT, as in `df[col].isna() | between(...)`. A range filter narrows the rows that
        # have a value; it is not a way of dropping the rows that do not.
        clauses.append(f"({_quote(col)} IS NULL OR {_quote(col)} BETWEEN ? AND ?)")
        params.extend([float(rng[0]), float(rng[1])])

    for col, rng in ((f or {}).get("date") or {}).items():
        if col not in columns or not rng:
            continue
        start = pd.to_datetime(rng[0])
        # A date input carries no time, so the end must cover the whole final day rather than
        # stopping at its midnight — the same +1 day the pandas path adds.
        end = pd.to_datetime(rng[1]) + pd.Timedelta(days=1)
        clauses.append(f"({_quote(col)} IS NOT NULL AND {_quote(col)} >= ? "
                       f"AND {_quote(col)} < ?)")
        params.extend([start.isoformat(sep=" "), end.isoformat(sep=" ")])

    query = ((f or {}).get("search") or "").strip().lower()
    if query:
        # `attrs` is excluded, and that is parity rather than taste: the pandas path searches the
        # columns the READER has, and by the time it searches, `_normalize` has expanded `attrs` into
        # `attr_*` columns and dropped the JSON itself. Leaving the raw JSON in this haystack made
        # `attrs` matchable by its own punctuation and key names — a row matching a search for a term
        # that appears nowhere the reader can see it.
        text_cols = [c for c, i in columns.items()
                     if i["kind"] in ("text", "categorical") and c != "attrs"]
        if text_cols:
            hay = " || ' ' || ".join(f"COALESCE({_quote(c)}, '')" for c in text_cols)
            for term in query.split():
                clauses.append(f"LOWER({hay}) LIKE ?")
                params.append(f"%{term}%")

    return (" AND ".join(clauses) if clauses else ""), params


def count_matching(path: Path, table: str, where: str, params: list) -> int:
    conn = connect(path)
    try:
        sql = f"SELECT COUNT(*) FROM {_quote(table)}"
        if where:
            sql += f" WHERE {where}"
        return int(conn.execute(sql, params).fetchone()[0])
    finally:
        conn.close()


# ── the two reads ───────────────────────────────────────────────────────────────────────

def analysis_columns(desc: dict) -> list[str]:
    """The columns worth loading to compute tiles and charts.

    Everything except prose. A `text` column — by definition here, one with more distinct values
    than `profile.CAT_MAX` — can be neither a filter checklist, a breakdown axis nor a measure that
    means anything, so loading a million post bodies to compute a bar chart of categories is pure
    cost. `attrs` is kept when present because `_normalize` expands it into the `attr_*` columns that
    ARE charted.
    """
    keep = [c for c, i in desc["columns"].items()
            if i["kind"] in ("datetime", "numeric", "bool", "categorical")]
    if "attrs" in desc["columns"] and "attrs" not in keep:
        keep.append("attrs")
    return keep


def load(path: Path, table: str, columns: list[str] | None = None, *, where: str = "",
         params: list | None = None, order_by: str | None = None,
         descending: bool = True, limit: int | None = None) -> pd.DataFrame:
    """A projected, filtered, optionally capped read, typed by `sources._normalize`."""
    cols = ", ".join(_quote(c) for c in columns) if columns else "*"
    sql = f"SELECT {cols} FROM {_quote(table)}"
    if where:
        sql += f" WHERE {where}"
    if order_by:
        sql += f" ORDER BY {_quote(order_by)} {'DESC' if descending else 'ASC'}"
    if limit is not None:
        sql += f" LIMIT {int(limit)}"
    conn = connect(path)
    try:
        raw = pd.read_sql_query(sql, conn, params=params or [])
    finally:
        conn.close()
    return sources._normalize(raw)


#: Rows per frame on a streaming read. What bounds memory during an export, so it is small enough
#: that the frame is nothing beside the file and big enough that neither `fetchmany` nor the CSV
#: writer is called often enough to matter.
STREAM_ROWS = 20_000


def iter_frames(path: Path, table: str, columns: list[str] | None = None, *, where: str = "",
                params: list | None = None, order_by: str | None = None,
                descending: bool = True, chunk: int = STREAM_ROWS):
    """The same read as `load`, in frames of `chunk` rows instead of one frame.

    For an export, where the whole selection has to be WRITTEN but never all held: a filtered slice
    of a gigabyte costs the slice under `load`, and an unfiltered export of it costs the gigabyte,
    which is the one read left in this file that could still exhaust memory. `fetchmany` walks the
    cursor, so what is resident is one frame and whatever SQLite buffers.

    Typed by `sources._normalize` per frame, exactly as `load` types its one. That makes each frame's
    own columns right and says nothing about the next one's — a chunk of nulls has no timestamps to
    find — so a caller writing one file out of many frames must fix the column list itself. That is
    what `export_columns` is for.
    """
    cols = ", ".join(_quote(c) for c in columns) if columns else "*"
    sql = f"SELECT {cols} FROM {_quote(table)}"
    if where:
        sql += f" WHERE {where}"
    if order_by:
        sql += f" ORDER BY {_quote(order_by)} {'DESC' if descending else 'ASC'}"
    conn = connect(path)
    try:
        cursor = conn.execute(sql, params or [])
        names = [d[0] for d in cursor.description or []]
        while True:
            rows = cursor.fetchmany(chunk)
            if not rows:
                return
            yield sources._normalize(pd.DataFrame(rows, columns=names))
    finally:
        conn.close()


def export_columns(path: Path, table: str, desc: dict, *, where: str = "",
                   params: list | None = None) -> list[str]:
    """The columns a streamed export carries, decided ONCE over the whole selection.

    One file has one header, and a header cannot be the first frame's opinion: `attrs` is expanded by
    a rule about which keys this dataset actually uses (`frame._expand_attrs`), so the first twenty
    thousand rows of a housing group would fix the header on the attributes THOSE rows happened to
    carry and the rest of the export would be reindexed onto it. Asking the question of the whole
    attrs column instead is the same read — and the same answer — as the frame path's.

    So this costs one projected read of `attrs` for a table that has one, and nothing at all for a
    table that does not, which is every file anybody but Rowsetta wrote.
    """
    plain = [c for c in desc["columns"] if c != _JSON_COLUMN]
    if _JSON_COLUMN not in desc["columns"]:
        return plain
    wanted = [_JSON_COLUMN] + [h for h in ("price_amount", "price_currency")
                               if h in desc["columns"]]
    frame = load(path, table, wanted, where=where, params=params)
    return plain + [c for c in frame.columns if c.startswith("attr_")]


def newest_datetime_column(desc: dict) -> str | None:
    """Which column the grid should sort by, newest first — the first datetime one, as the pandas
    path picks it. ISO text sorts chronologically, so SQLite needs no conversion to do this."""
    for col, info in desc["columns"].items():
        if info["kind"] == "datetime":
            return col
    return None

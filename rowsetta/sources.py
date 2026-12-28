"""Where the viewer's rows come from — files, and only files.

Every source resolves to a frame, whatever it was stored as. The loaders differ — CSV, TSV, JSON,
JSONL, SQLite — and the output is a DataFrame carrying THAT SOURCE'S columns.

Reading does not alter the dataset. This module adds no column, renames no column and fills no
blank; see `_normalize`, which is the whole of the policy and the reason it is short. The UI treats
a missing column as a filter it simply does not offer, rather than an error, so a one-column CSV of
prices is a legitimate, if boring, source — and a WAF log is a log, not a marketplace with an empty
price column. Deriving new columns is what the passes do, on request, in a working copy.

ONE READER, FOR EVERY DATASET. A database an extension made is a `.db` like any other, so every
feature works on it with no special case. A schema that wants its tables read together declares a
VIEW, which SQLite lists beside its tables.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pandas as pd

from . import frame, paths, workspace

#: Extensions `load` can open, in the order a file dialog should offer them.
FILE_SUFFIXES = (".db", ".sqlite", ".sqlite3", ".csv", ".tsv", ".json", ".jsonl", ".ndjson")

_TABULAR = {".csv", ".tsv"}
_JSON = {".json", ".jsonl", ".ndjson"}
_SQLITE = {".db", ".sqlite", ".sqlite3"}

# There is deliberately no alias table and no guaranteed-column list here any more. Both used to
# exist: names like `time`, `city` and `price` were renamed onto Rowsetta's own vocabulary, and any
# column the viewer read was injected blank when a file lacked it. Together they turned every file
# into a marketplace — see `_normalize` for what that did to a WAF log. Consumers guard for absent
# columns instead (`viewer._has`, `profile.is_domain_frame`), which is one rule rather than two.


def _norm(name: str) -> str:
    return "".join(ch for ch in str(name).lower() if ch.isalnum())


# --- discovery -------------------------------------------------------------------------

def list_sources() -> list[dict]:
    """Every source the picker should offer: working copies, then collected databases, then files.

    A source is `{kind, label, path, name, dir}` — what the filesystem knows about a file, and
    nothing more. Collected databases lead the real files because they are what this app made and what
    the user came back for, not because they are a different kind of thing; a CSV in the same
    folder would sort the same way and be read by the same loader.

    Working copies lead everything, because a copy exists only where a pass has already written
    columns into it: it is the version of that dataset with the new work in it, and the one the
    user was last looking at.
    """
    return [_file_source(p) for p in
            workspace.list_copies() + _scan_extensions() + _scan_imports()]


def _file_source(path: Path) -> dict:
    """One file, described from its own name.

    THE FILE IS NAMED BY THE FILE. This used to name a file with a folder of its own after the
    folder, because a collected database was `groups/<id>__<slug>/listings.db` and a picker full of
    entries called `listings.db` names every group identically. That fixed the group and broke
    everything else: "Save as" beside the original put two files in one folder and the picker
    offered both under the same name, which is a picker that cannot be used to pick. A folder is
    not a fact about a file — it is a fact about where somebody put it, and it changes when they
    move it. The group's identity moved into its filename instead (see `store.db_path`), which is
    where the group knew it all along.

    Nothing here opens the file: the label must be cheap enough to build for every source on every
    refresh, and the counts a group's old picker line carried ("350 posts · not translated") cost
    a query per group and knowledge of what a post is.

    A working copy is named for the file it was copied FROM, marked as a copy — its own name is a
    hash nobody typed, and the origin is the only thing about it a reader needs to recognise.
    """
    kind = "sqlite" if path.suffix.lower() in _SQLITE else path.suffix.lower().lstrip(".")
    copy_of = workspace.info(path)
    if copy_of:
        origin = Path(copy_of["origin"])
        return {"kind": kind, "label": f"{origin.name}  — working copy", "path": path,
                "name": origin.stem, "origin": str(origin)}
    return {"kind": kind, "label": f"{path.stem}  ({kind.upper()})", "path": path,
            "name": path.stem}


def _scan_imports() -> list[Path]:
    """Files sitting in the app's imports directory, newest first.

    Anything the user opens is kept there, so it is still listed on the next run without having
    to be found again.
    """
    folder = paths.imports_dir()
    if not folder.exists():
        return []
    found = [p for p in folder.iterdir()
             if p.is_file() and p.suffix.lower() in FILE_SUFFIXES]
    return sorted(found, key=lambda p: p.stat().st_mtime, reverse=True)


def _scan_extensions() -> list[Path]:
    """Databases an extension made, listed like any other file."""
    from . import extensions     # late: this module is imported early
    out = []
    for path in extensions.databases():
        try:
            extensions.ensure_schema(path)
        except Exception:  # noqa: BLE001 — an unreadable file costs its own row, not the picker
            continue
        out.append(Path(path))
    return out


def source_for_path(path: str | Path) -> dict:
    """A source entry for a file the user chose by hand. Raises if it is not a readable file."""
    path = Path(path).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f"no such file: {path}")
    if path.suffix.lower() not in FILE_SUFFIXES:
        raise ValueError(f"unsupported file type '{path.suffix}' — "
                         f"expected one of {', '.join(FILE_SUFFIXES)}")
    return _file_source(path)


def mtime(path: Path) -> float:
    """When the source last changed, for cache invalidation.

    The -wal file is checked too: under WAL journalling a commit lands there and may not touch the
    main file's mtime for some time, so watching only listings.db would show a live run as
    frozen. Harmless for a CSV, which simply has no such sibling.

    A working copy is asked of `workspace`, which counts the origin it reads through — a sidecar's
    own file holds the added columns only, and the rows can change under it.
    """
    return workspace.mtime(path)


# --- loading ---------------------------------------------------------------------------

def load(source: dict, currency: str | None = None) -> pd.DataFrame:
    """The source as a frame, whatever it was stored as. One path, for every source.

    `currency` is accepted and IGNORED. Prices are never converted — a price is shown in the
    currency the post stated it in (`price_amount` + `price_currency`). The parameter is kept only
    so a caller written against the old two-argument signature does not break on upgrade; nothing
    in this package passes it.
    """
    return load_file(Path(source["path"]), table=source.get("table"))


def load_file(path: Path, table: str | None = None) -> pd.DataFrame:
    """A CSV/TSV/JSON/JSONL/SQLite file as a normalised frame."""
    suffix = path.suffix.lower()
    if suffix in _SQLITE:
        raw = _read_sqlite(path, table)
    elif suffix in _TABULAR:
        raw = _read_tabular(path)
    elif suffix in _JSON:
        raw = _read_json(path)
    else:
        raise ValueError(f"unsupported file type '{suffix}'")
    return _normalize(raw)


def sqlite_tables(path: Path) -> list[str]:
    """Everything readable in a SQLite file: views first, then tables largest first.

    VIEWS ARE INCLUDED, and they lead. A view is a schema saying "this is how these tables are
    meant to be read together" — the only statement of intent a database can make about itself,
    and the reason the viewer needs no special case for a collected database. Reading `listings` alone
    gives prices with no text beside them; reading `posts_with_listings` gives what the old adapter
    used to build in Python. Whoever wrote the view knew; this module does not have to.

    Ordering is the whole of the default choice, so it is made from what the file says rather than
    from what anything is called. There is deliberately no list of blessed table names here — one
    used to exist (`posts`, `records` sorted first), and a name is a guess about meaning.

    Empty for the flat formats.
    """
    if path.suffix.lower() not in _SQLITE:
        return []
    conn = workspace.connect(path)
    try:
        # Asked of `workspace`, not of `sqlite_master`, because a source may be a sidecar working
        # copy — where the tables belong to the origin attached beside it, and the only thing in the
        # file itself is this app's bookkeeping. See `workspace.objects`.
        rows = workspace.objects(conn)
        views = [n for n, kind in rows if kind == "view" and '"' not in n]
        counted = []
        for name, kind in rows:
            if kind != "table" or '"' in name:
                continue          # cannot be quoted safely; see columns._assert_identifier
            try:
                counted.append((conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0],
                                name))
            except sqlite3.Error:
                continue
        # Views are not counted: COUNT(*) over one runs its join, which is real work to answer a
        # question nobody asked. Sorted by name, which is stable and cheap.
        return sorted(views) + [name for _count, name in sorted(counted, reverse=True)]
    finally:
        conn.close()


def _read_sqlite(path: Path, table: str | None = None) -> pd.DataFrame:
    """One table of a database Rowsetta knows nothing about.

    Read-only via a `file:...?mode=ro` URI, so opening someone's database to look at it can never
    modify it — and so a database currently being written to by something else still opens.

    With nothing named, the first of `sqlite_tables` is taken: a view if the schema declares one,
    otherwise the largest table. That is still a guess, and the UI offers a picker whenever there
    is more than one, because the biggest table is often the wrong one — a schema that keeps prose
    in one table and one row per item in another lands the guess on the table with nothing to read.
    """
    tables = sqlite_tables(path)
    if not tables:
        raise ValueError(f"{path.name} contains no readable tables")
    chosen = table or tables[0]
    if chosen not in tables:
        raise ValueError(f"no table named {chosen!r} in {path.name} — "
                         f"it has {', '.join(tables)}")
    conn = workspace.connect(path)
    try:
        return pd.read_sql_query(f'SELECT * FROM "{chosen}"', conn)
    finally:
        conn.close()


def save_upload(name: str, data: bytes) -> Path:
    """Persist an uploaded file and return its path, so it loads through the normal file path.

    Streamlit hands uploads over as an in-memory buffer, which `sqlite3` cannot open at all and
    the CSV/JSON readers would need a second code path for. Spilling to disk costs one write and
    keeps a single loader. The file lands beside the other imports so it is still there — and
    still listed — on the next run.
    """
    target = paths.imports_dir() / Path(name).name
    target.write_bytes(data)
    return target


def csv_shape(path: Path, separator: str, encoding: str, rows: int | None = 1000) -> dict:
    """`read_csv` arguments that keep every column under its own name.

    Left alone, pandas takes the first column as an index when rows are longer than the header, so
    each value lands one column to the left. `columns.with_extras` names the surplus the same way
    for the passes.
    """
    import csv
    from itertools import islice

    from .columns import with_extras
    widest = 0
    with path.open(encoding=encoding, newline="") as fh:
        reader = csv.reader(fh, delimiter=separator)
        header = next(reader, [])
        for row in islice(reader, rows):
            extra = row[len(header):]
            while extra and not extra[-1].strip():
                extra.pop()
            widest = max(widest, len(extra))
    shape: dict = {"index_col": False}
    if widest and len(set(header)) == len(header):
        shape.update(names=with_extras(header, widest), header=None, skiprows=1)
    return shape


def _read_tabular(path: Path) -> pd.DataFrame:
    """CSV/TSV, tolerant about encoding.

    Exports from spreadsheets are routinely UTF-8 with a BOM (utf-8-sig strips it; plain utf-8
    leaves it glued to the first header, so `post_id` silently becomes `\\ufeffpost_id` and every
    lookup misses) or, on Windows, cp1252. Falling back beats refusing to open the file.
    """
    separator = "\t" if path.suffix.lower() == ".tsv" else ","
    last: Exception | None = None
    for encoding in ("utf-8-sig", "utf-16", "cp1252", "latin-1"):
        try:
            try:
                return pd.read_csv(path, sep=separator, encoding=encoding,
                                   **csv_shape(path, separator, encoding))
            except pd.errors.ParserError:              # a longer row past the ones sampled
                return pd.read_csv(path, sep=separator, encoding=encoding,
                                   **csv_shape(path, separator, encoding, rows=None))
        except (UnicodeDecodeError, UnicodeError) as e:
            last = e
    raise ValueError(f"could not decode {path.name} as text") from last


def _read_json(path: Path) -> pd.DataFrame:
    """JSON in any of the shapes this project and its neighbours emit.

    Four are accepted: a bare array of records; a wrapper object (an object
    whose `listings` or `posts` key holds the array); any other object with exactly one list-valued
    key; and JSONL/NDJSON, one record per line.
    """
    text = path.read_text(encoding="utf-8-sig", errors="replace").strip()
    if not text:
        return pd.DataFrame()

    if path.suffix.lower() in {".jsonl", ".ndjson"}:
        records = [json.loads(line) for line in text.splitlines() if line.strip()]
        return pd.DataFrame(_flatten(records))

    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        # A .json file that is really JSONL — common enough to be worth the second attempt.
        records = [json.loads(line) for line in text.splitlines() if line.strip()]
        return pd.DataFrame(_flatten(records))

    if isinstance(payload, list):
        return pd.DataFrame(_flatten(payload))
    if isinstance(payload, dict):
        for key in ("listings", "posts", "records", "rows", "data", "items"):
            if isinstance(payload.get(key), list):
                return pd.DataFrame(_flatten(payload[key]))
        arrays = [v for v in payload.values() if isinstance(v, list)]
        if len(arrays) == 1:
            return pd.DataFrame(_flatten(arrays[0]))
        # A single record in a file by itself is still a table, with one row.
        return pd.DataFrame(_flatten([payload]))
    raise ValueError(f"{path.name} is not a JSON array or object of records")


def _flatten(records: list) -> list[dict]:
    """Lift the nested pieces our own exports carry up to top-level columns.

    `contact` is an object (`{"phones": [...], "other": ...}`) and a nested export
    puts a post's items under `listings`. A DataFrame column of dicts cannot be filtered, sorted or
    charted, so both are unpacked here — the nested form fans back out to one row per listing,
    which is the shape everything downstream expects.
    """
    out: list[dict] = []
    for record in records:
        if not isinstance(record, dict):
            continue
        base = dict(record)

        contact = base.pop("contact", None)
        if isinstance(contact, dict):
            phones = contact.get("phones") or []
            base.setdefault("phones", ", ".join(phones) if isinstance(phones, list) else phones)
            base.setdefault("contact_other", contact.get("other"))

        nested = base.pop("listings", None)
        if isinstance(nested, list) and nested:
            for item in nested:
                row = dict(base)
                if isinstance(item, dict):
                    row.update(item)
                out.append(row)
            continue
        out.append(base)
    return out


#: Column-name fragments that hint a text column holds timestamps, so the reader knows to try
#: parsing it (the real gate is still a 90%-parse check — a hint alone never converts a column).
_TEMPORAL_HINTS = ("time", "date", "seen", "posted", "created", "timestamp")


def _normalize(df: pd.DataFrame) -> pd.DataFrame:
    """The frame as the source stored it, with types read but nothing added.

    READING NEVER ALTERS THE DATASET. There is one reader for every source — a collected database, a
    marketplace export, a WAF log, a survey — and it does not decide what your data is about. It
    adds no column, renames no column and fills no blank. What you opened is what you see.

    That is a deliberate reversal. This function used to sniff for a marketplace and, when it
    thought it had found one, rename columns onto Rowsetta's own vocabulary (`time` → `posted_at`,
    `city` → `location`) and inject fourteen guaranteed columns, blank, so the viewer could read
    them unconditionally. Open a WAF log through that and it grew `Price`, `Cur`, `Category`,
    `Intent` and `Phones` columns that exist nowhere in the file, with `category` helpfully filled
    in as "uncategorized" for all 13,000 rows — and the log's own `city` relabelled `Location`.
    Columns that are not in your data are worse than useless: they are a claim about it.

    Only three things happen here, and each is reading a type rather than asserting a meaning:

    - text columns that parse as timestamps become timestamps, so a date range can be filtered on
    - `price_amount`, IF the source has one, is read as a number rather than a string
    - `attrs`, IF the source has one, is expanded — that is Rowsetta's own JSON column, from its
      own capture schema, and expanding it loses nothing

    A column the viewer wants and the source lacks is now simply absent, which every consumer
    already handles: `viewer._has` guards each curated filter, and `profile.is_domain_frame` tests
    for real, populated columns — so a genuine group frame still gets the curated marketplace view
    because it genuinely has those columns, and everything else gets the generic explorer.

    Enriching a dataset — deriving a category, extracting a price — is what the AI and
    passes are for. Those are explicit, they are asked for, and
    they write to the group's own database. Opening a file is not one of them.
    """
    if df.empty:
        return df
    df = df.copy()

    for col in df.columns:
        if df[col].dtype != object:
            continue
        sample = df[col].dropna().astype(str)
        if sample.empty:
            continue
        hinted = any(h in _norm(col) for h in _TEMPORAL_HINTS)
        looks = sample.head(200).str.contains(r"[-:/T]").mean() > 0.8
        if not (hinted or looks):
            continue
        parsed = _to_datetime(df[col])
        if parsed.notna().mean() >= 0.9:   # the real gate: most values are genuine timestamps
            df[col] = parsed

    if "price_amount" in df.columns:
        df["price_amount"] = pd.to_numeric(df["price_amount"], errors="coerce")

    if "attrs" in df.columns:
        df["attrs"] = df["attrs"].apply(_as_dict)
        df = frame._expand_attrs(df)
        # Dropped once expanded: every key is now its own `attr_*` column, so nothing is lost,
        # and a column of dicts cannot be filtered, sorted, charted, exported or put in a cell.
        # Leaving it in made `profile.classify` raise `unhashable type: 'dict'` the moment the
        # one analysis path started looking at group frames.
        df = df.drop(columns=["attrs"])
    return df


def _to_datetime(series: pd.Series) -> pd.Series:
    """Parse a column of dates that may be ISO strings, epoch seconds, or a mix."""
    parsed = pd.to_datetime(series, utc=True, errors="coerce", format="mixed")
    numeric = pd.to_numeric(series, errors="coerce")
    # Below this an "epoch" is far more likely to be a stray integer than a date in the 1970s.
    plausible = numeric.notna() & (numeric > 10**8) & parsed.isna()
    if plausible.any():
        # Milliseconds if the magnitude says so — 10^11 seconds is the year 5138.
        unit = "ms" if numeric[plausible].median() > 10**11 else "s"
        parsed = parsed.fillna(pd.to_datetime(numeric.where(plausible), unit=unit, utc=True,
                                              errors="coerce"))
    return parsed


def _as_dict(value) -> dict:
    if isinstance(value, dict):
        return value
    try:
        parsed = json.loads(value) if isinstance(value, str) and value else {}
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}

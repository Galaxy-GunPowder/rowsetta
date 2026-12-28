"""The app's data routes, on the Python standard library so nothing heavy has to ship.

`gate.py` owns the socket and serves first-run setup, then swaps `RowsettaHandler` in. The imports
at the top of this module, pandas among them, are paid at that moment rather than at start-up.

Every endpoint is a thin JSON wrapper over `sources`, `columns`, `settings` and `addons`. Long work
is never done inside a request: it is a child process or a background thread that writes progress
somewhere the page polls.
"""
from __future__ import annotations

import json
import math
import re
import sqlite3
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import urlparse, parse_qs

import numpy as np
import pandas as pd

import rowsetta
from rowsetta import (addons, capability, chrome, columns as columns_mod, engine, enrich,
                      extensions, gate, ingest, pace, profile, settings, sources,
                      sqlread, worker, workspace)


_TRANSLATED_RE = re.compile(
    rf"^(?P<base>.+){re.escape(columns_mod.LANG_SEP)}(?P<lang>[a-z]{{2,3}})$")


# ── source registry ────────────────────────────────────────────────────────────────────
# The picker sends back an id, not a whole source dict — a source names a path on this machine,
# which has no business round-tripping through the browser. `/api/sources` rebuilds this map every
# time it is called, so a file that appears or vanishes on disk is reflected on the next refresh.
_SOURCES: dict[str, dict] = {}
_OPENED: list[str] = []          # full paths the user opened by hand this session
_DF_CACHE: dict[tuple, pd.DataFrame] = {}


def _list_sources() -> list[dict]:
    found = sources.list_sources()
    known = {str(s["path"]) for s in found if s.get("path")}
    for path in reversed(_OPENED):
        if path not in known:
            try:
                found.insert(0, sources.source_for_path(path))
            except (FileNotFoundError, ValueError):
                pass

    _SOURCES.clear()
    out = []
    for i, source in enumerate(found):
        sid = str(i)
        _SOURCES[sid] = source
        tables = _tables_of(source)
        out.append({
            "id": sid,
            "label": source.get("label") or source.get("name") or sid,
            "name": source.get("name") or "",
            "kind": source.get("kind", "file"),
            "tables": tables,
            # Set only for a working copy: the file it was taken from, which the page shows so the
            # reader can see the original has not been touched and decide where to save.
            "origin": source.get("origin") or "",
        })
    return out


def _id_for_path(path: Path) -> str | None:
    """The source id naming `path`, rescanning first so a file made moments ago is found.

    A pass and a save both create a file the page has never heard of — a working copy, or the
    result of Save as — and the page addresses sources by id. Without this, "switch to what you
    are now looking at" would have to be a path travelling back through the browser, which is the
    one thing `_SOURCES` exists to avoid.
    """
    _list_sources()
    for sid, source in _SOURCES.items():
        if source.get("path") and Path(source["path"]) == path:
            return sid
    return None


def _writable_copy(source: dict) -> tuple[Path, str | None]:
    """The file a pass may write to, and the source id the page should move to.

    THE ONE PLACE COPY-ON-WRITE HAPPENS. Both passes come through here, so the guarantee is a
    property of "Rowsetta wrote a column" rather than of either pass remembering to. The id comes
    back because the page is now looking at the wrong file: it opened `sales.csv` and the columns
    are about to appear in a copy of it.
    """
    original = Path(source["path"])
    copy = workspace.begin(original)
    if copy == original:
        return original, None
    return copy, _id_for_path(copy)


def _tables_of(source: dict) -> list[str]:
    """What a source can be read as, for the picker. One entry means there is nothing to pick.

    Views come back first (see `sources.sqlite_tables`), so a database that declares how it is
    meant to be read opens that way, and a database that does not opens on its largest table.
    """
    if source.get("kind") != "sqlite" or not source.get("path"):
        return []
    try:
        tables = sources.sqlite_tables(Path(source["path"]))
    except Exception:  # noqa: BLE001 — an unreadable db is just one without a table list
        return []
    return tables if len(tables) > 1 else []


def _load_df(source: dict, table: str | None) -> pd.DataFrame:
    path = Path(source["path"]) if source.get("path") else None
    if path is not None and source.get("kind") == "sqlite":
        # Let our own store catch up before reading it. A translation adds its column through
        # `columns.py`'s connection, which knows how to ALTER a table and nothing about the joined
        # view, so without this the column you just watched fill up is missing from the reading
        # you were watching it for until the page is reloaded. A no-op — one read-only PRAGMA —
        # for a database that is up to date or was never ours.
        extensions.ensure_schema(path)
    stamp = sources.mtime(path) if path else 0.0
    key = (str(path), table, stamp)
    cached = _DF_CACHE.get(key)
    if cached is None:
        _DF_CACHE.clear()   # one dataset at a time is plenty for a single local viewer
        src = dict(source)
        if table:
            src["table"] = table
        cached = sources.load(src)
        _DF_CACHE[key] = cached
    return cached


# ── column helpers (mirrors ui.py) ─────────────────────────────────────────────────────

def _split_translated(column: str) -> tuple[str, str] | None:
    m = _TRANSLATED_RE.match(column)
    return (m["base"], m["lang"]) if m else None


def _language_columns(df: pd.DataFrame) -> list[str]:
    return sorted(c for c in df.columns if _split_translated(c))


def _translated_label(column: str) -> str:
    base, lang = _split_translated(column)
    return f"{base.replace('_', ' ').strip().capitalize()} ({lang.upper()})"


def _clean(obj):
    """JSON-safe: NaN/NaT/NA → null, numpy scalars → python, timestamps → ISO."""
    if isinstance(obj, dict):
        return {k: _clean(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_clean(v) for v in obj]
    if isinstance(obj, np.integer):
        return int(obj)
    if isinstance(obj, np.floating):
        f = float(obj)
        return None if math.isnan(f) else f
    if isinstance(obj, np.bool_):
        return bool(obj)
    if isinstance(obj, float):
        return None if math.isnan(obj) else obj
    if isinstance(obj, pd.Timestamp):
        return obj.isoformat()
    try:
        if obj is None or pd.isna(obj):
            return None
    except (TypeError, ValueError):
        pass
    return obj


# ── meta, filters, headline, charts, table ─────────────────────────────────────────────

#: A column's display type, read from its dtype. There is deliberately no table mapping column
#: NAMES to labels and types here any more: one used to exist, and it is why a WAF log rendered
#: with a `Price` column and its `city` values under a heading called `Location`. A column is
#: rendered as what it IS — a number, a timestamp, a link, some text — never as what its name
#: suggests it might mean.
def _column_type(series: pd.Series) -> str:
    if pd.api.types.is_datetime64_any_dtype(series):
        return "datetime"
    if pd.api.types.is_numeric_dtype(series) and not pd.api.types.is_bool_dtype(series):
        return "number"
    sample = series.dropna().astype(str)
    if not sample.empty and sample.head(20).str.startswith(("http://", "https://")).all():
        return "link"
    if not sample.empty and sample.str.len().mean() > 80:
        return "text-wide"
    return "text"


def _column_meta(column: str, series: pd.Series) -> dict:
    """How the front end should render one column. Its own name, tidied, is the label.

    The one naming convention still honoured is Rowsetta's own: `description__ja` is a column
    this app created by translating `description`, so it is labelled "Description (JA)". That is
    knowledge of what Rowsetta wrote, not a guess about what the user's data means.
    """
    if _split_translated(column):
        return {"key": column, "label": _translated_label(column), "type": "text-wide"}
    label = column.removeprefix("attr_").replace("_", " ").strip().capitalize()
    return {"key": column, "label": label, "type": _column_type(series)}


def _cell(value):
    """One value, JSON-ready. Formatted from its type, with no reference to its column."""
    if pd.isna(value):
        return None
    if isinstance(value, pd.Timestamp):
        return value.strftime("%Y-%m-%d %H:%M")
    if isinstance(value, (int, float, np.integer, np.floating)) and not isinstance(value, bool):
        return float(value)
    return str(value)


_TABLE_ROW_CAP = 2000


def _tile_candidates(meta: dict) -> list[str]:
    """Columns the WHOLE dataset calls categorical — the only ones allowed to become a "Distinct …"
    tile. See `profile.headline` for why the filtered frame cannot be trusted to decide that."""
    dims = (meta.get("profile") or {}).get("dimensions") or []
    return [d["column"] for d in dims]


def _chart_spec(body: dict, meta: dict) -> dict:
    """The picker state, with the default dimension taken from META rather than from the selection.

    `profile.charts` falls back to `_default_dim` over the frame it was handed, and the frame it is
    handed is the FILTERED one. That produced a first chart chosen by whatever a filter happened to
    make look low-cardinality: filter a group to one category and the default breakdown became
    `post_id` — twenty bars of height one — while the reader's own picker, populated from `meta`,
    was showing `category`. Meta is computed over the whole dataset, so it is the honest default,
    and it is also the one both read paths can agree on.
    """
    spec = dict(body.get("chart") or {})
    if not spec.get("dim"):
        spec["dim"] = ((meta.get("profile") or {}).get("defaults") or {}).get("dim")
    return spec


def _queryable(path: Path | None, table: str | None) -> tuple[Path | None, str | None]:
    """The database this source can be QUERIED through, and the table in it — or `(None, table)`.

    One decision, in one place, because two endpoints have to make it identically: what the reader
    sees and what the reader downloads must come from the same rows.

    A database is itself. A flat file big enough to hurt is read once into one (see `ingest`) and
    answered by the same code from then on; a small one is not, because building a cache for a 300 KB
    export is slower than reading it and leaves a file to invalidate for nothing. Anything this
    cannot arrange comes back as None and is read into a frame, which is what always happened.
    """
    if path is None:
        return None, table
    if sqlread.is_sqlite(path):
        return path, table
    if not ingest.worth_ingesting(path):
        return None, table
    try:
        return ingest.ensure(path), ingest.TABLE
    except (OSError, ValueError, sqlite3.Error) as e:
        print(f"[viewer] could not ingest {path.name} ({type(e).__name__}: {e}) — "
              f"loading the frame instead", flush=True)
        return None, table


def _table_payload(df: pd.DataFrame) -> dict:
    """Every column the frame has, in the order the source gave them.

    No preferred ordering and no hidden set. Both used to exist — a marketplace column order
    first, then a `_HIDDEN` list — and together they decided on the reader's behalf which of
    their own columns were worth seeing. A column that is in your data belongs in the table.

    `attrs` is the sole exception, and it is not a judgement about meaning: it holds a dict per
    row, which has no cell representation, and `sources._normalize` has already expanded it into
    the `attr_*` columns that are shown.
    """
    cols = [c for c in df.columns if c != "attrs"]
    view = df[cols]

    # Newest first when the frame has a timestamp at all — whichever column that turns out to be.
    stamps = [c for c in cols if pd.api.types.is_datetime64_any_dtype(df[c])]
    if stamps:
        view = view.sort_values(stamps[0], ascending=False, na_position="last")

    total = len(view)
    rows = [{c: _cell(record[c]) for c in cols}
            for _, record in view.head(_TABLE_ROW_CAP).iterrows()]

    langs = _language_columns(df)
    return {
        "columns": [_column_meta(c, df[c]) for c in cols],
        "rows": rows,
        "total": total,
        "shown": len(rows),
        "langs": [{"column": c, "label": _translated_label(c)} for c in langs],
    }


def _export_bytes(df: pd.DataFrame, fmt: str) -> tuple[bytes, str, str]:
    """The filtered frame as a downloadable file — the same columns the table shows.

    What you exported used to differ from what you were looking at: this built its own preferred
    order and dropped its own hidden set, and the JSON branch ignored even that and dumped the
    raw frame. Now both formats carry every column, in source order, so an export is the view.
    """
    view = df.drop(columns=["attrs"], errors="ignore")
    stamps = [c for c in view.columns if pd.api.types.is_datetime64_any_dtype(view[c])]
    if stamps:
        view = view.sort_values(stamps[0], ascending=False, na_position="last")
    if fmt == "json":
        body = view.to_json(orient="records", date_format="iso",
                            force_ascii=False).encode("utf-8")
        return body, "application/json", "rowsetta_export.json"
    return view.to_csv(index=False).encode("utf-8"), "text/csv", "rowsetta_export.csv"


# ── column-writing jobs (child process, progress polled) ────────────────────────────────
# Two passes write columns into the user's file: the translator (Chrome) and the enrich pass (the
# local model). They are different work with the same shape — a child process that prints `@@TR
# done total` and eventually exits — so they share one runner rather than two that drift. Each
# keeps its OWN state dict, because both can be running at once and the page polls them
# separately.

class _Job:
    """One long child process, its progress, and the lock guarding both.

    `job` is the name the child answers to when asked to stop. Stopping matters most for the
    enrich pass: a model filling 900 rows at two seconds each is a 30-minute commitment made from
    one button, and a run someone cannot call off is one they will kill the whole app to escape —
    which is how a half-written file happens.
    """

    def __init__(self, job: str, verb: str):
        self.job = job
        self.verb = verb
        self.lock = threading.Lock()
        self.started = 0.0
        #: `(monotonic, cells done)` when the pass was last seen to be actually translating. The rate
        #: is measured from here rather than from `started`, and it is reset every time the child
        #: reports a model download — see `_progress_text`.
        self.anchor: tuple[float, int] | None = None
        self.state = {"running": False, "fraction": 0.0, "text": "", "tail": [], "code": None}

    def snapshot(self) -> dict:
        with self.lock:
            return dict(self.state)

    def start(self, worker_name: str, args: list[str], first_message: str) -> dict:
        with self.lock:
            if self.state["running"]:
                return {"error": f"A {self.verb} is already running."}
            self.state.update(running=True, fraction=0.0, text=first_message, tail=[], code=None)
            self.started = time.monotonic()
            self.anchor = None
        # Cleared HERE, before the child exists, so a Stop pressed while it is still loading its
        # model is not swallowed by a child clearing its own flag on the way up.
        engine.clear_stop(self.job)
        try:
            proc = subprocess.Popen(worker.command(worker_name, *args),
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    text=True, encoding="utf-8", errors="replace", bufsize=1,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except OSError as e:
            with self.lock:
                self.state.update(running=False, text=f"Could not start the {self.verb} — {e}")
            return {"error": str(e)}
        threading.Thread(target=self._pump, args=(proc,), daemon=True).start()
        return {"ok": True}

    def _progress_text(self, done: int, total: int) -> str:
        """`Translation — 571/1,349 cells · 12.4 cells/sec · about 1m left`.

        CELLS PER SECOND is the honest unit here, and the reason is worth writing down: the
        translator is Chrome's on-device model reached one cell at a time, and it reports no tokens
        at all. A tokens/sec figure would have to be invented, and it would not even be comparable
        between languages — the same sentence is a different number of tokens in Vietnamese and
        English. Cells are what the bar is denominated in, so cells are what the rate and the
        estimate are built from.

        MEASURED FROM THE ANCHOR, NOT FROM THE START OF THE RUN, and that is the difference between a
        number and a wrong number. A translation spends its first minute or two launching Chrome and
        fetching a language pack; an enrich pass spends it loading a 1 GB model. Divide five cells by
        the ninety seconds that included the download and the panel reports "0.1 cells/sec" and an
        estimate of hours — alarming, and about work that is now going twenty times faster. The
        anchor is set at the first cell after the last download and the rate is measured from there.

        It still waits for a handful of cells: two of them, and a translator that has not warmed up,
        is not a rate anybody should be shown.
        """
        text = f"{self.verb.capitalize()} — {done:,}/{total:,} cells"
        now = time.monotonic()
        if self.anchor is None:
            self.anchor = (now, done)
            return text
        since, from_done = now - self.anchor[0], done - self.anchor[1]
        if from_done < 5 or since <= 0:
            return text
        rate = from_done / since
        text += f" · {rate:.1f} cells/sec"
        left = (total - done) / rate
        if left >= 1:
            text += f" · about {pace.human_duration(left)} left"
        return text

    def stop(self) -> dict:
        """Ask the child to stop at its next safe point, and let it flush what it has.

        A flag rather than killing it: the child checks between cells and unwinds through the
        `finally` that writes its work to disk. Terminating it throws away everything since the
        last flush and, for the translator, orphans a Chrome that goes on holding the profile.

        Not a signal either — see `engine.request_stop` for why that cannot work here.
        """
        with self.lock:
            if not self.state["running"]:
                return {"ok": True}
            self.state["text"] = "Stopping — finishing the current row…"
        engine.request_stop(self.job)
        return {"ok": True}

    def _pump(self, proc: subprocess.Popen) -> None:
        """Read the child's stdout into `state` — the `@@TR` / `@@DL` protocol, and log lines."""
        for line in proc.stdout:
            line = line.rstrip()
            if line.startswith("@@TR "):
                try:
                    _tag, done, total = line.split()
                    done_n, total_n = int(done), int(total)
                except ValueError:
                    continue
                with self.lock:
                    self.state.update(fraction=done_n / max(1, total_n),
                                      text=self._progress_text(done_n, total_n))
            elif line.startswith("@@DL "):
                rest = line[5:].strip()
                if rest not in ("done",) and not rest.startswith("error"):
                    try:
                        with self.lock:
                            # A download is not translating, so whatever rate was measured across it
                            # is thrown away and the next cell starts a fresh anchor.
                            self.anchor = None
                            self.state.update(
                                fraction=0.0,
                                text=f"Downloading the language model — {float(rest):.0%}")
                    except ValueError:
                        pass
            elif _worth_showing(line):
                with self.lock:
                    self.state["tail"] = (self.state["tail"] + [line])[-8:]

        code = proc.wait()
        with self.lock:
            self.state.update(
                running=False, code=code,
                fraction=1.0 if code == 0 else self.state["fraction"],
                # 130 is the stop path, not a failure: the child unwound and flushed on purpose.
                text=("Done" if code == 0 else
                      "Stopped — everything written so far is saved." if code == 130 else
                      f"Stopped (exit {code})."))
        if code in (0, 130):
            _DF_CACHE.clear()   # the file changed underneath the cache; new columns show at once


#: A log record from one of the libraries a pass drives, as `logging` formats it. The translator runs
#: Chrome over the DevTools protocol, and its client logs every websocket it opens at DEBUG — so the
#: progress panel filled up with `Browser WS Found at http://localhost:38223`, target ids and
#: `Navigated to: https://www.google.com`. None of that is the reader's business: they asked for a
#: translation, and which browser does it is an implementation detail of this product.
_LOG_RECORD = re.compile(r"^\[[\d\-: ,]+\]\s+.*?\s+-\s+(DEBUG|INFO|WARNING|WARN)\s+-\s+")

#: Lines with no log prefix that are still plumbing: a websocket URL, a devtools endpoint, or a bare
#: hex identifier printed on its own.
_MACHINE_NOISE = re.compile(r"^(ws://|wss://|https?://(localhost|127\.0\.0\.1)|[0-9A-Fa-f]{16,}$)")


def _worth_showing(line: str) -> bool:
    """Whether a child's stdout line belongs in the progress panel.

    ERROR and CRITICAL records are kept whatever they come from — when a pass fails, the library that
    failed is exactly what somebody needs to see. Everything else that announces itself as a log
    record, or is plainly an address or an id, is dropped.
    """
    if not line.strip():
        return False
    if _LOG_RECORD.match(line):
        return False
    return not _MACHINE_NOISE.match(line.strip())


_TRANSLATE = _Job(columns_mod.STOP_JOB, "translation")
_ENRICH = _Job(enrich.STOP_JOB, "enrich pass")


def _translate_start(path: Path, table: str | None, cols: list[str], source_lang: str,
                     targets: list[str], retranslate: bool, limit: int | None) -> dict:
    args = ["--file", str(path), "--columns", ",".join(cols),
            "--from", source_lang, "--to", ",".join(targets)]
    if table:
        args += ["--table", table]
    if retranslate:
        args.append("--retranslate")
    if limit:
        args += ["--limit", str(limit)]
    return _TRANSLATE.start("translate", args, "Starting Chrome…")


def _pass_cells(rows: int, per_row: int, limit: int | None) -> int:
    """How many cells a pass will visit: the rows it will read, times the columns it writes per row.

    The SAME arithmetic both passes denominate their progress bars in — `columns.translate_table` uses
    `row_count(limit) * len(columns) * len(targets)` and `enrich.enrich_table` uses
    `row_count(limit) * len(rules)` — so the estimate on the panel and the `571/1,349` the bar reports
    a minute later are counting the same thing. Anything else would be an estimate of a different run.

    An UPPER BOUND on the work, not on the wall clock: a cell that is already filled in is skipped
    without being translated (unless `retranslate`), so re-running a pass that was stopped half way
    projects the whole table and finishes in a fraction of it. Over-estimating a resumed run is the
    right way round — the alternative is scanning the table to count blanks before answering a
    question about whether the table is too big to scan.
    """
    return max(0, min(rows, limit) if limit else rows) * max(0, per_row)


def _enrich_start(path: Path, table: str | None, rules: list[dict], model: str | None,
                  redo: bool, limit: int | None) -> dict:
    args = ["--file", str(path), "--rules", json.dumps(rules, ensure_ascii=False)]
    if table:
        args += ["--table", table]
    if model:
        args += ["--model", model]
    if redo:
        args.append("--redo")
    if limit:
        args += ["--limit", str(limit)]
    return _ENRICH.start("enrich", args, "Loading the model…")


# ── settings payload ────────────────────────────────────────────────────────────────────

def _settings_payload() -> dict:
    return {
        "values": settings.load(),
        # Every folder the model picker searches, because "it says my model is not downloaded" is
        # unanswerable until the app will say where it looked. Not `values.model_dirs`, which is
        # the raw text the user typed.
        "searched_model_dirs": _searched_model_dirs(),
        "version": rowsetta.__version__, "site": rowsetta.SITE, "source_url": rowsetta.SOURCE_URL,
    }


def _searched_model_dirs() -> list[dict]:
    """Every folder the model picker looks in, said out loud.

    "It says my model is not downloaded" is unanswerable until the app will name where it looked,
    which is the whole reason this reaches the page. `own` marks Rowsetta's own download folder — the
    one that is always searched and always writable.
    """
    return [{"path": str(d), "exists": d.is_dir(), "own": i == 0}
            for i, d in enumerate(addons.model_dirs())]


def _addons_payload() -> dict:
    items = []
    for addon in addons.CATALOGUE.values():
        state = addons.status(addon)
        check = addons.preflight(addon)
        items.append({
            "key": addon.key, "title": addon.title, "summary": addon.summary,
            "approx_mb": addon.approx_mb,
            # What INSTALLING it fetches — not every component. The catalogue now carries eight
            # models, seven of them alternatives downloaded one at a time from the AI panel, and
            # listing all of them here quoted this card a shopping list nobody is buying.
            "components": [c.filename for c in addon.required()],
            "min_compute_cap": capability.MIN_COMPUTE_CAP,
            "status": _clean(state), "preflight": _clean(check),
        })
    return {"addons": items}


# ── HTTP handler ────────────────────────────────────────────────────────────────────────

class RowsettaHandler(gate.GateHandler):
    """Stage two: the data routes. Inherits the origin and token checks, and the setup routes."""

    #: numpy scalars, NaT and Timestamps all reach `_json` from the frame layer, and none of them
    #: is JSON. The gate has nothing but strings and floats and so needs no equivalent.
    _prepare = staticmethod(_clean)

    def _source_from(self, sid: str) -> dict | None:
        source = _SOURCES.get(sid)
        if source is None:
            _list_sources()            # rebuild once — the client may have a stale id after a scan
            source = _SOURCES.get(sid)
        return source

    # -- GET ------------------------------------------------------------------------------
    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        if not self._allowed(path, query):
            return self._error("not allowed", 403)

        if path in ("/", "/index.html") or path.startswith("/static/") or path == "/api/gate":
            return self._gate_get(path, query)
        if not gate.is_open():
            return self._locked()

        try:
            if path == "/api/bootstrap":
                return self._json({"extensions": extensions.scripts()})
            if path.startswith("/api/ext/"):
                return self._extension(path, {})
            if path == "/api/sources":
                return self._json({"sources": _list_sources()})
            if path == "/api/translate/progress":
                return self._json(_TRANSLATE.snapshot())
            if path == "/api/translate/describe":
                return self._describe(query)
            if path == "/api/enrich/progress":
                return self._json(_ENRICH.snapshot())
            if path == "/api/enrich/describe":
                return self._enrich_describe(query)
            if path == "/api/settings":
                return self._json(_settings_payload())
            if path == "/api/addons":
                return self._json(_addons_payload())
            if path == "/api/addons/progress":
                return self._json(addons.install_progress())
        except Exception as e:  # noqa: BLE001 — a bad source is a message, not a 500 page
            return self._error(str(e), 500)

        return self._gate_get(path, query)

    # -- POST -----------------------------------------------------------------------------
    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        if not self._allowed(path, query):
            return self._error("not allowed", 403)
        if path.startswith("/api/gate/") or path == "/api/quit":
            return self._gate_post(path)
        if not gate.is_open():
            return self._locked()

        try:
            if path == "/api/open":
                return self._open(self._body_json())
            if path == "/api/upload":
                return self._upload()
            if path == "/api/query":
                return self._query(self._body_json())
            if path == "/api/export":
                return self._export(self._body_json())
            if path == "/api/translate/start":
                return self._translate(self._body_json())
            if path == "/api/translate/stop":
                return self._json(_TRANSLATE.stop())
            if path == "/api/enrich/start":
                return self._enrich(self._body_json())
            if path == "/api/enrich/stop":
                return self._json(_ENRICH.stop())
            if path == "/api/workspace/save":
                return self._workspace_save(self._body_json())
            if path == "/api/workspace/discard":
                return self._workspace_discard(self._body_json())
            if path.startswith("/api/ext/"):
                return self._extension(path, self._body_json())
            if path == "/api/settings":
                return self._save_settings(self._body_json())
            if path == "/api/addons/install":
                return self._addon_install(self._body_json())
            if path == "/api/addons/remove":
                return self._addon_remove(self._body_json())
        except Exception as e:  # noqa: BLE001
            return self._error(str(e), 500)
        return self._gate_post(path)

    # -- source opening -------------------------------------------------------------------
    def _open(self, body: dict) -> None:
        typed = (body.get("path") or "").strip()
        if not typed:
            return self._error("give a file path")
        try:
            found = sources.source_for_path(typed)
        except (FileNotFoundError, ValueError) as e:
            return self._error(str(e))
        if str(found["path"]) not in _OPENED:
            _OPENED.append(str(found["path"]))
        return self._json({"sources": _list_sources()})

    def _upload(self) -> None:
        name = self.headers.get("X-Filename") or "upload.csv"
        length = int(self.headers.get("Content-Length") or 0)
        data = self.rfile.read(length) if length else b""
        if not data:
            return self._error("empty upload")
        saved = sources.save_upload(name, data)
        if str(saved) not in _OPENED:
            _OPENED.append(str(saved))
        return self._json({"sources": _list_sources()})

    # -- query ----------------------------------------------------------------------------
    def _query(self, body: dict) -> None:
        source = self._source_from(body.get("id", ""))
        if source is None:
            return self._error("unknown source", 404)
        table = body.get("table") or None
        path = Path(source["path"]) if source.get("path") else None
        title = source.get("name") or (path.stem if path else source.get("label"))
        queryable, table = _queryable(path, table)
        if queryable is not None:
            try:
                return self._query_sql(source, queryable, table, body, title)
            except (sqlite3.Error, ValueError) as e:
                # Falls through to the frame path rather than failing. Everything below works on any
                # source; the SQL path is an optimisation for sources that can answer in aggregate,
                # and one it cannot build a query for is still readable.
                print(f"[viewer] SQL read path declined ({type(e).__name__}: {e}) — "
                      f"loading the frame instead", flush=True)
        try:
            df = _load_df(source, body.get("table") or None)
        except Exception as e:  # noqa: BLE001
            return self._error(f"Could not read this source — {e}", 200)

        # One path for every source (see `profile`).
        meta = profile.build_meta(df)
        base = {"meta": meta, "title": title}
        if df.empty:
            return self._json({**base, "empty": True})
        filtered = profile.apply_filters(df, body.get("filters") or {})
        if filtered.empty:
            return self._json({**base, "no_match": True})
        cls = profile.classify(filtered)
        return self._json({
            **base,
            "headline": profile.headline(filtered, cls, _tile_candidates(meta)),
            "charts": profile.charts(filtered, _chart_spec(body, meta), cls),
            "table": _table_payload(filtered),
        })

    def _query_sql(self, source: dict, path: Path, table: str | None, body: dict,
                   title: str | None = None) -> None:
        """The same payload as `_query`, without ever holding the table in memory.

        Three reads instead of one, and each is bounded: SQLite answers the filters and the counts
        in aggregate, the analysis frame carries only the columns that can appear in a tile or a
        chart, and the grid carries every column but only a capped page of rows. The arithmetic is
        still `profile.py`'s — see `sqlread` for why that split is deliberate.
        """
        extensions.ensure_schema(path)                      # a no-op unless this is one of our own
        tables = sources.sqlite_tables(path)
        if not tables:
            raise ValueError(f"{path.name} contains no readable tables")
        chosen = table if table in tables else tables[0]

        desc = sqlread.describe(path, chosen)
        base = {"meta": sqlread.build_meta(desc, sqlread.attrs_meta(path, chosen, desc)),
                # Whatever the reader opened — for an ingested flat file `path` is now the derived
                # database, whose stem is `data`.
                "title": title or path.stem}
        if not desc["rows"]:
            return self._json({**base, "empty": True})

        where, params = sqlread.where_sql(desc, body.get("filters") or {})
        matched = sqlread.count_matching(path, chosen, where, params)
        if not matched:
            return self._json({**base, "no_match": True})

        analysis = sqlread.load(path, chosen, sqlread.analysis_columns(desc),
                                where=where, params=params)
        cls = profile.classify(analysis)
        headline = profile.headline(analysis, cls, _tile_candidates(base["meta"]))

        grid = sqlread.load(path, chosen, None, where=where, params=params,
                            order_by=sqlread.newest_datetime_column(desc),
                            limit=_TABLE_ROW_CAP)
        table_payload = _table_payload(grid)
        # `profile.headline` counted the columns of the frame it was handed, and that frame is a
        # projection. The reader asked how many columns their data has — which is what the table
        # shows, `attrs` already expanded into its `attr_*` columns by `_normalize`.
        for tile in headline:
            if tile["label"] == "Columns":
                tile["value"] = f"{len(table_payload['columns']):,}"
        # The page reports how many rows MATCHED, not how many were shipped: the cap is a property
        # of the transfer, and "2,000 rows" under a filter that selected 40,000 would be a lie.
        table_payload["total"] = matched

        return self._json({
            **base,
            "headline": headline,
            "charts": profile.charts(analysis, _chart_spec(body, base["meta"]), cls),
            "table": table_payload,
        })

    def _export(self, body: dict) -> None:
        """The filtered rows as a file. Every one of them — the grid's cap is not applied here.

        Filtered where the source can filter, which is the same choice `_query` makes and for the
        same reason: a download that came from a different read than the view it was started from
        could disagree with it.

        STREAMED, when the source is one this can query. It was not, and that made this the last read
        in the app that could still run the process out of memory: a filtered export cost the slice,
        and an unfiltered export of a gigabyte-sized group built the whole gigabyte as one frame, then
        a second copy of it as bytes, before a single byte reached the socket. Now frames of
        `sqlread.STREAM_ROWS` rows are written to the socket as they arrive and never accumulate, so
        an export costs what one chunk weighs no matter how large the answer is.

        The frame path stays for everything else — a small file, or a source SQL declined — and it is
        unchanged: those are the sources that fit in memory by definition.
        """
        source = self._source_from(body.get("id", ""))
        if source is None:
            return self._error("unknown source", 404)
        table = body.get("table") or None
        path = Path(source["path"]) if source.get("path") else None
        filters = body.get("filters") or {}
        fmt = body.get("fmt") or "csv"
        queryable, sql_table = _queryable(path, table)
        if queryable is not None:
            try:
                readable = sources.sqlite_tables(queryable)
                chosen = sql_table if sql_table in readable else readable[0]
                desc = sqlread.describe(queryable, chosen)
                where, params = sqlread.where_sql(desc, filters)
                return self._export_stream(queryable, chosen, desc, where, params, fmt)
            except (sqlite3.Error, ValueError, IndexError) as e:
                # Before any header is sent, so falling back is still an option — which is why the
                # description and the column list are computed here rather than inside the writer.
                print(f"[viewer] SQL export declined ({type(e).__name__}: {e}) — "
                      f"loading the frame instead", flush=True)
        df = profile.apply_filters(_load_df(source, table), filters)
        data, ctype, filename = _export_bytes(df, fmt)
        self._bytes(data, ctype, headers={
            "Content-Disposition": f'attachment; filename="{filename}"'})

    def _export_stream(self, path: Path, table: str, desc: dict, where: str, params: list,
                       fmt: str) -> None:
        """Write the selection to the socket, one frame at a time.

        NO `Content-Length`, because the length is not known without producing the file first, which
        is the thing being avoided. The viewer speaks HTTP/1.0, where a response body ends when the
        connection does, so this needs no chunked framing and the browser still streams it to disk.
        The cost is no progress bar in the download — a size nobody can predict is the price of never
        holding the file, and it is the right way round.

        The COLUMN LIST is fixed before the first frame (`sqlread.export_columns`) and every frame is
        reindexed onto it: one file has one header, and a frame that happened to hold no timestamps or
        a different set of `attr_*` keys must not shift the columns half way down the CSV.
        """
        columns = sqlread.export_columns(path, table, desc, where=where, params=params)
        is_json = fmt == "json"
        ctype = "application/json" if is_json else "text/csv"
        filename = "rowsetta_export.json" if is_json else "rowsetta_export.csv"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.end_headers()

        frames = sqlread.iter_frames(path, table, None, where=where, params=params,
                                     order_by=sqlread.newest_datetime_column(desc))
        wrote = False
        try:
            if is_json:
                self.wfile.write(b"[")
            for frame in frames:
                view = frame.reindex(columns=columns)
                if is_json:
                    # `to_json` of a frame is `[{…},{…}]`; the records go in without their brackets so
                    # many frames become one array rather than an array of arrays.
                    body = view.to_json(orient="records", date_format="iso",
                                        force_ascii=False)[1:-1]
                    if not body:
                        continue
                    self.wfile.write((b"," if wrote else b"") + body.encode("utf-8"))
                else:
                    self.wfile.write(view.to_csv(index=False, header=not wrote).encode("utf-8"))
                wrote = True
            if is_json:
                self.wfile.write(b"]")
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            # The reader cancelled the download. Nothing to report and nothing to clean up: the
            # generator's `finally` closes the connection on the way out of this frame.
            frames.close()

    # -- translate ------------------------------------------------------------------------
    def _describe(self, query: dict) -> None:
        source = self._source_from(query.get("id", ""))
        if source is None or not source.get("path"):
            return self._error("this source cannot be translated", 400)
        path = Path(source["path"])
        # Real tables only — `columns_mod.list_tables` excludes views on purpose. A translation
        # adds a column with ALTER TABLE, which a view has no answer to; offering one here would
        # let someone pick `posts_with_listings` and get an error instead of a translation. The
        # table being READ can be a view; the table being WRITTEN cannot.
        tables = columns_mod.list_tables(path)
        table = query.get("table") or None
        if table not in tables:
            table = tables[0] if tables else None
        try:
            info = columns_mod.describe(path, table)
        except Exception as e:  # noqa: BLE001
            return self._error(f"Cannot read this file's columns — {e}", 200)
        return self._json({
            "tables": tables,
            "table": table,
            "info": info,
            "sources": [{"code": c, "name": n} for c, n in engine._SOURCE_OPTIONS],
            "targets": [{"code": c, "name": n} for c, n in engine._TARGET_OPTIONS
                        if c != engine.NONE],
            # The rate this pass runs at, so the panel can price the run the reader is assembling
            # against `info["rows"]` as they tick columns and languages — see `pace.payload`.
            "pace": pace.payload("translate"),
        })

    def _translate(self, body: dict) -> None:
        source = self._source_from(body.get("id", ""))
        if source is None or not source.get("path"):
            return self._error("this source cannot be translated", 400)
        if chrome.find() is None:
            return self._error(chrome.NEEDED)
        cols = [c for c in (body.get("columns") or []) if c]
        targets = [t for t in (body.get("targets") or []) if t]
        if not cols or not targets:
            return self._error("choose at least one column and one language")
        limit = int(body["limit"]) if body.get("limit") else None
        # HOW LONG THIS WILL TAKE, asked before anything is started. The panel prices the run as the
        # form is filled in, but the answer has to be reached here too and for the same reason
        # any endpoint checks its own request: a stale page or a hand-made POST must not be able
        # to start a six-week pass with no question asked. Server-side is also where the row count
        # is honest — the browser was told it by an earlier `describe` of a file that may since have
        # grown.
        #
        # Before the working copy, like the enrich confirmation below: the user may well answer no,
        # and copying a 2 GB database to ask a question would leave them a copy to discard by hand.
        if not body.get("confirm"):
            rows = columns_mod.describe(Path(source["path"]), body.get("table") or None)["rows"]
            question = pace.confirmation(
                "translate", _pass_cells(rows, len(cols) * len(targets), limit),
                trial=limit is not None)
            if question:
                return self._json({"needs_confirm": question})
        path, moved_to = _writable_copy(source)
        result = _translate_start(path, body.get("table") or None, cols,
                                  body.get("from") or engine.AUTO, targets,
                                  bool(body.get("retranslate")), limit)
        if result.get("ok") and moved_to:
            result["source_id"] = moved_to
        return self._json(result, 200 if result.get("ok") else 400)

    # -- enrich ---------------------------------------------------------------------------
    def _enrich_describe(self, query: dict) -> None:
        """What the enrich panel needs to draw itself: columns, models, and the starter rules.

        The same `columns_mod.list_tables` the translate panel uses, and for the same reason — the
        pass ADDS a column, so its target has to be a real table rather than one of the views the
        reader offers.
        """
        source = self._source_from(query.get("id", ""))
        if source is None or not source.get("path"):
            return self._error("this source cannot be enriched", 400)
        path = Path(source["path"])
        tables = columns_mod.list_tables(path)
        table = query.get("table") or None
        if table not in tables:
            table = tables[0] if tables else None
        try:
            info = columns_mod.describe(path, table)
        except Exception as e:  # noqa: BLE001
            return self._error(f"Cannot read this file's columns — {e}", 200)
        return self._json({
            "tables": tables,
            "table": table,
            "info": info,
            "models": addons.models(),
            # The runtime's own state and the folders searched for weights. Both used to live on an
            # Addons tab and a Settings tab that no longer exist, and this panel is the only place
            # either one means anything: it is where a model is chosen, so it is where "the runtime
            # is not installed" and "here is where I looked for your model" have to be said.
            "runtime": addons.status(addons.CATALOGUE["llm"]),
            "runtime_mb": addons.install_mb(addons.LLM_ADDON),
            "model_dirs": _searched_model_dirs(),
            "model_dirs_text": settings.load()["model_dirs"],
            "pace": pace.payload("enrich"),
        })

    def _enrich(self, body: dict) -> None:
        source = self._source_from(body.get("id", ""))
        if source is None or not source.get("path"):
            return self._error("this source cannot be enriched", 400)
        try:
            rules = enrich._clean_rules(body.get("rules") or [])
        except ValueError as e:
            return self._error(str(e))
        limit = int(body["limit"]) if body.get("limit") else None
        # TWO THINGS WORTH STOPPING FOR, ASKED AS ONE QUESTION. Overwriting a column that already
        # holds something is irreversible; a run projected in days is a commitment. Both are answered
        # from one `describe` and joined into one prompt, because two sequential confirmations for one
        # button press is a dialog somebody clicks through without reading — and the second would
        # arrive only after they had agreed to the first.
        #
        # Asked BEFORE the working copy is taken, and answered from the source's own columns. This
        # returns without starting anything, and the user may well answer no — copying a 2 GB
        # database to find out is work done for a question, and it would strand the copy in the
        # picker for them to discard by hand.
        if not body.get("confirm"):
            info = columns_mod.describe(Path(source["path"]), body.get("table") or None)
            questions = []
            # A rule aimed at a column that already exists is only dangerous WITH `redo`, and that is
            # the only case that asks. Without it the pass cannot touch a cell that holds anything —
            # so pointing at an existing column fills its blanks and leaves the rest, which is exactly
            # what re-running a pass that was stopped half way has to do. Refusing that outright is
            # what an earlier version of this check did, and it made "stop, then carry on" impossible.
            if body.get("redo"):
                existing = set(info["columns"])
                clashes = [r["column"] for r in rules if r["column"] in existing]
                if clashes:
                    questions.append(
                        f"Refill will overwrite what is already in {', '.join(clashes)} — including "
                        f"anything that was not written by this pass.")
            question = pace.confirmation("enrich", _pass_cells(info["rows"], len(rules), limit),
                                         trial=limit is not None)
            if question:
                questions.append(question)
            elif questions:
                questions.append("Continue?")
            if questions:
                return self._json({"needs_confirm": "\n\n".join(questions)})
        path, moved_to = _writable_copy(source)
        result = _enrich_start(path, body.get("table") or None, rules,
                               (body.get("model") or "").strip() or None,
                               bool(body.get("redo")), limit)
        if result.get("ok") and moved_to:
            result["source_id"] = moved_to
        return self._json(result, 200 if result.get("ok") else 400)

    # -- workspace ------------------------------------------------------------------------
    def _workspace_save(self, body: dict) -> None:
        """Write a working copy out — over the original, or to a file of its own.

        The running check is not politeness. A pass holds the SQLite connection open and flushes
        every 200 rows; copying the file out from under it would capture whichever rows happened
        to be committed at that instant and then retire the copy the pass is still writing to.
        """
        source = self._source_from(body.get("id", ""))
        if source is None or not source.get("path"):
            return self._error("unknown source", 404)
        copy = Path(source["path"])
        if workspace.info(copy) is None:
            return self._error("This is your own file — there is no working copy to save.")
        if _TRANSLATE.snapshot()["running"] or _ENRICH.snapshot()["running"]:
            return self._error("A pass is still running — stop it first, then save.")
        try:
            saved = workspace.save(copy, (body.get("path") or "").strip() or None)
        except (ValueError, OSError) as e:
            return self._error(str(e))
        # Saved somewhere the picker does not scan (Save as, to a folder of the user's own): it is
        # remembered the same way a hand-opened file is, or it would vanish from the list it was
        # just written into.
        if str(saved) not in _OPENED:
            _OPENED.append(str(saved))
        _DF_CACHE.clear()
        return self._json({"saved": str(saved), "sources": _list_sources(),
                           "id": _id_for_path(saved)})

    def _workspace_discard(self, body: dict) -> None:
        source = self._source_from(body.get("id", ""))
        if source is None or not source.get("path"):
            return self._error("unknown source", 404)
        copy = Path(source["path"])
        detail = workspace.info(copy)
        if detail is None:
            return self._error("This is your own file — there is no working copy to discard.")
        if _TRANSLATE.snapshot()["running"] or _ENRICH.snapshot()["running"]:
            return self._error("A pass is still running — stop it first.")
        workspace.discard(copy)
        _DF_CACHE.clear()
        origin = Path(detail["origin"])
        return self._json({"sources": _list_sources(),
                           "id": _id_for_path(origin) if origin.is_file() else None})

    # -- extensions -----------------------------------------------------------------------
    def _extension(self, path: str, body: dict) -> None:
        name, _, action = path[len("/api/ext/"):].partition("/")
        if action == "script":
            source = extensions.script(name)
            if source is None:
                return self._error("not found", 404)
            return self._bytes(source, "application/javascript; charset=utf-8",
                               headers={"Cache-Control": "no-store"})
        reply = extensions.handle(name, action, body)
        if reply is None:
            return self._error("not found", 404)
        return self._json(reply, 400 if reply.get("error") else 200)

    # -- settings -------------------------------------------------------------------------
    def _save_settings(self, body: dict) -> None:
        changes = {}
        if "model_dirs" in body:
            # Folders are only READ, so there is no write check here — the point of the setting is
            # to use a library that already exists, which may well sit on a read-only share. A
            # folder that is not there is still refused, because the likeliest cause is a typo and
            # a silently ignored path looks exactly like a model that will not be found.
            entries = [c.strip().strip('"') for c in re.split(r"[;\n]",
                                                              str(body["model_dirs"] or ""))]
            missing = [c for c in entries if c and not Path(c).expanduser().is_dir()]
            if missing:
                return self._error("Not a folder: " + "; ".join(missing))
            changes["model_dirs"] = "\n".join(c for c in entries if c)
        if changes:
            settings.update(**changes)
        return self._json(_settings_payload())

    # -- addons ---------------------------------------------------------------------------
    def _addon_install(self, body: dict) -> None:
        addon = addons.CATALOGUE.get(body.get("key", ""))
        if addon is None:
            return self._error("unknown addon", 404)
        return self._json(addons.start_install(addon,
                                               (body.get("component") or "").strip() or None))

    def _addon_remove(self, body: dict) -> None:
        addon = addons.CATALOGUE.get(body.get("key", ""))
        if addon is None:
            return self._error("unknown addon", 404)
        addons.uninstall(addon)
        return self._json(_addons_payload())


def serve(port: int | None = None) -> int:
    """Start Rowsetta. `gate` owns the socket; this module only answers on it."""
    return gate.serve(port)

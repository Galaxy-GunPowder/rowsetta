"""How every dataset is analysed. There is no other path.

Rowsetta used to have two views: a curated one written for one marketplace schema
(`price_amount`, `category`, `intent`, `posted_at`) and a generic one for everything else. What
you could do with a file therefore depended on whether Rowsetta recognised it — and worse, the
reader tried to MAKE files recognisable, renaming columns and injecting blank ones until a WAF
log had a `Price` column. Both the curated view and the sniffing are gone. This module is now the
only one, and it applies equally to a collected database, a CSV, a survey and a log.

The filters, the headline tiles and the charts are derived FROM THE DATA — each column's type and
cardinality — rather than from a schema written in advance. The reader picks a dimension, a
measure and an aggregation; `svgBars`/`svgPie` in the front end draw whatever that produces, so
a pie of any column against any measure is one selection, not a feature someone had to add.

Nothing here interprets values by meaning: a "categorical" column is one with few distinct
values, a "measure" is any numeric column, and an aggregation is count / unique / sum / average
over whatever the reader chose. The point is to be right about SHAPE and say nothing about
MEANING — meaning belongs to the person reading, and to the passes they ask
for, never to the viewer.
"""
from __future__ import annotations

import pandas as pd

# ── knobs ──────────────────────────────────────────────────────────────────────────────
#: Above this many distinct values a text column is prose, not a category — it becomes search
#: fodder, never a filter checklist or a breakdown axis (a pie with 900 wedges is not a chart).
CAT_MAX = 50
#: And above this many characters it is prose whatever its cardinality. Cardinality alone was not
#: enough: a column holding the same 900-character boilerplate on every row has ONE distinct value,
#: so it passed `CAT_MAX` comfortably and became a filter checklist of 900-character options and a
#: breakdown axis whose labels were paragraphs. It also made it the most expensive column in the
#: table to describe — the `GROUP BY` behind that checklist is over the longest values in the file.
#: A category is something short enough to read in a checkbox; the rule is the sampled mean length.
CAT_MAX_LEN = 120
#: How many values either read path looks at to decide that. Matches `sqlread._TYPE_SAMPLE` and
#: `sources._normalize`'s own sample, so all three ask the same question of the same many rows.
_LEN_SAMPLE = 200
#: A multiselect filter never lists more than this many options; the longest tail is unreachable
#: by checkbox, but a categorical breakdown still folds it into "other" so nothing is lost there.
MULTI_MAX = 40
#: A numeric column needs more than this many distinct values before a range slider beats simply
#: treating it as a small category (a 0/1/2 "score" is a category, not a range).
NUM_RANGE_MIN_DISTINCT = 5
#: A numeric column with at most this many distinct values may ALSO serve as a breakdown axis.
NUM_AS_DIM_MAX = 12
#: The breakdown keeps this many biggest groups as their own bar/slice; the rest collapse to one
#: "other" so the chart stays a chart.
TOP_GROUPS = 12

_AGGS = [
    {"code": "count", "label": "Count of rows"},
    {"code": "unique", "label": "Unique values of…"},
    {"code": "sum", "label": "Sum of…"},
    {"code": "avg", "label": "Average of…"},
]


def _label(column: str) -> str:
    return column.replace("_", " ").strip().capitalize() or column


def _default_dim(cls: dict[str, dict]) -> str | None:
    """The column to break down by when the picker has not chosen one yet — the first low-cardinality
    category (or boolean), falling back to the first datetime. Keeps the first render from arriving
    with an empty chart and a picker the reader then has to touch to see anything."""
    cats = [c for c, i in cls.items()
            if (i["kind"] in ("categorical", "bool") and 1 < i["nunique"] <= CAT_MAX)
            or (i["kind"] == "numeric" and 1 < i["nunique"] <= NUM_AS_DIM_MAX)]
    if cats:
        return cats[0]
    dts = [c for c, i in cls.items() if i["kind"] == "datetime"]
    return dts[0] if dts else None


# ── classification ───────────────────────────────────────────────────────────────────────

def _nunique(series: pd.Series) -> int:
    """Distinct values, or 0 for a column of unhashable ones.

    A JSON file may well have a column of objects or lists — `pandas` holds those as dicts and
    lists, and `nunique` raises `unhashable type` on them. Since this module profiles ANY file,
    that has to be a shrug rather than a 500: the column is reported as text with no cardinality,
    which keeps it out of the filter and dimension lists and leaves it visible in the table.
    """
    try:
        return int(series.dropna().nunique())
    except TypeError:
        return 0


def is_long_text(values: list[str]) -> bool:
    """Whether a sample of values is too long to be a category — see `CAT_MAX_LEN`.

    Takes a list rather than a Series because `sqlread` asks the same question of rows SQLite handed
    back, and the two paths must answer it identically or a column is a checklist in one and prose in
    the other. The mean, not the max: one long outlier in a column of city names does not make the
    column prose, while a column of paragraphs has a mean nothing can mistake.
    """
    lengths = [len(v) for v in values if v]
    return bool(lengths) and (sum(lengths) / len(lengths)) > CAT_MAX_LEN


def _kind(series: pd.Series, nunique: int | None = None) -> str:
    nonnull = series.dropna()
    if nonnull.empty:
        return "empty"
    if pd.api.types.is_bool_dtype(series):
        return "bool"
    if pd.api.types.is_datetime64_any_dtype(series):
        return "datetime"
    if pd.api.types.is_numeric_dtype(series):
        return "numeric"
    nun = _nunique(series) if nunique is None else nunique
    if not 0 < nun <= CAT_MAX:
        return "text"
    sample = [str(v) for v in nonnull.head(_LEN_SAMPLE).tolist()]
    return "text" if is_long_text(sample) else "categorical"


def classify(df: pd.DataFrame) -> dict[str, dict]:
    """Per-column {kind, nunique, nonnull}. Computed once and threaded through the rest so a wide
    frame is not re-scanned for every tile and chart."""
    out: dict[str, dict] = {}
    for col in df.columns:
        s = df[col]
        nun = _nunique(s)
        out[col] = {"kind": _kind(s, nun), "nunique": nun, "nonnull": int(s.notna().sum())}
    return out


def _options(series: pd.Series) -> list[str]:
    """Up to MULTI_MAX distinct values, most common first — the order a reader scanning a filter
    for 'the big ones' expects.

    Ties break alphabetically, which matters for a reason outside this function: `sqlread` answers
    the same question with `GROUP BY ... ORDER BY COUNT(*) DESC` for databases too large to load, and
    a checklist whose tail reshuffles depending on which engine answered is a difference the reader
    would see. `value_counts` leaves ties in an order nothing promises; a second key makes both
    engines produce the same list.
    """
    counts = series.dropna().astype(str).value_counts()
    ordered = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    return [str(v) for v, _n in ordered[:MULTI_MAX]]


# ── meta (filters + the chart picker's options) ────────────────────────────────────────────

def build_meta(df: pd.DataFrame, cls: dict[str, dict] | None = None) -> dict:
    """Filter definitions and the dimension/measure lists, computed from the FULL frame so a
    slider's bounds and a checklist's options do not shrink as the user narrows the selection
    (the curated `viewer._meta` does the same for the same reason)."""
    cls = cls or classify(df)
    filters: list[dict] = []
    searchable: list[str] = []
    dimensions: list[dict] = []
    measures: list[dict] = []

    for col, info in cls.items():
        kind, nun = info["kind"], info["nunique"]
        label = _label(col)
        if kind == "datetime":
            lo, hi = df[col].min(), df[col].max()
            if pd.notna(lo) and pd.notna(hi) and lo < hi:
                filters.append({"column": col, "label": label, "kind": "date",
                                "lo": pd.Timestamp(lo).isoformat(),
                                "hi": pd.Timestamp(hi).isoformat()})
            dimensions.append({"column": col, "label": label, "kind": "datetime"})
        elif kind == "bool":
            filters.append({"column": col, "label": label, "kind": "multi",
                            "options": ["true", "false"]})
            dimensions.append({"column": col, "label": label, "kind": "bool"})
        elif kind == "categorical":
            opts = _options(df[col])
            if 1 < len(opts):
                filters.append({"column": col, "label": label, "kind": "multi", "options": opts})
            if 1 < nun <= CAT_MAX:
                dimensions.append({"column": col, "label": label, "kind": "categorical"})
        elif kind == "numeric":
            lo, hi = float(df[col].min()), float(df[col].max())
            if nun > NUM_RANGE_MIN_DISTINCT and lo < hi:
                filters.append({"column": col, "label": label, "kind": "range",
                                "min": lo, "max": hi})
            measures.append({"column": col, "label": label, "numeric": True})
            if 1 < nun <= NUM_AS_DIM_MAX:
                dimensions.append({"column": col, "label": label, "kind": "categorical"})
        elif kind == "text":
            searchable.append(col)

    # Every non-constant column is a valid target for "unique" (count distinct) — the natural way
    # to ask "how many distinct IPs passed". sum/avg still need a number, flagged by `numeric` so
    # the front end (and `_breakdown`) can refuse them on a text column.
    have = {m["column"] for m in measures}
    for col, info in cls.items():
        if col not in have and info["kind"] in ("text", "categorical", "datetime") and info["nunique"] > 1:
            measures.append({"column": col, "label": _label(col), "numeric": False})

    default_dim = _default_dim(cls)
    return {"profile": {
        "filters": filters,
        "searchable": searchable,
        "dimensions": dimensions,
        "measures": measures,
        "aggs": _AGGS,
        "defaults": {"dim": default_dim, "agg": "count", "measure": None},
    }}


# ── headline ─────────────────────────────────────────────────────────────────────────────

def headline(df: pd.DataFrame, cls: dict[str, dict] | None = None,
             candidates: list[str] | None = None) -> list[dict]:
    """The tiles above the table. `candidates` limits which columns may produce a "Distinct …" tile.

    That limit exists because `cls` describes the FILTERED frame, and filtering changes what looks
    like a category: narrow a group to twenty rows and `post_id` has twenty distinct values, so the
    tiles became "Distinct Post id: 20" — a restatement of the row count — while `description` and
    `permalink` took the other two slots. The caller passes the columns the WHOLE dataset considers
    categorical (`build_meta`'s dimensions), so the tiles stay the same three facts as the reader
    filters, and both read paths choose them from the same list.
    """
    cls = cls or classify(df)
    tiles = [{"label": "Rows", "value": f"{len(df):,}"},
             {"label": "Columns", "value": f"{len(df.columns):,}"}]
    allowed = None if candidates is None else set(candidates)
    cats = [c for c, i in cls.items()
            if (allowed is None or c in allowed)
            and i["kind"] in ("categorical", "bool") and 1 < i["nunique"] <= CAT_MAX]
    for col in cats[:3]:
        tiles.append({"label": f"Distinct {_label(col)}", "value": f"{cls[col]['nunique']:,}"})
    nums = [c for c, i in cls.items() if i["kind"] == "numeric"]
    if nums:
        col = nums[0]
        med = df[col].median()
        tiles.append({"label": f"Median {_label(col)}",
                      "value": f"{med:,.2f}" if pd.notna(med) else "—"})
    return tiles


# ── filters ──────────────────────────────────────────────────────────────────────────────

def apply_filters(df: pd.DataFrame, f: dict | None) -> pd.DataFrame:
    """Filter by the generic state the front end sends: {multi:{col:[vals]}, range:{col:[lo,hi]},
    date:{col:[loISO,hiISO]}, search:"terms"}. A missing column is skipped, never an error — the
    same frame is queried by a client that may still hold a previous source's filter keys."""
    f = f or {}

    for col, vals in (f.get("multi") or {}).items():
        if col not in df.columns or not vals:
            continue
        s = df[col]
        if pd.api.types.is_bool_dtype(s):
            wanted = {str(v).lower() in ("true", "1", "yes") for v in vals}
            df = df[s.isin(wanted)]
        else:
            df = df[s.astype(str).isin([str(v) for v in vals])]

    for col, rng in (f.get("range") or {}).items():
        if col not in df.columns or not rng:
            continue
        lo, hi = float(rng[0]), float(rng[1])
        df = df[df[col].isna() | df[col].between(lo, hi)]

    for col, rng in (f.get("date") or {}).items():
        if col not in df.columns or not rng:
            continue
        start = pd.to_datetime(rng[0])
        # A date input carries no time, so its end must include the whole final day rather than
        # cutting off at that day's midnight.
        end = pd.to_datetime(rng[1]) + pd.Timedelta(days=1)
        s = df[col]
        if getattr(s.dt, "tz", None) is not None:
            s = s.dt.tz_localize(None)
        df = df[s.notna() & (s >= start) & (s < end)]

    query = (f.get("search") or "").strip().lower()
    if query:
        text_cols = [c for c in df.columns if df[c].dtype == object]
        if text_cols:
            hay = df[text_cols].fillna("").astype(str).agg(" ".join, axis=1).str.lower()
            for term in query.split():
                df = df[hay.str.contains(term, regex=False)]
                hay = hay.loc[df.index]
    return df


# ── charts ───────────────────────────────────────────────────────────────────────────────

def _breakdown(df: pd.DataFrame, dim: str, agg: str, measure: str | None) -> dict:
    key = df[dim].astype(str).where(df[dim].notna(), "—")
    grouped = df.assign(_k=key).groupby("_k", dropna=False)

    have_measure = bool(measure) and measure in df.columns
    numeric_measure = have_measure and pd.api.types.is_numeric_dtype(df[measure])
    if agg == "unique" and have_measure:
        series, unit = grouped[measure].nunique(), f"unique {_label(measure)}"
    elif agg == "sum" and numeric_measure:
        series, unit = grouped[measure].sum(), f"sum of {_label(measure)}"
    elif agg == "avg" and numeric_measure:
        series, unit = grouped[measure].mean(), f"avg {_label(measure)}"
    else:
        series, unit = grouped.size(), "rows"

    # A group can aggregate to nothing: average a measure over a group whose every value is null
    # and the answer is NaN, which serialises to JSON null and gives the bar/pie chart a slice of
    # height `null` to draw. Those groups are dropped — there is no number to show for them.
    series = series[series.notna()].sort_values(ascending=False)
    top = series.head(TOP_GROUPS)
    bars = [{"name": str(k), "value": float(v)} for k, v in top.items()]
    rest = float(series.iloc[TOP_GROUPS:].sum())
    if rest:
        bars.append({"name": "other", "value": rest})
    return {"dim": dim, "agg": agg, "measure": measure if have_measure else None,
            "unit": unit, "bars": bars, "total": float(series.sum()),
            "groups": int(series.shape[0])}


def charts(df: pd.DataFrame, spec: dict | None, cls: dict[str, dict] | None = None) -> dict:
    """The one generic chart, driven by the picker state `spec` = {dim, measure, agg}.

    breakdown: group by `dim`, aggregate `measure` under `agg` → the bar + pie the picker drives.

    There used to be two more — a timeline over the first datetime column and a histogram of the
    first numeric one — chosen for the reader rather than by them. Both said the same thing the
    breakdown says when you point it at those columns, and neither could be aimed anywhere else, so
    they were three answers to a question only one of them let you ask.
    """
    cls = cls or classify(df)
    spec = spec or {}
    out: dict = {}

    dim = spec.get("dim") or _default_dim(cls)
    agg = spec.get("agg") or "count"
    measure = spec.get("measure")
    out["spec"] = {"dim": dim, "agg": agg, "measure": measure}

    if dim and dim in df.columns:
        out["breakdown"] = _breakdown(df, dim, agg, measure)
    return out

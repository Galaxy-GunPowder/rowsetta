"""Analysis over a listing-per-row frame, with the dataset's own attributes discovered from data.

The old version of this module asked for `bedrooms IN (1, 2)` and called the result a summary.
That is a rental question, and a group of any other subject answers it with an empty frame. What
generalises is not the fields but the SHAPE: something was posted, at a time, in a category, at
a price. Every group can answer that, so those are the axes here, and anything group-specific
arrives through `attrs` — expanded into `attr_*` columns from whatever the data actually holds,
rather than from a list written in advance.

Prices are NEVER converted. Every aggregation here therefore requires its input to already be
narrowed to one currency (`viewer._price_scope` does that, picking the most common one and naming
it in the label) — a group that quotes both Dong and dollars would otherwise have its two halves
averaged together as if they were the same unit, producing a number wrong by a factor of ~25,000.
"""
from __future__ import annotations

import pandas as pd

# An attribute has to appear on this share of priced listings before it becomes a column. Below
# it, the model mentioned something once and expanding it just adds a column of NULLs to a UI
# filter list.
_ATTR_MIN_SHARE = 0.05


def _expand_attrs(df: pd.DataFrame) -> pd.DataFrame:
    """Promote the attribute keys this group actually uses into their own columns.

    This is what keeps the storage schema generic without making the UI useless: a housing group
    grows `attr_bedrooms` and a jobs group grows `attr_salary_period`, each discovered from its
    own data, and neither carries the other's dead columns.
    """
    if "attrs" not in df.columns or df.empty:
        return df

    counts: dict[str, int] = {}
    for attrs in df["attrs"]:
        for key in (attrs or {}):
            counts[key] = counts.get(key, 0) + 1

    threshold = max(1, int(len(df) * _ATTR_MIN_SHARE))
    for key, count in sorted(counts.items(), key=lambda kv: -kv[1]):
        if count < threshold:
            continue
        column = f"attr_{key}"
        if column not in df.columns:
            df[column] = df["attrs"].apply(lambda a, k=key: (a or {}).get(k))
    return df


def attr_columns(df: pd.DataFrame) -> list[str]:
    return sorted(c for c in df.columns if c.startswith("attr_"))


# --- aggregates ------------------------------------------------------------------------

def over_time(df: pd.DataFrame, freq: str = "D", by: str | None = "category") -> pd.DataFrame:
    """Posting volume per period — the answer to "is this group busier lately"."""
    if df.empty:
        return pd.DataFrame()
    # Dropped to naive UTC explicitly. `to_period` discards the timezone anyway and warns about
    # it on every call; doing it here keeps the exact same bucket boundaries (the values are
    # already UTC — see `sources._to_datetime`) without the warning on every query.
    stamps = df["posted_at"]
    if getattr(stamps.dt, "tz", None) is not None:
        stamps = stamps.dt.tz_localize(None)
    period = stamps.dt.to_period(freq).dt.to_timestamp()
    keys = [period.rename("period")] + ([df[by]] if by and by in df.columns else [])
    out = df.groupby(keys, dropna=False).size().reset_index(name="listings")
    return out.sort_values("period")


def price_summary(df: pd.DataFrame, by: str = "category",
                  currency: str = "") -> pd.DataFrame:
    """Count, median and range of price per group of `by`.

    Median rather than mean is the headline: marketplace prices are long-tailed, and one
    mispriced or misparsed listing moves a mean far more than it moves the middle of the market.

    `df` MUST already be narrowed to a single currency — nothing converts, so aggregating a frame
    holding both Dong and dollars would average two units into a number wrong by a factor of
    ~25,000. `viewer._price_scope` is what does that narrowing; `currency` here only names the
    unit in the output column labels.
    """
    if df.empty or "price_amount" not in df.columns:
        return pd.DataFrame()
    priced = df[df["price_amount"].notna()]
    if priced.empty:
        return pd.DataFrame()

    out = (priced.groupby(by, dropna=False)["price_amount"]
           .agg(listings="count", median="median", mean="mean", low="min", high="max")
           .reset_index()
           .sort_values("listings", ascending=False))
    unit = (currency or "price").lower()
    return out.rename(columns={"median": f"median_{unit}", "mean": f"mean_{unit}",
                               "low": f"low_{unit}", "high": f"high_{unit}"})



def export_excel(df: pd.DataFrame, path: str = "rowsetta_export.xlsx") -> str:
    # attrs is a dict per row; openpyxl cannot write one, and the expanded attr_* columns
    # already carry the same information in a form a spreadsheet can sort.
    df.drop(columns=["attrs"], errors="ignore").to_excel(path, index=False, engine="openpyxl")
    return path

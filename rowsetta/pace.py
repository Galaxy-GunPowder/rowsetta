"""How long a pass will take, and when that is long enough to have to be agreed to.

The reader's ceiling and the passes' ceiling are not the same number, and until this module existed
nothing in the app said so. `sqlread` and `ingest` raised what can be OPENED to a gigabyte — filters,
counts and charts are answered from disk in constant memory, so an 800,000-row group reads as
comfortably as a 400-row one. Neither of them made a gigabyte ENRICHABLE, and nothing about the page
admitted the difference: the same two panels, the same Run button, the same one click, over a table
where one pass finishes during a coffee and the other finishes next month.

WHY A PASS CANNOT BE MADE FAST. A translation is one round trip per cell into Chrome's on-device
translator; the AI pass is one generation per cell from a model on this machine. Both are bounded by
work that happens outside this process, per cell, and there is no aggregate form of either — no
`GROUP BY` that translates a million rows, no projection that makes a model read fewer of them. So
the honest answer is not a faster pass, it is a number said out loud before the run starts.

WHAT THIS IS NOT. Not a limit, and not a refusal. A long run is a legitimate thing to want: both
passes flush as they go and Stop keeps everything already written (see `columns.translate_table`), so
a translation left overnight is real work banked, not a gamble. This exists so that starting one is a
decision somebody made rather than one they discovered.

THE RATES ARE ROUGH AND DELIBERATELY PESSIMISTIC. They are a projection over a table nobody has read
yet, from a per-cell cost that varies with the length of the text, the model, and whether there is a
GPU — an estimate that cannot be exact. Erring slow is the safe direction for a number whose only job
is to stop someone starting a run they cannot wait for: too optimistic and the warning does not fire
for the run that needed it. Once a pass is actually running, `viewer._Job._progress_text` measures
the real rate from the child's own progress and says that instead — a measured number beats a
projected one the moment there is one.
"""
from __future__ import annotations

#: Cells a translation gets through per second, once Chrome has its language pack. One cell is one
#: round trip into the browser's translator, which `columns.translate_table` puts at ~200ms — and the
#: two things that move it move in both directions: the repeat cache turns a duplicated string into a
#: lookup and pulls the average up, a 5,000-character description pushes it down.
TRANSLATE_CELLS_PER_SEC = 5.0

#: And for the AI pass — one generation per cell. The enrich panel has always told people "a second
#: or two per cell"; this is the slow end of that, because it is also the end that is true on a
#: machine with no usable GPU and for the larger models in the catalogue.
ENRICH_CELLS_PER_SEC = 0.5

CELLS_PER_SEC = {"translate": TRANSLATE_CELLS_PER_SEC, "enrich": ENRICH_CELLS_PER_SEC}

#: Above this projection a run has to be agreed to rather than merely started. An hour is the line
#: between a pass you wait for and a pass you leave the machine to: under it the estimate on the panel
#: is all anybody needs, over it one click is too little ceremony for the commitment being made.
CONFIRM_AFTER_SECONDS = 60 * 60


def seconds(kind: str, cells: int) -> float:
    """How long `cells` cells of pass `kind` should take. 0 for a pass with nothing to do."""
    rate = CELLS_PER_SEC.get(kind)
    if not rate or cells <= 0:
        return 0.0
    return cells / rate


def human_duration(value: float) -> str:
    """`45s`, `3m`, `1h 20m`, `12d 4h` — as much precision as is useful and no more.

    An estimate printed to the second implies a confidence a per-cell rate does not have. DAYS are
    carried because this is now asked about projections as well as remaining time, and "1052h" is a
    number nobody reads as "six weeks" — which is exactly the reading that should stop them.
    """
    total = int(value)
    if total < 60:
        return f"{total}s"
    minutes, secs = divmod(total, 60)
    if minutes < 60:
        return f"{minutes}m" if minutes >= 10 or not secs else f"{minutes}m {secs}s"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours}h {minutes}m" if minutes else f"{hours}h"
    days, hours = divmod(hours, 24)
    return f"{days}d {hours}h" if hours else f"{days}d"


def payload(kind: str) -> dict:
    """What a pass panel needs to estimate its own run as the reader fills the form in.

    THE RATE TRAVELS, NOT THE ANSWER. The page recomputes the projection on every tick of a column or
    a language checkbox, and asking the server for arithmetic on each one would be a request per
    keystroke for a number this file already knows. So the rate — the only part that is a FACT about
    this app, and the part that must not exist twice — is defined here and sent; the page formats it,
    the same way `_export_bytes` and the grid both render values a caller decided. `app.js`'s
    `humanDuration` mirrors the function above for that reason and for no other: if the two ever
    disagree it is about the wording of a duration, never about how long a pass takes.
    """
    return {"kind": kind, "cells_per_sec": CELLS_PER_SEC.get(kind, 0.0),
            "confirm_after_seconds": CONFIRM_AFTER_SECONDS}


def confirmation(kind: str, cells: int, *, trial: bool = False) -> str | None:
    """The question to ask before starting this run, or None when it is short enough to just start.

    `trial` says the form already carries a row limit, which changes only the advice: telling someone
    who asked for the first 200 rows to try the first few hundred rows is noise.
    """
    projected = seconds(kind, cells)
    if projected < CONFIRM_AFTER_SECONDS:
        return None
    advice = ("" if trial else
              " You can put a row limit on this run, look at what comes back, and then run the "
              "rest — a second run skips the cells that are already filled in.")
    return (f"This is {cells:,} cells, which at this pass's usual pace is about "
            f"{human_duration(projected)} of work. It writes as it goes and Stop keeps everything "
            f"filled in so far, so nothing is lost by starting — but it will not finish while you "
            f"wait.{advice} Start it anyway?")

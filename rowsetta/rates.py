"""How fast a pass fills cells — so the panel can say how long it will take BEFORE it is started.

The reader can open a dataset far larger than either pass can process. The SQL read path answers a
gigabyte-sized group in seconds, and the two passes that WRITE columns are one cell at a time: the
translator is a round trip into Chrome's on-device model, and the enrich pass is a local model
generating an answer per row. That is fine — it is what makes them free and private — but it means
"tick two columns and press Translate" on a table the viewer opened instantly can be a commitment of
days, and nothing said so. A progress bar that appears after the button is pressed is not an answer:
by then the decision has been made, and the number it eventually shows is one the panel could have
shown beforehand.

So each panel states the size of the job in front of the button, and the estimate moves as the form
is filled in — cells are rows × columns × languages for a translation and rows × rules for an enrich,
so the fourth language is visibly the fourth multiple of the work.

MEASURED, THEN REMEASURED. The starting numbers are what the code already reports at run time, taken
from real runs on real groups (`viewer._Job._progress_text` prints the same unit), and every completed
run replaces the one for its own pass. That matters because these rates are properties of the
MACHINE, not of Rowsetta: a laptop with no GPU runs the 1.5B model an order of magnitude slower than
the box these defaults came from, and the second estimate it shows should be its own.

The last run wins rather than a running average, and deliberately: what changed between runs is
usually the thing that decides the rate — a bigger model, a different language pair, a machine on
battery — so a mean over both describes neither. What is kept beside the rate is how many cells it
was measured over, which is what lets a caller say "measured" honestly.

NOT A PROMISE, and the wording in the UI says so. An estimate from a rate is arithmetic; a translator
still has a language pack to fetch and a model has a gigabyte to load, and neither is in the rate —
`_progress_text` anchors its live rate after exactly those, for the same reason.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from rowsetta import paths

#: Cells per second, before this machine has measured its own. Both come from runs recorded in the
#: repo: ~12 cells/sec for Chrome's translator (README's end-to-end capture: 383 posts, none failing),
#: and ~0.5 for a 1.5B model on a GPU — "a model filling 900 rows at two seconds each is half an
#: hour", which is the number `passRunner`'s own docstring quotes.
DEFAULTS = {"translate": 12.0, "enrich": 0.5}

#: Below this many cells a run says nothing about a rate: it is startup, a language pack and a model
#: load divided by a handful of cells. `_progress_text` waits for 5 before it will show a rate at
#: all; a number that is going to be remembered until the next run should wait for more.
MIN_CELLS = 50


def _file() -> Path:
    return paths.root() / "rates.json"


def _load() -> dict:
    try:
        data = json.loads(_file().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def get(job: str) -> dict:
    """`{"cells_per_sec": float, "measured": bool, "cells": int}` for one pass.

    `measured` is what the UI needs to choose its wording: an estimate from this machine's own last
    run can be stated plainly, while one from a shipped default is a guess about somebody else's
    hardware and should read like one.
    """
    stored = _load().get(job) or {}
    rate = stored.get("cells_per_sec")
    if isinstance(rate, (int, float)) and rate > 0:
        return {"cells_per_sec": float(rate), "measured": True,
                "cells": int(stored.get("cells") or 0)}
    return {"cells_per_sec": DEFAULTS.get(job, 1.0), "measured": False, "cells": 0}


def record(job: str, cells: int, seconds: float) -> None:
    """Remember what a finished run actually managed. Ignores runs too short to mean anything.

    Failure to write is a shrug: a missing rates file costs the next estimate its "measured", and
    nothing else. This is called at the end of a pass that has just written someone's columns, and
    that work is not worth failing over a cache of one number.
    """
    if cells < MIN_CELLS or seconds <= 0:
        return
    data = _load()
    data[job] = {"cells_per_sec": cells / seconds, "cells": int(cells),
                 "at": int(time.time())}
    try:
        _file().write_text(json.dumps(data, indent=2), encoding="utf-8")
    except OSError:
        pass

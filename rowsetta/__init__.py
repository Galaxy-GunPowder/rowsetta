"""Rowsetta — translate and explore any spreadsheet, offline.

Open a CSV, TSV, JSON, JSONL or SQLite file; filter, chart and export it; and translate any text
column into any language using Chrome's built-in on-device translator — no API key, no
per-character bill, and the text never leaves the machine.

The package is standalone by construction: nothing here imports the application that ships it.

There is one kind of source — a file — and one reader for it. A database Rowsetta captured itself
is discovered, opened, filtered, charted and translated by exactly the code that opens a CSV
somebody dropped in, because there is no path through this package that a dataset has to be
recognised to take. A schema with an opinion about how its tables read together states it as a
SQL view, which the reader lists beside the tables and otherwise knows nothing about.

Entry points:

    rowsetta.app        the entry point — serves, and opens a browser at what it serves
    rowsetta.gate       first-run setup, and the server that becomes the app
    rowsetta.viewer     the viewer half of that server, which renders the page from JSON
    rowsetta.columns    the column translator, also a CLI
    rowsetta.enrich     filling columns you describe with a local AI model
    rowsetta.extensions optional add-ins from the data directory
    rowsetta.sources    reading files into one frame shape
"""
import sys

from . import paths

__all__ = ["paths"]
__version__ = "0.4.0"

SITE = "https://rowsetta.lientertainment.site"
SOURCE_URL = "https://github.com/Galaxy-GunPowder/rowsetta"


def _force_utf8_console() -> None:
    """Make stdout and stderr able to carry the text this package handles.

    Every module here prints Vietnamese — post text, price phrases like `8tr5/tháng`, test names —
    and on Windows a console stream still defaults to cp1252, which cannot encode `ệ` and raises
    `UnicodeEncodeError` mid-print. That is not a display glitch: it kills a running pass at a
    random post, and the traceback points at `print` rather than at the encoding.

    Done here, at package import, rather than by asking the operator to remember `PYTHONUTF8=1` —
    an environment variable that is also easy to get wrong, since `PYTHONUTF8=1 python …` is bash
    syntax that Windows `cmd` reads as a command name. `errors="replace"` because a stream that
    mangles one character is still better than one that ends the run.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:                  # a pipe, a captured buffer, or a frozen build's
            continue                             # DEVNULL — nothing to fix and nothing to break
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (ValueError, OSError):
            pass                                 # already detached or not reconfigurable


_force_utf8_console()

"""Find the Google Chrome that does the translating.

Rowsetta translates by asking Chrome's built-in Translator API, so a Chrome has to exist. Most
machines have one. When none is found the setup page sends the user to Google's own download and
carries on by itself once Chrome appears.

IT USED TO FETCH ONE, and that never worked. The build it fetched was Google's "Chrome for Testing",
which has the Translator API but does not receive the language packs: measured, the first pack was
still at 0% after three minutes, where an ordinary Chrome finished a whole run in under forty
seconds. The launcher was never told where that copy was either.
"""
from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

#: Google's own page, which offers the right installer for the machine reading it.
DOWNLOAD_URL = "https://www.google.com/chrome/"

NEEDED = ("Translation needs Google Chrome, and none was found on this PC. "
          "Install it from google.com/chrome, then try again.")


# --- finding -----------------------------------------------------------------------------

def _windows_candidates() -> list[Path]:
    roots = [os.environ.get("PROGRAMFILES"), os.environ.get("PROGRAMFILES(X86)"),
             os.environ.get("LOCALAPPDATA")]
    return [Path(r) / "Google" / "Chrome" / "Application" / "chrome.exe"
            for r in roots if r]


def _candidates() -> list[Path]:
    """Where a system Chrome plausibly lives, most likely first.

    Chromium and Edge are deliberately NOT probed. Both are Chromium, but the on-device
    Translator API ships with Google Chrome specifically; falling back to a browser that lacks it
    would replace a clear "no Chrome found" with a confusing "translation unavailable" much later.
    """
    if sys.platform.startswith("win"):
        return _windows_candidates()
    if sys.platform == "darwin":
        return [Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
                Path.home() / "Applications/Google Chrome.app/Contents/MacOS/Google Chrome"]
    return [Path(p) for p in ("/usr/bin/google-chrome", "/usr/bin/google-chrome-stable",
                              "/opt/google/chrome/chrome", "/snap/bin/chromium")]


def system_chrome() -> Path | None:
    """An installed Chrome, or None. Also checks PATH, which covers unusual installs."""
    for candidate in _candidates():
        if candidate.is_file():
            return candidate
    for name in ("google-chrome", "google-chrome-stable", "chrome"):
        found = shutil.which(name)
        if found:
            return Path(found)
    return None


def find() -> Path | None:
    """The Chrome to drive, or None."""
    return system_chrome()

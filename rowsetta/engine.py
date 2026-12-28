"""Chrome's on-device Translator API, driven over CDP.

Chrome ships a translation model that runs locally: it costs nothing, needs no API key and sends
no text anywhere. Rowsetta is built on that one fact — the alternative, a cloud MT service, bills
per character and would make translating a 50,000-row spreadsheet a real expense.

This module is the engine and nothing else. It knows how to ask a browser to translate a string;
it has no opinion about where strings come from or where translations are stored. `columns.py`
supplies both.

Translation is LOSSY in ways that matter. Measured on a real listing, "Gia 8tr5/thang" came back
as "Price 8 million/month", quietly dropping 500,000 VND. Every caller therefore keeps the
original text alongside the translation, and anything parsed for meaning - prices, phone numbers -
is parsed from the original, never from the output of this module.
"""
from __future__ import annotations

import asyncio
import json
import signal

from . import paths



# Offered in the picker. Chrome supports more; these are the ones worth putting in a menu.
LANGUAGES: list[tuple[str, str]] = [
    ("vi", "Vietnamese"),
    ("en", "English"),
    ("zh", "Chinese"),
    ("ko", "Korean"),
    ("ja", "Japanese"),
    ("th", "Thai"),
    ("km", "Khmer"),
    ("id", "Indonesian"),
    ("ms", "Malay"),
    ("fr", "French"),
    ("de", "German"),
    ("es", "Spanish"),
    ("pt", "Portuguese"),
    ("ru", "Russian"),
    ("ar", "Arabic"),
    ("hi", "Hindi"),
]

AUTO = "auto"
NONE = "none"

# Chrome caps a single translate() call; posts are well under this but a pathological one is cut
# rather than throwing away the whole post.
_MAX_CHARS = 4000


# Which source>target pairs we have seen Chrome confirm. Chrome exposes no cheap "is this pair
# here?" without opening a browser - far too slow for a dropdown change - so a confirmed pair is
# remembered here and the file is read to decide instantly whether a download is needed.
#
# TREAT THIS AS A HINT, NOT THE TRUTH. It is our record, not Chrome's. Measured: a pair recorded
# here read back as "downloadable" from a later browser, so Chrome had not kept it. Two reasons,
# neither under our control:
#
#   - The models are PER-PROFILE, not machine-wide (TranslateKit/ is ~95 MB inside *each* profile
#     that has translated). A pair fetched by one profile is not present in another.
#   - Availability reads "downloadable" for a while after a cold start, before the component is
#     registered, even when the files are on disk.
#
# Being wrong is cheap: every pass downloads the pair up front with real progress, so a stale
# entry costs one silent fetch, never a failure - which is why this stays a fast local file
# rather than a browser round-trip.
_PAIRS_FILE = paths.profile_dir() / "downloaded_pairs.json"

_SOURCE_OPTIONS = [(AUTO, "Detect automatically")] + LANGUAGES
_TARGET_OPTIONS = [(NONE, "No translation - keep the original only")] + LANGUAGES


def _pair_key(source: str, target: str) -> str:
    return f"{source}>{target}"


def downloaded_pairs() -> set[str]:
    try:
        return set(json.loads(_PAIRS_FILE.read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError, TypeError):
        return set()


def is_pair_downloaded(source: str, target: str) -> bool:
    return _pair_key(source, target) in downloaded_pairs()


def mark_downloaded(source: str, target: str) -> None:
    pairs = downloaded_pairs()
    pairs.add(_pair_key(source, target))
    _PAIRS_FILE.parent.mkdir(parents=True, exist_ok=True)
    _PAIRS_FILE.write_text(json.dumps(sorted(pairs)), encoding="utf-8")


def label(code: str) -> str:
    for value, name in LANGUAGES:
        if value == code:
            return f"{name} ({code})"
    return code


# --------------------------------------------------------------------------------------------
# Browser side
# --------------------------------------------------------------------------------------------

_SETUP = """
(async () => {
  window.__tr = window.__tr || {};
  try {
    if (!("Translator" in self)) return JSON.stringify({ok: false, err: "no Translator API"});
    if (%(detect)s && !window.__tr.detector) {
      window.__tr.detector = await LanguageDetector.create();
    }
    return JSON.stringify({ok: true});
  } catch (e) {
    return JSON.stringify({ok: false, err: e.name + ": " + e.message});
  }
})()
"""

# Translators are cached per source language: a feed can mix languages, and building one costs
# a model load the first time each pair is seen.
_TRANSLATE = """
(async () => {
  const text = %(text)s;
  const target = %(target)s;
  let source = %(source)s;
  try {
    if (source === "auto") {
      const guesses = await window.__tr.detector.detect(text);
      source = (guesses && guesses.length) ? guesses[0].detectedLanguage : "und";
    }
    if (!target || source === target || source === "und") {
      return JSON.stringify({ok: true, source: source, out: null});
    }
    window.__tr.pairs = window.__tr.pairs || {};
    const key = source + ">" + target;
    if (!window.__tr.pairs[key]) {
      const avail = await Translator.availability(
        {sourceLanguage: source, targetLanguage: target});
      if (avail === "unavailable") {
        return JSON.stringify({ok: false, source: source, err: "pair unavailable: " + key});
      }
      window.__tr.pairs[key] = await Translator.create(
        {sourceLanguage: source, targetLanguage: target});
    }
    const out = await window.__tr.pairs[key].translate(text);
    return JSON.stringify({ok: true, source: source, out: out});
  } catch (e) {
    return JSON.stringify({ok: false, source: source, err: e.name + ": " + e.message});
  }
})()
"""


# Availability of a pair: "available" (model here), "downloadable"/"downloading" (fetchable),
# "unavailable" (Chrome cannot translate this pair). Cheap — no model load.
_AVAILABILITY = """
(async () => {
  try {
    if (!("Translator" in self)) return JSON.stringify({ok: false, err: "no Translator API"});
    const a = await Translator.availability(
      {sourceLanguage: %(source)s, targetLanguage: %(target)s});
    return JSON.stringify({ok: true, availability: a});
  } catch (e) {
    return JSON.stringify({ok: false, err: e.name + ": " + e.message});
  }
})()
"""

# Kick off the model download and return immediately. The create() promise is intentionally NOT
# awaited here: it only resolves once the (up to ~100 MB) model has finished downloading, and we
# want to stream progress meanwhile. downloadprogress fires with e.loaded in 0..1; the handler
# parks the number on window.__dl for _DOWNLOAD_POLL to read.
_DOWNLOAD_START = """
(async () => {
  const source = %(source)s, target = %(target)s;
  try {
    if (!("Translator" in self)) return JSON.stringify({ok: false, err: "no Translator API"});
    window.__dl = {progress: 0, done: false, err: null};
    const avail = await Translator.availability({sourceLanguage: source, targetLanguage: target});
    if (avail === "unavailable") {
      return JSON.stringify({ok: false, err: "pair unavailable: " + source + ">" + target});
    }
    if (avail === "available") {
      window.__dl.progress = 1; window.__dl.done = true;
      return JSON.stringify({ok: true, availability: avail});
    }
    Translator.create({
      sourceLanguage: source, targetLanguage: target,
      monitor(m) {
        m.addEventListener("downloadprogress", (e) => { window.__dl.progress = e.loaded; });
      },
    }).then((t) => {
      window.__tr = window.__tr || {}; window.__tr.pairs = window.__tr.pairs || {};
      window.__tr.pairs[source + ">" + target] = t;      // reuse it for the run that follows
      window.__dl.progress = 1; window.__dl.done = true;
    }).catch((e) => { window.__dl.err = e.name + ": " + e.message; window.__dl.done = true; });
    return JSON.stringify({ok: true, availability: avail});
  } catch (e) {
    return JSON.stringify({ok: false, err: e.name + ": " + e.message});
  }
})()
"""

_DOWNLOAD_POLL = "(() => JSON.stringify(window.__dl || {progress: 0, done: false, err: null}))()"



class BrowserTranslator:
    """Chrome's Translator API, driven over CDP.

    One instance per run. Translator objects live on the page and are reused across posts, so
    the per-pair model load happens once rather than per post.
    """

    def __init__(self, driver, source: str = AUTO):
        self.driver = driver
        self.source = source

    async def _eval(self, expression: str, timeout: int = 300):
        res = await self.driver.send_cmd("Runtime.evaluate", params={
            "expression": expression,
            "returnByValue": True,
            "awaitPromise": True,
            # Starting a model download can require user activation.
            "userGesture": True,
        }, get_res=True, timeout=timeout)
        value = res.get("result", {}).get("result", {}).get("value")
        try:
            return json.loads(value)
        except (TypeError, json.JSONDecodeError):
            return {"ok": False, "err": f"unparseable reply: {value!r}"}

    async def start(self) -> tuple[bool, str | None]:
        reply = await self._eval(
            _SETUP % {"detect": "true" if self.source == AUTO else "false"}, timeout=300)
        return bool(reply.get("ok")), reply.get("err")

    async def translate(self, text: str, target: str | None) -> tuple[str | None, str | None, str | None]:
        """Returns (translation, detected_source, error). Translation is None when not needed."""
        reply = await self._eval(_TRANSLATE % {
            "text": json.dumps(text[:_MAX_CHARS]),
            "target": json.dumps(target),
            "source": json.dumps(self.source),
        }, timeout=300)
        if not reply.get("ok"):
            return None, reply.get("source"), reply.get("err")
        return reply.get("out"), reply.get("source"), None

    async def forget_pairs(self) -> None:
        """Drop the translators made so far; the next cell builds its own.

        Installing a second language pack breaks a translator created before it: every later call
        on the old one fails with "UnknownError: Other generic failures occurred." Measured on a
        new profile, vi>en then vi>ja: all 40 English cells failed and all 40 Japanese ones worked.
        """
        await self._eval("(() => { if (window.__tr) window.__tr.pairs = {}; return '{}'; })()",
                         timeout=30)

    async def availability(self, source: str, target: str) -> tuple[str | None, str | None]:
        """Returns (availability, error). availability is one of available / downloadable /
        downloading / unavailable."""
        reply = await self._eval(_AVAILABILITY % {
            "source": json.dumps(source), "target": json.dumps(target)}, timeout=60)
        if not reply.get("ok"):
            return None, reply.get("err")
        return reply.get("availability"), None

    async def download(self, source: str, target: str, progress_cb=None,
                       poll: float = 0.4) -> tuple[bool, str | None]:
        """Download the `source>target` model, reporting progress in 0..1 via `progress_cb`.

        Returns (ok, error). Resolves instantly when the model is already present. The download
        itself runs inside Chrome; this polls a page global rather than blocking on the create()
        promise, so the progress bar keeps moving.
        """
        reply = await self._eval(_DOWNLOAD_START % {
            "source": json.dumps(source), "target": json.dumps(target)}, timeout=120)
        if not reply.get("ok"):
            return False, reply.get("err")
        last = -1.0
        while True:
            state = await self._eval(_DOWNLOAD_POLL, timeout=30)
            frac = float(state.get("progress") or 0.0)
            if progress_cb and frac != last:
                progress_cb(frac)
                last = frac
            if state.get("err"):
                return False, state["err"]
            if state.get("done"):
                if progress_cb and last < 1.0:
                    progress_cb(1.0)
                return True, None
            await asyncio.sleep(poll)


def emit_progress(done: int, total: int) -> None:
    """One machine-readable progress line the UI parses into its progress bar.

    Prefixed with `@@TR` so a parent process can pick it out of this child's stdout and route it
    to a bar instead of the log. Harmless noise in a plain terminal.
    """
    print(f"@@TR {done} {total}", flush=True)


# ── stopping a pass ─────────────────────────────────────────────────────────────────────
# A FLAG FILE, not a signal.
#
# The signal route does not work here and cannot be made to. A pass is spawned with
# CREATE_NO_WINDOW so no console flashes up on the user's screen, which means the child has no
# console at all — and `CTRL_BREAK_EVENT` is a CONSOLE control event, delivered by
# `GenerateConsoleCtrlEvent` to processes attached to a console. Measured: pressing Stop on a
# 40-row run sent the break, the child never saw it, and the pass ran happily to completion. The
# frozen build makes it worse, since the launcher is a windowed exe with no console to share.
#
# The flag costs one `os.path.exists` per cell — microseconds against a model call — and it stops
# the pass BETWEEN cells, which is the only place a stop is safe: mid-write is how a half-written
# row happens.


def _stop_file(job: str) -> "Path":
    from pathlib import Path
    return Path(paths.root()) / f"stop-{job}.flag"


def request_stop(job: str) -> None:
    """Ask a running pass to stop at its next safe point. Called by the parent."""
    try:
        _stop_file(job).write_text("stop", encoding="utf-8")
    except OSError:
        pass


def clear_stop(job: str) -> None:
    """Forget a previous stop. Called by the parent BEFORE spawning, never by the child — a child
    that cleared its own flag on startup would swallow a Stop pressed while it was still loading."""
    try:
        _stop_file(job).unlink(missing_ok=True)
    except OSError:
        pass


def stop_requested(job: str) -> bool:
    return _stop_file(job).exists()


def install_stop_handlers() -> None:
    """Turn a stop signal into a KeyboardInterrupt so Python unwinds instead of being shot.

    This is not cosmetic. A parent process stopping this one sends CTRL_BREAK_EVENT (it cannot
    send a plain Ctrl+C to one child without hitting the whole process group), and Windows'
    default SIGBREAK action terminates immediately - exit 0xC000013A, no finally blocks, no
    __aexit__. The browser we launched is then never closed, and the orphan keeps holding the
    profile, so the NEXT launch dies with PROFILE_IN_USE. Measured exactly that: one stop left
    pid 6876 owning the profile.

    Raising KeyboardInterrupt instead lets the `async with` tear the browser down properly - and
    it is what lets a half-finished translation still be flushed to disk.
    """
    def _stop(_signum, _frame):
        raise KeyboardInterrupt

    for name in ("SIGBREAK", "SIGINT", "SIGTERM"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            signal.signal(sig, _stop)
        except (ValueError, OSError):
            pass                      # not the main thread, or unsupported on this platform

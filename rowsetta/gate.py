"""The server, and the first-run setup it serves before the app.

Two stages on one socket. `GateHandler` answers first: the page, the setup steps, and a refusal for
every data route. When setup is over `_hand_over` swaps in `viewer.RowsettaHandler`, which is where
the seconds of importing pandas are spent, behind a page that is already on screen.

There is no account and nothing to pay. What still guards this port is `Base._allowed`: without it
any web page the user happens to visit could `fetch` it and read their files, so it runs before
every route in both stages.
"""
from __future__ import annotations

import json
import secrets
import socket
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

import rowsetta
from rowsetta import addons, chrome, paths, settings

#: Regenerated every launch and never written anywhere but the session file below. This is what
#: separates "the user's own page, which the launcher opened with `?t=`" from "some other page in
#: the same browser that guessed the port".
TOKEN = secrets.token_urlsafe(24)

#: Host names that mean "this machine". Anything else in a `Host:` header is a DNS name that
#: resolved to 127.0.0.1 — which is exactly what a rebinding attack looks like.
_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}

STEP_CHROME, STEP_AI = "chrome", "ai"
_STEP_LABELS = ((STEP_CHROME, "Google Chrome"), (STEP_AI, "AI model"))


def _static_dir() -> Path:
    import sys
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    candidate = base / "rowsetta" / "static"
    if candidate.is_dir():
        return candidate
    return Path(__file__).resolve().parent / "static"


_STATIC_TYPES = {".html": "text/html", ".css": "text/css", ".js": "application/javascript",
                 ".svg": "image/svg+xml", ".png": "image/png", ".ico": "image/x-icon",
                 ".json": "application/json"}


# ── the shared half of both stages ──────────────────────────────────────────────────────

class Base(BaseHTTPRequestHandler):
    """How a reply is written, and who is allowed to ask for one.

    `viewer.RowsettaHandler` extends this rather than repeating it, so the check that keeps other
    web pages off this port cannot be present on one stage and missing on the other.
    """

    server_version = "Rowsetta"

    # Quiet. A line per request buries the one line worth reading — a worker's traceback.
    def log_message(self, *args):
        pass

    # -- who is asking --------------------------------------------------------------------

    def _allowed(self, path: str, query: dict) -> bool:
        """Reject anything that is not this app's own page.

        Three separate holes, and each needs its own answer:

        `Host` — a page on evil.example can point a name it controls at 127.0.0.1 and let the
        browser treat the result as same-origin (DNS rebinding). The browser sends the name it
        dialled, so a `Host` that is not literally loopback is not us.

        `Origin` — a page on any other site can `fetch` this port directly. Cross-origin reads are
        blocked by the browser, but a POST still *arrives*, and several of these endpoints do work
        rather than answer questions. Same-origin GETs send no `Origin` at all, so this is checked
        only when present.

        The token — closes the case the other two cannot: another program on this machine, which
        sends whatever headers it likes. It cannot read the URL the launcher opened.
        """
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]")
        if host not in _LOCAL_HOSTS:
            return False

        origin = self.headers.get("Origin")
        if origin:
            parsed = urlparse(origin)
            if parsed.hostname not in _LOCAL_HOSTS:
                return False
            if (parsed.port or 80) != self.server.server_port:
                return False

        # The page itself is fetched by a browser that has no token yet — that request IS how the
        # token arrives. Everything the page then asks for has to carry it.
        if not path.startswith("/api/"):
            return True
        return secrets.compare_digest(self._token(query), TOKEN)

    def _token(self, query: dict) -> str:
        """The header, or the query string.

        Both, because the export is a form submission rather than a `fetch` — a navigation, so the
        browser writes the download straight to disk instead of holding the whole file in memory —
        and a navigation cannot carry a custom header.
        """
        return (self.headers.get("X-Rowsetta-Token") or query.get("t") or "")

    # -- response helpers -----------------------------------------------------------------

    @staticmethod
    def _prepare(obj):
        """Last chance to make an object serialisable. Identity here; `viewer` has numpy scalars
        and NaT to deal with and overrides it."""
        return obj

    def _json(self, obj, status: int = 200) -> None:
        body = json.dumps(self._prepare(obj), ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _bytes(self, data: bytes, ctype: str, status: int = 200,
               headers: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _error(self, msg: str, status: int = 400) -> None:
        self._json({"error": msg}, status)

    def _locked(self) -> None:
        """A data route asked for before setup is over. Flagged, so the page puts setup back up
        instead of showing a red toast."""
        self._json({"error": "Rowsetta is still starting.", "gated": True}, 403)

    def _body_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        raw = self.rfile.read(length)
        # A FORM POST carries the same JSON in a `payload` field, and only the export uses it: a
        # download reached by `fetch` has to be read into a Blob before the browser will save it,
        # which is the whole file in the browser's memory — exactly what the streaming writer exists
        # to avoid, moved one process over. Submitting a form navigates instead, so Chrome writes the
        # response to disk as it arrives and this stays one endpoint with one body shape.
        if "application/x-www-form-urlencoded" in (self.headers.get("Content-Type") or ""):
            field = parse_qs(raw.decode("utf-8", "replace")).get("payload") or [""]
            raw = field[0].encode("utf-8")
        try:
            return json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return {}

    def _static(self, rel: str) -> None:
        root = _static_dir()
        target = (root / rel).resolve()
        if not str(target).startswith(str(root.resolve())) or not target.is_file():
            return self._error("not found", 404)
        ctype = _STATIC_TYPES.get(target.suffix.lower(), "application/octet-stream")
        if "text" in ctype or "javascript" in ctype:
            ctype += "; charset=utf-8"
        # Read from disk every time and never cached: in a source checkout these files change under
        # a running server, and a reload that shows yesterday's page is a confusing way to find out.
        self._bytes(target.read_bytes(), ctype, headers={"Cache-Control": "no-store"})


# ── the gate itself ─────────────────────────────────────────────────────────────────────

class _Gate:
    """First-run setup, as something a page can poll: a Chrome to translate with, then an AI model.

    Neither is required. A table opens, filters and charts with no Chrome and no model, so each step
    can be skipped, and the app says what is missing at the moment it is needed.

    Both steps are reported at all times, because a user on one wants to see what is still ahead.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self.steps = {key: {"key": key, "label": label, "state": "wait", "detail": "waiting",
                            "progress": None}
                      for key, label in _STEP_LABELS}
        self.open = False
        self.hint = ""
        self.ai: dict = {}
        self._begun = False
        self._finishing = False

    # -- reporting ------------------------------------------------------------------------

    def _set(self, key: str, state: str, detail: str, progress: float | None = None) -> None:
        with self._lock:
            self.steps[key].update(state=state, detail=detail, progress=progress)

    def payload(self) -> dict:
        with self._lock:
            return {
                "steps": [dict(self.steps[key]) for key, _ in _STEP_LABELS],
                "open": self.open, "hint": self.hint, "ai": dict(self.ai),
                "version": rowsetta.__version__, "site": rowsetta.SITE,
                "source_url": rowsetta.SOURCE_URL, "chrome_url": chrome.DOWNLOAD_URL,
            }

    # -- step 1: a browser to translate with ----------------------------------------------

    def start(self) -> None:
        """Begin once, then keep an eye out for Chrome.

        `/api/gate` calls this and the page polls `/api/gate`, so everything here has to be safe to
        repeat. The one thing worth repeating is the look for Chrome while the page is asking for
        it: the user is off installing it, and should not have to come back and press a button.
        """
        with self._lock:
            waiting = self.steps[STEP_CHROME]["state"] == "ask"
            if self.open or (self._begun and not waiting):
                return
            first, self._begun = not self._begun, True
        if first or chrome.find() is not None:
            self._chrome_step()

    def _chrome_step(self) -> None:
        if chrome.find() is None:
            self.hint = ("Rowsetta translates with the translator built into Google Chrome. "
                         "Install Chrome and this page continues by itself.")
            self._set(STEP_CHROME, "ask", "not found on this PC")
            return
        self.hint = ""
        self._set(STEP_CHROME, "ok", "ready")
        self._ai_step()

    def skip_chrome(self) -> dict:
        self._set(STEP_CHROME, "skip", "skipped, translation will ask for it")
        self._ai_step()
        return self.payload()

    # -- step 2: an AI model ----------------------------------------------------------------

    def _ai_step(self) -> None:
        """Offer the models once. After that the AI panel on the Data page is where they live."""
        self.hint = ""
        if not addons.LLM_ADDON.runtime_missing():
            self._set(STEP_AI, "ok", "ready")
            return self._finish()
        if settings.load()["setup_done"]:
            self._set(STEP_AI, "skip", "not installed, add it from Label with AI")
            return self._finish()
        self._set(STEP_AI, "run", "checking this PC…")
        threading.Thread(target=self._offer_ai, daemon=True).start()

    def _offer_ai(self) -> None:
        try:
            blocked = addons.preflight(addons.LLM_ADDON)["blocked"]
        except Exception as e:  # noqa: BLE001 — a failed check must not strand the setup page
            blocked = [f"This PC could not be checked ({e})."]
        models = [] if blocked else [m for m in addons.models() if m["catalogued"]]
        with self._lock:
            self.ai = {"models": models, "blocked": blocked,
                       "runtime_mb": addons.runtime_mb(addons.LLM_ADDON)}
        self.hint = ("" if blocked else "Label with AI fills columns you describe, on this PC. "
                     "Pick a model to download, or skip and add one later.")
        self._set(STEP_AI, "ask", "cannot run on this PC" if blocked else "optional")

    def choose_ai(self, model: str) -> dict:
        reply = addons.start_install(addons.LLM_ADDON, only=model)
        if reply.get("error"):
            self._set(STEP_AI, "fail", reply["error"])
            return self.payload()
        self.hint = "You can start now. The download carries on in the background."
        self._set(STEP_AI, "run", "starting the download…", 0.0)
        threading.Thread(target=self._watch_ai, daemon=True).start()
        return self.payload()

    def _watch_ai(self) -> None:
        while True:
            job = addons.install_progress()
            if not job["running"]:
                break
            self._set(STEP_AI, "run", job["log"] or "downloading…", job["fraction"])
            time.sleep(0.4)
        if job["error"]:
            self.hint = ""
            self._set(STEP_AI, "fail", job["error"])
            return
        self._set(STEP_AI, "ok", "ready")
        self.finish()

    # -- done -------------------------------------------------------------------------------

    def finish(self) -> dict:
        """Setup is over: skipped, installed, or still downloading behind an open app."""
        settings.update(setup_done=True)
        self._finish()
        return self.payload()

    def _finish(self) -> None:
        with self._lock:
            if self.open or self._finishing:
                return
            self._finishing = True
        threading.Thread(target=self._open_app, daemon=True).start()

    def _open_app(self) -> None:
        _hand_over()
        with self._lock:
            self.open = True

    def is_open(self) -> bool:
        return self.open


_GATE = _Gate()


def is_open() -> bool:
    return _GATE.is_open()


class GateHandler(Base):
    """Stage one: the page, the setup endpoints, and 403 for everything else."""

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        if not self._allowed(path, query):
            return self._error("not allowed", 403)
        return self._gate_get(path, query)

    def _gate_get(self, path: str, query: dict) -> None:
        if path in ("/", "/index.html"):
            return self._static("index.html")
        if path.startswith("/static/"):
            return self._static(path[len("/static/"):])
        if path == "/api/gate":
            _GATE.start()
            return self._json(_GATE.payload())
        if path.startswith("/api/"):
            return self._locked()
        return self._error("not found", 404)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        if not self._allowed(path, query):
            return self._error("not allowed", 403)
        return self._gate_post(path)

    def _gate_post(self, path: str) -> None:
        if path == "/api/gate/chrome/skip":
            return self._json(_GATE.skip_chrome())
        if path == "/api/gate/ai":
            return self._json(_GATE.choose_ai(str(self._body_json().get("model") or "")))
        if path == "/api/gate/finish":
            return self._json(_GATE.finish())
        if path == "/api/quit":
            # The window used to be how you stopped Rowsetta. Without one, this is.
            self._json({"ok": True})
            threading.Thread(target=_shutdown, daemon=True).start()
            return
        if path.startswith("/api/"):
            return self._locked()
        return self._error("not found", 404)


# ── the server, and the handover ────────────────────────────────────────────────────────

_HTTPD: ThreadingHTTPServer | None = None
_HANDOVER = threading.Lock()
_HANDED_OVER = False


def _hand_over() -> None:
    """Swap in the full handler. Once only, and the setup routes keep answering afterwards."""
    global _HANDED_OVER
    with _HANDOVER:
        if _HANDED_OVER or _HTTPD is None:
            return
        started = time.time()
        from rowsetta import extensions, viewer
        extensions.loaded()
        # The viewer is no longer its own process, but it still has no memory of any earlier
        # process's `paths.set_groups_dir` call — the persisted setting is what tells it where to
        # look, and it has to be applied before the first source list is built.
        settings.apply_data_root()
        _HTTPD.RequestHandlerClass = viewer.RowsettaHandler
        _HANDED_OVER = True
        print(f"[gate] open — viewer ready in {time.time() - started:.1f}s", flush=True)


def _shutdown() -> None:
    if _HTTPD is not None:
        _HTTPD.shutdown()


# ── one copy at a time ──────────────────────────────────────────────────────────────────

class _Server(ThreadingHTTPServer):
    """`ThreadingHTTPServer` with the address reuse turned back off.

    IT DEFAULTS TO ON, AND ON WINDOWS THAT IS NOT WHAT IT SOUNDS LIKE. On Linux `SO_REUSEADDR`
    only lets a new socket take a port left in TIME_WAIT by a closed one. On Windows it lets a
    second *live* socket bind a port another live socket is already serving, and the two then
    split incoming connections between them non-deterministically.

    Measured here, before this class existed: a second copy started on the same port, printed that
    it was serving, wrote its own token to the session file — and every request went to the first
    copy, which rejected the new token as forged. Two Rowsettas, one port, one of them invisible.
    A refused bind is the answer; `serve` falls back to a port the OS picks, and `running_elsewhere`
    has already sent the common case (a second double-click) to the copy that is up.
    """

    allow_reuse_address = False


def _session_file() -> Path:
    return paths.root() / "session.json"


def running_elsewhere() -> str | None:
    """The URL of a Rowsetta already serving on this machine, or None.

    Double-clicking the icon twice used to start a second server on a second port, with its own
    downloads and its own token. It now finds the first one and opens a tab at
    it — which needs the running copy's token, so the session file is where that is left.
    """
    try:
        session = json.loads(_session_file().read_text("utf-8"))
        port, token = int(session["port"]), str(session["token"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    url = f"http://127.0.0.1:{port}/?t={token}"
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.4) as probe:
            probe.sendall(f"GET /api/gate HTTP/1.0\r\nHost: 127.0.0.1:{port}\r\n"
                          f"X-Rowsetta-Token: {token}\r\n\r\n".encode())
            head = probe.recv(64).decode("latin-1", "replace")
    except OSError:
        return None
    # Something is on the port. Only OUR token gets a 200 out of it; anything else is a stale file
    # pointing at a port somebody else has since taken.
    return url if head.startswith("HTTP/1.0 200") else None


def _remember(port: int) -> None:
    try:
        # `paths.root()` is not created by reading it — only `paths._sub` does that, for the
        # directories under it. On a first run nothing has called one yet, so without this the
        # write fails, and it fails on exactly the install where a second double-click is most
        # likely: the one where the user is waiting out a download.
        path = _session_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"port": port, "token": TOKEN}), "utf-8")
    except OSError:
        pass          # a session file we cannot write costs a duplicate copy, not a broken app


def _forget() -> None:
    try:
        _session_file().unlink(missing_ok=True)
    except OSError:
        pass


def _bind(port: int | None) -> _Server:
    """The server, on `port` — or on 8501, or on whatever the OS has spare.

    Binding IS the probe. The old launcher opened a throwaway socket to test a port and then bound
    a second one to use it, which is a race with anything else starting at the same moment; the
    only reliable test of whether a port is free is the bind you intend to keep.
    """
    last: OSError | None = None
    for candidate in ([port] if port is not None else [8501, 0]):
        try:
            return _Server(("127.0.0.1", candidate), GateHandler)
        except OSError as e:
            last = e
    raise last          # an explicitly requested port that is taken is an error, not a fallback


def url_for(port: int) -> str:
    return f"http://127.0.0.1:{port}/?t={TOKEN}"


def serve(port: int | None = None, open_browser: bool = False) -> int:
    """Bind, hand the browser the page, and answer until something stops us.

    Binding happens before anything slow so that a failure to bind is reported in the tenth of a
    second the caller can still put a message box on — see `app.launch`.
    """
    global _HTTPD
    # Versions before 0.4.0 kept a sign-in token here. Nothing reads it any more.
    (paths.root() / "account.json").unlink(missing_ok=True)
    _HTTPD = _bind(port)
    chosen = _HTTPD.server_port
    _remember(chosen)
    print(f"[gate] serving on http://127.0.0.1:{chosen}", flush=True)
    if open_browser:
        webbrowser.open(url_for(chosen))
    try:
        _HTTPD.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        _HTTPD.server_close()
        _forget()
    return 0

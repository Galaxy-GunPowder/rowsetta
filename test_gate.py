"""The server's front door: who may ask, and what first-run setup does.

    1. A data route asked for before setup is over is refused.
    2. Another web page cannot drive this port: wrong Origin, wrong Host, no token.
    3. Setup needs no account, waits for Chrome, offers the models once, and lets both be skipped.

    python test_gate.py
"""
import json
import pathlib
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from rowsetta import paths  # noqa: E402

# A throwaway root before anything reads one, so the real settings are never touched.
_ROOT = pathlib.Path(tempfile.mkdtemp(prefix="rowsetta-gate-"))
paths.set_root(str(_ROOT))

from rowsetta import addons, chrome, gate, settings, worker  # noqa: E402

fails = []


def ck(name, ok, detail=""):
    print(f"{'  ok  ' if ok else 'FAIL  '}{name}" + ("" if ok else f"  — {detail}"))
    if not ok:
        fails.append(name)


def call(path, token=gate.TOKEN, origin=None, host=None, method="GET"):
    """(status, body) for one request. Never raises — a refusal IS the result under test."""
    url = f"http://127.0.0.1:{PORT}{path}"
    req = urllib.request.Request(url, method=method)
    if token is not None:
        req.add_header("X-Rowsetta-Token", token)
    if origin:
        req.add_header("Origin", origin)
    if host:
        req.add_header("Host", host)
    try:
        with urllib.request.urlopen(req, timeout=5) as res:
            return res.status, res.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8")


# ── a server, with the gate deliberately shut ───────────────────────────────────────────
# `_Gate.start` is never called, so no step runs and nothing reaches out to Google or to
# lientertainment.site. A closed gate is the state most of this file is about anyway.
httpd = gate._bind(None)
gate._HTTPD = httpd
PORT = httpd.server_port
threading.Thread(target=httpd.serve_forever, daemon=True).start()
time.sleep(0.2)

print(f"gate on 127.0.0.1:{PORT}\n")

# ── 1. closed means closed ──────────────────────────────────────────────────────────────
for route in ("/api/sources", "/api/settings", "/api/addons"):
    status, body = call(route)
    ck(f"{route} is refused while the gate is shut",
       status == 403 and json.loads(body).get("gated") is True, f"{status} {body[:60]}")

status, _ = call("/")
ck("the page itself is still served — it is what draws the gate", status == 200, status)

status, body = call("/api/gate")
ck("the gate's own endpoint answers", status == 200 and "steps" in json.loads(body), status)

# ── 2. the argv that used to walk past all of it ────────────────────────────────────────
# Asserted as the command, not as a comment: `worker.command("viewer", ...)` is what the frozen
# exe re-invokes, and the regression would be someone pointing `_viewer` back at a bare server.
src = pathlib.Path(worker.__file__).read_text(encoding="utf-8")
viewer_body = src.split("def _viewer(")[1].split("\ndef ")[0]
ck("--worker viewer starts the GATE, not a bare viewer",
   "gate.serve" in viewer_body and "viewer.serve" not in viewer_body,
   "worker._viewer no longer routes through gate.serve")

from rowsetta import viewer  # noqa: E402  — imported late; this is the expensive half

ck("the viewer's handler is a subclass of the gate's",
   issubclass(viewer.RowsettaHandler, gate.GateHandler),
   "a handler that does not inherit the gate does not inherit its refusals")
viewer_src = pathlib.Path(viewer.__file__).read_text(encoding="utf-8")
ck("viewer.py binds no socket of its own",
   "ThreadingHTTPServer(" not in viewer_src and "return gate.serve(" in viewer_src,
   "a server constructed here is a server the gate never sees")

# ── 3. the port is not the page's private property ──────────────────────────────────────
status, _ = call("/api/gate", token=None)
ck("no token is refused", status == 403, status)

status, _ = call("/api/gate", token="not-the-token")
ck("a wrong token is refused", status == 403, status)

status, _ = call("/api/gate", host="evil.example")
ck("a rebound Host is refused", status == 403, status)

status, _ = call("/api/gate", origin="https://evil.example")
ck("a cross-origin request is refused", status == 403, status)

status, _ = call("/api/gate", origin=f"http://127.0.0.1:{PORT}")
ck("the page's own origin is allowed", status == 200, status)

# A token long enough that guessing it is not the attack anybody would try.
ck("the token is not guessable", len(gate.TOKEN) >= 24, len(gate.TOKEN))

# ── 4. first-run setup ──────────────────────────────────────────────────────────────────
def until(check, seconds=20):
    deadline = time.time() + seconds
    while not check() and time.time() < deadline:
        time.sleep(0.05)
    return check()


def fresh(**saved):
    settings.save({**settings.defaults(), **saved})
    gate._GATE = gate._Gate()
    gate._GATE.start()
    return gate._GATE


def state(g, key):
    return g.steps[key]["state"]


installed = []
real = (chrome.find, addons.preflight, addons.install, addons.LLM_ADDON.runtime_missing,
        gate._hand_over)
gate._hand_over = lambda: None
addons.preflight = lambda addon: {"blocked": []}
addons.LLM_ADDON.runtime_missing = lambda: ["runtime"]
addons.install = lambda addon, progress=None, log=None, only=None: installed.append(only)
try:
    chrome.find = lambda: None
    g = fresh()
    ck("no Chrome: setup asks for it", state(g, "chrome") == "ask", g.steps)
    ck("and offers Google's own download", "google.com/chrome" in g.payload()["chrome_url"])
    g.start()
    ck("still missing: it keeps waiting", state(g, "chrome") == "ask" and not g.open)
    chrome.find = lambda: pathlib.Path("chrome.exe")
    g.start()
    ck("once installed, setup carries on by itself", until(lambda: state(g, "ai") == "ask"),
       g.steps)
    ck("every catalogue model is offered", len(g.payload()["ai"]["models"]) == len(addons._MODELS))
    ck("each with its download size", all(m["approx_mb"] for m in g.payload()["ai"]["models"]))
    pick = addons._MODELS[0][0]
    g.choose_ai(pick)
    ck("choosing a model downloads THAT one and opens the app",
       until(lambda: g.open) and installed == [pick], installed)

    g = fresh(setup_done=True)
    ck("the second start does not ask again", until(lambda: g.open), g.steps)

    chrome.find = lambda: None
    g = fresh()
    g.skip_chrome()
    until(lambda: state(g, "ai") == "ask")
    g.finish()
    ck("both steps can be skipped", until(lambda: g.open) and settings.load()["setup_done"])

    addons.preflight = lambda addon: {"blocked": ["No graphics card."]}
    chrome.find = lambda: pathlib.Path("chrome.exe")
    g = fresh()
    until(lambda: state(g, "ai") == "ask")
    ck("a PC that cannot run the AI is told why and offered no download",
       g.payload()["ai"]["blocked"] == ["No graphics card."] and not g.payload()["ai"]["models"])
    g.choose_ai("nope.gguf")
    ck("an unknown model is refused", state(g, "ai") == "fail", g.steps)
finally:
    (chrome.find, addons.preflight, addons.install, addons.LLM_ADDON.runtime_missing,
     gate._hand_over) = real

# ── 5. free means free ──────────────────────────────────────────────────────────────────
package = pathlib.Path(gate.__file__).parent
ck("no account module ships", not (package / "account.py").exists())
text = "".join(p.read_text("utf-8").lower() for p in package.rglob("*")
               if p.suffix in (".py", ".js", ".html"))
ck("nothing asks for a subscription", "subscri" not in text and "device_token" not in text)

httpd.shutdown()
print("\n" + ("all passed" if not fails else f"{len(fails)} FAILED: {', '.join(fails)}"))
raise SystemExit(1 if fails else 0)

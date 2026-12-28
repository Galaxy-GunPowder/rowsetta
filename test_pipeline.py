"""The passes, the reader, the AI installer and the workers.

    python test_pipeline.py
"""
import asyncio
import json
import pathlib
import shutil
import subprocess
import sys
import tempfile
import zipfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from rowsetta import paths  # noqa: E402

# A throwaway root before anything reads one, so the real data is never touched.
_ROOT = pathlib.Path(tempfile.mkdtemp(prefix="rowsetta-test-"))
paths.set_root(str(_ROOT))

from rowsetta import addons, columns, extensions, worker  # noqa: E402

fails = []


def ck(name, ok, detail=""):
    print(f"{'  ok  ' if ok else 'FAIL  '}{name}" + ("" if ok else f"  — {detail}"))
    if not ok:
        fails.append(name)


# ── the generic explorer opens a file the marketplace view was never written for ──────────
# A WAF log is not listings: it has no price, category or permalink. `profile` must derive its
# filters and charts from column TYPES, and `sources` must not graft the marketplace skeleton onto
# it. These pin both, because the whole point of the generic path is that a foreign file keeps its
# own shape.
import pandas as pd  # noqa: E402
from rowsetta import profile, sources  # noqa: E402

print("\none analysis path, driven by whatever columns the frame has")
foreign = pd.DataFrame({
    "ip": [f"1.2.3.{i}" for i in range(10)],
    "verdict": (["passed"] * 4) + (["blocked"] * 5) + ["challenge"],
    "country": ["US", "US", "VN", "DE", "US", "CN", "US", "DE", "US", "US"],
    "bytes": [10, 20, 30, 40, 50, 60, 70, 80, 90, 100],
    "when": pd.to_datetime([f"2026-07-{d:02d}" for d in range(19, 29)]),
})
kinds = {c: profile.classify(foreign)[c]["kind"] for c in foreign.columns}
ck("column kinds are read from the data",
   kinds == {"ip": "categorical", "verdict": "categorical", "country": "categorical",
             "bytes": "numeric", "when": "datetime"}, kinds)

meta = profile.build_meta(foreign)["profile"]
ck("categoricals become breakdown dimensions",
   {"verdict", "country"} <= {d["column"] for d in meta["dimensions"]})
ck("the numeric column is a measure", "bytes" in {m["column"] for m in meta["measures"]})
ck("a non-numeric column can still be a unique-target measure",
   any(m["column"] == "ip" and not m["numeric"] for m in meta["measures"]))

cls = profile.classify(foreign)
bd = profile.charts(foreign, {"dim": "verdict", "agg": "count"}, cls)["breakdown"]
ck("count breakdown groups the rows",
   {b["name"]: int(b["value"]) for b in bd["bars"]} == {"blocked": 5, "passed": 4, "challenge": 1})
uq = profile.charts(foreign, {"dim": "verdict", "agg": "unique", "measure": "ip"}, cls)["breakdown"]
ck("unique-of-ip counts distinct visitors per verdict",
   {b["name"]: int(b["value"]) for b in uq["bars"]}["passed"] == 4 and uq["unit"] == "unique Ip")
ck("the breakdown is the only chart — no timeline, no histogram",
   set(profile.charts(foreign, {"dim": "verdict"}, cls)) == {"spec", "breakdown"})
ck("sum on a text column falls back to count rather than concatenating",
   profile.charts(foreign, {"dim": "country", "agg": "sum", "measure": "ip"}, cls)["breakdown"]["unit"]
   == "rows")

filtered = profile.apply_filters(foreign, {"multi": {"verdict": ["passed"]}})
ck("a multi filter narrows to the chosen values", len(filtered) == 4, len(filtered))

# Reading must not alter the dataset. `_normalize` may read a TYPE — a text column that is really
# timestamps becomes timestamps, so a date filter has something to compare — but it may not
# add, rename or fill a column, for any frame, marketplace-shaped or not.
norm = sources._normalize(foreign.astype({"when": str}))
ck("normalize does not graft marketplace columns onto a foreign frame",
   "price_amount" not in norm.columns and "post_id" not in norm.columns)
ck("normalize still coerces an obvious timestamp column",
   pd.api.types.is_datetime64_any_dtype(norm["when"]))
ck("normalize invents nothing at all — same columns in, same columns out",
   list(norm.columns) == list(foreign.columns), list(norm.columns))

# A marketplace-LOOKING frame gets no special treatment either. `price` used to be renamed to
# `price_amount` and `permalink` used to trigger fourteen injected columns; both are gone, so a
# foreign export keeps its own names and the reader picks the columns they care about.
market = pd.DataFrame({"permalink": ["http://x/1"], "price": [100], "text": ["hello"]})
mnorm = sources._normalize(market)
ck("a permalink no longer triggers marketplace normalisation",
   list(mnorm.columns) == ["permalink", "price", "text"], list(mnorm.columns))
ck("and the same profiler handles it — its own columns become the picker's options",
   "price" in {m["column"] for m in profile.build_meta(mnorm)["profile"]["measures"]})


# Chrome breaks a translator that was created before another language pack was installed: every
# later call on it fails. This fake does the same, so a pass that reuses one fails here too.
print("\ntwo languages on a machine that has neither pack")


class StaleChrome:
    """The replies Chrome gives, keyed on which script the engine sends."""

    def __init__(self):
        self.pairs = {}

    async def send_cmd(self, _method, params, **_kw):
        js, reply = params["expression"], {"ok": True}
        lang = next((x for x in ("en", "ja") if f'target = "{x}"' in js), None)
        if "monitor(m)" in js:
            self.pairs = {k: "stale" for k in self.pairs}
            self.pairs[lang] = "good"
        elif "window.__dl ||" in js:
            reply = {"progress": 1, "done": True, "err": None}
        elif "pairs = {}; return" in js:
            self.pairs = {}
        elif ".translate(text)" in js:
            state = self.pairs.setdefault(lang, "good")
            reply = ({"ok": True, "source": "vi", "out": f"{lang} text"} if state == "good"
                     else {"ok": False, "source": "vi", "err": "UnknownError"})
        return {"result": {"result": {"value": json.dumps(reply)}}}


two = _ROOT / "two.csv"
two.write_text("body\nxin chào\ntạm biệt\n", encoding="utf-8")
done = asyncio.run(columns.translate_table(
    columns.open_table(two, None), ["body"], "vi", ["en", "ja"], StaleChrome()))
ck("every cell in both languages is filled", (done["translated"], done["failed"]) == (4, 0), done)


# ── a packaged worker starts, and one that breaks says so ────────────────────
# The launcher used to `chdir` into its own source folder on import. A frozen build has no such
# folder, so the packaged app could never translate; and the crash sat behind an error dialog, so
# the page waited for ever.
print("\nworkers in a packaged build")
started = subprocess.run(
    [sys.executable, "-c", "import os; before = os.getcwd(); import rowsetta.driver.launcher; "
                           "raise SystemExit(os.getcwd() != before)"],
    cwd=pathlib.Path(__file__).resolve().parent, capture_output=True, text=True)
ck("loading the browser launcher leaves the working folder alone", started.returncode == 0,
   started.stderr[-200:])


def broken(_args):
    raise FileNotFoundError("gone")


worker.WORKERS["broken"] = broken
try:
    code = worker.dispatch(["broken"])
except Exception as e:  # noqa: BLE001
    code = repr(e)
ck("a worker that raises exits with 1 instead of escaping", code == 1, code)

# ── two wheels that share a folder ───────────────────────────────────────────
# Both NVIDIA wheels unpack into `nvidia/`. The second used to delete the first, so the AI runtime
# could not load on any machine without CUDA installed some other way.
print("\nthe ai runtime unpacks whole")


def wheel(name, *files):
    path = paths.addons_dir() / name
    with zipfile.ZipFile(path, "w") as z:
        for f in files:
            z.writestr(f, name)
    return path


first = wheel("a.whl", "nvidia/runtime/bin/rt.dll", "a.dist-info/RECORD")
second = wheel("b.whl", "nvidia/blas/bin/blas.dll", "b.dist-info/RECORD")
package = wheel("c.whl", "pkg/__init__.py", "pkg/new.py")
stale = addons.lib_dir() / "pkg" / "old.py"
stale.parent.mkdir(parents=True, exist_ok=True)
stale.write_text("old")
for w in (first, second, package):
    addons._unpack_wheel(w)
ck("both wheels are still there", addons._unpacked(first) and addons._unpacked(second))
ck("a package's old files still go", addons._unpacked(package) and not stale.exists())

shutil.rmtree(addons.lib_dir() / "nvidia" / "runtime")
said = []
addons.install(addons.Addon("t", "t", "t", [addons.Component("pypi-wheel", "a.whl", 1, url="x")]),
               log=said.append)
ck("installing again repairs a damaged copy", addons._unpacked(first), said)

# ── rows longer than the header ──────────────────────────────────────────────
print("\na row with more values than the header")
from rowsetta import sources  # noqa: E402
LONG = {"every row": "id,body\n1,a, x\n2,b, y\n", "one late row": "id,body\n1,a\n2,b, y\n",
        "past the sample": "id,body\n" + "1,a\n" * 1500 + "2,b, y\n"}
for why, text in LONG.items():
    f = _ROOT / "long.csv"
    f.write_text(text, "utf-8")
    frame = sources._read_tabular(f)
    ck(f"{why}: nothing shifts and nothing is lost",
       list(frame.columns) == ["id", "body", "extra_1"]
       and frame.iloc[-1].tolist() == [2, "b", " y"], frame.tail(1).to_dict())
    table = columns._DelimitedTable(f).load()
    table.flush()
    ck(f"{why}: a pass writes the extra value back", f.read_text("utf-8").endswith("2,b, y\n"))
f.write_text("id,body\n1,a,\n2,b,\n", "utf-8")
ck("a trailing comma adds no column", list(sources._read_tabular(f).columns) == ["id", "body"]
   and sources._read_tabular(f)["id"].tolist() == [1, 2]
   and columns._DelimitedTable(f).load().columns == ["id", "body"])

# ── extensions ───────────────────────────────────────────────────────────────
print("\nextensions load from the data folder")
home = extensions.folder() / "demo"
home.mkdir(parents=True)
(home / "__init__.py").write_text(
    "from . import part\nWORKERS = {'demo': lambda args: 7}\nSCRIPT = 'x.js'\n"
    "def handle(action, body):\n    return {'said': action + part.WORD}\n", "utf-8")
(home / "part.py").write_text("WORD = '!'\n", "utf-8")
(home / "x.js").write_text("1", "utf-8")
(extensions.folder() / "broken").mkdir()
(extensions.folder() / "broken" / "__init__.py").write_text("1/0", "utf-8")
ck("a good one loads and a broken one is left out", list(extensions.loaded()) == ["demo"])
ck("its worker runs", worker.dispatch(["demo"]) == 7)
ck("its route answers", extensions.handle("demo", "hi", {}) == {"said": "hi!"})
ck("its script is served", extensions.script("demo") == b"1")
ck("a name that is not loaded reads nothing", extensions.script("../demo") is None)

shutil.rmtree(_ROOT, ignore_errors=True)
print(f"\n{'FAILED: ' + ', '.join(fails) if fails else 'all passed'}")
raise SystemExit(1 if fails else 0)

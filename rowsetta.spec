# -*- mode: python ; coding: utf-8 -*-
#
# rowsetta.spec — the Windows build.
#
#   pyinstaller rowsetta.spec          (or: python build.py, which also zips it)
#
# Output: dist/Rowsetta/Rowsetta.exe plus its dependency folder.
#
# ── Why ONEDIR and not onefile ───────────────────────────────────────────────
# A single .exe is the nicer download, and it is the wrong shape for THIS app.
#
# The application is three processes, not one: the launcher window, the viewer
# server, and a translation pass — see worker.py, which re-invokes THIS SAME
# executable with `--worker` because a frozen build has no python.exe to hand to
# a subprocess. Under onefile every process start runs the bootloader, which
# unpacks the whole bundle into a fresh temp directory before a line of our code
# runs. Extraction reuse across a self-spawned child depends on an inherited
# private environment variable, and when it does not hold the user pays that
# unpack three times for one launch, then again for every translation run.
#
# Onedir starts in about a second, spawns children for free, and the folder is
# still "unzip and run": nothing is installed, no registry key is written and no
# elevation is asked for. Uninstalling remains deleting a folder.
#
# ── What the swap away from Streamlit removed ────────────────────────────────
# The viewer used to be a Streamlit page, and freezing Streamlit meant shipping
# its metadata, its whole frontend build, and altair + pyarrow (Arrow IPC) — well
# over a hundred megabytes reached by one bar chart. The viewer is now an
# http.server app (viewer.py) that serves the static/ front end, so none of that
# is collected here anymore. What ships is pandas, the CDP translator stack, and
# a folder of HTML/CSS/JS.
#
# The front end is DATA, not code: PyInstaller's module graph never sees
# static/*.html|css|js, so they are added explicitly below and resolved at
# runtime under sys._MEIPASS by viewer._static_dir().

from PyInstaller.utils.hooks import copy_metadata

APP_NAME = "Rowsetta"

# pandas and a couple of siblings read their own version via importlib.metadata at
# import time; PyInstaller does not ship .dist-info unless asked, and the failure
# is a PackageNotFoundError from deep inside a third-party import.
metadata = []
for dist in ("pandas", "numpy", "packaging", "requests", "httpx", "openpyxl"):
    try:
        metadata += copy_metadata(dist)
    except Exception:
        # An optional dependency that is not installed is not a build failure.
        pass

datas = [
    # The front end the viewer serves. Added under the package-relative path
    # viewer._static_dir() looks for beneath sys._MEIPASS.
    ("rowsetta/static", "rowsetta/static"),
]
datas += metadata

hiddenimports = [
    # Reached only through worker.dispatch()'s deliberately-late imports, so the
    # module graph cannot see them from app.py.
    "rowsetta.columns", "rowsetta.gate", "rowsetta.viewer", "rowsetta.engine",
    "rowsetta.sources",
    "rowsetta.frame", "rowsetta.browser", "rowsetta.chrome",
    "rowsetta.paths", "rowsetta.driver", "rowsetta.extensions",
    # pandas resolves its readers/writers by format name at call time.
    "pandas._libs.tslibs.base", "openpyxl", "sqlite3",
    # The CDP stack that drives Chrome's translator.
    "websockets", "websockets.legacy.client", "httpx", "requests",
    # What llama_cpp imports. It arrives at runtime as an addon, so the module graph never sees
    # it, and without these the AI columns fail in the packaged app and only there.
    "diskcache", "jinja2", "jinja2.sandbox", "typing_extensions", "numpy.typing",
    "ctypes", "multiprocessing", "uuid", "fnmatch",
]

# Nothing here is imported by this app, and each drags in tens — or thousands — of
# megabytes. The real defense is building in a CLEAN VENV that has only this
# package's declared dependencies installed (pandas, requests, websockets, httpx,
# openpyxl); then none of the below is even present to collect. See build.py.
#
# This list is belt-and-braces for a build run in a polluted interpreter. It is
# not paranoia: built once in a dev env that also had a full ML/media stack
# installed, PyInstaller followed the *optional* `try: import torch` branches
# buried inside transitive dependencies and collected torch, transformers, cv2,
# yt_dlp and friends — a 3 GB onedir, 1.8 GB zipped, none of it reachable at
# runtime. The AI model and its inference wheel are an ADDON installed at runtime
# (addons.py), never frozen into the exe, so excluding the whole stack is correct.
excludes = [
    "matplotlib", "scipy", "IPython", "notebook", "jupyter", "pytest",
    "PyQt5", "PyQt6", "PySide2", "PySide6",
    # Tk went out with the launcher window (see gate.py). Measured in the 0.1.0 onedir it was
    # ~9.2 MB unpacked — _tcl_data 4.5, tcl86t.dll 1.8, tk86t.dll 1.6, _tk_data 1.0 — and it is
    # excluded rather than merely unused so that an accidental `import tkinter` fails the build
    # instead of quietly putting all of it back.
    "tkinter", "_tkinter",
    "plotly", "pydeck", "lxml", "bokeh", "graphviz", "sympy", "numba",
    # The ML / media stack. Reachable only through optional imports in transitive
    # deps; the app uses none of it. torch alone is 2.3 GB.
    "torch", "torchvision", "torchaudio", "torio", "tensorflow", "transformers",
    "accelerate", "timm", "huggingface_hub", "tokenizers", "safetensors",
    "sentencepiece", "datasets", "bitsandbytes", "sklearn", "cv2", "av",
    "soundfile", "yt_dlp", "mutagen", "curl_cffi", "aiohttp", "joblib", "hf_xet",
    # The former viewer stack — excluded so a leftover import fails the build
    # loudly instead of silently pulling ~100 MB back in.
    "streamlit", "altair", "pyarrow",
]


a = Analysis(
    ["rowsetta/app.py"],
    pathex=["."],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name=APP_NAME,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,          # UPX-packed exes are a reliable way to be quarantined
    # No console window: the app is a page in the user's browser, and a black
    # box behind it is not part of the product. It does not silence the server —
    # with no console PyInstaller leaves `sys.stdout` as None, so `app.launch`
    # redirects both streams to `rowsetta.log` in the data directory. That log is
    # what replaced the window's Details pane.
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    # The gem cut out of brand/Rowsetta_brand.png — the same mark the app's own
    # pages carry as their favicon (rowsetta/static/brand/icon.png). The wordmark
    # itself cannot be an icon: it is three times as wide as it is tall and reads
    # as a smear at 16px, which is the size Explorer and the taskbar ask for.
    icon="brand/rowsetta.ico",
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name=APP_NAME,
)

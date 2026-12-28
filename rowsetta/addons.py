"""Optional payloads that are too big to ship, fetched on demand into the user's data directory.

Rowsetta installs as a signed executable of a few tens of megabytes. The local extraction model is
about 1 GB and the runtime that loads it is another ~300 MB of CUDA-linked binaries, and most
users never turn that feature on. Putting either in the installer would multiply its size for a
capability most downloads would not use, so both are addons: absent until asked for, downloaded
once, and kept somewhere the user owns.

WHY NOT pip. The obvious way to install `llama-cpp-python` at runtime is to shell out to pip. In
the frozen build there is nothing to shell out to — PyInstaller bundles a Python *runtime*, not a
Python *installation*, so there is no `python.exe` and no pip, and `sys.executable` is Rowsetta
itself. What there is instead is the fact that a wheel is a zip file: for a package like this one,
built as binaries for a specific ABI rather than compiled on install, unpacking that zip into a
directory on `sys.path` IS the installation. `pip` would additionally resolve dependencies and
write metadata, neither of which this package needs to import. So `install()` downloads the wheel
the project's own requirements.txt points at, unzips it, and `activate()` puts it on the path.

The ABI is the constraint that makes this safe to do by hand and is checked before downloading:
a cp312 wheel loads only into CPython 3.12, and the build pins that. A mismatch is refused with an
explanation rather than downloaded and left to fail at import with a DLL error.

What this module does NOT do is decide anything is wrong with the user's machine. `status()`
reports what is present and what actually imports; the UI decides what to say about it.
"""
from __future__ import annotations

import importlib
import json
import os
import re
import shutil
import sys
import threading
import zipfile
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin
from urllib.request import Request, urlopen

from rowsetta import capability, paths

#: Where an unpacked wheel lands. One directory for all of them, prepended to `sys.path` as a unit
#: so activation is a single operation rather than one per addon.
LIB_DIRNAME = "lib"

#: Where model weights land, kept out of `lib/` so a runtime reinstall never touches a 1 GB file.
MODEL_DIRNAME = "models"

#: The wheel index from requirements.txt — prebuilt CUDA binaries, so nothing is compiled here and
#: no MSVC toolchain is required. cu122 matches the CUDA runtime the pinned build links against.
LLAMA_WHEEL_INDEX = "https://abetlen.github.io/llama-cpp-python/whl/cu122"

#: Pinned rather than "latest" on purpose. This is the newest CUDA + Windows + cp312 wheel that
#: exists (Dec 2024); resolving "newest" at runtime would silently move users onto a build that
#: has never been tested against this application.
LLAMA_VERSION = "0.3.4"

_HEADERS = {"User-Agent": "Rowsetta"}
_CHUNK = 1 << 20


class AddonError(RuntimeError):
    """Something went wrong installing an addon, phrased for the user rather than the log."""


# --------------------------------------------------------------------------------------------
# Catalogue
# --------------------------------------------------------------------------------------------

class Component:
    """One downloadable file belonging to an addon.

    `kind` is what to do with it once it is down: `wheel` unzips into `lib/`, `model` is written
    into `models/` and left alone.

    `optional` marks a component the addon WORKS WITHOUT — every model past the first. The runtime,
    the CUDA libraries and one model are what "installed" means; the other models are alternatives
    to that one, downloaded individually from the AI panel by whoever wants them, and deliberately
    not part of the size quoted on the Addons page.

    `title` is what a person calls this file. It matters for models and for nothing else: the
    picker used to show the ADDON's title against each entry, so a list of eight models read as
    eight rows all called "Local AI model". `approx_mb` is likewise this file's own size, measured
    from what the host actually serves, not the addon's total.
    """

    def __init__(self, kind: str, filename: str, approx_mb: int, url: str | None = None,
                 optional: bool = False, title: str = "", note: str = ""):
        self.kind = kind
        self.filename = filename
        self.approx_mb = approx_mb
        self.url = url
        self.optional = optional
        self.title = title
        self.note = note

    def path(self) -> Path:
        """Where a DOWNLOAD writes this file. Where it is *found* is `resolve` — for models the two
        differ, because a user may already own the weights somewhere else."""
        base = paths.addons_dir() / (MODEL_DIRNAME if self.kind == "model" else "")
        base.mkdir(parents=True, exist_ok=True)
        return base / self.filename

    def resolve(self) -> Path | None:
        """The copy of this file on disk — in any folder Rowsetta searches — or None.

        Models are matched against a DIRECTORY LISTING rather than asked about one file at a time,
        and that is a bug fix rather than a tidy-up. `Path.exists()` reports every OSError as False,
        so a stat the OS refuses — a scanner holding the file, a sharing violation, a permission the
        parent process did not hand down — is indistinguishable from a download that never happened.
        A 1 GB model already on disk being labelled "not downloaded", with a Download button
        offering to fetch it again, is exactly the shape that failure takes. A listing answers from
        the directory entry instead, which is also where the size comes from, so nothing opens the
        file and one refusal cannot make a present model invisible.
        """
        if self.kind != "model":
            path = self.path()
            try:
                return path if path.stat().st_size > 0 else None
            except OSError:
                return None
        return installed_models().get(self.filename.lower())

    def present(self) -> bool:
        return self.resolve() is not None


class Addon:
    """A capability the user can add, and everything needed to decide whether it is usable."""

    def __init__(self, key: str, title: str, summary: str, components: list[Component],
                 probe_import: str | None = None):
        self.key = key
        self.title = title
        self.summary = summary
        self.components = components
        self.probe_import = probe_import

    @property
    def approx_mb(self) -> int:
        """Download size for a working install — what the user is asked to agree to, so it has to
        be the number they will actually wait for."""
        return sum(c.approx_mb for c in self.components if not c.optional)

    def required(self) -> list[Component]:
        return [c for c in self.components if not c.optional]

    def missing(self, include_optional: bool = False) -> list[Component]:
        pool = self.components if include_optional else self.required()
        return [c for c in pool if not c.present()]

    def runtime_missing(self) -> list[Component]:
        """Required components that are NOT model weights — the runtime proper.

        Separate from `missing()` because the two answer different questions and conflating them
        says something false. `DEFAULT_MODEL` is a required component, so one absent GGUF makes
        `missing()` non-empty and `status()` report the whole addon as not installed — which reads,
        in a panel that already lets you pick any of eight models, as "the AI runtime is not
        installed" when llama.cpp and its CUDA libraries are sitting right there and working.
        """
        return [c for c in self.required() if c.kind != "model" and not c.present()]


#: The models the shipped runtime can actually load, smallest first.
#:
#: WHAT DECIDES THIS LIST. `llama-cpp-python` 0.3.4 is pinned above, which pins the llama.cpp build
#: inside it, which pins the set of model ARCHITECTURES that will load — a GGUF for an architecture
#: added to llama.cpp after that build fails at load with a tensor-name error, no matter how
#: current the model is. Every entry here is an architecture that build supports (Qwen2, Llama 3,
#: Phi-3, Mistral, Gemma 2), in the Q4_K_M quantisation, which is the size/quality knee for this
#: kind of work. Raising `LLAMA_VERSION` is what makes newer families listable; adding one here
#: without that produces a download that cannot be used.
#:
#: Sizes are the real `Content-Length` the host serves, in MB, not an estimate — this number is
#: what the user is asked to agree to before a multi-gigabyte download. A model whose size is not
#: known does not get a size shown; it does not get a made-up one.
#:
#: SINGLE-FILE ONLY. A GGUF over a publisher's split threshold is served as
#: `...-00001-of-00002.gguf` and needs to be joined before it loads; `_download` fetches one URL to
#: one path, so a split model would arrive as an unusable fragment. That is why the 7B here comes
#: from a republisher that keeps it whole rather than from Qwen's own repository, which splits it.
_MODELS = [
    ("qwen2.5-0.5b-instruct-q4_k_m.gguf", "Qwen2.5 0.5B Instruct", 491,
     "Fastest and least accurate. Good for yes/no or one-word labels.",
     "https://huggingface.co/Qwen/Qwen2.5-0.5B-Instruct-GGUF/resolve/main/"
     "qwen2.5-0.5b-instruct-q4_k_m.gguf"),
    ("qwen2.5-1.5b-instruct-q4_k_m.gguf", "Qwen2.5 1.5B Instruct", 1117,
     "The default. Runs on a 4 GB card.",
     "https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct-GGUF/resolve/main/"
     "qwen2.5-1.5b-instruct-q4_k_m.gguf"),
    ("Llama-3.2-3B-Instruct-Q4_K_M.gguf", "Llama 3.2 3B Instruct", 2019,
     "Follows awkward instructions better, at about half the speed.",
     "https://huggingface.co/bartowski/Llama-3.2-3B-Instruct-GGUF/resolve/main/"
     "Llama-3.2-3B-Instruct-Q4_K_M.gguf"),
    ("qwen2.5-3b-instruct-q4_k_m.gguf", "Qwen2.5 3B Instruct", 2105,
     "Try it when the default leaves too many cells blank.",
     "https://huggingface.co/Qwen/Qwen2.5-3B-Instruct-GGUF/resolve/main/"
     "qwen2.5-3b-instruct-q4_k_m.gguf"),
    ("Phi-3.5-mini-instruct-Q4_K_M.gguf", "Phi-3.5 mini (3.8B)", 2393,
     "Good at classifying and summarising short text.",
     "https://huggingface.co/bartowski/Phi-3.5-mini-instruct-GGUF/resolve/main/"
     "Phi-3.5-mini-instruct-Q4_K_M.gguf"),
    ("Mistral-7B-Instruct-v0.3-Q4_K_M.gguf", "Mistral 7B Instruct v0.3", 4373,
     "Needs about 5 GB of graphics memory, or it gets very slow.",
     "https://huggingface.co/bartowski/Mistral-7B-Instruct-v0.3-GGUF/resolve/main/"
     "Mistral-7B-Instruct-v0.3-Q4_K_M.gguf"),
    ("Qwen2.5-7B-Instruct-Q4_K_M.gguf", "Qwen2.5 7B Instruct", 4683,
     "The most accurate Qwen here, and the slowest.",
     "https://huggingface.co/bartowski/Qwen2.5-7B-Instruct-GGUF/resolve/main/"
     "Qwen2.5-7B-Instruct-Q4_K_M.gguf"),
    ("gemma-2-9b-it-Q4_K_M.gguf", "Gemma 2 9B", 5761,
     "The largest here. Needs about 6.5 GB of graphics memory.",
     "https://huggingface.co/bartowski/gemma-2-9b-it-GGUF/resolve/main/"
     "gemma-2-9b-it-Q4_K_M.gguf"),
]

#: Which of them a fresh install downloads. The rest are alternatives to it, not additions.
DEFAULT_MODEL = "qwen2.5-1.5b-instruct-q4_k_m.gguf"


def _model_components() -> list[Component]:
    return [Component(kind="model", filename=name, approx_mb=size, url=url, title=title,
                      note=note, optional=name != DEFAULT_MODEL)
            for name, title, size, note, url in _MODELS]


LLM_ADDON = Addon(
    key="llm",
    title="Local AI runtime",
    summary=(
        "llama.cpp with CUDA, plus Qwen2.5 1.5B to start with — the machinery that reads your "
        "rows and writes the columns you describe. It runs on your own machine: nothing is "
        "uploaded and there is no API key. Bigger models are listed in the AI panel on the Data "
        "page and download individually from there."
    ),
    components=[
        *_model_components(),
        # No URL: resolved from the wheel index at install time, because the filename encodes the
        # CUDA and ABI tags and hard-coding it would rot on the next index rebuild.
        Component(kind="wheel", filename=f"llama_cpp_python-{LLAMA_VERSION}.whl", approx_mb=444),
        # THE CUDA RUNTIME, and it is NOT optional — this is the part that is easy to get wrong.
        # The llama-cpp CUDA wheel ships `ggml-cuda.dll` but NOT the CUDA libraries that DLL links
        # against, so on a machine without the CUDA toolkit installed the import fails with
        # "could not find module ... or one of its dependencies" while pointing at a DLL that is
        # plainly present. Verified directly: adding a directory containing cudart64_12 /
        # cublas64_12 / cublasLt64_12 makes llama.dll load and the model run.
        #
        # NVIDIA publishes exactly these as redistributable wheels on PyPI, which is why they can
        # be fetched the same way as everything else here.
        Component(kind="pypi-wheel", filename="nvidia_cuda_runtime_cu12.whl", approx_mb=4,
                  url="nvidia-cuda-runtime-cu12"),
        Component(kind="pypi-wheel", filename="nvidia_cublas_cu12.whl", approx_mb=553,
                  url="nvidia-cublas-cu12"),
    ],
    probe_import="llama_cpp",
)

CATALOGUE: dict[str, Addon] = {LLM_ADDON.key: LLM_ADDON}


# --------------------------------------------------------------------------------------------
# ABI
# --------------------------------------------------------------------------------------------

def abi_tag() -> str:
    """`cp312` for CPython 3.12 — the tag a wheel must carry to be loadable here."""
    return f"cp{sys.version_info.major}{sys.version_info.minor}"


def platform_tag() -> str:
    return "win_amd64" if sys.platform.startswith("win") else "linux_x86_64"


def abi_supported() -> tuple[bool, str]:
    """Whether a prebuilt wheel exists for this interpreter, and why not when it does not.

    Checked BEFORE downloading 1.4 GB. The published CUDA wheels are Windows-only and stop at the
    Python version they were built for; on anything else the honest answer is that this addon
    cannot be installed here, not a download that fails at the last step.
    """
    if not sys.platform.startswith("win"):
        return False, ("The prebuilt AI runtime is published for Windows only. On this platform "
                       "it would have to be compiled from source, which Rowsetta does not do.")
    if sys.version_info[:2] != (3, 12):
        got = f"{sys.version_info.major}.{sys.version_info.minor}"
        return False, (f"The AI runtime is published for Python 3.12 and this build runs {got}. "
                       f"A wheel for another version cannot be loaded.")
    return True, ""


# --------------------------------------------------------------------------------------------
# Activation
# --------------------------------------------------------------------------------------------

def lib_dir() -> Path:
    path = paths.addons_dir() / LIB_DIRNAME
    path.mkdir(parents=True, exist_ok=True)
    return path


def _site_cuda_dirs() -> list[Path]:
    """CUDA library directories from ordinary wheels on `sys.path`, for a source checkout.

    A frozen build has no site-packages worth scanning and this returns nothing there. From source
    it finds `nvidia/*/bin` beside an ordinary `pip install nvidia-cublas-cu12`, which is how a
    developer's machine is set up and which `lib_dir()` knows nothing about.
    """
    if getattr(sys, "frozen", False):
        return []
    out: list[Path] = []
    for entry in sys.path:
        try:
            base = Path(entry) / "nvidia"
            if base.is_dir():
                out += [p for p in base.glob("*/bin") if p.is_dir()]
        except OSError:
            continue
    return out


def activate() -> None:
    """Make installed addons importable. Safe to call repeatedly and before anything is installed.

    Three steps, and the last two are what make an addon usable in the SAME session it was
    installed in, with no restart:

    `sys.path` lets Python find `llama_cpp/__init__.py`. `invalidate_caches` is what makes it look:
    Python caches each directory's listing, and a directory that was scanned while empty stays
    empty as far as the import system is concerned, so a freshly unpacked package is invisible
    until the cache is dropped.

    `add_dll_directory` is the Windows-only one that is easy to miss. Having found the module,
    Python loads `llama.dll` through ctypes, and since 3.8 Windows no longer searches PATH for a
    DLL's *own* dependencies. Without this the import fails with "could not find module ... or one
    of its dependencies", naming a DLL that is plainly sitting right there.
    """
    target = str(lib_dir())
    if target not in sys.path:
        sys.path.insert(0, target)
    importlib.invalidate_caches()
    if not sys.platform.startswith("win"):
        return

    # Both `llama_cpp/lib` (ggml, llama) and `nvidia/*/bin` (cudart, cublas) — the second is where
    # the CUDA libraries the first links against actually live.
    #
    # `_site_cuda_dirs()` covers the source checkout, where a developer has pip-installed
    # llama-cpp-python and the NVIDIA wheels normally. Those land in site-packages rather than in
    # the addon directory, and without them the import fails exactly as it does for a user missing
    # the addon — which sends you looking for the wrong bug.
    for candidate in (list(lib_dir().glob("*/lib")) + list(lib_dir().glob("nvidia/*/bin"))
                      + _site_cuda_dirs()):
        if not candidate.is_dir():
            continue
        try:
            os.add_dll_directory(str(candidate))
        except OSError:
            pass                                       # already added, or gone since the glob
        # AND on PATH, which is not belt-and-braces: `llama_cpp` opens its DLL with
        # `ctypes.CDLL(..., winmode=0)`, and winmode=0 selects the *standard* search order, which
        # consults PATH and ignores directories registered with add_dll_directory. Verified the
        # hard way — with only add_dll_directory the load still failed; adding PATH fixed it.
        entry = str(candidate)
        if entry not in os.environ.get("PATH", "").split(os.pathsep):
            os.environ["PATH"] = entry + os.pathsep + os.environ.get("PATH", "")


def forget_runtime(package: str) -> None:
    """Drop a half-imported package so the next import genuinely retries.

    A failed `import llama_cpp` does not always leave `sys.modules` clean, and any entry it does
    leave is returned by the next import without re-executing anything. That is exactly the
    situation right after a repair: the user installs the missing piece, the page probes again,
    and gets the cached failure from before the fix. Clearing the package and its submodules is
    what lets "install, then use" work without restarting the application.
    """
    for name in [n for n in sys.modules
                 if n == package or n.startswith(f"{package}.")]:
        sys.modules.pop(name, None)


def status(addon: Addon) -> dict:
    """What is on disk and whether it actually loads.

    `importable` is a real import attempt, not a file check, because the failure this addon
    actually hits in the field is a wheel that unpacked perfectly and still will not load — the
    CUDA runtime it links against is a separate install that the wheel does not carry.
    """
    ok_abi, abi_reason = abi_supported()
    missing = addon.missing()
    runtime_missing = addon.runtime_missing()
    result = {
        "installed": not missing,
        "missing": [c.filename for c in missing],
        # The runtime on its own, model weights excluded. A caller that wants to know whether a model
        # can be RUN asks this; `installed` also counts the default model as part of the addon.
        "runtime_ready": not runtime_missing,
        "runtime_missing": [c.filename for c in runtime_missing],
        "abi_ok": ok_abi,
        "abi_reason": abi_reason,
        "importable": False,
        "import_error": "",
    }
    # Probed whenever the RUNTIME is complete, even with every model missing. Skipping the probe
    # because a GGUF is absent hid the one fact the AI panel needs — whether llama.cpp loads on this
    # machine — behind a download the user may not want.
    if runtime_missing or not addon.probe_import:
        return result
    activate()
    forget_runtime(addon.probe_import)
    try:
        __import__(addon.probe_import)
        result["importable"] = True
    except Exception as e:                             # noqa: BLE001 — any failure is "unusable"
        result["import_error"] = f"{type(e).__name__}: {e}"
    return result


def preflight(addon: Addon) -> dict:
    """Can this machine install and run `addon`, and what should the user be told first?

    Called BEFORE the download, which is the whole point — 1.7 GB is far too much to spend
    discovering that the graphics card cannot run the kernels. Combines the two independent
    questions: is there a wheel for this interpreter (`abi_supported`), and does the GPU clear the
    baseline (`capability.report`, which checks compute capability, free VRAM and driver).
    """
    machine = capability.report()
    ok_abi, abi_reason = abi_supported()
    blocked = list(machine["blocked"])
    if not ok_abi:
        blocked.append(abi_reason)
    return {
        **machine,
        "abi_ok": ok_abi,
        "can_install": not blocked,
        "blocked": blocked,
        "summary": capability.summary_line(machine) if not blocked else blocked[0],
    }


def load_model(n_ctx: int = 4096, weights: Path | str | None = None, **kwargs):
    """The downloaded GGUF, loaded and ready to answer — the payoff for everything above.

    `weights` names WHICH model, defaulting to the catalogue's own. It exists because the enrich
    pass lets the user pick from `models()`, which includes any GGUF they dropped into the models
    directory themselves — a file this module has never heard of and has no catalogue entry for.
    The runtime, the CUDA libraries and the layer placement are the same either way; only the path
    differs, so this is one parameter rather than a second loader.

    Layer placement comes from `capability.gpu_layers` rather than a constant: the same call has
    to work on the 4 GB card this was built for and on a laptop with no GPU at all, and the only
    difference between those two cases is this number.

    Raises AddonError rather than letting a ctypes failure out, because by the time this is called
    the user has already been told the addon is installed and working — anything that goes wrong
    here is worth phrasing rather than dumping.
    """
    if weights is not None:
        weights = Path(weights)
        if not weights.is_file():
            raise AddonError(f"No model file at {weights}")
    else:
        weights = model_path()
    if weights is None:
        raise AddonError("The AI model is not downloaded yet — install it from the Addons page.")
    activate()
    try:
        from llama_cpp import Llama
    except Exception as e:                             # noqa: BLE001 — ctypes raises broadly
        raise AddonError(
            f"The AI runtime is installed but will not load ({type(e).__name__}: {e}). This is "
            f"usually a missing NVIDIA CUDA runtime.") from e
    try:
        return Llama(model_path=str(weights), n_ctx=n_ctx,
                     n_gpu_layers=capability.gpu_layers(), verbose=False, **kwargs)
    except Exception as e:                             # noqa: BLE001 — model load failures vary
        raise AddonError(f"The model could not be loaded: {type(e).__name__}: {e}") from e


def model_path() -> Path | None:
    """The GGUF weights to use when nobody named one. `llm_extract` is pointed at this.

    `DEFAULT_MODEL` wins whenever it is present, rather than "the first one downloaded". The
    catalogue is ordered smallest-first, so a user who fetched the 7B for the AI panel and left the
    1.5B in place would otherwise have every unattended pass silently run on the 0.5B — the weakest
    model in the list, chosen by nothing but its position.
    """
    present = [(c, found) for c in LLM_ADDON.components
               if c.kind == "model" and (found := c.resolve()) is not None]
    for component, found in present:
        if component.filename == DEFAULT_MODEL:
            return found
    return present[0][1] if present else None


def models_dir() -> Path:
    """Where Rowsetta puts the models IT downloads. Always searched, and always writable."""
    path = paths.addons_dir() / MODEL_DIRNAME
    path.mkdir(parents=True, exist_ok=True)
    return path


def extra_model_dirs() -> list[Path]:
    """Folders the user pointed at, from the `model_dirs` setting.

    A 1 GB GGUF is not Rowsetta's to own. Someone running LM Studio, Ollama or llama.cpp already has
    these exact files on disk, and the honest answer to "I downloaded Qwen already" is to read them
    where they are rather than make the user fetch a second copy into an AppData folder they never
    chose. Read-only is fine: nothing here writes to these, so a folder on a NAS or a full drive
    still works.

    Unparseable or missing entries are skipped rather than raised on. This runs on every listing, and
    a drive that was unplugged since the setting was typed must not take the model picker down with
    it — the folder simply contributes nothing, and `model_dirs()` still reports it as searched.
    """
    from rowsetta import settings          # local: `settings` imports paths, never this module

    out: list[Path] = []
    for chunk in re.split(r"[;\n]", str(settings.load().get("model_dirs") or "")):
        text = chunk.strip().strip('"')
        if not text:
            continue
        try:
            path = Path(text).expanduser()
        except (OSError, ValueError):
            continue
        if path not in out:
            out.append(path)
    return out


def model_dirs() -> list[Path]:
    """Every folder searched for weights, in priority order — Rowsetta's own download folder first,
    so a model it fetched itself is never shadowed by a same-named file somewhere else."""
    return [models_dir(), *extra_model_dirs()]


def installed_models() -> dict[str, Path]:
    """Lowercased filename → where it is, for every non-empty `.gguf` in every searched folder.

    Lowercased because Windows filenames are case-insensitive and the catalogue's spelling of a
    file is not necessarily the spelling on disk: `Qwen2.5-7B-Instruct-Q4_K_M.gguf` downloaded by
    another tool is the same file the catalogue calls the same name in different case, and a
    case-sensitive dict lookup would call it missing and offer to download it again.

    Not cached. A cache here is precisely what produces "I just downloaded it and it says I didn't".
    """
    found: dict[str, Path] = {}
    for directory in model_dirs():
        try:
            entries = list(os.scandir(directory))
        except OSError:
            continue                        # unplugged, unreadable, or never created — see above
        for entry in entries:
            key = entry.name.lower()
            if not key.endswith(".gguf") or key in found:
                continue                    # first folder in `model_dirs()` wins
            try:
                if not entry.is_file() or entry.stat().st_size <= 0:
                    continue                # a 0-byte file is an interrupted download, not a model
            except OSError:
                continue
            found[key] = Path(entry.path)
    return found


def models() -> list[dict]:
    """Every model this build can run, catalogue entries first, then whatever else is there.

    A list rather than the single `model_path()` because the enrich pass asks the user which model
    to use, and the honest answer is "these ones". Catalogue entries appear whether or not they are
    downloaded — an entry that is not there yet is the download button — and any other `.gguf` in
    the models directory appears as itself. That last part is not a loose end: a user who wants a
    model this app ships no link for should be able to drop the file in and use it, and there is
    nothing in the runtime that has to be told about it first. Unknown files are listed under their
    own filename, since nothing here knows a better name for them.

    Each entry carries the MODEL's name and the MODEL's size. Both used to come from the addon —
    every row was titled "Local AI model" and quoted 1762 MB, the total for the runtime and the
    CUDA libraries as well — which named the wrong thing and then priced it wrong too. A size of 0
    means it is not known, and the UI is expected to show nothing rather than "0 MB".
    """
    found = installed_models()
    out, seen = [], set()
    for addon in CATALOGUE.values():
        for component in addon.components:
            if component.kind != "model":
                continue
            here = found.get(component.filename.lower())
            seen.add(component.filename.lower())
            out.append({
                # `path` is where the model IS when there is one, and where a download would put it
                # when there is not. The enrich pass is handed this path, so a catalogue model the
                # user already owns in their own folder is loaded from there and never re-fetched.
                "key": component.filename, "title": component.title or component.path().stem,
                "note": component.note, "addon": addon.key,
                "path": str(here or component.path()),
                "installed": here is not None, "approx_mb": component.approx_mb,
                "default": component.filename == DEFAULT_MODEL, "catalogued": True,
            })
    for key, path in sorted(found.items()):
        if key in seen:
            continue
        try:
            size = round(path.stat().st_size / 1e6)
        except OSError:
            size = 0                        # listed anyway: it is there, only its size is unknown
        out.append({
            "key": path.name, "title": path.stem,
            "note": f"Found in {path.parent} — Rowsetta did not download this one.",
            "addon": "", "path": str(path), "installed": True,
            "approx_mb": size, "default": False, "catalogued": False,
        })
    return out


# --------------------------------------------------------------------------------------------
# Install
# --------------------------------------------------------------------------------------------

class _LinkParser(HTMLParser):
    """Hrefs out of a PEP 503 simple index page. An index is a flat list of anchors by spec."""

    def __init__(self):
        super().__init__()
        self.links: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            for name, value in attrs:
                if name == "href" and value:
                    self.links.append(value)


def _fetch(url: str, timeout: int = 60) -> bytes:
    with urlopen(Request(url, headers=_HEADERS), timeout=timeout) as response:
        return response.read()


def resolve_wheel_url() -> str:
    """The download URL for the pinned llama-cpp-python wheel matching this interpreter.

    Read off the index rather than assembled from a template: the filename carries the build tag
    the index maintainer chose, and guessing it produces a 404 that looks like a network fault.
    """
    ok, reason = abi_supported()
    if not ok:
        raise AddonError(reason)
    index = f"{LLAMA_WHEEL_INDEX}/llama-cpp-python/"
    try:
        page = _fetch(index).decode("utf-8", "replace")
    except OSError as e:
        raise AddonError(f"Could not reach the runtime index: {e}") from e

    parser = _LinkParser()
    parser.feed(page)
    wanted = (LLAMA_VERSION, abi_tag(), platform_tag())
    for href in parser.links:
        name = href.split("#")[0].rstrip("/").split("/")[-1]
        if name.endswith(".whl") and all(token in name for token in wanted):
            return urljoin(index, href)
    raise AddonError(
        f"No llama-cpp-python {LLAMA_VERSION} wheel for {abi_tag()}/{platform_tag()} is published "
        f"at {LLAMA_WHEEL_INDEX}.")


def resolve_pypi_wheel(project: str) -> str:
    """The newest wheel for `project` on PyPI that matches this platform.

    Used only for NVIDIA's redistributable CUDA libraries. Those wheels are `py3-none-win_amd64`
    — no Python code and no ABI tag, just the DLLs — so the match is on platform alone and any
    recent version will do. Read from the JSON API rather than hard-coded because the version
    moves and a stale pin would 404.
    """
    try:
        payload = json.loads(_fetch(f"https://pypi.org/pypi/{project}/json").decode("utf-8"))
    except (OSError, ValueError) as e:
        raise AddonError(f"Could not look up {project} on PyPI: {e}") from e

    plat = platform_tag()
    best: tuple[str, str] | None = None
    for entry in payload.get("urls", []) or []:
        name = entry.get("filename", "")
        if name.endswith(".whl") and plat in name:
            best = (name, entry["url"])
    if best is None:
        # `urls` is only the latest release; fall back to scanning the full history for the
        # newest release that published a wheel for this platform.
        for version in reversed(list(payload.get("releases", {}))):
            for entry in payload["releases"][version]:
                name = entry.get("filename", "")
                if name.endswith(".whl") and plat in name:
                    best = (name, entry["url"])
                    break
            if best:
                break
    if best is None:
        raise AddonError(f"{project} publishes no wheel for {plat}.")
    return best[1]


def _download(url: str, destination: Path, progress=None) -> None:
    """Fetch `url` to `destination`, resuming a previous attempt where it left off.

    Two things make this more than `urlretrieve`, and both exist because the model is a gigabyte:

    It streams to a `.part` file and renames only on success. An interrupted download must never
    be mistaken for a finished one — `Component.present()` checks existence, and a truncated GGUF
    would load as a corrupt model with a baffling error rather than an obvious one.

    It RESUMES. A `.part` file from an earlier attempt is kept, and a `Range` header asks the
    server to continue from that byte. Losing 900 MB of progress to a dropped connection, on a
    download that is already the slowest part of the experience, is the difference between an
    addon people install and one they give up on. A server that ignores `Range` answers 200
    instead of 206, and the partial file is discarded and started over — correctness first.
    """
    destination.parent.mkdir(parents=True, exist_ok=True)
    partial = destination.with_suffix(destination.suffix + ".part")
    resume_from = partial.stat().st_size if partial.exists() else 0

    headers = dict(_HEADERS)
    if resume_from:
        headers["Range"] = f"bytes={resume_from}-"

    try:
        with urlopen(Request(url, headers=headers), timeout=60) as response:
            resumed = response.status == 206
            if resume_from and not resumed:
                resume_from = 0                        # server ignored Range — start clean
            total = int(response.headers.get("Content-Length") or 0) + resume_from
            done = resume_from
            with partial.open("ab" if resumed else "wb") as handle:
                while True:
                    chunk = response.read(_CHUNK)
                    if not chunk:
                        break
                    handle.write(chunk)
                    done += len(chunk)
                    if progress and total:
                        progress(min(done / total, 1.0))
    except OSError as e:
        # The `.part` file is deliberately LEFT behind: it is what the next attempt resumes from.
        raise AddonError(f"Download failed: {e}") from e
    partial.replace(destination)


def _unpack_wheel(wheel: Path) -> None:
    """Unzip a wheel into `lib/`, replacing any previous copy of the packages it contains.

    Removing the old package directories first rather than unzipping over them: a wheel that
    shipped a file the new one drops would leave that file behind, and a stale `.pyd` next to a
    new one is the kind of half-state that produces import errors nobody can reproduce.

    A folder with no `__init__.py` is SHARED, so only this wheel's part of it goes. Both NVIDIA
    wheels unpack into `nvidia/`: removing the whole of it meant the second one installed deleted
    `cudart64_12.dll` from the first, and llama.cpp could not load.
    """
    try:
        with zipfile.ZipFile(wheel) as archive:
            names = archive.namelist()
            for name in {n.split("/")[0] for n in names if "/" in n}:
                if name.endswith((".dist-info", ".data")):
                    continue
                if f"{name}/__init__.py" in names:
                    owned = {name}
                else:
                    owned = {"/".join(n.split("/")[:2]) for n in names if n.startswith(f"{name}/")}
                for folder in owned - {f"{name}/"}:
                    shutil.rmtree(lib_dir() / folder, ignore_errors=True)
            archive.extractall(lib_dir())
    except (OSError, zipfile.BadZipFile) as e:
        raise AddonError(f"The runtime archive could not be unpacked: {e}") from e


def _unpacked(wheel: Path) -> bool:
    """Is everything in this wheel still on disk? A version before 0.3.0 could delete part of it."""
    try:
        with zipfile.ZipFile(wheel) as archive:
            return all((lib_dir() / name).exists() for name in archive.namelist())
    except (OSError, zipfile.BadZipFile):
        return False


def install(addon: Addon, progress=None, log=None, include_optional: bool = False,
            only: str | None = None) -> None:
    """Download and install what `addon` is missing, and leave it ready to use.

    `progress(fraction)` is called per component and `log(message)` once per step, so a caller can
    render a bar and a running commentary without knowing what the components are. Already-present
    components are skipped, which — with the resuming download above — is what makes a retry after
    a failure cost only what is actually left.

    `only` names ONE component to fetch — a particular model, chosen in the AI panel. The runtime
    and its CUDA libraries come with it regardless of what was named, because a model file on its
    own is not a thing that can be run, and a user who picked "Gemma 2 9B" from a list is asking to
    use it, not to acquire it. What `only` does exclude is the other seven models: it is the
    difference between a 5.8 GB download and a 12 GB one.

    The final `activate()` is what "use it immediately" rests on. Nothing here asks the user to
    restart — the path is extended, the import caches are dropped, and the very next call to
    `load_model` picks up what was just written.
    """
    def say(message: str) -> None:
        if log:
            log(message)

    if only:
        chosen = [c for c in addon.components if c.filename == only]
        if not chosen:
            raise AddonError(f"{addon.title} has nothing called {only}.")
        wanted = [c for c in addon.required() if c.kind != "model"] + chosen
    elif include_optional:
        wanted = addon.components
    else:
        wanted = addon.required()
        if installed_models():
            # Somebody who picked another model does not need the default one as well.
            wanted = [c for c in wanted if c.kind != "model"]

    for component in wanted:
        if component.present():
            if component.kind in ("wheel", "pypi-wheel") and not _unpacked(component.path()):
                say(f"Repairing {component.filename}…")
                _unpack_wheel(component.path())
            else:
                say(f"{component.filename} is already there.")
            continue
        if component.kind == "wheel":
            ok, reason = abi_supported()
            if not ok:
                raise AddonError(reason)
            url = resolve_wheel_url()
        elif component.kind == "pypi-wheel":
            # `url` holds the PROJECT NAME for these, not an address — the real one is looked up
            # so the pinned version cannot rot into a 404.
            url = resolve_pypi_wheel(component.url)
        else:
            url = component.url
        if not url:
            raise AddonError(f"No download is defined for {component.filename}.")
        say(f"Downloading {component.filename} (~{component.approx_mb} MB)…")
        _download(url, component.path(), progress=progress)
        if component.kind in ("wheel", "pypi-wheel"):
            say(f"Unpacking {component.filename}…")
            _unpack_wheel(component.path())
    activate()
    say("Ready to use.")


# ── one install at a time, in the background ────────────────────────────────────────────
# Here rather than in the viewer because the setup page starts one before the viewer is imported,
# and the AI panel then has to find that same download still running.

_JOB_LOCK = threading.Lock()
_JOB = {"running": False, "key": "", "fraction": 0.0, "log": "", "error": "", "done": False}


def install_progress() -> dict:
    with _JOB_LOCK:
        return dict(_JOB)


def start_install(addon: Addon, only: str | None = None) -> dict:
    """Install an addon, or the runtime plus the one model named by `only`."""
    if only and only not in {c.filename for c in addon.components}:
        return {"error": f"There is no model called {only}."}
    with _JOB_LOCK:
        if _JOB["running"]:
            return {"error": "A download is already running."}
        _JOB.update(running=True, key=addon.key, fraction=0.0, log="", error="", done=False)

    def _put(**fields):
        with _JOB_LOCK:
            _JOB.update(fields)

    def _run():
        try:
            install(addon, progress=lambda f: _put(fraction=float(f)),
                    log=lambda m: _put(log=str(m)), only=only)
        except Exception as e:  # noqa: BLE001 — a dead thread would leave "running" set for ever
            _put(running=False, error=str(e) or type(e).__name__, done=True)
        else:
            _put(running=False, fraction=1.0, done=True)

    threading.Thread(target=_run, daemon=True).start()
    return {"ok": True}


def runtime_mb(addon: Addon) -> int:
    """What the runtime alone downloads, for quoting beside a model's own size."""
    return sum(c.approx_mb for c in addon.required() if c.kind != "model" and not c.present())


def install_mb(addon: Addon) -> int:
    """What the plain install button downloads: the runtime, and a first model if there is none."""
    first = 0 if installed_models() else sum(
        c.approx_mb for c in addon.required() if c.kind == "model")
    return runtime_mb(addon) + first


def uninstall(addon: Addon) -> None:
    """Delete an addon's downloads. The 1 GB model is the whole reason this button exists."""
    for component in addon.components:
        component.path().unlink(missing_ok=True)
        # Any resumable leftovers too, or a reinstall would resume onto a file it should refetch.
        component.path().with_suffix(component.path().suffix + ".part").unlink(missing_ok=True)
    if any(c.kind in ("wheel", "pypi-wheel") for c in addon.components):
        # Everything the wheels unpacked, not just the Python package: `nvidia/` holds the CUDA
        # libraries and is over half a gigabyte, which is most of what "Remove" is asked for.
        for top in ("llama_cpp", "nvidia"):
            shutil.rmtree(lib_dir() / top, ignore_errors=True)
    forget_runtime("llama_cpp")

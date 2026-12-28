"""What this machine can actually run, checked BEFORE anything is downloaded.

The AI addon is about 1.7 GB — a 1.07 GB model, the CUDA build of the runtime, and the NVIDIA
libraries that runtime links against. Finding out after that download that the graphics card
cannot run the kernels is the worst possible order to learn it in, so everything knowable up
front is checked up front and the Addons page can say "this card can run it, here is the free
memory it has" or "it cannot, and here is why" before the user commits to the download.

THE MODEL RUNS ON THE GPU. That is a decision, not a limitation of this module: measured on the
development machine (GTX 1650 Ti, 4 GB) the model loads in 4 seconds and generates at 38
tokens/second, and a CPU of the same vintage is several times slower on a workload that runs once
per post over thousands of posts. So `gpu_baseline` is a gate rather than a preference, and the
three things it checks are the three that make the model not run AT ALL:

    an NVIDIA card         — the runtime is a CUDA build
    compute capability 5.0 — below this llama.cpp's kernels do not exist
    free VRAM              — weights plus KV cache have to fit

A fourth, the driver version, is reported separately because it is the only one the user can fix
in ten minutes without buying hardware.

EVERY PROBE FAILS SOFT. `nvidia-smi` may be missing, WMI may be disabled, a container may report
nonsense for the disk. An unknown answer is reported as unknown and treated as "probably fine",
because a capability check that blocks a working install because it could not measure something
is worse than no check at all.
"""
from __future__ import annotations

import ctypes
import os
import shutil
import subprocess
import sys
from pathlib import Path

from rowsetta import paths

#: Disk needed to install the AI addon. The downloads are ~1.7 GB, but the wheels UNPACK to more
#: than they compress to — `ggml-cuda.dll` alone is 730 MB and cuBLAS another 608 MB — and the
#: .whl files sit alongside the unpacked copies until the install finishes. Measured end state is
#: about 3.1 GB with roughly 4 GB needed at the peak; 5 leaves room to not think about it.
REQUIRED_FREE_GB = 5.0

#: Free VRAM the model actually needs: ~1070 MB of Q4 weights plus ~200 MB of KV cache at 4096
#: tokens, plus headroom for the display and anything else already on the card. Measured on a
#: 4 GB GTX 1650 Ti, which reports 3935 MB free and runs it at 38 tokens/second.
#:
#: Deliberately well under 4 GB: the point of this number is to admit every card that CAN run the
#: model, not to demand a comfortable one. A 3 GB card runs it.
MODEL_VRAM_MB = 2200

#: llama.cpp's CUDA backend requires compute capability 5.0 (Maxwell). Anything older is a card
#: from before 2014 and cannot run the kernels at all — this is a hard floor, not a speed matter.
MIN_COMPUTE_CAP = 5.0

#: The runtime is built against CUDA 12.2, which needs a driver from the 525+ series. An older
#: driver loads the DLL and then fails at the first kernel launch, which surfaces as a crash
#: rather than a message, so it is worth catching here.
MIN_NVIDIA_DRIVER = 525.0

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _run(command: list[str], timeout: int = 6) -> str:
    """A short-lived probe command's stdout, or "" for any failure at all.

    Deliberately total: a missing binary, a non-zero exit, a hang and a permissions error are all
    the same answer here — "this probe did not tell us anything".
    """
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=timeout,
                                creationflags=_NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


# --------------------------------------------------------------------------------------------
# Individual probes
# --------------------------------------------------------------------------------------------

def gpu() -> dict:
    """The NVIDIA GPU this machine has, if any.

    `nvidia-smi` first because it is the only source that reports VRAM and driver version
    together and is installed with every NVIDIA driver. The WMI fallback exists for machines where
    the binary is not on PATH; it can name the adapter but its VRAM figure is a 32-bit field that
    wraps above 4 GB, so it is reported as unknown rather than wrong.
    """
    out = _run(["nvidia-smi",
                "--query-gpu=name,memory.total,memory.free,compute_cap,driver_version",
                "--format=csv,noheader,nounits"])
    if out:
        parts = [p.strip() for p in out.splitlines()[0].split(",")]
        if len(parts) >= 5:
            def _number(text: str, digits: int = 2) -> float:
                try:
                    return float(".".join(text.split(".")[:digits]))
                except ValueError:
                    return 0.0

            return {
                "vendor": "nvidia",
                "name": parts[0],
                "vram_mb": int(_number(parts[1], 1)),
                # FREE, not total. A card with 4 GB and a game already on it cannot load the
                # model, and total would cheerfully say it can.
                "vram_free_mb": int(_number(parts[2], 1)),
                "compute_cap": _number(parts[3]),
                "driver": _number(parts[4]),
            }

    if sys.platform.startswith("win"):
        name = _run(["powershell", "-NoProfile", "-Command",
                     "(Get-CimInstance Win32_VideoController | "
                     "Select-Object -First 1 -ExpandProperty Name)"])
        if name:
            vendor = "nvidia" if "nvidia" in name.lower() else "other"
            # VRAM omitted on purpose: Win32_VideoController.AdapterRAM is a uint32 and reports
            # 4095 MB for anything larger, which would silently downgrade an 8 GB card.
            return {"vendor": vendor, "name": name, "vram_mb": 0, "vram_free_mb": 0,
                    "compute_cap": 0.0, "driver": 0.0}

    return {"vendor": "none", "name": "", "vram_mb": 0, "vram_free_mb": 0,
            "compute_cap": 0.0, "driver": 0.0}


def memory_gb() -> float:
    """Installed RAM in GB, or 0.0 when it cannot be determined.

    ctypes rather than psutil: this has to work in the frozen build, and adding a dependency to
    answer one question is a poor trade when the platform APIs are three lines each.
    """
    if sys.platform.startswith("win"):
        class _Status(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong),
                        ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong),
                        ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

        status = _Status()
        status.dwLength = ctypes.sizeof(_Status)
        try:
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                return round(status.ullTotalPhys / (1024 ** 3), 1)
        except (AttributeError, OSError):
            return 0.0
        return 0.0
    try:
        return round(os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / (1024 ** 3), 1)
    except (ValueError, OSError, AttributeError):
        return 0.0


def free_disk_gb(where: Path | None = None) -> float:
    """Free space where addons are written — not on the system drive, which may differ."""
    target = where or paths.addons_dir()
    try:
        return round(shutil.disk_usage(target).free / (1024 ** 3), 1)
    except OSError:
        return 0.0


def chrome_present() -> bool:
    """Whether a Chrome the translator can drive is available.

    Not part of the AI verdict — translation and extraction are separate features — but the
    Addons page reports it because the supported order is translate, then extract, and a machine
    with no Chrome cannot do the first half.
    """
    try:
        from rowsetta import chrome
        return chrome.find() is not None
    except Exception:                                  # noqa: BLE001 — probing must never raise
        return False


# --------------------------------------------------------------------------------------------
# Verdict
# --------------------------------------------------------------------------------------------

def gpu_baseline(card: dict | None = None) -> dict:
    """Can this GPU run Qwen 1.5B at all? The question the Addons page asks before downloading.

    Three independent hard requirements, each of which makes the model simply not run rather than
    run slowly:

      * an NVIDIA card, because the runtime is a CUDA build;
      * compute capability >= 5.0, below which the kernels do not exist;
      * enough FREE VRAM for the weights and the KV cache.

    plus one soft requirement — a driver new enough for CUDA 12 — which is separated out because
    it is the only failure the user can fix in ten minutes without buying anything.

    Returns `ready` and the reasons it is not, phrased for a person. An unmeasurable card (the WMI
    fallback, which cannot read VRAM) is given the benefit of the doubt: refusing a download over
    a number we failed to read would block cards that work.
    """
    card = card or gpu()
    reasons: list[str] = []
    fixable: list[str] = []

    if card["vendor"] != "nvidia":
        what = card["name"] or "no dedicated graphics card"
        return {"ready": False, "measured": True, "reasons": [
            f"The AI model needs an NVIDIA graphics card and this machine has {what}."],
            "fixable": []}

    measured = bool(card["vram_free_mb"] or card["compute_cap"])
    if card["compute_cap"] and card["compute_cap"] < MIN_COMPUTE_CAP:
        reasons.append(
            f"{card['name']} is compute capability {card['compute_cap']}, and the model needs "
            f"{MIN_COMPUTE_CAP} or newer.")
    if card["vram_free_mb"] and card["vram_free_mb"] < MODEL_VRAM_MB:
        reasons.append(
            f"{card['name']} has {card['vram_free_mb']} MB of memory free and the model needs "
            f"about {MODEL_VRAM_MB} MB. Closing other programs using the card may be enough.")
    if card["driver"] and card["driver"] < MIN_NVIDIA_DRIVER:
        fixable.append(
            f"The NVIDIA driver is {card['driver']:.0f} and the runtime needs "
            f"{MIN_NVIDIA_DRIVER:.0f} or newer. Updating the driver is all this needs.")

    return {"ready": not reasons and not fixable, "measured": measured,
            "reasons": reasons, "fixable": fixable}


def gpu_layers(card: dict | None = None) -> int:
    """How many transformer layers to put on the GPU.

    `-1` means "offload everything" to llama.cpp. There is no useful middle setting for a model
    this small — a partial offload pays the transfer cost on every token for a fraction of the
    speed-up — so this is a yes/no dressed as a number.
    """
    return -1 if gpu_baseline(card)["ready"] else 0


def report() -> dict:
    """Everything the Addons page needs to decide what to show, in one pass.

    `blocked` is the only field that prevents an install. `speed` is advisory and is what the page
    turns into "about a second per post" or "several seconds per post".
    """
    card = gpu()
    baseline = gpu_baseline(card)
    free = free_disk_gb()

    blocked = list(baseline["reasons"])
    warnings = list(baseline["fixable"])

    if free and free < REQUIRED_FREE_GB:
        blocked.append(
            f"Only {free} GB free where addons are stored, and the AI addon needs about "
            f"{REQUIRED_FREE_GB:.0f} GB to download and unpack.")
    if baseline["ready"] and not baseline["measured"]:
        warnings.append(f"Found {card['name']} but could not read its memory size, so this is a "
                        f"best guess rather than a measurement.")

    return {
        "gpu": card,
        "gpu_ready": baseline["ready"],
        "ram_gb": memory_gb(),
        "free_disk_gb": free,
        "cpu_count": os.cpu_count() or 0,
        "chrome": chrome_present(),
        "gpu_layers": gpu_layers(card),
        "blocked": blocked,
        "warnings": warnings,
        "ok": not blocked,
    }


def summary_line(data: dict | None = None) -> str:
    """One line for the top of the addon card, before any of the detail."""
    data = data or report()
    card = data["gpu"]
    if data["ok"] and data["gpu_ready"]:
        return (f"{card['name']} can run this — "
                f"{card['vram_free_mb']} MB free, compute {card['compute_cap']}.")
    return data["blocked"][0] if data["blocked"] else "This machine cannot run the AI model."

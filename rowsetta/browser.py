"""Find a Chrome to work in, and only launch one if there is nothing to find.

This exists because launching a second Chrome is the thing that was failing. Two separate causes,
both of which produced the same unhelpful "Chrome process exited immediately after launch":

  1. ONE DEBUG PORT FOR EVERYONE. ChromeLauncher defaults to `--remote-debugging-port=3000`, and
     both the capture and the translator took that default. With a capture already running, the
     second Chrome could not bind the port, so either it died or — worse — `/json/version` answered
     from the CAPTURE's browser and the translator silently drove the wrong one.

  2. A STALE SINGLETON LOCK. Chrome writes SingletonLock/SingletonCookie into a profile while it
     owns it. If a previous run was killed rather than closed, those files survive. Launching
     against a profile that still looks owned makes chrome.exe forward its command line to the
     (now nonexistent) owner and exit ~instantly, with nothing on stdout or stderr.

So: probe for a Chrome that is already listening, and use that one. A capture's browser is a
perfectly good place to translate — it is a real Chrome with a secure context, and Chrome caches
translation models machine-wide, so a model fetched in one profile is available to the others.
Only when nothing answers do we launch, and then on our own port with the locks cleared.
"""
from __future__ import annotations

import asyncio
import contextlib
import shutil
from pathlib import Path

import requests

from . import chrome, paths

# One port per role, so a capture and a translation pass can never contend — and both deliberately
# obscure. The old capture port was ChromeLauncher's default 3000, which is the single most
# contended port on a development machine (Node, Vite, Rails, Flask all want it). A dev server
# holding 3000 does not answer /json/version, so it would not be mistaken for Chrome, but it does
# stop Chrome binding the port and take the debug endpoint away from the capture entirely.
CAPTURE_PORT = 38222
TRANSLATE_PORT = 38223

TRANSLATE_PROFILE = paths.profile_dir()

# Probed in order, so an already-open browser is preferred over starting one. The capture's port
# is included deliberately: reusing its Chrome is the whole point.
_PROBE_PORTS = (TRANSLATE_PORT, CAPTURE_PORT)

_LOCK_FILES = ("SingletonLock", "SingletonCookie", "SingletonSocket", "lockfile")

# Chrome exit code 21 is RESULT_CODE_PROFILE_IN_USE: another live Chrome already owns that
# --user-data-dir. This is the failure that reads as "exited immediately after launch", and on
# Windows it is NOT accompanied by a SingletonLock file — that mechanism is POSIX-only. Windows
# keys the lock on a named mutex held by the owning process, so the only reliable way to find the
# owner is to look at running processes.
PROFILE_IN_USE = 21

# Chrome downloads Gemini Nano (~4 GB, under OptGuideOnDeviceModel/) into any profile that touches
# the built-in AI APIs. The Translator API does not need it: translation models live in
# TranslateKit/ and cost ~96 MB. Measured — with this flag set, Translator.availability still
# reports "available" and vi->en translation returns correct output. So we opt out and keep the
# profile two orders of magnitude smaller.
NO_ON_DEVICE_LLM = "--disable-features=OptimizationGuideOnDeviceModel"


def chrome_processes() -> list[tuple[int, str]]:
    """(pid, command line) for every Chrome BROWSER process (no renderers/GPU children).

    Spawning PowerShell costs ~0.4s, so this is the batched primitive: query ONCE and match many
    profiles against the result. Calling it per profile is what made the panel's refresh take
    2.7 seconds. Windows only; [] elsewhere, where the SingletonLock file check still applies.
    """
    import subprocess
    import sys as _sys

    if not _sys.platform.startswith("win"):
        return []
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | "
             "Where-Object { $_.CommandLine -notmatch '--type=' } | "
             "ForEach-Object { \"$($_.ProcessId)`t$($_.CommandLine)\" }"],
            capture_output=True, text=True, timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        return []
    found = []
    for line in out.stdout.splitlines():
        pid, _, cmdline = line.partition("\t")
        if pid.strip().isdigit():
            found.append((int(pid), cmdline))
    return found


def owning_processes(profile: Path, procs: list[tuple[int, str]] | None = None) -> list[int]:
    """PIDs of Chrome processes holding `profile` as their --user-data-dir.

    Pass `procs` from a single chrome_processes() call when checking several profiles. An orphan
    here — a headless Chrome left by a run that was killed rather than closed — makes every later
    launch on that profile exit with PROFILE_IN_USE, forever, until it is gone.
    """
    if procs is None:
        procs = chrome_processes()
    wanted = str(profile).rstrip("\\/").lower()
    return [pid for pid, cmdline in procs if wanted in cmdline.lower()]


def release_profile(profile: Path) -> list[int]:
    """Kill whatever still owns `profile`, so the next launch can have it. Returns the PIDs."""
    import os
    import signal as _signal

    killed = []
    for pid in owning_processes(profile):
        try:
            os.kill(pid, _signal.SIGTERM)
            killed.append(pid)
        except OSError:
            pass
    return killed


def probe(port: int, timeout: float = 1.0) -> dict | None:
    """Is a CDP-speaking Chrome listening on `port`? Returns its /json/version, or None.

    Short timeout on purpose — this runs on a UI thread and in a launch path, and "nothing there"
    is the common answer.
    """
    try:
        res = requests.get(f"http://localhost:{port}/json/version", timeout=timeout)
        res.raise_for_status()
        info = res.json()
    except (requests.RequestException, ValueError):
        return None
    if not info.get("webSocketDebuggerUrl"):
        return None                       # answering, but not usable over CDP
    return {"port": port, **info}


def find_running(ports=_PROBE_PORTS) -> dict | None:
    """First live Chrome among `ports`, or None."""
    for port in ports:
        found = probe(port)
        if found:
            return found
    return None


def is_live(port: int) -> bool:
    return probe(port) is not None


def clear_stale_locks(profile: Path) -> list[str]:
    """Remove ownership markers from a profile no Chrome is actually using.

    Only safe once you know nothing is live on that profile — the caller checks the port first.
    Returns the names removed, for the log.
    """
    removed = []
    for name in _LOCK_FILES:
        path = profile / name
        try:
            if path.is_symlink() or path.exists():
                if path.is_dir():
                    shutil.rmtree(path, ignore_errors=True)
                else:
                    path.unlink()
                removed.append(name)
        except OSError:
            pass                          # a real owner still holds it; the launch will say so
    return removed


async def _page_targets(driver) -> list[dict]:
    """Open page targets in the attached browser, newest last."""
    res = await driver.send_cmd("Target.getTargets", get_res=True)
    return [t for t in res.get("result", {}).get("targetInfos", [])
            if t.get("type") == "page"]


@contextlib.asynccontextmanager
async def translator_browser(headless: bool = True, log=print):
    """A driver with a usable tab, attached to a running Chrome when there is one.

    Yields (driver, attached). `attached` is True when we joined an existing browser — in which
    case the tab we opened is closed on the way out and the browser itself is left running, since
    it is not ours to close.
    """
    from .driver import Chrome as Small_Zombie

    found = find_running()
    if found:
        log(f"Using the Chrome already running on port {found['port']} "
            f"({found.get('Browser', 'Chrome')}) — not launching another.")
        driver = Small_Zombie(launch=False, port=found["port"],
                              user_dir=str(TRANSLATE_PROFILE), delete_profile=False)
        target_id = None
        try:
            driver.find_browser_ws_endpoint()
            # NOT create_a_tab(): that opens the tab in the foreground, and this browser belongs to
            # somebody else who may be using it.
            await driver.connect(driver.browser_ws)
            created = await driver.send_cmd("Target.createTarget", get_res=True, params={
                "url": "about:blank", "background": True})
            target_id = created.get("result", {}).get("targetId")
            if not target_id:
                raise RuntimeError("could not open a tab in the running Chrome")
            driver.current_ws = f"ws://{driver.ip}:{driver.port}/devtools/page/{target_id}"
            await driver.connect(driver.current_ws)
            # Any real https origin will do; the Translator API needs a secure context.
            await driver.navigate("https://www.google.com", wait_for_load=20)
            yield driver, True
        finally:
            # Leave the borrowed browser exactly as we found it, minus our tab.
            if target_id:
                with contextlib.suppress(Exception):
                    await driver.send_cmd("Target.closeTarget",
                                          params={"targetId": target_id})
            with contextlib.suppress(Exception):
                await driver.ws_close()
        return

    TRANSLATE_PROFILE.mkdir(parents=True, exist_ok=True)
    dropped = clear_stale_locks(TRANSLATE_PROFILE)
    if dropped:
        log(f"Cleared stale profile lock file(s): {', '.join(dropped)}.")
    # The decisive check on Windows: an orphaned browser still owning this profile makes the
    # launch below exit with code 21 no matter how many times it is retried.
    orphans = owning_processes(TRANSLATE_PROFILE)
    if orphans:
        killed = release_profile(TRANSLATE_PROFILE)
        log(f"Closed {len(killed)} orphaned Chrome process(es) still holding the translator "
            f"profile (pid {', '.join(str(p) for p in killed)}) — they were left by a run that "
            f"was killed rather than closed, and would have blocked this launch.")
        await asyncio.sleep(2)            # let Windows release the profile mutex
    log(f"No Chrome listening on {', '.join(str(p) for p in _PROBE_PORTS)} — "
        f"launching one on port {TRANSLATE_PORT}.")
    async with Small_Zombie(user_dir=str(TRANSLATE_PROFILE), delete_profile=False,
                            headless=headless, port=TRANSLATE_PORT,
                            chrome_path=str(chrome.find() or ""),
                            extra_args=[NO_ON_DEVICE_LLM]) as driver:
        driver.find_browser_ws_endpoint()
        await driver.create_a_tab()
        await driver.navigate("https://www.google.com", wait_for_load=20)
        yield driver, False


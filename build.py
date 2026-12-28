"""Build the Windows client and write the manifest the download page reads.

    python build.py                 # build, zip, stamp the manifest
    python build.py --publish https://…/Rowsetta-0.1.0-win64.zip   # ...and publish it

Run this from a CLEAN virtualenv that has ONLY this package's declared
dependencies installed (pandas, requests, websockets, httpx, openpyxl) plus
pyinstaller. PyInstaller collects whatever it can reach through optional
`try: import …` branches in transitive deps, so building in an interpreter that
also has a torch / transformers / opencv stack installed silently bundles all of
it — a 3 GB build of a 38 MB app. `rowsetta.spec`'s `excludes` is a second net,
but the venv is the real fix. The AI translation model is an addon downloaded at
runtime (see rowsetta/addons.py); it is never frozen in.

Two artefacts come out:

    dist/Rowsetta-<version>-win64.zip          the download itself (~hundreds of MB)
    dist/rowsetta_release.json                 version, size, sha256, url

── Why the zip is not served from the box ───────────────────────────────────
`serve_static` reads a whole file into memory before writing it (h1base.py), so
a 400 MB artefact would allocate 400 MB per concurrent download on a box that is
also running four products. It is also far too big for git.

So the binary is published to a release host — GitLab releases on this repo,
GitHub releases on a public mirror, or object storage — and `/rowsetta/download`
302s to whatever URL this manifest names. That is why the URL is data rather than
a route: changing hosts is a one-line edit to a committed JSON file, not a code
change, and the page's size hint and checksum move with it automatically.

── ONEDIR means a zip, not an exe ───────────────────────────────────────────
rowsetta.spec builds onedir (it argues why — three processes, one bootloader
unpack each under onefile). The output is a folder, so what a user downloads is
a zip of that folder. "Unzip and run" is still the promise the product page
makes: nothing is installed, nothing is written to the registry.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import tomllib
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
DIST = HERE / "dist"
APP_NAME = "Rowsetta"            # must match APP_NAME in rowsetta.spec
# Beside the zip it describes. The website keeps its own committed copy.
MANIFEST = DIST / "rowsetta_release.json"

# Read in 1 MiB blocks rather than slurping the file: this hashes an artefact
# that is deliberately too big to hold in memory, which is the whole premise of
# not serving it from the box.
_HASH_BLOCK = 1024 * 1024


def version() -> str:
    """The single source of truth, so a release cannot ship with two versions on
    it. pyproject.toml is it; the page and the manifest both quote this."""
    with (HERE / "pyproject.toml").open("rb") as fh:
        return tomllib.load(fh)["project"]["version"]


def run_pyinstaller() -> Path:
    """Freeze the client. Returns the built folder."""
    if shutil.which("pyinstaller") is None and not _module_available("PyInstaller"):
        sys.exit("pyinstaller is not installed — pip install pyinstaller")

    out = DIST / APP_NAME
    # --noconfirm: this script is the only caller and it has already decided to
    # rebuild. An interactive "delete dist/?" prompt would hang a CI run.
    cmd = [sys.executable, "-m", "PyInstaller", "rowsetta.spec", "--noconfirm",
           "--distpath", str(DIST), "--workpath", str(HERE / "build")]
    print(f"$ {' '.join(cmd)}\n")
    proc = subprocess.run(cmd, cwd=HERE)
    if proc.returncode != 0:
        sys.exit(f"pyinstaller failed ({proc.returncode})")

    exe = out / f"{APP_NAME}.exe"
    if not exe.is_file():
        sys.exit(f"build reported success but {exe} is missing")
    return out


def _module_available(name: str) -> bool:
    import importlib.util
    return importlib.util.find_spec(name) is not None


def make_zip(folder: Path, ver: str) -> Path:
    """Zip the onedir build.

    The folder is nested INSIDE the archive rather than zipped flat, so a user
    who extracts to Downloads gets one `Rowsetta\\` folder instead of several
    hundred loose files in whatever directory they happened to be in.
    """
    archive = DIST / f"{APP_NAME}-{ver}-win64.zip"
    archive.unlink(missing_ok=True)

    files = sorted(p for p in folder.rglob("*") if p.is_file())
    print(f"zipping {len(files)} files -> {archive.name}")
    # ZIP_DEFLATED, not stored: most of the payload is Python bytecode and DLLs,
    # which roughly halve. That is a few hundred MB off every user's download.
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for path in files:
            zf.write(path, Path(APP_NAME) / path.relative_to(folder))
    return archive


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(_HASH_BLOCK), b""):
            digest.update(block)
    return digest.hexdigest()


def write_manifest(archive: Path, ver: str, url: str) -> dict:
    """Stamp what the page needs to describe and hand out this build.

    `url` empty is a legitimate state and NOT an error: the artefact exists but
    has not been uploaded anywhere yet. rowsetta_mixin.py reads that as "not
    published" and shows the page without a live download button, which is the
    honest thing to render — better than a button that 302s to a 404.
    """
    size = archive.stat().st_size
    manifest = {
        "_comment": "Written by build.py. Upload the zip to a "
                    "release host, then `python build.py --publish <url>`. An "
                    "empty url means no build is published, and the download "
                    "page says so instead of handing out a broken link.",
        "version": ver,
        "filename": archive.name,
        "url": url,
        "size_bytes": size,
        "size_mb": round(size / 1_000_000),
        "sha256": sha256(archive),
    }
    MANIFEST.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def _read_manifest() -> dict:
    try:
        return json.loads(MANIFEST.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def publish(url: str) -> int:
    """Point the download page at an already-uploaded zip.

    Its own mode rather than a flag on the build, because this is the step that
    happens SECOND and on its own: you build, you upload the artefact somewhere,
    and only then do you know its URL. Re-zipping 4,684 files to change one
    string would be minutes of work to write a line of JSON — and worse, it would
    re-hash a fresh archive, so the published checksum would stop describing the
    file that was actually uploaded.
    """
    manifest = _read_manifest()
    if not manifest.get("sha256"):
        sys.exit("nothing built yet — run `python build.py` first")
    if not url.startswith("https://"):
        # http:// would publish a download whose integrity nobody can rely on,
        # and the page prints a checksum next to it implying otherwise.
        sys.exit(f"refusing a non-https download URL: {url!r}")
    if not url.endswith(manifest["filename"]):
        # Not fatal — a release host may serve the file under a different name —
        # but it is the most likely way to publish a URL for the wrong build.
        print(f"warning: URL does not end in {manifest['filename']!r} — "
              f"check it points at THIS build.\n")

    manifest["url"] = url
    MANIFEST.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(f"published {manifest['version']} -> {url}")
    print(f"  {manifest['size_mb']} MB   sha256 {manifest['sha256']}")
    print(f"  manifest -> {MANIFEST.relative_to(HERE.parent.parent)}")
    print("\nCommit the manifest and restart the box; the page reads it at boot.")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--publish", metavar="URL", default=None,
                    help="stamp the URL of an already-uploaded zip onto the "
                         "manifest and exit. Does not build.")
    ap.add_argument("--skip-build", action="store_true",
                    help="re-zip and re-stamp an existing dist/ build")
    args = ap.parse_args(argv)

    if args.publish:
        return publish(args.publish)

    ver = version()
    print(f"{APP_NAME} {ver}\n")

    folder = DIST / APP_NAME if args.skip_build else run_pyinstaller()
    if not folder.is_dir():
        sys.exit(f"{folder} does not exist — run without --skip-build first")

    archive = make_zip(folder, ver)

    # A rebuild keeps the URL already in the manifest ONLY if the artefact is
    # byte-identical; otherwise the published URL would name a file whose
    # checksum this manifest no longer describes. Different bytes, unpublished.
    previous = _read_manifest()
    manifest = write_manifest(archive, ver, "")
    if previous.get("url") and previous.get("sha256") == manifest["sha256"]:
        manifest = write_manifest(archive, ver, previous["url"])
        print("\nunchanged build — kept the published URL")

    print(f"\n  {archive}")
    print(f"  {manifest['size_mb']} MB   sha256 {manifest['sha256'][:16]}…")
    print(f"  manifest -> {MANIFEST.relative_to(HERE.parent.parent)}")
    if not manifest["url"]:
        print("\nNOT PUBLISHED — the page will show the download as unavailable.")
        print("Upload the zip to a release host, then:")
        print(f"  python build.py --publish https://…/{archive.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

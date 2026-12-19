"""Prepare what the desktop app needs to install the Automailic server on first launch.

Local mode doesn't freeze the server. The app ships uv, Automailic's own wheel, and a pinned,
hashed list of its dependencies; on first launch it has uv download a Python and install them
into the app's data folder (see ``local_runtime`` in src-tauri/src/lib.rs). Run this on each
platform you build the app for, with uv installed for that platform:

    python runtime/build.py                 # uv from PATH
    UV=/path/to/uv python runtime/build.py  # or a specific uv

It writes ``src-tauri/runtime/`` (gitignored):

- ``uv`` (``uv.exe``): copied from the uv it ran with.
- ``automailic-<version>-py3-none-any.whl``: built from the repo, with the prebuilt UI.
- ``requirements.txt``: every dependency pinned with hashes, resolved for one platform (this
  machine's, or ``TARGET_PLATFORM``, a uv ``--python-platform`` such as ``x86_64-apple-darwin``)
  and only from prebuilt wheels: users' machines have no compiler, and a version with wheels
  for one platform may have none for another.
- ``manifest.json``: the Python version, the wheel's name, and an ``id`` that changes whenever
  any of the above does, so an updated app installs a fresh environment.

``npm run build:local`` then ships that folder in the app's resources.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

PYTHON = "3.13"
HERE = Path(__file__).resolve().parent
DESKTOP = HERE.parent
REPO = DESKTOP.parent
OUT = DESKTOP / "src-tauri" / "runtime"


def target_platform() -> str:
    explicit = os.environ.get("TARGET_PLATFORM", "").strip()
    if explicit:
        return explicit
    machine = platform.machine().lower()
    arch = {"arm64": "aarch64", "aarch64": "aarch64", "amd64": "x86_64", "x86_64": "x86_64"}.get(machine, machine)
    if sys.platform == "darwin":
        return f"{arch}-apple-darwin"
    if sys.platform == "win32":
        return f"{arch}-pc-windows-msvc"
    return f"{arch}-unknown-linux-gnu"


def find_uv() -> Path | None:
    explicit = os.environ.get("UV")
    if explicit:
        return Path(explicit).expanduser()
    found = shutil.which("uv")
    return Path(found) if found else None


def run(*args: str | Path) -> None:
    print("+", " ".join(str(a) for a in args), flush=True)
    subprocess.run([str(a) for a in args], check=True)


def main() -> int:
    uv = find_uv()
    if uv is None or not uv.is_file():
        print("uv isn't installed (https://docs.astral.sh/uv/) or UV doesn't point at it.", file=sys.stderr)
        return 1
    # The same commit builds the same wheel (and manifest id), so rebuilding an unchanged app
    # doesn't make every user reinstall.
    commit_time = subprocess.run(["git", "log", "-1", "--format=%ct"], cwd=REPO, capture_output=True, text=True)
    if commit_time.returncode == 0 and commit_time.stdout.strip():
        os.environ.setdefault("SOURCE_DATE_EPOCH", commit_time.stdout.strip())
    shutil.rmtree(OUT, ignore_errors=True)
    OUT.mkdir(parents=True)

    # Wheel from an sdist (uv build's default), so a stale build/ folder in the repo can't
    # leak old files into it.
    run(uv, "build", "--out-dir", OUT, REPO)
    for leftover in [*OUT.glob("*.tar.gz"), OUT / ".gitignore"]:
        leftover.unlink(missing_ok=True)
    wheels = sorted(OUT.glob("automailic-*.whl"))
    if len(wheels) != 1:
        print(f"Expected one Automailic wheel, found {[w.name for w in wheels]}", file=sys.stderr)
        return 1
    wheel = wheels[0]

    # --require-hashes at install time refuses anything that doesn't match these pins. The
    # macOS platforms target macOS 12 and later (uv's default), whatever this machine runs.
    requirements = OUT / "requirements.txt"
    target = target_platform()
    run(
        uv, "pip", "compile", REPO / "pyproject.toml",
        "--python-version", PYTHON, "--python-platform", target, "--generate-hashes",
        "--only-binary", ":all:",
        "--no-header", "--no-annotate", "--quiet",
        "--output-file", requirements,
    )

    uv_name = "uv.exe" if sys.platform == "win32" else "uv"
    shutil.copy2(uv, OUT / uv_name)

    digest = hashlib.sha256()
    for part in (PYTHON.encode(), wheel.read_bytes(), requirements.read_bytes()):
        digest.update(hashlib.sha256(part).digest())
    version = wheel.name.split("-")[1]
    manifest = {
        "id": f"{version}-{digest.hexdigest()[:12]}",
        "python": PYTHON,
        "platform": target,
        "wheel": wheel.name,
        "version": version,
    }
    (OUT / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")

    size = sum(p.stat().st_size for p in OUT.iterdir()) / 1e6
    print(f"Wrote {OUT} ({size:.0f} MB): {manifest['id']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Freeze the Automailic server with PyInstaller for the desktop app.

Run it with a Python 3.13 environment that has PyInstaller and Automailic installed (a
regular install, not editable, so the frozen app gets the package's files):

    python -m venv .venv-freeze
    .venv-freeze/bin/pip install pyinstaller ..      # (Windows: .venv-freeze\\Scripts\\pip)
    .venv-freeze/bin/python sidecar/build.py

It writes ``src-tauri/server/automailic/`` (one folder, not one file: a one-file build unpacks
itself on every launch, which is slow and trips Windows antivirus). ``npm run build:bundled``
then ships that folder in the app's resources, where the shell looks first.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
DESKTOP = HERE.parent
OUT = DESKTOP / "src-tauri" / "server"
WORK = DESKTOP / "build" / "pyinstaller"


def main() -> int:
    try:
        import PyInstaller.__main__ as pyinstaller
    except ImportError:
        print("PyInstaller isn't installed in this Python environment (pip install pyinstaller).", file=sys.stderr)
        return 1
    try:
        import automailic  # noqa: F401
    except ImportError:
        print("Automailic isn't installed in this Python environment (pip install <repo root>).", file=sys.stderr)
        return 1
    shutil.rmtree(OUT / "automailic", ignore_errors=True)
    pyinstaller.run(
        [
            str(HERE / "automailic_server.py"),
            "--name", "automailic",  # the bridge relaunches the server by this name (bridge/spawn.py)
            "--onedir",
            "--noconfirm",
            "--clean",
            "--log-level", "WARN",
            # Templates, the built UI, and modules imported by name at runtime.
            "--collect-all", "automailic",
            "--collect-submodules", "uvicorn",
            "--collect-submodules", "pydantic_ai",
            # Packages that look up their own (or a dependency's) installed version.
            "--recursive-copy-metadata", "automailic",
            "--exclude-module", "tkinter",
            "--exclude-module", "pytest",
            "--exclude-module", "IPython",
            "--distpath", str(OUT),
            "--workpath", str(WORK),
            "--specpath", str(WORK),
        ]
    )
    print(f"Frozen server: {OUT / 'automailic'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

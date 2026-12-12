from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]


def test_frontend_typecheck_and_build() -> None:
    npm = shutil.which("npm")
    assert npm is not None, "npm is required to validate the frontend"
    if not (ROOT / "frontend" / "node_modules").exists():
        # CI's python job installs no frontend packages; its frontend job runs this same check.
        pytest.skip("frontend packages are not installed (run `npm ci` in frontend/)")

    completed = subprocess.run(
        [npm, "--prefix", "frontend", "run", "check"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )

    assert completed.returncode == 0, "\n".join(
        part for part in [completed.stdout.strip(), completed.stderr.strip()] if part
    )
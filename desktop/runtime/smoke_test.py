"""Smoke-test local mode with the real app: first-launch install, start, quit, relaunch.

    python runtime/smoke_test.py <path to the app's executable>

For CI (.github/workflows/desktop.yml) on a fresh machine: it uses the real app data folder,
so on a developer's machine point HOME (macOS) or LOCALAPPDATA (Windows) somewhere disposable
first. The workspace is a new temporary folder. The server's certificate isn't trusted on a CI
machine, so the app stops at its "trust" screen; this checks the server itself, without
verifying the certificate.
"""

from __future__ import annotations

import json
import os
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

APP_ID = "com.londereetechnologies.automailic"
PORT = 3077


def runtime_dir() -> Path:
    if sys.platform == "win32":
        return Path(os.environ["LOCALAPPDATA"]) / APP_ID / "runtime"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / APP_ID / "runtime"
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / APP_ID / "runtime"


def get(path: str) -> int | None:
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    try:
        with urllib.request.urlopen(f"https://127.0.0.1:{PORT}{path}", context=context, timeout=5) as response:
            return response.status
    except Exception:  # noqa: BLE001 — not up yet
        return None


def port_open() -> bool:
    with socket.socket() as sock:
        sock.settimeout(1)
        return sock.connect_ex(("127.0.0.1", PORT)) == 0


def wait(what: str, check, timeout: float) -> float:
    start = time.monotonic()
    while time.monotonic() - start < timeout:
        if check():
            elapsed = time.monotonic() - start
            print(f"  {what}: {elapsed:.1f}s", flush=True)
            return elapsed
        time.sleep(0.5)
    raise SystemExit(f"Timed out after {timeout:.0f}s waiting for: {what}")


def launch(app: str, env: dict[str, str], log: Path) -> subprocess.Popen:
    return subprocess.Popen([app], env=env, stdout=log.open("ab"), stderr=subprocess.STDOUT)


def quit_app(proc: subprocess.Popen) -> None:
    # macOS: SIGTERM is the app's own quit path. Windows has no SIGTERM: this kills the app
    # outright, and the server must notice its parent is gone (AUTOMAILIC_PARENT_PID).
    proc.terminate()
    proc.wait(timeout=30)


def dump(*paths: Path) -> None:
    for path in paths:
        if path.is_file():
            print(f"----- {path}\n{path.read_text(errors='replace')[-6000:]}")


def main() -> int:
    app = sys.argv[1]
    rt = runtime_dir()
    workspace = Path(tempfile.mkdtemp(prefix="automailic-smoke-"))
    (workspace / "config.json").write_text(json.dumps({"host": "127.0.0.1", "port": PORT}))
    env = {**os.environ, "AUTOMAILIC_HOME": str(workspace)}
    env.pop("AUTOMAILIC_BIN", None)
    app_log = workspace / "app.log"
    print(f"app {app}\nruntime {rt}\nworkspace {workspace}", flush=True)
    try:
        print("First launch (installs the server):", flush=True)
        proc = launch(app, env, app_log)
        def installed() -> bool:
            if any(rt.glob("envs/*/.automailic-installed")):
                return True
            if get("/health") == 200:
                raise SystemExit("A server started without installing: the app found another automailic")
            return False

        wait("install finished", installed, 900)
        wait("server answering", lambda: get("/health") == 200, 300)
        if get("/ui?tenantId=local") != 200:
            raise SystemExit("The UI page didn't load")
        print("  UI page: 200", flush=True)
        quit_app(proc)
        wait("server stopped after quit", lambda: not port_open(), 30)

        print("Second launch (already installed):", flush=True)
        proc = launch(app, env, app_log)
        wait("server answering", lambda: get("/health") == 200, 120)
        quit_app(proc)
        wait("server stopped after quit", lambda: not port_open(), 30)
        installs = [p.name for p in (rt / "envs").iterdir()]
        print(f"Environments: {installs}")
        return 0
    finally:
        dump(rt / "install.log", workspace / "desktop-server.log", app_log)


if __name__ == "__main__":
    raise SystemExit(main())

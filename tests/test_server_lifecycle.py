"""One server per workspace, a clear "port in use" message, and stopping with the parent app."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
from pathlib import Path

import pytest
import typer

from automailic import cli
from automailic.cli import LocalCliConfig
from automailic.server_lifecycle import (
    WorkspaceInUseError,
    WorkspaceLock,
    parent_pid_from_env,
    port_in_use,
    watch_parent,
)

SRC = str(Path(__file__).resolve().parents[1] / "src")


def test_workspace_lock_refuses_a_second_holder_and_names_the_first(tmp_path) -> None:
    first = WorkspaceLock(tmp_path, url="https://127.0.0.1:3000/ui")
    first.acquire()
    try:
        with pytest.raises(WorkspaceInUseError) as refused:
            WorkspaceLock(tmp_path, url="https://127.0.0.1:3000/ui").acquire()
        assert refused.value.holder == {"pid": os.getpid(), "url": "https://127.0.0.1:3000/ui"}
        assert f"pid {os.getpid()}" in str(refused.value)
    finally:
        first.release()
    # Released: the next server gets it, and the file no longer names the old holder.
    with WorkspaceLock(tmp_path, url="https://127.0.0.1:3001/ui") as second:
        assert json.loads(second.path.read_text())["url"] == "https://127.0.0.1:3001/ui"
    assert second.path.read_text() == ""


def test_workspace_lock_is_freed_when_its_holder_is_killed(tmp_path) -> None:
    """A crashed or force-killed server must not leave a stale lock behind."""
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sys, time; from pathlib import Path; "
            "from automailic.server_lifecycle import WorkspaceLock; "
            f"lock = WorkspaceLock(Path({str(tmp_path)!r})); lock.acquire(); "
            "print('locked', flush=True); time.sleep(60)",
        ],
        env={**os.environ, "PYTHONPATH": SRC},
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout.readline().strip() == "locked"
        with pytest.raises(WorkspaceInUseError) as refused:
            WorkspaceLock(tmp_path).acquire()
        assert refused.value.holder["pid"] == holder.pid
    finally:
        holder.kill()
        holder.wait()
    WorkspaceLock(tmp_path).acquire()  # no stale lock


def test_port_in_use_sees_a_listener_and_frees_after_it_closes() -> None:
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    port = listener.getsockname()[1]
    try:
        assert port_in_use("127.0.0.1", port) is True
    finally:
        listener.close()
    assert port_in_use("127.0.0.1", port) is False


def test_watch_parent_fires_once_the_parent_is_gone() -> None:
    checks = iter([True, True, False])
    exited = threading.Event()
    thread = watch_parent(4242, interval=0.01, is_alive=lambda pid: next(checks), on_parent_exit=exited.set)
    assert exited.wait(2)
    thread.join(2)
    assert not thread.is_alive()


def test_parent_pid_from_env_ignores_junk() -> None:
    assert parent_pid_from_env({}) is None
    assert parent_pid_from_env({"AUTOMAILIC_PARENT_PID": " 123 "}) == 123
    assert parent_pid_from_env({"AUTOMAILIC_PARENT_PID": "app"}) is None
    assert parent_pid_from_env({"AUTOMAILIC_PARENT_PID": "0"}) is None


def _stub_server_start(monkeypatch, tmp_path) -> dict[str, object]:
    monkeypatch.setenv("HOME", str(tmp_path))
    captured: dict[str, object] = {}
    monkeypatch.setattr(cli, "ensure_https", lambda c: c)
    monkeypatch.setattr(cli, "ensure_local_runtime", lambda c: captured.setdefault("runtime_opened", True))
    monkeypatch.setattr(cli, "close_runtime", lambda r: None)
    monkeypatch.setattr(cli, "create_app", lambda runtime, settings: object())
    return captured


def test_launch_server_refuses_a_workspace_another_server_holds(tmp_path, monkeypatch, capsys) -> None:
    captured = _stub_server_start(monkeypatch, tmp_path)
    monkeypatch.setattr(cli.uvicorn, "run", lambda app, **kw: captured.update(served=True))
    config = LocalCliConfig(host="127.0.0.1", data_dir=str(tmp_path / "data"))
    with WorkspaceLock(config.data_path, url="https://127.0.0.1:3000/ui"):
        with pytest.raises(typer.Exit):
            cli.launch_server(config, open_browser=False, log_level="info")
    assert "already using this workspace" in capsys.readouterr().err
    assert "runtime_opened" not in captured and "served" not in captured  # never touched the DB
    # With the other server gone, it starts, and lets go of the lock when it stops.
    cli.launch_server(config, open_browser=False, log_level="info")
    assert captured["served"] is True
    WorkspaceLock(config.data_path).acquire()


def test_launch_server_explains_a_port_that_is_taken(tmp_path, monkeypatch, capsys) -> None:
    _stub_server_start(monkeypatch, tmp_path)
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    port = listener.getsockname()[1]

    def fail_to_bind(app, **kw):
        raise SystemExit(1)  # what uvicorn does after logging "address already in use"

    monkeypatch.setattr(cli.uvicorn, "run", fail_to_bind)
    try:
        with pytest.raises(SystemExit):
            cli.launch_server(
                LocalCliConfig(host="127.0.0.1", port=port, data_dir=str(tmp_path / "data")),
                open_browser=False,
                log_level="info",
            )
    finally:
        listener.close()
    err = capsys.readouterr().err
    assert f"Port {port} on 127.0.0.1 is already in use" in err
    assert "redirect" in err

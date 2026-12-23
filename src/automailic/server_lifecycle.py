"""Keep one local server per workspace, explain a taken port, and stop with a parent app.

Used by ``cli.launch_server``. Three pieces, each small:

* ``WorkspaceLock``: an exclusive OS lock on ``<data dir>/server.lock`` for as long as the
  server runs. A second ``automailic serve`` (or the desktop app starting one while the CLI
  already serves) on the same workspace stops with the other server's pid and URL instead of
  racing it for the same SQLite database. The OS drops the lock when the process dies, so a
  crash never leaves a stale lock behind. Filesystems that can't lock (SMB, some NFS) only
  produce a warning: cloud deployments run exactly one replica instead.
* ``port_in_use``: lets the CLI explain uvicorn's bare "address already in use". Automailic
  doesn't pick another port, because OAuth redirect addresses are registered against this one.
* ``watch_parent``: when ``AUTOMAILIC_PARENT_PID`` names the process that started the server
  (the desktop app), the server shuts down gracefully once that process is gone, so a crashed
  or force-quit app doesn't leave an orphaned server behind.
"""

from __future__ import annotations

import errno
import json
import logging
import os
import signal
import socket
import sys
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import IO

logger = logging.getLogger(__name__)

LOCK_FILE_NAME = "server.lock"
PARENT_PID_ENV = "AUTOMAILIC_PARENT_PID"

# Errors meaning "this filesystem can't lock", as opposed to "someone else holds the lock".
_LOCK_UNSUPPORTED = {errno.ENOLCK, errno.EOPNOTSUPP, getattr(errno, "ENOTSUP", errno.EOPNOTSUPP)}


class WorkspaceInUseError(RuntimeError):
    """Another live server holds this workspace's lock."""

    def __init__(self, lock_path: Path, holder: Mapping[str, object]) -> None:
        self.lock_path = lock_path
        self.holder = dict(holder)
        pid = self.holder.get("pid", "unknown")
        url = self.holder.get("url")
        where = f" at {url}" if url else ""
        super().__init__(
            f"Another Automailic server (pid {pid}){where} is already using this workspace "
            f"({lock_path.parent}). Stop it first, or point this one at another workspace "
            "with AUTOMAILIC_HOME."
        )


def _try_lock(handle: IO[str]) -> None:
    """Take an exclusive, non-blocking lock on the open file, or raise OSError."""
    if sys.platform == "win32":
        import msvcrt  # noqa: PLC0415

        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl  # noqa: PLC0415

        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock(handle: IO[str]) -> None:
    if sys.platform == "win32":
        import msvcrt  # noqa: PLC0415

        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl  # noqa: PLC0415

        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


class WorkspaceLock:
    """Exclusive lock on a workspace's data directory while a server runs.

    ``with WorkspaceLock(data_dir, url=...):`` raises ``WorkspaceInUseError`` when another
    process holds it. The file records the holder's pid and URL for that message.
    """

    def __init__(self, data_dir: Path, *, url: str | None = None) -> None:
        self.path = Path(data_dir) / LOCK_FILE_NAME
        self.url = url
        self._handle: IO[str] | None = None

    def _read_holder(self) -> dict[str, object]:
        try:
            holder = json.loads(self.path.read_text(encoding="utf-8") or "{}")
        except (OSError, ValueError):
            return {}
        return holder if isinstance(holder, dict) else {}

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Open without truncating: if someone else holds the lock, their pid/URL must survive.
        handle = open(self.path, "a+", encoding="utf-8")  # noqa: SIM115 — held for the server's life
        try:
            _try_lock(handle)
        except OSError as exc:
            handle.close()
            if exc.errno in _LOCK_UNSUPPORTED:
                logger.warning(
                    "Can't lock %s on this filesystem (%s); make sure only one server uses this workspace.",
                    self.path,
                    exc,
                )
                return
            raise WorkspaceInUseError(self.path, self._read_holder()) from exc
        handle.seek(0)
        handle.truncate()
        handle.write(json.dumps({"pid": os.getpid(), "url": self.url}))
        handle.flush()
        self._handle = handle

    def release(self) -> None:
        handle, self._handle = self._handle, None
        if handle is None:
            return
        try:
            handle.seek(0)
            handle.truncate()
            handle.flush()
            _unlock(handle)
        except OSError:
            pass
        finally:
            handle.close()

    def __enter__(self) -> WorkspaceLock:
        self.acquire()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.release()


def port_in_use(host: str, port: int) -> bool:
    """Whether binding ``host:port`` fails because something else already listens there."""
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as probe:
        if sys.platform != "win32":
            # Same option uvicorn sets, so a socket left in TIME_WAIT by a server that just
            # stopped doesn't count as "in use". (On Windows it would let us share the port.)
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind((host or "0.0.0.0", port))
        except OSError as exc:
            return exc.errno in {errno.EADDRINUSE, getattr(errno, "WSAEADDRINUSE", -1), errno.EACCES}
    return False


def port_in_use_message(host: str, port: int) -> str:
    return (
        f"Port {port} on {host} is already in use by another program. Automailic doesn't move to "
        "another port, because sign-in redirect addresses are registered for this one. Stop the "
        "other program, or choose another port with `automailic serve --port <port>` and update "
        "your app registrations' redirect URLs to match."
    )


def _process_alive(pid: int) -> bool:
    if sys.platform == "win32":
        import ctypes  # noqa: PLC0415

        synchronize, wait_object_0 = 0x00100000, 0
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(synchronize, False, pid)
        if not handle:
            return False
        try:
            return kernel32.WaitForSingleObject(handle, 0) != wait_object_0
        finally:
            kernel32.CloseHandle(handle)
    # Re-parented (to launchd/init) means the original parent is gone, even if its pid has
    # since been reused by an unrelated process.
    if os.getppid() != pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _request_graceful_shutdown() -> None:
    # Delivered to this process's own handler, so uvicorn shuts down exactly as for Ctrl+C:
    # it stops accepting, gives open requests their grace period, then runs shutdown hooks.
    signal.raise_signal(signal.SIGTERM if sys.platform != "win32" else signal.SIGINT)


def watch_parent(
    parent_pid: int,
    *,
    interval: float = 1.0,
    is_alive: Callable[[int], bool] = _process_alive,
    on_parent_exit: Callable[[], None] = _request_graceful_shutdown,
) -> threading.Thread:
    """Start a daemon thread that calls ``on_parent_exit`` once ``parent_pid`` is gone."""

    def run() -> None:
        while is_alive(parent_pid):
            time.sleep(interval)
        logger.info("The app that started this server (pid %s) has exited; shutting down.", parent_pid)
        on_parent_exit()

    thread = threading.Thread(target=run, name="automailic-parent-watch", daemon=True)
    thread.start()
    return thread


def parent_pid_from_env(environ: Mapping[str, str] | None = None) -> int | None:
    raw = (os.environ if environ is None else environ).get(PARENT_PID_ENV, "").strip()
    if not raw:
        return None
    try:
        pid = int(raw)
    except ValueError:
        logger.warning("Ignoring %s=%r: not a process id.", PARENT_PID_ENV, raw)
        return None
    return pid if pid > 0 else None

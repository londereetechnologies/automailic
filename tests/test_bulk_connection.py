"""The bulk-work connection (get_bulk_driver) is checked before reuse: one that timed out
mid-command, or was logged out, still says it's connected, and handing it out again made
every later batch fail until the server restarted."""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

from automailic.drivers.manager import AsyncPersistedMailboxDriverManager


class _Conn:
    built = 0

    def __init__(self) -> None:
        _Conn.built += 1
        self.serial_lock = threading.RLock()
        self.connected = False
        self.answers = True
        self.disconnected = False

    def connect(self, credentials) -> None:
        self.connected = True

    def is_connected(self) -> bool:
        return self.connected

    def health_check(self) -> bool:
        if not self.answers:
            raise OSError("cannot read from timed out object")
        return True

    def disconnect(self) -> None:
        self.disconnected = True
        self.connected = False


def _manager() -> AsyncPersistedMailboxDriverManager:
    primary = _Conn()
    primary.connect(None)
    sync = SimpleNamespace(_drivers={("t", "m"): primary}, build_unconnected_driver=lambda t, m: (_Conn(), None))
    return AsyncPersistedMailboxDriverManager(sync)  # type: ignore[arg-type]


def test_a_bulk_connection_that_answers_is_reused() -> None:
    manager = _manager()

    async def go():
        first = await manager.get_bulk_driver("t", "m")
        second = await manager.get_bulk_driver("t", "m")
        return first, second

    first, second = asyncio.run(go())
    assert first._driver is second._driver


def test_a_bulk_connection_that_stopped_answering_is_replaced() -> None:
    manager = _manager()

    async def go():
        first = await manager.get_bulk_driver("t", "m")
        first._driver.answers = False  # timed out mid-command; still flagged connected
        second = await manager.get_bulk_driver("t", "m")
        return first, second

    first, second = asyncio.run(go())
    assert second._driver is not first._driver
    assert first._driver.disconnected
    assert second._driver.is_connected()

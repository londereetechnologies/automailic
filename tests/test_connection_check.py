"""Checking a mailbox's connection must not break the mail work that is using it: opening the
Connections page used to drop the shared IMAP connection in the middle of a mail catch-up."""

from __future__ import annotations

import asyncio
import threading
import time
from types import SimpleNamespace

import pytest

from automailic.drivers import manager as manager_module
from automailic.drivers.manager import AsyncPersistedMailboxDriverManager
from automailic.email import AuthenticationError


class _Imap:
    """A connection-bound driver: one command at a time, under ``serial_lock``."""

    def __init__(self, login: str) -> None:
        self._config = "imap.example.com"
        self._credentials = None
        self.login = login
        self.serial_lock = threading.RLock()
        self.connected = False
        self.answers = True
        self.disconnects = 0
        self.started = threading.Event()

    def connect(self, credentials) -> None:
        if credentials == "wrong":
            raise AuthenticationError("invalid credentials")
        self._credentials = credentials
        self.connected = True

    def disconnect(self) -> None:
        self.disconnects += 1
        self.connected = False

    def is_connected(self) -> bool:
        return self.connected

    def health_check(self) -> bool:
        if not self.answers:
            raise OSError("socket error: EOF")
        return True

    def get_message(self, seconds: float) -> str:
        self.started.set()
        time.sleep(seconds)
        return "whole message" if self.connected else "garbled"


class _Api:
    """An API driver: async, no connection of its own."""

    def __init__(self, login: str) -> None:
        self._config = "api"
        self._credentials = None
        self.connected = False

    async def connect(self, credentials) -> None:
        self._credentials = credentials
        self.connected = True

    async def disconnect(self) -> None:
        self.connected = False

    def is_connected(self) -> bool:
        return self.connected

    async def get_message(self) -> str:
        return "whole message"


def _manager(kind=_Imap):
    stored = {"login": "first"}
    built: list = []

    def build(tenant_id, mailbox_id):
        built.append(kind(stored["login"]))
        return built[-1], stored["login"]

    sync = SimpleNamespace(_drivers={}, build_unconnected_driver=build)
    return AsyncPersistedMailboxDriverManager(sync), stored, built  # type: ignore[arg-type]


def test_a_check_leaves_work_on_the_shared_connection_alone() -> None:
    manager, _stored, built = _manager()

    async def go() -> str:
        shared = await manager.get_driver("t", "m")
        fetching = asyncio.create_task(shared.get_message(0.2))
        await asyncio.to_thread(built[0].started.wait)
        await manager.check_connection("t", "m")
        assert (await manager.get_driver("t", "m"))._driver is built[0]
        return await fetching

    assert asyncio.run(go()) == "whole message"
    assert built[0].disconnects == 0 and built[0].connected
    assert len(built) == 2 and built[1].disconnects == 1  # it did sign in, and tidied up


def test_a_connection_too_busy_to_answer_is_kept(monkeypatch) -> None:
    monkeypatch.setattr(manager_module, "_BUSY_SECONDS", 0.05)
    manager, _stored, built = _manager()

    async def go() -> str:
        shared = await manager.get_driver("t", "m")
        fetching = asyncio.create_task(shared.get_message(0.4))
        await asyncio.to_thread(built[0].started.wait)
        await manager.check_connection("t", "m")
        return await fetching

    assert asyncio.run(go()) == "whole message"
    assert built[0].disconnects == 0


def test_the_first_check_connects_the_mailbox() -> None:
    manager, _stored, built = _manager()

    async def go():
        await manager.check_connection("t", "m")
        return await manager.get_driver("t", "m")

    assert asyncio.run(go())._driver is built[0]
    assert len(built) == 1


def test_a_changed_login_takes_over_the_shared_connection() -> None:
    manager, stored, built = _manager()

    async def go():
        await manager.get_driver("t", "m")
        stored["login"] = "second"
        await manager.check_connection("t", "m")
        return await manager.get_driver("t", "m")

    assert asyncio.run(go())._driver is built[1]
    assert built[0].disconnects == 1 and built[1].connected


def test_a_refused_login_is_reported_and_leaves_the_shared_connection_up() -> None:
    manager, stored, built = _manager()

    async def go() -> None:
        await manager.get_driver("t", "m")
        stored["login"] = "wrong"
        with pytest.raises(AuthenticationError):
            await manager.check_connection("t", "m")

    asyncio.run(go())
    assert built[0].connected and built[0].disconnects == 0
    assert built[1].disconnects == 1


def test_a_dead_shared_connection_is_replaced() -> None:
    manager, _stored, built = _manager()

    async def go():
        await manager.get_driver("t", "m")
        built[0].answers = False  # the socket broke; it still says it's connected
        await manager.check_connection("t", "m")
        return await manager.get_driver("t", "m")

    assert asyncio.run(go())._driver is built[1]
    assert built[0].disconnects == 1


def test_an_api_driver_in_use_keeps_working_when_its_token_changed() -> None:
    manager, stored, built = _manager(_Api)

    async def go():
        held = await manager.get_driver("t", "m")
        stored["login"] = "refreshed token"
        await manager.check_connection("t", "m")
        return held, await manager.get_driver("t", "m")

    held, current = asyncio.run(go())
    assert held is built[0] and held.connected
    assert current is built[1]


def test_closing_waits_for_the_call_in_progress() -> None:
    manager, _stored, built = _manager()

    async def go() -> str:
        shared = await manager.get_driver("t", "m")
        fetching = asyncio.create_task(shared.get_message(0.2))
        await asyncio.to_thread(built[0].started.wait)
        await manager.close_mailbox("t", "m")
        return await fetching

    assert asyncio.run(go()) == "whole message"
    assert built[0].disconnects == 1

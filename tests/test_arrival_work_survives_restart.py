"""A program's arrival work (copy, mark, move, `later:`) survives the server stopping.

The work runs after the agent's turn on the message, so it can outlive the ingest that
decided it, and by then the mail watch has moved past the message: a stop in between used
to lose it. Each message's pending work is now recorded before the message is stored,
cleared once done, and done at the next start if it is still there.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from automailic.conversation_manager import ConversationManager
from automailic.email import ensure_async_email_driver
from automailic.ingest import MailWatchSupervisor, WatchStateStore
from automailic.rules import RulesEngine
from tests.test_parallel_agent_turns import _Feed, _manager_and_store, _raw, _Turns, _until

_PREFIX = "arrival_pending:"


class _Drivers:
    def __init__(self, driver) -> None:
        self._driver = ensure_async_email_driver(driver)

    async def get_driver(self, tenant_id: str, mailbox_id: str, **_: object):
        return self._driver


def _restarted(persistence) -> ConversationManager:
    return ConversationManager(persistence, rules_engine=RulesEngine(persistence))


def _moves(turns: _Turns) -> list[str]:
    return [what for kind, what in turns.log if kind == "move"]


def test_arrival_work_is_cleared_once_done(tmp_path) -> None:
    manager, persistence = _manager_and_store(tmp_path)
    turns = _Turns()
    manager.set_wake_dispatcher(turns.dispatch)
    manager.set_router(turns.route)

    async def scenario() -> None:
        await manager.ingest_message("mailbox_a", _raw("q1@example.com", "Quote"), background_wake=True)
        assert len(await persistence.list_config_keys("tenant_a", prefix=_PREFIX)) == 1
        turns.release.set()
        await manager.drain_background_wakes()
        assert _moves(turns) == ["p-q1@example.com"]
        assert await persistence.list_config_keys("tenant_a", prefix=_PREFIX) == []

    asyncio.run(scenario())


def test_a_stop_during_the_turn_files_the_mail_after_the_rerun_turn(tmp_path) -> None:
    """Stopped while the assistant worked on the message: at the next start the turn runs
    again and the program's move follows it, as it would have on arrival."""
    manager, persistence = _manager_and_store(tmp_path)
    first = _Turns()
    manager.set_wake_dispatcher(first.dispatch)
    manager.set_router(first.route)

    async def scenario() -> None:
        await manager.ingest_message("mailbox_a", _raw("q1@example.com", "Quote"), background_wake=True)
        await _until(lambda: first.running == 1)
        # The server stops: the turn and the move queued behind it never finish.
        for task in list(manager.__dict__.get("_background_wakes", ())):
            task.cancel()
        await asyncio.gather(*manager.__dict__.get("_background_wakes", ()), return_exceptions=True)
        assert _moves(first) == []

        restarted = _restarted(persistence)
        again = _Turns()
        again.release.set()
        restarted.set_wake_dispatcher(again.dispatch)
        restarted.set_router(again.route)
        supervisor = MailWatchSupervisor(
            SimpleNamespace(
                persistence=persistence,
                driver_manager=_Drivers(_Feed([])),
                conversation_manager=restarted,
            ),
            WatchStateStore(persistence),
            poll_interval=60,
        )
        await supervisor.start()
        try:
            await restarted.drain_background_wakes()
        finally:
            await supervisor.stop()
        assert [kind for kind, _ in again.log] == ["start", "end", "move"]
        assert _moves(again) == ["p-q1@example.com"]
        assert await persistence.list_config_keys("tenant_a", prefix=_PREFIX) == []

    asyncio.run(scenario())


def test_a_stop_after_the_turn_files_the_mail_at_the_next_start(tmp_path) -> None:
    """Stopped after the message was stored but before the move ran, with no turn owed:
    the next start does the move once, and a later start does nothing more."""
    manager, persistence = _manager_and_store(tmp_path)

    async def never(*args, **kwargs) -> None:  # the server stops right here
        return None

    manager._complete_arrival = never  # type: ignore[method-assign]

    async def scenario() -> None:
        await manager.ingest_message("mailbox_a", _raw("q1@example.com", "Quote"))
        assert len(await persistence.list_config_keys("tenant_a", prefix=_PREFIX)) == 1

        restarted = _restarted(persistence)
        turns = _Turns()
        restarted.set_router(turns.route)
        assert await restarted.resume_pending_arrivals("tenant_a") == ["q1@example.com"]
        assert _moves(turns) == ["p-q1@example.com"]
        assert await restarted.resume_pending_arrivals("tenant_a") == []
        assert _moves(turns) == ["p-q1@example.com"]

    asyncio.run(scenario())


def test_work_for_a_message_that_was_never_stored_is_dropped(tmp_path) -> None:
    """Stopped after the record was written but before the message was stored: the mail
    watch has not moved past it, so it arrives again. Resuming must not act on it."""
    manager, persistence = _manager_and_store(tmp_path)
    turns = _Turns()
    manager.set_router(turns.route)

    async def scenario() -> None:
        await manager.ingest_message("mailbox_a", _raw("q1@example.com", "Quote"))
        assert await persistence.list_config_keys("tenant_a", prefix=_PREFIX) == []  # done on arrival
        # A record whose message never made it into the store.
        await persistence.set_config(
            "tenant_a",
            f"{_PREFIX}conv-x:ghost@example.com",
            {
                "mailbox_id": "mailbox_a",
                "conversation_id": "conv-x",
                "message_id": "ghost@example.com",
                "provider_message_id": "p-ghost",
                "folders": [],
                "folder_name": None,
                "rule_evaluation": {"merged_effects": {"copy_to": ["Elsewhere"]}},
            },
        )
        assert await manager.resume_pending_arrivals("tenant_a") == []
        assert _moves(turns) == ["p-q1@example.com"]
        assert await persistence.list_config_keys("tenant_a", prefix=_PREFIX) == []

    asyncio.run(scenario())

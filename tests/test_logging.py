"""Tests for automailic.logging_config and logging integration in agent_runtime."""

from __future__ import annotations

import asyncio
import logging
from collections import deque

import pytest

from automailic.agent_runtime import (
    AgentExecutionStatus,
    AgentModelResponse,
    AgentRuntime,
)
from automailic.conversation_manager import ConversationManager, WakeTrigger
from automailic.logging_config import configure_logging
from automailic.persistence import SQLitePersistenceDriver, ensure_async_persistence
from automailic.prompt_assembly import PromptAssembler
from automailic.tool_framework import ToolRegistry

# ---------------------------------------------------------------------------
# Helpers reused from test_agent_runtime (duplicated here to keep the test
# self-contained and not couple to another test module's internals).
# ---------------------------------------------------------------------------

from automailic.domain import (
    AutomationMode,
    ConversationRecord,
    ConversationState,
    Mailbox,
    Tenant,
    User,
)
from automailic.events import EventSource, EventType, create_event, create_user_chat_event


class _RaisingModelRunner:
    """A model runner that always raises, simulating a hard agent failure."""

    def __init__(self, error: Exception) -> None:
        self._error = error

    async def run(self, assembly, *, conversation, run_id, tool_definitions, model_override=None):
        raise self._error


def _seed(driver: SQLitePersistenceDriver):
    driver.upsert_tenant(Tenant(id="tenant_a", name="Tenant A"))
    driver.upsert_user(User(id="user_a", tenant_id="tenant_a", email="user@example.com"))
    driver.upsert_mailbox(
        Mailbox(
            id="mailbox_a",
            tenant_id="tenant_a",
            user_id="user_a",
            provider="imap",
            address="user@example.com",
        )
    )
    conversation = ConversationRecord(
        id="conv_a",
        tenant_id="tenant_a",
        mailbox_id="mailbox_a",
        state=ConversationState.ACTIVE,
        automation_mode=AutomationMode.AUTOMATED,
        root_message_id="root@example.com",
        subject="Hello",
    )
    driver.upsert_conversation(conversation)
    trigger_event = create_user_chat_event("conv_a", "user_a", "Hello")
    asyncio.run(
        ConversationManager(ensure_async_persistence(driver)).append_event(
            "tenant_a", "conv_a", trigger_event
        )
    )
    return conversation.id, trigger_event


# ---------------------------------------------------------------------------
# configure_logging idempotency
# ---------------------------------------------------------------------------


def test_configure_logging_is_idempotent():
    """Calling configure_logging twice must not add duplicate handlers."""
    import automailic.logging_config as lc

    # Reset internal flag so the test works even after another call earlier
    # in the session.
    original_flag = lc._CONFIGURED
    lc._CONFIGURED = False
    automailic_logger = logging.getLogger("automailic")
    # Clear any handlers the logger may have accumulated from prior test runs.
    automailic_logger.handlers.clear()

    try:
        configure_logging()
        handlers_after_first = list(automailic_logger.handlers)
        configure_logging()  # second call — must be a no-op
        handlers_after_second = list(automailic_logger.handlers)
    finally:
        # Restore so other tests that call configure_logging aren't affected.
        lc._CONFIGURED = original_flag

    assert len(handlers_after_first) == 1
    assert len(handlers_after_second) == 1


def test_configure_logging_respects_level_argument():
    import automailic.logging_config as lc

    original_flag = lc._CONFIGURED
    lc._CONFIGURED = False
    automailic_logger = logging.getLogger("automailic")
    automailic_logger.handlers.clear()

    try:
        configure_logging(level="DEBUG")
    finally:
        lc._CONFIGURED = original_flag

    assert automailic_logger.level == logging.DEBUG


# ---------------------------------------------------------------------------
# Agent run failure produces an ERROR log record with the traceback
# ---------------------------------------------------------------------------


def test_agent_run_failure_logs_traceback(tmp_path):
    """Agent run failure must emit an ERROR log record with the full traceback.

    Because ``automailic`` logger has ``propagate=False`` (it ships its own
    handler so it does not double-log under uvicorn), pytest's ``caplog``
    fixture cannot intercept records via the root logger.  Instead we attach a
    temporary ``MemoryHandler``-style handler directly to the
    ``automailic.agent_runtime`` logger for the duration of this test.
    """
    driver = SQLitePersistenceDriver(tmp_path / "logging.db")
    conversation_id, trigger_event = _seed(driver)
    async_driver = ensure_async_persistence(driver)
    manager = ConversationManager(async_driver)
    prompt_assembler = PromptAssembler(async_driver)
    registry = ToolRegistry(async_driver, manager)

    boom = RuntimeError("intentional test failure")
    runtime = AgentRuntime(
        async_driver,
        manager,
        prompt_assembler,
        registry,
        _RaisingModelRunner(boom),
    )

    # Attach a collecting handler directly to the logger under test.
    target_logger = logging.getLogger("automailic.agent_runtime")

    class _CollectingHandler(logging.Handler):
        def __init__(self):
            super().__init__()
            self.records: list[logging.LogRecord] = []

        def emit(self, record: logging.LogRecord) -> None:
            self.records.append(record)

    handler = _CollectingHandler()
    handler.setLevel(logging.ERROR)
    target_logger.addHandler(handler)
    # Temporarily enable propagation so the handler fires even if the
    # "automailic" parent is not propagating to root.
    original_level = target_logger.level
    target_logger.setLevel(logging.ERROR)
    try:
        result = asyncio.run(
            runtime.handle_trigger("tenant_a", conversation_id, WakeTrigger.USER_CHAT, trigger_event)
        )
    finally:
        target_logger.removeHandler(handler)
        target_logger.setLevel(original_level)

    assert result.status == AgentExecutionStatus.FAILED

    error_records = [r for r in handler.records if r.levelno == logging.ERROR]
    assert error_records, "Expected an ERROR log record from automailic.agent_runtime"

    record = error_records[0]
    assert conversation_id in record.getMessage(), (
        f"Expected conversation_id in log message; got: {record.getMessage()!r}"
    )
    assert record.exc_info is not None, "Expected exc_info to be attached (logger.exception was called)"
    assert record.exc_info[1] is boom, "Expected the original exception to be attached to the log record"

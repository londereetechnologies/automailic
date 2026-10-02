"""Shared state and lifecycle for ConversationManager."""

from __future__ import annotations

import logging

from automailic.domain import MessageRecord
from automailic.events import Event
from automailic.persistence.base import AsyncPersistenceDriver
from automailic.rules import ClassifyFn, RulesEngine
from collections.abc import Awaitable, Callable
from automailic.conversation_manager.models import WakeTrigger

# (tenant_id, mailbox_id, provider_message_id, folder) -> None; raises on failure.
RouteFn = Callable[[str, str, str, str], Awaitable[None]]

logger = logging.getLogger(__name__)

class ConversationManagerBase:
    def __init__(
        self,
        persistence: AsyncPersistenceDriver,
        *,
        rules_engine: RulesEngine | None = None,
        wake_dispatcher: Callable[[str, str, WakeTrigger, Event], object | Awaitable[object]] | None = None,
        message_index_hook: Callable[[MessageRecord], Awaitable[None]] | None = None,
    ) -> None:
        self._persistence = persistence
        self._rules_engine = rules_engine
        self._wake_dispatcher = wake_dispatcher
        # Optional RAG indexing seam (Domain 09): invoked after a message is persisted.
        # Best-effort — never allowed to break ingestion. The hook itself decides whether
        # to do the work inline or offload it (so embedding latency stays off this path).
        self._message_index_hook = message_index_hook
        # Inline classifiers in programs need a model. Set when the agent runtime is built;
        # None means classify steps are skipped (and say so in the trace).
        self._classify: "ClassifyFn | None" = None
        # Moves a message at the provider when a program step says `move:`. Set at
        # bootstrap (it needs the mailbox drivers); None leaves the move to the next
        # agent run, as before.
        self._route: "RouteFn | None" = None

    def set_wake_dispatcher(
        self,
        wake_dispatcher: Callable[[str, str, WakeTrigger, Event], object | Awaitable[object]] | None,
    ) -> None:
        self._wake_dispatcher = wake_dispatcher

    def set_classifier(self, classify: "ClassifyFn | None") -> None:
        self._classify = classify

    def set_router(self, route: "RouteFn | None") -> None:
        self._route = route

    def set_message_index_hook(
        self,
        message_index_hook: Callable[[MessageRecord], Awaitable[None]] | None,
    ) -> None:
        self._message_index_hook = message_index_hook

    async def _run_message_index_hook(self, message: MessageRecord) -> None:
        """Fire the RAG index hook for a freshly-persisted message. Guarded: indexing
        failures must never break ingestion (mirrors the inline-image guard)."""
        if self._message_index_hook is None:
            return
        try:
            await self._message_index_hook(message)
        except Exception:  # noqa: BLE001 - indexing must never break ingestion
            logger.warning("message_index_hook failed for %s", message.message_id, exc_info=True)


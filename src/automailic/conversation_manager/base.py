"""Shared state and lifecycle for ConversationManager."""

from __future__ import annotations

from typing import Any

import asyncio
import logging

from automailic.domain import MessageRecord, utc_now
from automailic.message_digest import MessageDigest, digest_prompt, finalize_digest
from automailic.events import Event
from automailic.persistence.base import AsyncPersistenceDriver
from automailic.rules import ClassifyFn, RulesEngine
from collections.abc import Awaitable, Callable
from automailic.conversation_manager.models import WakeTrigger

# (tenant_id, mailbox_id, provider_message_id, folder) -> None; raises on failure.
# (tenant_id, mailbox_id, provider_message_id, folder) -> the message's new id, when known.
RouteFn = Callable[[str, str, str, str], Awaitable["str | None"]]
# (tenant_id, prompt) -> MessageDigest; see message_digest.py.
SummarizeFn = Callable[[str, str], Awaitable[MessageDigest]]
# Model calls for summaries in flight at once, across every mailbox.
MESSAGE_DIGEST_CONCURRENCY = 4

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
        # A program's `copy:` (same shape as RouteFn: copies, leaves the original) and
        # `later:` (automailic.delayed_actions.DelayedActionService). Set at bootstrap.
        self._copy: "RouteFn | None" = None
        self._mark: Any = None
        self._delayed_actions: Any = None
        # Writes a message's summary + brief with a model after ingest ("smart"
        # ingestion, message_digest.py). None leaves only the snippet ("dumb" ingestion).
        self._summarize: "SummarizeFn | None" = None

    def set_wake_dispatcher(
        self,
        wake_dispatcher: Callable[[str, str, WakeTrigger, Event], object | Awaitable[object]] | None,
    ) -> None:
        self._wake_dispatcher = wake_dispatcher

    def set_classifier(self, classify: "ClassifyFn | None") -> None:
        self._classify = classify

    def set_router(self, route: "RouteFn | None") -> None:
        self._route = route

    def set_copier(self, copy: "RouteFn | None") -> None:
        self._copy = copy

    def set_marker(self, mark: Any) -> None:
        """A program's `mark:`: ``await mark(tenant, mailbox, provider_id, {"read": True})``."""
        self._mark = mark

    def set_delayed_actions(self, service: Any) -> None:
        self._delayed_actions = service

    def set_summarizer(self, summarize: "SummarizeFn | None") -> None:
        self._summarize = summarize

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

    def _schedule_message_digest(self, message: MessageRecord) -> None:
        """Write the message's summary and brief in the background (when a model is
        configured), so ingest never waits on a model call. See ``_digest_message``."""
        if self._summarize is None or message.summary is not None:
            return
        tasks: set[asyncio.Task[None]] = self.__dict__.setdefault("_message_digests", set())
        task = asyncio.create_task(self._digest_message(message), name=f"digest:{message.message_id}")
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    def _digest_slots(self) -> asyncio.Semaphore:
        # One gate per event loop, as _mail_agent_slots does.
        loop = asyncio.get_running_loop()
        gate = self.__dict__.get("_digest_gate")
        if gate is None or gate[0] is not loop:
            gate = (loop, asyncio.Semaphore(MESSAGE_DIGEST_CONCURRENCY))
            self.__dict__["_digest_gate"] = gate
        return gate[1]

    async def _digest_message(self, message: MessageRecord) -> MessageRecord | None:
        """Ask the model for a summary and brief, store them on the message and re-index
        it. Best-effort: a failure leaves the snippet as the only preview."""
        summarize = self._summarize
        if summarize is None:
            return None
        content = message.unique_body or message.snippet or ""
        prompt = digest_prompt(subject=message.subject, from_address=message.from_address, content=content)
        try:
            async with self._digest_slots():
                digest = await summarize(message.tenant_id, prompt)
            summary, brief = finalize_digest(digest, content=content)
            if summary is None and brief is None:
                return None
            # Re-read so a change made while the model was answering (a move, new tags)
            # is kept rather than overwritten.
            current = await self._persistence.get_message(message.tenant_id, message.message_id)
            updated = await self._persistence.upsert_message(
                current.model_copy(update={"summary": summary, "brief": brief, "updated_at": utc_now()})
            )
        except Exception:  # noqa: BLE001 - previews are best-effort; ingest already succeeded
            logger.warning("message digest failed for %s", message.message_id, exc_info=True)
            return None
        await self._run_message_index_hook(updated)
        return updated

    async def drain_message_digests(self) -> None:
        """Wait for every background summary/brief started on this event loop."""
        loop = asyncio.get_running_loop()
        tasks: set[asyncio.Task[None]] = self.__dict__.setdefault("_message_digests", set())
        while True:
            pending = [task for task in tasks if not task.done() and task.get_loop() is loop]
            if not pending:
                return
            await asyncio.gather(*pending, return_exceptions=True)


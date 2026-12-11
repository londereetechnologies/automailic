"""EventsMixin for ConversationManager."""

from __future__ import annotations

import asyncio

import logging
import os
from typing import Any
from collections.abc import Awaitable, Callable

from automailic.domain import utc_now, ConversationRecord
from automailic.events import ApprovalExpiredPayload, ApprovalRequestedPayload, AutomationStartRequestedPayload, ConversationViewedPayload, EmailReceivedPayload, Event, EventSource, EventType, create_event, get_event_bus
from datetime import datetime
from automailic.persistence.base import PersistenceNotFoundError
from automailic.conversation_manager.models import MailSummaryFields
from automailic.conversation_locks import conversation_write_lock

logger = logging.getLogger(__name__)

# How many agent turns woken by arriving mail may run at once. Each is a full model turn
# (often minutes, with tool calls), so a burst of mail, or the backlog after downtime, must
# not start dozens together: the rest wait for a free slot. A person's own chat never waits
# on this.
MAIL_AGENT_CONCURRENCY_ENV = "AUTOMAILIC_MAIL_AGENT_CONCURRENCY"
DEFAULT_MAIL_AGENT_CONCURRENCY = 3


def mail_agent_concurrency() -> int:
    raw = os.environ.get(MAIL_AGENT_CONCURRENCY_ENV, "").strip()
    if not raw:
        return DEFAULT_MAIL_AGENT_CONCURRENCY
    try:
        return max(1, int(raw))
    except ValueError:
        return DEFAULT_MAIL_AGENT_CONCURRENCY


def _message_key(message_id: object) -> str:
    """A Message-ID as threading stores it (no angle brackets, lower case). The mail API
    records a move with the provider's raw header value, so compare on this."""
    return str(message_id or "").strip().strip("<>").strip().lower()


class EventsMixin:
    async def append_event(
        self,
        tenant_id: str,
        conversation_id: str,
        event: Event,
        *,
        dispatch_wake: bool = True,
        background_wake: bool = False,
    ) -> Event:
        """Store ``event`` and, with ``dispatch_wake``, run the agent turn it wakes. That turn is
        awaited here unless ``background_wake``: then it runs as a task and this returns as
        soon as the event is stored (an HTTP caller must not hold its request open, or its
        page's controls, for a whole turn)."""
        stored_event = await self._persistence.append_event(tenant_id, conversation_id, event)
        # Notify in-process SSE subscribers immediately after persistence (T02.1).
        get_event_bus().publish(stored_event)
        async with conversation_write_lock(tenant_id, conversation_id):
            conversation = await self._persistence.get_conversation(tenant_id, conversation_id)
            conversation_update = self._conversation_update_for_event(conversation, stored_event)
            if conversation_update is not None:
                conversation = await self._persistence.upsert_conversation(conversation_update)
        if stored_event.type == EventType.EMAIL_MOVED:
            await self._record_moved_message_folder(tenant_id, conversation_id, stored_event)
        if dispatch_wake and self._should_wake(conversation, stored_event):
            if background_wake:
                self._spawn_background_wake(tenant_id, conversation.id, stored_event)
            else:
                await self._dispatch_wake(tenant_id, conversation.id, self._wake_trigger_for_event(stored_event), stored_event)
        return stored_event

    async def _record_moved_message_folder(self, tenant_id: str, conversation_id: str, event: Event) -> None:
        """Keep the moved message's record in step with every move (a program's ``move:`` at
        arrival, the ``email.move`` tool, the mail API): the rules runtime reads its folder for
        ``folder:`` conditions, and a provider's own folder name wins over ``folder`` when both are
        set. Best-effort: the move itself already happened."""
        data = event.payload.model_dump(mode="json")
        to_folder = str(data.get("to_folder") or "").strip()
        key = _message_key(data.get("message_id"))
        if not to_folder or not key:
            return
        try:
            for message in await self._persistence.list_messages_by_conversation(tenant_id, conversation_id):
                if _message_key(message.message_id) != key:
                    continue
                metadata = dict(message.metadata or {})
                metadata["folder"] = to_folder
                if "folder_name" in metadata:
                    metadata["folder_name"] = to_folder
                if metadata != (message.metadata or {}):
                    await self._persistence.upsert_message(message.model_copy(update={"metadata": metadata}))
                return
        except Exception:  # noqa: BLE001
            logger.warning("could not record the new folder of %s", key, exc_info=True)

    async def record_conversation_view(
        self,
        tenant_id: str,
        conversation_id: str,
        *,
        viewed_by: str,
        host: str | None = None,
    ) -> Event:
        # A view only means something when there is new content since the last view.
        # If the newest event is already this viewer's view, appending another adds no
        # information (last_viewed_at is derived from the newest view event) and, worse,
        # bumps the client's event count so it POSTs /view again — an unbounded loop that
        # filled the event table with tens of thousands of view rows.
        total = await self._persistence.count_events(tenant_id, conversation_id)
        if total:
            latest = await self._persistence.list_events(
                tenant_id, conversation_id, after_sequence=max(total - 1, 0)
            )
            if latest and latest[-1].type == EventType.CONVERSATION_VIEWED:
                previous = latest[-1]
                if previous.source.identity == viewed_by:
                    return previous
        return await self.append_event(
            tenant_id,
            conversation_id,
            create_event(
                conversation_id,
                EventType.CONVERSATION_VIEWED,
                EventSource(kind="user", identity=viewed_by),
                ConversationViewedPayload(viewed_by=viewed_by, host=host),
            ),
            dispatch_wake=True,
        )

    async def request_automation_start(
        self,
        tenant_id: str,
        conversation_id: str,
        *,
        requested_by: str,
        trigger: str = "button",
        reason: str | None = None,
        background_wake: bool = False,
    ) -> Event:
        """Record a start request. With ``background_wake`` the agent run is scheduled
        as a task instead of awaited inline — an HTTP caller (the New Chat button) gets
        its response immediately and watches the run over the event stream, instead of
        the button staying disabled for the whole first model turn."""
        if background_wake:
            event = await self._append_start_event(
                tenant_id, conversation_id, requested_by=requested_by, trigger=trigger, reason=reason, dispatch_wake=False
            )
            conversation = await self._persistence.get_conversation(tenant_id, conversation_id)
            if self._should_wake(conversation, event):
                self._spawn_background_wake(tenant_id, conversation_id, event)
            return event
        return await self._append_start_event(
            tenant_id, conversation_id, requested_by=requested_by, trigger=trigger, reason=reason, dispatch_wake=True
        )

    def _spawn_background_wake(
        self,
        tenant_id: str,
        conversation_id: str,
        event: Event,
        *,
        limited: bool = False,
        then: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        """Run the agent turn ``event`` wakes as a task, so the caller moves on at once and
        turns in different conversations run side by side (one conversation's turns still
        take its lock in order). ``limited`` turns, the ones arriving mail wakes, share
        ``mail_agent_concurrency()`` slots. ``then`` runs after the turn, even a failed one."""
        tasks: set[asyncio.Task[None]] = self.__dict__.setdefault("_background_wakes", set())
        task = asyncio.create_task(
            self._run_background_wake(tenant_id, conversation_id, event, limited=limited, then=then),
            name=f"wake:{conversation_id}",
        )
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    async def _run_background_wake(
        self,
        tenant_id: str,
        conversation_id: str,
        event: Event,
        *,
        limited: bool,
        then: Callable[[], Awaitable[None]] | None,
    ) -> None:
        trigger = self._wake_trigger_for_event(event)
        try:
            if limited:
                async with self._mail_agent_slots():
                    await self._dispatch_wake(tenant_id, conversation_id, trigger, event)
            else:
                await self._dispatch_wake(tenant_id, conversation_id, trigger, event)
        except Exception:  # noqa: BLE001 - a background turn has no caller to raise to
            logger.exception("agent turn for %s/%s failed", tenant_id, conversation_id)
        if then is not None:
            try:
                await then()
            except Exception:  # noqa: BLE001
                logger.exception("follow-up to the agent turn for %s/%s failed", tenant_id, conversation_id)

    def _mail_agent_slots(self) -> asyncio.Semaphore:
        # One gate per event loop: a semaphore can't be shared across loops (tests run many).
        loop = asyncio.get_running_loop()
        gate = self.__dict__.get("_mail_agent_gate")
        if gate is None or gate[0] is not loop:
            gate = (loop, asyncio.Semaphore(mail_agent_concurrency()))
            self.__dict__["_mail_agent_gate"] = gate
        return gate[1]

    async def drain_background_wakes(self) -> None:
        """Wait for every background agent turn started on this event loop, including the
        turns those turns queue up."""
        loop = asyncio.get_running_loop()
        tasks: set[asyncio.Task[None]] = self.__dict__.setdefault("_background_wakes", set())
        while True:
            pending = [task for task in tasks if not task.done() and task.get_loop() is loop]
            if not pending:
                return
            await asyncio.gather(*pending, return_exceptions=True)

    async def _append_start_event(
        self,
        tenant_id: str,
        conversation_id: str,
        *,
        requested_by: str,
        trigger: str,
        reason: str | None,
        dispatch_wake: bool,
    ) -> Event:
        return await self.append_event(
            tenant_id,
            conversation_id,
            create_event(
                conversation_id,
                EventType.AUTOMATION_START_REQUESTED,
                EventSource(kind="user", identity=requested_by),
                AutomationStartRequestedPayload(
                    requested_by=requested_by,
                    trigger=trigger,
                    reason=reason,
                ),
            ),
            dispatch_wake=dispatch_wake,
        )

    async def get_events(
        self,
        tenant_id: str,
        conversation_id: str,
        *,
        since_sequence: int | None = None,
        limit: int | None = None,
        type_filter: list[EventType] | None = None,
    ) -> list[Event]:
        return await self._persistence.list_events(
            tenant_id,
            conversation_id,
            after_sequence=since_sequence,
            types=type_filter,
            limit=limit,
        )

    async def get_latest_events(self, tenant_id: str, conversation_id: str, count: int) -> list[Event]:
        events = await self.get_events(tenant_id, conversation_id)
        return events[-count:]

    async def get_conversation_folder(self, tenant_id: str, conversation_id: str) -> str | None:
        """Primary folder for grouping (mail only): where the thread's newest received message
        is now (see ``_thread_folder``)."""
        events = await self.get_events(
            tenant_id, conversation_id, type_filter=[EventType.EMAIL_RECEIVED, EventType.EMAIL_MOVED]
        )
        return self._thread_folder(events)

    async def get_mail_summary_fields(
        self, tenant_id: str, conversation_id: str
    ) -> MailSummaryFields:
        """Derive WS2/§2 thread-grouping fields (folder/flags/snippet/etc.) from the event stream.

        unread_count derivation: count `email.received` events whose timestamp is after the
        most recent `system.conversation_viewed` event (or all of them if never viewed).
        flagged/important are taken from the `flags` dict of the latest email.received event.
        folder follows the newest received message through later `email.moved` events.
        """
        events = await self.get_events(tenant_id, conversation_id)
        last_viewed_at: datetime | None = None
        email_events: list[Event] = []
        agent_events: list[Event] = []
        # The most recent turn-taking activity (inbound mail / agent reply / operator
        # chat), tracked in stream order so the last one wins.
        last_turn: str | None = None
        for event in events:
            if event.type == EventType.CONVERSATION_VIEWED:
                last_viewed_at = event.timestamp
            elif event.type == EventType.EMAIL_RECEIVED:
                email_events.append(event)
                last_turn = "mail"
            elif event.type == EventType.AGENT_RESPONSE:
                agent_events.append(event)
                last_turn = "agent"
            elif event.type == EventType.USER_CHAT:
                last_turn = "user"

        if last_viewed_at is None:
            unread_count = len(email_events)
            agent_unread = len(agent_events)
        else:
            unread_count = sum(1 for event in email_events if event.timestamp > last_viewed_at)
            agent_unread = sum(1 for event in agent_events if event.timestamp > last_viewed_at)

        latest_payload = self._payload_of(email_events[-1]) if email_events else None
        folder = self._thread_folder(events)
        flags = latest_payload.flags if latest_payload is not None else {}
        snippet = latest_payload.snippet if latest_payload is not None else None
        # Event payloads are immutable, so the summary written after ingest lives on the
        # stored message, not the email.received event.
        latest_record = None
        if latest_payload is not None:
            try:
                latest_record = await self._persistence.get_message(tenant_id, latest_payload.message_id)
            except PersistenceNotFoundError:
                latest_record = None
        primary_participant = (
            latest_payload.from_name or latest_payload.from_address if latest_payload is not None else None
        )
        return MailSummaryFields(
            folder=folder,
            message_count=len(email_events),
            unread_count=unread_count,
            agent_unread=agent_unread,
            flagged=bool(flags.get("flagged", False)),
            important=bool(flags.get("important", False)),
            primary_participant=primary_participant,
            snippet=snippet,
            summary=latest_record.summary if latest_record is not None else None,
            brief=latest_record.brief if latest_record is not None else None,
            last_turn=last_turn,
        )

    async def attach_message_previews(self, tenant_id: str, events: list[dict[str, Any]]) -> None:
        """Add the stored message's model-written ``summary``/``brief`` to each dumped
        ``email.received`` event. The event is immutable and predates them (they are
        written after ingest, see message_digest.py), so they are joined in on read."""
        for event in events:
            if event.get("type") != EventType.EMAIL_RECEIVED.value:
                continue
            payload = event.get("payload")
            message_id = payload.get("message_id") if isinstance(payload, dict) else None
            if not message_id:
                continue
            try:
                record = await self._persistence.get_message(tenant_id, message_id)
            except PersistenceNotFoundError:
                continue
            payload["summary"] = record.summary
            payload["brief"] = record.brief

    def _payload_of(self, event: Event) -> EmailReceivedPayload:
        return EmailReceivedPayload.model_validate(event.payload.model_dump(mode="json"))

    def _thread_folder(self, events: list[Event]) -> str | None:
        """Where the thread's newest received message is now: the folder it arrived in (the
        first label of its ``email.received``) until an ``email.moved`` for that message says
        otherwise. Every move records one — a program's ``move:`` at arrival, the ``email.move``
        tool, the mail API's move — so the summary follows all of them. Moving an older message
        of the thread doesn't change it; a newer message arriving does."""
        folder: str | None = None
        newest: str | None = None
        for event in events:
            if event.type not in (EventType.EMAIL_RECEIVED, EventType.EMAIL_MOVED):
                continue
            data = event.payload.model_dump(mode="json")
            if event.type == EventType.EMAIL_RECEIVED:
                newest = _message_key(data.get("message_id"))
                labels = data.get("labels") or []
                folder = str(labels[0]) if labels else None
            elif newest and data.get("to_folder") and _message_key(data.get("message_id")) == newest:
                folder = str(data["to_folder"])
        return folder

    async def get_pending_approvals(self, tenant_id: str, conversation_id: str) -> list[Event]:
        pending: dict[str, Event] = {}
        for event in await self.get_events(tenant_id, conversation_id):
            if event.type == EventType.APPROVAL_REQUESTED:
                payload = ApprovalRequestedPayload.model_validate(event.payload.model_dump(mode="json"))
                pending[payload.request_id] = event
            elif event.type in {
                EventType.APPROVAL_GRANTED,
                EventType.APPROVAL_DENIED,
                EventType.APPROVAL_MODIFIED,
                EventType.APPROVAL_EXPIRED,
            }:
                request_id = self._approval_request_id(event)
                pending.pop(request_id, None)
        return list(pending.values())

    async def expire_approvals_for_draft(
        self, tenant_id: str, conversation_id: str, draft_id: str, *, reason: str
    ) -> list[str]:
        """Resolve (expire) every pending approval whose target is ``draft_id``.

        Called when the user sends or discards a draft by hand: the agent's pending
        "send this draft?" card is then stale, and approving it later re-sent the same
        email (seen live 2026-09-14). Returns the expired request ids.
        """
        expired: list[str] = []
        for event in await self.get_pending_approvals(tenant_id, conversation_id):
            payload = ApprovalRequestedPayload.model_validate(event.payload.model_dump(mode="json"))
            if payload.target_draft_id != draft_id:
                continue
            await self.append_event(
                tenant_id,
                conversation_id,
                create_event(
                    conversation_id,
                    EventType.APPROVAL_EXPIRED,
                    EventSource(kind="system", identity="drafts"),
                    ApprovalExpiredPayload(request_id=payload.request_id, expired_at=utc_now(), fallback_action=reason),
                ),
                dispatch_wake=False,
            )
            expired.append(payload.request_id)
        return expired

    async def get_pending_approvals_all(self, tenant_id: str) -> list[tuple[ConversationRecord, Event]]:
        rows: list[tuple[ConversationRecord, Event]] = []
        for conversation in await self._persistence.list_conversations(tenant_id):
            for event in await self.get_pending_approvals(tenant_id, conversation.id):
                rows.append((conversation, event))
        return rows


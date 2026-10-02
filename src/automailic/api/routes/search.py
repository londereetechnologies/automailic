"""HTTP routes for the search surface (split out of api/app.py)."""

from __future__ import annotations

import logging
import asyncio

from automailic.api._constants import SYSTEM_MAILBOX_ID
from automailic.api.visibility import WS_FORBIDDEN, WS_NOT_FOUND, ConversationVisibility, attach_websocket_session  # Domain 14
from automailic.api.models import SearchApproveRequest, SearchChatRequest, SearchCreateRequest, SearchRequeryRequest
from automailic.domain import AutomationMode, ConversationRecord, ConversationState, SEARCH_CONVERSATION_TYPE, SEARCH_TOOL_ACTIVATION_GLOB
from automailic.events import ApprovalDeniedPayload, ApprovalGrantedPayload, ConversationCreatedPayload, EventSource, EventType, SystemNotePayload, create_event, create_user_chat_event, generate_event_id
from automailic.persistence.base import PersistenceNotFoundError
from automailic.tool_framework import ToolExecutionContext
from fastapi import HTTPException, Header, Query, Request, WebSocket, WebSocketDisconnect

logger = logging.getLogger(__name__)


def register(app, deps):
    # Domain 14 — a search conversation is a tenant-level (__system__) conversation owned by
    # whoever started it; see automailic/api/visibility.py for the rule and the 403 convention.
    visibility = ConversationVisibility(deps)

    @app.post("/api/search")
    async def create_search(
        payload: SearchCreateRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        """US-AIS-F10: create an ephemeral search conversation, seed the origin folder/
        chat as a system note for prompt grounding, append the user's query, wake the
        agent. The conversation lives on `__system__` and is excluded from both listings.
        """
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        mailbox = await deps.async_persistence.get_mailbox(resolved_tenant_id, SYSTEM_MAILBOX_ID)
        conversation_id = generate_event_id()
        message_id = generate_event_id()
        conversation = ConversationRecord(
            id=conversation_id,
            tenant_id=resolved_tenant_id,
            mailbox_id=mailbox.id,
            state=ConversationState.ACTIVE,
            automation_mode=AutomationMode.ASSISTED,
            root_message_id=message_id,
            subject=payload.text[:120] or "Inbox search",
            participants=[],
            labels=[],
            # Auto-activate the (skill-gated) Search tool bundle for this conversation so
            # search.query/search.reveal are unlocked (US-AIS-F05). agent_runtime further
            # narrows the loaded tools to exactly the search bundle.
            active_tools=[SEARCH_TOOL_ACTIVATION_GLOB],
            metadata={
                "conversation_type": SEARCH_CONVERSATION_TYPE,
                # Persist the origin on the conversation (not just as a prompt note) so the
                # tool layer can populate ctx.metadata["search_origin"] and `scope_to_origin`
                # actually narrows to the folder the user came from (US-AIS-11).
                "search_origin": {
                    "origin_folder": payload.origin_folder,
                    "origin_mailbox_id": payload.origin_mailbox_id,
                    "origin_conversation_id": payload.origin_conversation_id,
                },
                # Owner stamp: only its creator (or an org_admin) may see this search.
                **visibility.owner_metadata(request, mailbox),
            },
        )
        await deps.async_persistence.upsert_conversation(conversation)
        creation_event = create_event(
            conversation_id,
            EventType.CONVERSATION_CREATED,
            EventSource(kind="system", identity="api.create-search"),
            ConversationCreatedPayload(
                conversation_type=SEARCH_CONVERSATION_TYPE,
                initial_message_id=message_id,
                mailbox_id=mailbox.id,
                automation_mode=conversation.automation_mode,
            ),
        )
        await deps.runtime.conversation_manager.append_event(
            resolved_tenant_id, conversation_id, creation_event, dispatch_wake=False
        )
        # Seed origin context (US-AIS-11): a system note the prompt assembler replays so
        # the agent can state "the user was viewing folder X" and scope to it.
        origin_bits = []
        if payload.origin_folder:
            origin_bits.append(f"folder '{payload.origin_folder}'")
        if payload.origin_mailbox_id:
            origin_bits.append(f"mailbox '{payload.origin_mailbox_id}'")
        if payload.origin_conversation_id:
            origin_bits.append(f"conversation '{payload.origin_conversation_id}'")
        origin_text = (
            "Before searching, the user was viewing " + ", ".join(origin_bits) + "."
            if origin_bits
            else "The user started this search from no specific folder."
        )
        await deps.runtime.conversation_manager.append_event(
            resolved_tenant_id,
            conversation_id,
            create_event(
                conversation_id,
                EventType.SYSTEM_NOTE,
                EventSource(kind="system", identity="api.create-search"),
                SystemNotePayload(category="search_origin", message=origin_text),
            ),
            dispatch_wake=False,
        )
        # The user's natural-language query — wakes the search agent (US-AIS-02).
        await deps.runtime.conversation_manager.append_event(
            resolved_tenant_id,
            conversation_id,
            create_user_chat_event(conversation_id, deps._actor_id(request, mailbox), payload.text),
            dispatch_wake=True,
        )
        return {"conversation": await deps.summarize_conversation(conversation)}

    @app.get("/api/search/{conversation_id}/events")
    async def get_search_events(
        conversation_id: str,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
        since_sequence: int | None = Query(default=None, ge=1),
        limit: int | None = Query(default=None, ge=1, le=500),
        type_filter: list[str] | None = Query(default=None),
    ) -> dict[str, object]:
        """US-AIS-F11: event history, reusing the conversation event store."""
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        conversation = await deps._get_search_conversation(resolved_tenant_id, conversation_id)
        await visibility.require_visible(request, resolved_tenant_id, conversation=conversation)
        events = await deps.runtime.conversation_manager.get_events(
            resolved_tenant_id,
            conversation_id,
            since_sequence=since_sequence,
            limit=limit,
            type_filter=deps.parse_event_types(type_filter),
        )
        return {"events": [event.model_dump(mode="json") for event in events]}

    @app.websocket("/api/search/{conversation_id}/stream")
    async def stream_search_events(websocket: WebSocket, conversation_id: str) -> None:
        """US-AIS-F11: live event stream. Polls the conversation event store and pushes
        new events (the codebase delivers live updates by event-sequence polling; this
        wraps that over a socket so the search panel streams)."""
        # Sockets skip the HTTP session middleware, so authenticate here: the session then
        # pins the tenant and the owner-only visibility below applies (Domain 14).
        refused = await attach_websocket_session(
            websocket, deps.app_session_service, require_session=deps.resolved_settings.require_session
        )
        if refused is not None:
            await websocket.close(code=refused)
            return
        resolved_tenant_id = await deps.get_tenant_id(websocket, websocket.headers.get("X-Tenant-Id"))
        try:
            conversation = await deps._get_search_conversation(resolved_tenant_id, conversation_id)
        except (HTTPException, PersistenceNotFoundError):
            await websocket.close(code=WS_NOT_FOUND)
            return
        try:
            await visibility.require_visible(websocket, resolved_tenant_id, conversation=conversation)
        except HTTPException:
            await websocket.close(code=WS_FORBIDDEN)
            return
        await websocket.accept()
        cursor: int | None = None
        try:
            while True:
                events = await deps.runtime.conversation_manager.get_events(
                    resolved_tenant_id, conversation_id, since_sequence=cursor
                )
                for event in events:
                    if event.sequence is not None:
                        cursor = event.sequence
                    await websocket.send_json(event.model_dump(mode="json"))
                await asyncio.sleep(0.5)
        except WebSocketDisconnect:
            return

    @app.post("/api/search/{conversation_id}/chat")
    async def post_search_chat(
        conversation_id: str,
        payload: SearchChatRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        """US-AIS-F11: a follow-up message that wakes the search agent for refinement."""
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        conversation = await deps._get_search_conversation(resolved_tenant_id, conversation_id)
        await visibility.require_actionable(request, resolved_tenant_id, conversation=conversation)
        user_id = await deps._conversation_actor_id(request, resolved_tenant_id, conversation.mailbox_id)
        event = await deps.runtime.conversation_manager.append_event(
            resolved_tenant_id,
            conversation_id,
            create_user_chat_event(conversation_id, user_id, payload.text),
            dispatch_wake=True,
            background_wake=True,  # the refinement streams in; don't hold the request for the turn
        )
        return {"event": event.model_dump(mode="json")}

    @app.post("/api/search/{conversation_id}/requery")
    async def requery_search(
        conversation_id: str,
        payload: SearchRequeryRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        """US-OTQ-F01: re-evaluate an operator task queue's membership by replaying a
        captured `search.query` filter — **agent-less**. Calls `SearchService.query`
        directly (the identical code path the agent uses), so an approved/aged-out row
        drops on the next navigation without an LLM turn. Read-only."""
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        conversation = await deps._get_search_conversation(resolved_tenant_id, conversation_id)
        await visibility.require_visible(request, resolved_tenant_id, conversation=conversation)
        # The replayed filter is caller-supplied; SearchService.query confines it to what this
        # search conversation's owner may see (Domain 14, automailic/visibility.py).
        ctx = ToolExecutionContext(
            conversation_id=conversation_id,
            run_id=generate_event_id(),
            tenant_id=resolved_tenant_id,
            tool_name="search.query",
            persistence=deps.async_persistence,
            # Carry the origin so a replayed `scope_to_origin` filter still resolves
            # (the echoed filter normally bakes origin into folders, but be robust).
            metadata={"search_origin": dict(conversation.metadata.get("search_origin", {}))},
        )
        return await deps.runtime.search_service.query(dict(payload.filter), ctx)

    @app.post("/api/search/{conversation_id}/approve")
    async def approve_search_action(
        conversation_id: str,
        payload: SearchApproveRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        """US-AIS-F11: approve/deny a `search.reveal` (or any) gated tool call, reusing
        the standard approval gate (docs/agentic-search.md D4)."""
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        conversation = await deps._get_search_conversation(resolved_tenant_id, conversation_id)
        await visibility.require_actionable(request, resolved_tenant_id, conversation=conversation)
        mailbox = await deps.async_persistence.get_mailbox(resolved_tenant_id, conversation.mailbox_id)
        request_payload = await deps.ensure_pending_request(
            resolved_tenant_id, conversation_id, payload.approval_request_id
        )
        await deps.enforce_approval_permission(resolved_tenant_id, deps._actor_id(request, mailbox), request_payload)
        if payload.decision == "approve":
            event = create_event(
                conversation_id,
                EventType.APPROVAL_GRANTED,
                EventSource(kind="user", identity=deps._actor_id(request, mailbox)),
                ApprovalGrantedPayload(
                    request_id=payload.approval_request_id,
                    granted_by=deps._actor_id(request, mailbox),
                    comment=payload.comment,
                ),
            )
        elif payload.decision == "deny":
            event = create_event(
                conversation_id,
                EventType.APPROVAL_DENIED,
                EventSource(kind="user", identity=deps._actor_id(request, mailbox)),
                ApprovalDeniedPayload(
                    request_id=payload.approval_request_id,
                    denied_by=deps._actor_id(request, mailbox),
                    reason=payload.reason,
                ),
            )
        else:
            raise HTTPException(status_code=422, detail="decision must be 'approve' or 'deny'")
        stored_event = await deps.runtime.conversation_manager.append_event(
            resolved_tenant_id, conversation_id, event, dispatch_wake=True
        )
        return {"event": stored_event.model_dump(mode="json")}

    @app.delete("/api/search/{conversation_id}")
    async def delete_search(
        conversation_id: str,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        """US-AIS-F12: dismiss — delete the ephemeral conversation. No history retained."""
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        conversation = await deps._get_search_conversation(resolved_tenant_id, conversation_id)
        await visibility.require_actionable(request, resolved_tenant_id, conversation=conversation)
        deleted = await deps.async_persistence.delete_conversation(resolved_tenant_id, conversation_id)
        return {"deleted": deleted}

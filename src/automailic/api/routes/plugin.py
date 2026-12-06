"""HTTP routes for the plugin surface (split out of api/app.py)."""

from __future__ import annotations

import logging

from automailic.api.models import ConversationApprovalRequest, ConversationChatRequest, ConversationDenyRequest, ConversationModeRequest, ConversationStartRequest, ConversationViewRequest, PluginQuickActionRequest
from automailic.events import ApprovalDeniedPayload, ApprovalGrantedPayload, ApprovalModifiedPayload, EventSource, EventType, ModeChangedPayload, create_event, create_user_chat_event
from automailic.plugin_api import PluginAuthMethod, PluginContextCreateRequest, PluginSessionCreateRequest
from fastapi import Header, Query, Request

logger = logging.getLogger(__name__)


def register(app, deps):
    @app.get("/api/plugin/info")
    def plugin_info() -> dict[str, object]:
        return deps.plugin_service.get_info().model_dump(mode="json")

    @app.get("/api/plugin/auth/start")
    def plugin_auth_start(provider: str = Query(...)) -> dict[str, object]:
        info = deps.plugin_service.get_info().model_dump(mode="json")
        provider_methods = info["authentication_methods"].get(provider, [PluginAuthMethod.TOKEN_EXCHANGE])
        suggested_urls = {
            "microsoft": "https://login.microsoftonline.com/common/oauth2/v2.0/authorize",
            "google": "https://accounts.google.com/o/oauth2/v2/auth",
        }
        return {
            "provider": provider,
            "recommended_auth_methods": provider_methods,
            "authorization_url": suggested_urls.get(provider),
            "token_exchange_endpoint": "/api/plugin/session",
        }

    @app.post("/api/plugin/session")
    async def create_plugin_session(payload: PluginSessionCreateRequest, request: Request) -> dict[str, object]:
        # Only the trusted local host (no session enforcement) may mint a plugin session
        # without proving the identity to the provider — there every route is already open.
        require_verified = bool(request.app.state.settings.require_session)
        return await deps.plugin_service.create_session(payload, require_verified_identity=require_verified)

    @app.get("/api/plugin/session/validate")
    async def validate_plugin_session(
        authorization: str | None = Header(default=None, alias="Authorization"),
        plugin_session_token: str | None = Header(default=None, alias="X-Plugin-Session"),
    ) -> dict[str, object]:
        session = await deps.get_plugin_session(authorization, plugin_session_token)
        return {"valid": True, "session": deps.plugin_service._session_summary(session)}

    @app.get("/api/plugin/context")
    async def get_plugin_context(
        message_id: str | None = Query(default=None),
        provider: str | None = Query(default=None),
        internet_message_id: str | None = Query(default=None, alias="internetMessageId"),
        mailbox_id: str | None = Query(default=None, alias="mailboxId"),
        authorization: str | None = Header(default=None, alias="Authorization"),
        plugin_session_token: str | None = Header(default=None, alias="X-Plugin-Session"),
    ) -> dict[str, object]:
        session = await deps.get_plugin_session(authorization, plugin_session_token)
        return await deps.plugin_service.resolve_context(
            session,
            message_id=message_id,
            provider=provider,
            internet_message_id=internet_message_id,
            mailbox_id=mailbox_id,
        )

    @app.post("/api/plugin/context/create")
    async def create_plugin_context(
        payload: PluginContextCreateRequest,
        authorization: str | None = Header(default=None, alias="Authorization"),
        plugin_session_token: str | None = Header(default=None, alias="X-Plugin-Session"),
    ) -> dict[str, object]:
        session = await deps.get_plugin_session(authorization, plugin_session_token)
        return await deps.plugin_service.create_context(session, payload)

    @app.get("/api/plugin/badge")
    async def get_plugin_badge(
        authorization: str | None = Header(default=None, alias="Authorization"),
        plugin_session_token: str | None = Header(default=None, alias="X-Plugin-Session"),
    ) -> dict[str, object]:
        session = await deps.get_plugin_session(authorization, plugin_session_token)
        return await deps.plugin_service.get_badge(session)

    @app.get("/api/plugin/recent")
    async def get_plugin_recent(
        mailbox_id: str | None = Query(default=None, alias="mailboxId"),
        limit: int = Query(default=10, ge=1, le=100),
        authorization: str | None = Header(default=None, alias="Authorization"),
        plugin_session_token: str | None = Header(default=None, alias="X-Plugin-Session"),
    ) -> dict[str, object]:
        session = await deps.get_plugin_session(authorization, plugin_session_token)
        return {"conversations": await deps.plugin_service.get_recent_conversations(session, mailbox_id=mailbox_id, limit=limit)}

    @app.get("/api/plugin/conversations/{conversation_id}")
    async def get_plugin_conversation(
        conversation_id: str,
        authorization: str | None = Header(default=None, alias="Authorization"),
        plugin_session_token: str | None = Header(default=None, alias="X-Plugin-Session"),
    ) -> dict[str, object]:
        session = await deps.get_plugin_session(authorization, plugin_session_token)
        conversation = await deps.plugin_service.get_conversation(session, conversation_id)
        return await deps.summarize_conversation(conversation)

    @app.get("/api/plugin/conversations/{conversation_id}/events")
    async def get_plugin_conversation_events(
        conversation_id: str,
        since_sequence: int | None = Query(default=None, ge=1),
        limit: int | None = Query(default=None, ge=1, le=500),
        authorization: str | None = Header(default=None, alias="Authorization"),
        plugin_session_token: str | None = Header(default=None, alias="X-Plugin-Session"),
    ) -> dict[str, object]:
        session = await deps.get_plugin_session(authorization, plugin_session_token)
        return {
            "events": await deps.plugin_service.list_events(
                session,
                conversation_id,
                since_sequence=since_sequence,
                limit=limit,
            )
        }

    @app.get("/api/plugin/conversations/{conversation_id}/files/content")
    async def get_plugin_conversation_file(
        conversation_id: str,
        ref: str = Query(..., description="VFS path, e.g. /workspace/quote.pdf"),
        version: int | None = Query(default=None, ge=1),
        disposition: str = Query(default="attachment", pattern="^(attachment|inline)$"),
        authorization: str | None = Header(default=None, alias="Authorization"),
        plugin_session_token: str | None = Header(default=None, alias="X-Plugin-Session"),
    ):
        """Plugin twin of ``GET /api/conversations/{id}/files/content``. Authenticated by the
        plugin session HEADER only (the panel fetches the bytes and opens a blob), so the
        session token never appears in a URL. Same inline/nosniff/CSP rules."""
        from automailic.api._helpers import file_response  # noqa: PLC0415

        session = await deps.get_plugin_session(authorization, plugin_session_token)
        await deps.plugin_service.get_conversation(session, conversation_id)
        resolved = await deps.runtime.vfs.resolve_file(session.tenant_id, conversation_id, ref, version=version)
        return file_response(
            resolved.data, filename=resolved.filename, mime_type=resolved.mime_type, disposition=disposition
        )

    @app.post("/api/plugin/conversations/{conversation_id}/chat")
    async def post_plugin_conversation_chat(
        conversation_id: str,
        payload: ConversationChatRequest,
        authorization: str | None = Header(default=None, alias="Authorization"),
        plugin_session_token: str | None = Header(default=None, alias="X-Plugin-Session"),
    ) -> dict[str, object]:
        session = await deps.get_plugin_session(authorization, plugin_session_token)
        conversation = await deps.plugin_service.get_conversation(session, conversation_id)
        event = await deps.runtime.conversation_manager.append_event(
            session.tenant_id,
            conversation_id,
            create_user_chat_event(
                conversation_id,
                session.user_id,
                payload.text,
                quick_action=payload.quick_action,
                client_message_id=payload.client_message_id,
            ),
            dispatch_wake=True,
            background_wake=True,  # the reply streams in; don't hold the request for the turn
        )
        return {"conversation": await deps.summarize_conversation(conversation), "event": event.model_dump(mode="json")}

    @app.post("/api/plugin/conversations/{conversation_id}/start")
    async def start_plugin_conversation_automation(
        conversation_id: str,
        payload: ConversationStartRequest,
        authorization: str | None = Header(default=None, alias="Authorization"),
        plugin_session_token: str | None = Header(default=None, alias="X-Plugin-Session"),
    ) -> dict[str, object]:
        session = await deps.get_plugin_session(authorization, plugin_session_token)
        conversation = await deps.plugin_service.get_conversation(session, conversation_id)
        event = await deps.runtime.conversation_manager.request_automation_start(
            session.tenant_id,
            conversation_id,
            requested_by=session.user_id,
            trigger="button",
            reason=payload.reason,
        )
        return {"conversation": await deps.summarize_conversation(conversation), "event": event.model_dump(mode="json")}

    @app.post("/api/plugin/conversations/{conversation_id}/view")
    async def view_plugin_conversation(
        conversation_id: str,
        payload: ConversationViewRequest,
        authorization: str | None = Header(default=None, alias="Authorization"),
        plugin_session_token: str | None = Header(default=None, alias="X-Plugin-Session"),
    ) -> dict[str, object]:
        session = await deps.get_plugin_session(authorization, plugin_session_token)
        conversation = await deps.plugin_service.get_conversation(session, conversation_id)
        event = await deps.runtime.conversation_manager.record_conversation_view(
            session.tenant_id,
            conversation_id,
            viewed_by=session.user_id,
            host=payload.host,
        )
        return {"conversation": await deps.summarize_conversation(conversation), "event": event.model_dump(mode="json")}

    @app.post("/api/plugin/conversations/{conversation_id}/approve")
    async def approve_plugin_conversation_action(
        conversation_id: str,
        payload: ConversationApprovalRequest,
        authorization: str | None = Header(default=None, alias="Authorization"),
        plugin_session_token: str | None = Header(default=None, alias="X-Plugin-Session"),
    ) -> dict[str, object]:
        session = await deps.get_plugin_session(authorization, plugin_session_token)
        conversation = await deps.plugin_service.get_conversation(session, conversation_id)
        request_payload = await deps.ensure_pending_request(session.tenant_id, conversation_id, payload.request_id)
        # Same gate as the web route: a call that requires a permission may only be
        # resolved by a user who holds it.
        await deps.enforce_approval_permission(session.tenant_id, session.user_id, request_payload)
        if payload.modifications:
            event = create_event(
                conversation_id,
                EventType.APPROVAL_MODIFIED,
                EventSource(kind="user", identity=session.user_id),
                ApprovalModifiedPayload(
                    request_id=payload.request_id,
                    modified_by=session.user_id,
                    modifications=payload.modifications,
                    comment=payload.comment,
                ),
            )
        else:
            event = create_event(
                conversation_id,
                EventType.APPROVAL_GRANTED,
                EventSource(kind="user", identity=session.user_id),
                ApprovalGrantedPayload(
                    request_id=payload.request_id,
                    granted_by=session.user_id,
                    comment=payload.comment,
                ),
            )
        stored_event = await deps.runtime.conversation_manager.append_event(
            session.tenant_id,
            conversation_id,
            event,
            dispatch_wake=True,
        )
        return {"conversation": await deps.summarize_conversation(conversation), "event": stored_event.model_dump(mode="json")}

    @app.post("/api/plugin/conversations/{conversation_id}/deny")
    async def deny_plugin_conversation_action(
        conversation_id: str,
        payload: ConversationDenyRequest,
        authorization: str | None = Header(default=None, alias="Authorization"),
        plugin_session_token: str | None = Header(default=None, alias="X-Plugin-Session"),
    ) -> dict[str, object]:
        session = await deps.get_plugin_session(authorization, plugin_session_token)
        conversation = await deps.plugin_service.get_conversation(session, conversation_id)
        request_payload = await deps.ensure_pending_request(session.tenant_id, conversation_id, payload.request_id)
        # Same gate as the web route: a call that requires a permission may only be
        # resolved by a user who holds it.
        await deps.enforce_approval_permission(session.tenant_id, session.user_id, request_payload)
        stored_event = await deps.runtime.conversation_manager.append_event(
            session.tenant_id,
            conversation_id,
            create_event(
                conversation_id,
                EventType.APPROVAL_DENIED,
                EventSource(kind="user", identity=session.user_id),
                ApprovalDeniedPayload(
                    request_id=payload.request_id,
                    denied_by=session.user_id,
                    reason=payload.reason,
                ),
            ),
            dispatch_wake=True,
        )
        return {"conversation": await deps.summarize_conversation(conversation), "event": stored_event.model_dump(mode="json")}

    @app.patch("/api/plugin/conversations/{conversation_id}/mode")
    async def update_plugin_conversation_mode(
        conversation_id: str,
        payload: ConversationModeRequest,
        authorization: str | None = Header(default=None, alias="Authorization"),
        plugin_session_token: str | None = Header(default=None, alias="X-Plugin-Session"),
    ) -> dict[str, object]:
        session = await deps.get_plugin_session(authorization, plugin_session_token)
        conversation = await deps.plugin_service.get_conversation(session, conversation_id)
        if conversation.automation_mode == payload.mode:
            return await deps.summarize_conversation(conversation)
        updated = await deps.async_persistence.upsert_conversation(
            conversation.model_copy(update={"automation_mode": payload.mode})
        )
        await deps.runtime.conversation_manager.append_event(
            session.tenant_id,
            conversation_id,
            create_event(
                conversation_id,
                EventType.MODE_CHANGED,
                EventSource(kind="user", identity=session.user_id),
                ModeChangedPayload(
                    previous_mode=conversation.automation_mode,
                    new_mode=payload.mode,
                    changed_by=session.user_id,
                    reason=payload.reason,
                ),
            ),
            dispatch_wake=False,
        )
        return await deps.summarize_conversation(updated)

    @app.post("/api/plugin/quick-action")
    async def post_plugin_quick_action(
        payload: PluginQuickActionRequest,
        authorization: str | None = Header(default=None, alias="Authorization"),
        plugin_session_token: str | None = Header(default=None, alias="X-Plugin-Session"),
    ) -> dict[str, object]:
        session = await deps.get_plugin_session(authorization, plugin_session_token)
        await deps.plugin_service.get_conversation(session, payload.conversation_id)
        event = await deps.runtime.conversation_manager.append_event(
            session.tenant_id,
            payload.conversation_id,
            create_user_chat_event(
                payload.conversation_id,
                session.user_id,
                payload.text or payload.action.replace("_", " "),
                quick_action=payload.action,
            ),
            dispatch_wake=True,
        )
        return {"event": event.model_dump(mode="json")}

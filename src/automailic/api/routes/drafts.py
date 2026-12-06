"""HTTP routes for the drafts surface (split out of api/app.py)."""

from __future__ import annotations

import logging

from automailic.api._helpers import _merge_draft_attachments, _outbound_from_draft_content, _serialize_draft_attachments, file_response
from automailic.api.models import DraftCreateRequest, DraftEditRequest, DraftUpdateRequest
from automailic.domain import ArtifactRecord
from automailic.email import OutboundMessage
from automailic.email_tools.attachments import (
    chip_summary,
    decode_draft_attachment,
    draft_attachment_details,
    keep_draft_attachment,
    outbound_attachments_from_draft,
)
from automailic.events import EmailDraftCreatedPayload, EmailDraftDiscardedPayload, EmailDraftUpdatedPayload, EmailSentPayload, EventType, generate_event_id
from automailic.tool_framework import ToolValidationError
from automailic.api.visibility import ConversationVisibility
from fastapi import HTTPException, Header, Query, Request
from fastapi.responses import Response

logger = logging.getLogger(__name__)


def register(app, deps):
    @app.post("/api/drafts/edit")
    async def edit_draft(
        payload: DraftEditRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        """T07.E2: the compose 'edit with AI' strip. Runs a one-shot, tool-free model
        call that rewrites the draft per the instruction. No conversation is created and
        no timeline events are emitted — the draft is the only state. The rewritten HTML
        is sanitized before it returns to the editor."""
        from automailic.html_email import sanitize_html, to_inline_html

        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        if deps.runtime.agent_runtime is None:
            raise HTTPException(status_code=503, detail="Agent runtime is not configured")
        result = await deps.runtime.agent_runtime.edit_draft(
            resolved_tenant_id,
            instruction=payload.instruction,
            subject=payload.subject,
            body_html=payload.body_html,
            scope=payload.scope,
        )
        # allow_style so the agent's fonts/colors survive (presentational CSS only). A
        # selection edit is spliced back inline, so flatten any block tags it returned.
        body_html = sanitize_html(result.body_html, allow_style=True, allow_data_images=True)
        if payload.scope == "selection":
            body_html = to_inline_html(body_html)
        return {"subject": result.subject, "body_html": body_html}

    @app.post("/api/drafts")
    async def create_draft_endpoint(
        payload: DraftCreateRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        mailbox = await deps.async_persistence.get_mailbox(resolved_tenant_id, payload.mailbox_id)
        deps._require_mailbox_access(request, payload.mailbox_id)
        driver = await deps.get_mailbox_driver(resolved_tenant_id, payload.mailbox_id)

        if payload.conversation_id:
            # The caller must be able to act in that conversation, and it must belong to the
            # mailbox the draft is written from — otherwise a draft (and its timeline event)
            # could be planted in someone else's thread.
            conversation = await ConversationVisibility(deps).require_actionable(
                request, resolved_tenant_id, payload.conversation_id
            )
            if conversation.mailbox_id != payload.mailbox_id:
                raise HTTPException(status_code=400, detail="conversation belongs to a different mailbox")
        else:
            conversation = await deps._create_draft_conversation(request, resolved_tenant_id, mailbox, payload.subject)

        # Thread the headers off the original (fallback drivers) + default the subject.
        in_reply_to_header: str | None = None
        references: list[str] = []
        subject = payload.subject
        if payload.kind in ("reply", "forward") and payload.reply_to:
            original = await driver.get_message(payload.mailbox_id, payload.reply_to)
            in_reply_to_header = original.message_id
            # RawMessage has no `references` field — the original thread's References
            # live in raw_headers (mirrors GraphDriver.send_reply). Reading a missing
            # attribute here 500'd every reply/forward draft create.
            prior_references = original.raw_headers.get("References", "").split()
            references = [
                *filter(None, prior_references),
                *([original.message_id] if original.message_id else []),
            ]
            if not subject:
                orig_subject = original.raw_headers.get("Subject", "")
                prefix = "Re: " if payload.kind == "reply" else "Fwd: "
                subject = orig_subject if orig_subject.lower().startswith(prefix.lower()) else f"{prefix}{orig_subject}"

        stored_attachments = _serialize_draft_attachments(payload.attachments)
        outbound = OutboundMessage(
            to=payload.to,
            cc=payload.cc,
            bcc=payload.bcc,
            subject=subject,
            text_body=payload.body,
            html_body=payload.body_html,
            in_reply_to=in_reply_to_header,
            references=references,
            attachments=outbound_attachments_from_draft(stored_attachments),
        )

        if payload.kind == "reply" and payload.reply_to:
            provider_draft_id = await driver.create_reply(payload.mailbox_id, payload.reply_to, outbound)
        elif payload.kind == "forward" and payload.reply_to:
            provider_draft_id = await driver.create_forward(payload.mailbox_id, payload.reply_to, outbound)
        else:
            provider_draft_id = await driver.create_draft(payload.mailbox_id, outbound)

        draft_id = generate_event_id()
        await deps.async_persistence.create_artifact(
            ArtifactRecord(
                id=draft_id,
                tenant_id=resolved_tenant_id,
                conversation_id=conversation.id,
                type="email_draft",
                version=1,
                state="draft",
                content={
                    "to": list(payload.to),
                    "cc": list(payload.cc),
                    "bcc": list(payload.bcc),
                    "subject": subject,
                    "body": payload.body,
                    "body_html": payload.body_html,
                    "in_reply_to": in_reply_to_header,
                    "references": references,
                    "attachments": stored_attachments,
                },
                metadata={
                    "mailbox_id": payload.mailbox_id,
                    "provider_draft_id": provider_draft_id,
                    "reply_to": payload.reply_to,
                    "origin": "user",
                    "kind": payload.kind,
                },
            )
        )
        created_details = draft_attachment_details(stored_attachments)
        event = await deps._append_manual_event(
            resolved_tenant_id,
            conversation,
            EventType.EMAIL_DRAFT_CREATED,
            EmailDraftCreatedPayload(
                draft_id=draft_id,
                reply_to=payload.reply_to,
                to=list(payload.to),
                cc=list(payload.cc),
                bcc=list(payload.bcc),
                subject=subject,
                body=payload.body,
                body_html=payload.body_html,
                version=1,
                origin="user",
                kind=payload.kind,
                attachments=[detail["filename"] for detail in created_details],
                provider_draft_id=provider_draft_id,
                attachment_details=created_details,
            ),
            deps._actor_id(request, mailbox),
        )
        return {
            "draft_id": draft_id,
            "conversation_id": conversation.id,
            "provider_draft_id": provider_draft_id,
            "version": 1,
            "event": event.model_dump(mode="json"),
        }

    @app.put("/api/drafts/{draft_id}")
    async def update_draft_endpoint(
        draft_id: str,
        payload: DraftUpdateRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        artifact = await deps._require_draft(resolved_tenant_id, draft_id)
        mailbox_id = str(artifact.metadata["mailbox_id"])
        deps._require_mailbox_access(request, mailbox_id)
        provider_draft_id = artifact.metadata.get("provider_draft_id")
        mailbox = await deps.async_persistence.get_mailbox(resolved_tenant_id, mailbox_id)
        driver = await deps.get_mailbox_driver(resolved_tenant_id, mailbox_id)

        # Attachment round-trip contract: omitted/null → the stored attachments are kept
        # untouched (an editor that never loaded them can't wipe an agent's files); a list →
        # the complete desired set, where {"id"} keeps a stored file (its exact bytes stay
        # server-side) and {"filename","mime_type","content_base64"} adds a new one.
        stored_attachments = list(artifact.content.get("attachments") or [])
        if payload.attachments is None:
            attachments = [
                keep_draft_attachment(stored_attachments, detail["id"])
                for detail in draft_attachment_details(stored_attachments)
            ]
        else:
            attachments = _merge_draft_attachments(stored_attachments, payload.attachments)
        outbound = OutboundMessage(
            to=payload.to,
            cc=payload.cc,
            bcc=payload.bcc,
            subject=payload.subject,
            text_body=payload.body,
            html_body=payload.body_html,
            attachments=outbound_attachments_from_draft(attachments),
        )
        if provider_draft_id:
            await driver.update_draft(mailbox_id, str(provider_draft_id), outbound)

        version = artifact.version + 1
        await deps.async_persistence.update_artifact(
            resolved_tenant_id,
            draft_id,
            {
                "version": version,
                "content": {
                    "to": list(payload.to),
                    "cc": list(payload.cc),
                    "bcc": list(payload.bcc),
                    "subject": payload.subject,
                    "body": payload.body,
                    "body_html": payload.body_html,
                    # Threading isn't editable from the UI — carry it forward so a local
                    # draft still threads when sent after an autosave.
                    "in_reply_to": artifact.content.get("in_reply_to"),
                    "references": list(artifact.content.get("references") or []),
                    "attachments": attachments,
                },
            },
        )
        updated_details = draft_attachment_details(attachments)
        conversation = await deps.runtime.conversation_manager.get_conversation(
            resolved_tenant_id, artifact.conversation_id
        )
        event = await deps._append_manual_event(
            resolved_tenant_id,
            conversation,
            EventType.EMAIL_DRAFT_UPDATED,
            EmailDraftUpdatedPayload(
                draft_id=draft_id,
                version=version,
                changes_summary="autosave",
                body=payload.body,
                updated_by=deps._actor_id(request, mailbox),
                subject=payload.subject,
                to=list(payload.to),
                cc=list(payload.cc),
                bcc=list(payload.bcc),
                body_html=payload.body_html,
                attachments=[detail["filename"] for detail in updated_details],
                attachment_details=updated_details,
            ),
            deps._actor_id(request, mailbox),
        )
        return {
            "draft_id": draft_id,
            "version": version,
            "attachments": updated_details,
            "event": event.model_dump(mode="json"),
        }

    @app.post("/api/drafts/{draft_id}/send")
    async def send_draft_endpoint(
        draft_id: str,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        artifact = await deps._require_draft(resolved_tenant_id, draft_id)
        if artifact.state in {"sent", "discarded"}:
            raise HTTPException(status_code=409, detail=f"draft is already {artifact.state}")
        mailbox_id = str(artifact.metadata["mailbox_id"])
        deps._require_mailbox_access(request, mailbox_id)
        provider_draft_id = artifact.metadata.get("provider_draft_id")
        reply_to = artifact.metadata.get("reply_to")
        content = artifact.content
        mailbox = await deps.async_persistence.get_mailbox(resolved_tenant_id, mailbox_id)
        driver = await deps.get_mailbox_driver(resolved_tenant_id, mailbox_id)

        if provider_draft_id:
            # User draft already on the server — send it as-is.
            message_id = await driver.send_draft(mailbox_id, str(provider_draft_id))
        else:
            # Local (agent) draft — reconstruct from stored content (threading + attachment
            # bytes) and send fresh. A reply threads via the original; forward/standalone
            # go out as new sends.
            outbound = _outbound_from_draft_content(content)
            if artifact.metadata.get("kind") == "reply" and reply_to:
                message_id = await driver.send_reply(mailbox_id, str(reply_to), outbound)
            else:
                message_id = await driver.send_message(mailbox_id, outbound)

        await deps.async_persistence.update_artifact(
            resolved_tenant_id, draft_id, {"state": "sent", "metadata": {**artifact.metadata, "sent_message_id": message_id}}
        )
        conversation = await deps.runtime.conversation_manager.get_conversation(
            resolved_tenant_id, artifact.conversation_id
        )
        # The agent may be waiting on approval to send this same draft — that card is now
        # stale and approving it would send the email twice.
        await deps.runtime.conversation_manager.expire_approvals_for_draft(
            resolved_tenant_id, artifact.conversation_id, draft_id, reason="draft sent by the user"
        )
        event = await deps._append_manual_event(
            resolved_tenant_id,
            conversation,
            EventType.EMAIL_SENT,
            EmailSentPayload(
                message_id=message_id,
                to=list(content.get("to", [])),
                cc=list(content.get("cc", [])),
                bcc=list(content.get("bcc", [])),
                subject=str(content.get("subject", "")),
                body_preview=str(content.get("body", ""))[:200],
                sent_by=deps._actor_id(request, mailbox),
                draft_id=draft_id,
                attachments=[
                    chip_summary({key: value for key, value in detail.items() if key not in {"id", "source"}})
                    for detail in draft_attachment_details(content)
                ],
            ),
            deps._actor_id(request, mailbox),
        )
        return {
            "message_id": message_id,
            "conversation_id": artifact.conversation_id,
            "event": event.model_dump(mode="json"),
        }

    @app.get("/api/drafts/{draft_id}/attachments/{attachment_id}")
    async def draft_attachment_content(
        draft_id: str,
        attachment_id: str,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
        tenant: str | None = Query(default=None, description="Tenant id (browser download fallback)."),
        disposition: str = Query(default="attachment", pattern="^(attachment|inline)$"),
    ) -> Response:
        """The exact stored bytes of a draft attachment — what Send will attach — for the
        editor's chip Preview/Download. Same inline rules as the conversation file route:
        only PDFs / raster images render inline; everything else downloads."""
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id or tenant)
        artifact = await deps._require_draft(resolved_tenant_id, draft_id)
        deps._require_mailbox_access(request, str(artifact.metadata["mailbox_id"]))
        try:
            item = keep_draft_attachment(artifact.content.get("attachments") or [], attachment_id)
        except ToolValidationError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        attachment = decode_draft_attachment(item)
        return file_response(
            attachment.content, filename=attachment.filename, mime_type=attachment.mime_type, disposition=disposition
        )

    @app.delete("/api/drafts/{draft_id}")
    async def discard_draft_endpoint(
        draft_id: str,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        artifact = await deps._require_draft(resolved_tenant_id, draft_id)
        mailbox_id = str(artifact.metadata["mailbox_id"])
        deps._require_mailbox_access(request, mailbox_id)
        provider_draft_id = artifact.metadata.get("provider_draft_id")
        mailbox = await deps.async_persistence.get_mailbox(resolved_tenant_id, mailbox_id)
        if provider_draft_id:
            driver = await deps.get_mailbox_driver(resolved_tenant_id, mailbox_id)
            await driver.delete_draft(mailbox_id, str(provider_draft_id))
        await deps.async_persistence.update_artifact(resolved_tenant_id, draft_id, {"state": "discarded"})
        await deps.runtime.conversation_manager.expire_approvals_for_draft(
            resolved_tenant_id, artifact.conversation_id, draft_id, reason="draft discarded by the user"
        )
        conversation = await deps.runtime.conversation_manager.get_conversation(
            resolved_tenant_id, artifact.conversation_id
        )
        await deps._append_manual_event(
            resolved_tenant_id,
            conversation,
            EventType.EMAIL_DRAFT_DISCARDED,
            EmailDraftDiscardedPayload(draft_id=draft_id, discarded_by=deps._actor_id(request, mailbox)),
            deps._actor_id(request, mailbox),
        )
        return {"draft_id": draft_id, "discarded": True}

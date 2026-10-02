"""DraftsMixin for EmailToolService."""

from __future__ import annotations

import logging

from automailic.domain import utc_now
from automailic.email_tools.attachments import (
    chip_summary,
    draft_attachment_details,
    keep_draft_attachment,
    outbound_attachments_from_draft,
    serialize_draft_attachment,
)
from automailic.events import EmailDraftDiscardedPayload, EmailDraftUpdatedPayload, EmailSentPayload, EventType
from automailic.tool_framework import ToolExecutionContext, ToolValidationError
from typing import Any

logger = logging.getLogger(__name__)

class DraftsMixin:
    async def _merge_draft_attachment_args(
        self, stored: list[Any], items: Any, context: ToolExecutionContext
    ) -> list[dict[str, Any]]:
        """Build a draft's new FULL attachment set from tool arguments.

        ``{"attachment_id": "<id>"}`` keeps a file the draft already stores (its pinned
        bytes, untouched); ``{"file_ref": …}`` / inline items add a file, resolved to
        exact bytes now. Anything not listed is removed.
        """
        if not isinstance(items, list):
            raise ToolValidationError("attachments must be an array")
        merged: list[dict[str, Any]] = []
        for item in items:
            if not isinstance(item, dict):
                raise ToolValidationError("attachments must be objects")
            keep_id = item.get("attachment_id") or item.get("id")
            is_new = item.get("file_ref") is not None or item.get("content") is not None or item.get("content_base64") is not None
            if keep_id and not is_new:
                merged.append(keep_draft_attachment(stored, str(keep_id)))
                continue
            resolved = await self._resolve_attachment_detail(item, context)
            merged.append(serialize_draft_attachment(resolved.attachment, resolved.meta))
        return merged

    async def email_update_draft(self, args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        artifact = await self._require_draft_artifact(context.tenant_id, str(args.get("draft_id")), context)
        conversation = await self._conversation(context)
        mailbox, driver = await self._mailbox_and_driver(context)
        # Preserve identity/threading keys (in_reply_to, references, attachments) and
        # patch only the explicitly-supplied fields. Optional args arrive as None when
        # omitted, so a None must not clobber the stored value.
        draft_content = dict(artifact.content)
        if args.get("body") is not None:
            draft_content["body"] = args["body"]
        if args.get("body_html") is not None:
            # T14.H1: sanitize before storage so send_draft never ships unsanitized HTML.
            draft_content["body_html"] = self._sanitize_html(str(args["body_html"]))
        for field in ("to", "cc", "bcc", "subject"):
            if args.get(field) is not None:
                draft_content[field] = args[field]
        if args.get("attachments") is not None:
            # Resolved to exact bytes now (file_ref / inline) or kept by id — never stored
            # as a raw reference that would be silently dropped at send time.
            draft_content["attachments"] = await self._merge_draft_attachment_args(
                list(artifact.content.get("attachments") or []), args["attachments"], context
            )
        # Agent drafts are local — only an already-server-backed draft is pushed to the
        # provider (never the case for agent-authored drafts, kept for safety).
        provider_draft_id = artifact.metadata.get("provider_draft_id")
        if provider_draft_id:
            outbound = await self._outbound_from_args(
                draft_content, context, attachments=outbound_attachments_from_draft(draft_content)
            )
            await driver.update_draft(mailbox.id, str(provider_draft_id), outbound)
        updated = await self._persistence.update_artifact(
            context.tenant_id,
            artifact.id,
            {
                "content": draft_content,
                "version": artifact.version + 1,
                "updated_at": utc_now(),
            },
        )
        details = draft_attachment_details(draft_content)
        await self._emit_event(
            conversation,
            context,
            EventType.EMAIL_DRAFT_UPDATED,
            EmailDraftUpdatedPayload(
                draft_id=artifact.id,
                version=updated.version,
                changes_summary="Draft body or recipients updated.",
                body=str(draft_content.get("body") or ""),
                updated_by=context.run_id,
                subject=str(draft_content.get("subject") or ""),
                to=list(draft_content.get("to") or []),
                cc=list(draft_content.get("cc") or []),
                bcc=list(draft_content.get("bcc") or []),
                body_html=draft_content.get("body_html"),
                attachments=[detail["filename"] for detail in details],
                attachment_details=details,
            ),
        )
        result: dict[str, Any] = {"draft_id": artifact.id, "version": updated.version}
        if details:
            result["attachments"] = [
                {"attachment_id": detail["id"], "filename": detail["filename"]} for detail in details
            ]
        return result

    async def email_send_draft(self, args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        artifact = await self._require_draft_artifact(context.tenant_id, str(args.get("draft_id")), context)
        # Idempotent: a draft the user already sent from the editor (or discarded) while
        # this call sat behind an approval card must not go out a second time.
        if artifact.state == "sent":
            return {
                "draft_id": artifact.id,
                "message_id": artifact.metadata.get("sent_message_id"),
                "already_sent": True,
                "note": "This draft was already sent (by the user); nothing was sent again.",
            }
        if artifact.state == "discarded":
            raise ToolValidationError("draft was discarded by the user; nothing was sent")
        # An approved send is pinned to the draft version the reviewer saw: if the draft
        # was edited after the approval card was raised, that card is stale.
        expected_version = args.get("expected_version")
        if expected_version is not None and artifact.version != expected_version:
            raise ToolValidationError(
                f"the draft changed after this send was proposed (reviewed version {expected_version}, "
                f"now version {artifact.version}); nothing was sent — review the latest draft and send it again"
            )
        conversation = await self._conversation(context)
        mailbox, driver = await self._mailbox_and_driver(context)
        content = dict(artifact.content)
        provider_draft_id = artifact.metadata.get("provider_draft_id")
        if provider_draft_id:
            # A server-backed draft (e.g. a user draft) — dispatch it as-is.
            message_id = await driver.send_draft(mailbox.id, str(provider_draft_id))
        else:
            # Local (agent) draft — reconstruct from stored content and send fresh. A reply
            # threads via the original (send_reply); forward/standalone go out as new sends
            # (threading headers ride along in the reconstructed message).
            outbound = self._outbound_from_draft_content(content)
            reply_to = artifact.metadata.get("reply_to")
            if artifact.metadata.get("kind") == "reply" and reply_to:
                message_id = await driver.send_reply(mailbox.id, str(reply_to), outbound)
            else:
                message_id = await driver.send_message(mailbox.id, outbound)
        updated = await self._persistence.update_artifact(
            context.tenant_id,
            artifact.id,
            {
                "state": "sent",
                "version": artifact.version + 1,
                "metadata": {**artifact.metadata, "sent_message_id": message_id},
                "updated_at": utc_now(),
            },
        )
        await self._emit_event(
            conversation,
            context,
            EventType.EMAIL_SENT,
            EmailSentPayload(
                message_id=message_id,
                in_reply_to=content.get("in_reply_to"),
                to=list(content.get("to", [])),
                cc=list(content.get("cc", [])),
                bcc=list(content.get("bcc", [])),
                subject=str(content.get("subject", "")),
                body_preview=str(content.get("body", ""))[:200],
                sent_by=context.run_id,
                draft_id=updated.id,
                attachments=[
                    chip_summary({key: value for key, value in detail.items() if key not in {"id", "source"}})
                    for detail in draft_attachment_details(content)
                ],
            ),
        )
        return {"draft_id": updated.id, "message_id": message_id}

    async def email_discard_draft(self, args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        artifact = await self._require_draft_artifact(context.tenant_id, str(args.get("draft_id")), context)
        conversation = await self._conversation(context)
        mailbox, driver = await self._mailbox_and_driver(context)
        # Local (agent) drafts have no provider draft to delete; only clean up a
        # server-backed one.
        provider_draft_id = artifact.metadata.get("provider_draft_id")
        if provider_draft_id:
            await driver.delete_draft(mailbox.id, str(provider_draft_id))
        updated = await self._persistence.update_artifact(
            context.tenant_id,
            artifact.id,
            {
                "state": "discarded",
                "version": artifact.version + 1,
                "updated_at": utc_now(),
            },
        )
        await self._emit_event(
            conversation,
            context,
            EventType.EMAIL_DRAFT_DISCARDED,
            EmailDraftDiscardedPayload(
                draft_id=updated.id,
                reason=str(args.get("reason")) if args.get("reason") is not None else None,
                discarded_by=context.run_id,
            ),
        )
        return {"draft_id": updated.id, "discarded": True}

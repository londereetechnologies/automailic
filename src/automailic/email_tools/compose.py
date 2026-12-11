"""ComposeMixin for EmailToolService."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from automailic.domain import ConversationRecord, Mailbox, MessageRecord
from automailic.email import AsyncEmailDriver, OutboundMessage, RawMessage
from automailic.email_tools.attachments import attachment_meta, chip_summary, draft_attachment_details
from automailic.events import EmailDraftCreatedPayload, EmailForwardedPayload, EmailSentPayload, EventType
from automailic.message_ids import agent_message_id as derive_agent_message_id
from automailic.signatures import apply_signature
from automailic.tool_framework import ToolExecutionContext, ToolValidationError
from typing import Any

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class PreparedEmail:
    """An outbound email fully assembled from tool arguments.

    The executor sends (or drafts) exactly this, and the approval preview renders exactly
    this — one code path, so what a reviewer approves is what goes out.
    """

    action: str  # "compose" | "reply" | "forward"
    conversation: ConversationRecord
    mailbox: Mailbox
    driver: AsyncEmailDriver
    outbound: OutboundMessage
    mode: str  # "send" | "draft"
    # Chip metadata per outbound attachment (same order as ``outbound.attachments``).
    attachments: list[dict[str, Any]] = field(default_factory=list)
    # ``args["attachments"]`` rewritten to pin the exact bytes (None when none were passed).
    pinned_attachment_args: list[dict[str, Any]] | None = None
    # The agent-authored HTML before a quoted original was appended (reply only).
    authored_html: str | None = None
    message_record: MessageRecord | None = None
    provider_message_id: str | None = None
    original: RawMessage | None = None
    # Forward: the user-authored note prepended to the forwarded message.
    user_body: str = ""


class ComposeMixin:
    # ------------------------------------------------------------------
    # Preparation (shared by the executors and the approval preview)
    # ------------------------------------------------------------------

    async def _prepare_compose(self, args: dict[str, Any], context: ToolExecutionContext) -> PreparedEmail:
        conversation = await self._conversation(context)
        mailbox, driver = await self._mailbox_and_driver(context)
        resolved = await self._resolve_attachments_detailed(args.get("attachments"), context)
        outbound = await self._outbound_from_args(
            args, context, attachments=[item.attachment for item in resolved]
        )
        return PreparedEmail(
            action="compose",
            conversation=conversation,
            mailbox=mailbox,
            driver=driver,
            outbound=outbound,
            mode=self._effective_mode(conversation, args.get("mode")),
            attachments=[item.meta for item in resolved],
            pinned_attachment_args=[item.pinned for item in resolved] if args.get("attachments") is not None else None,
        )

    async def _prepare_reply(self, args: dict[str, Any], context: ToolExecutionContext) -> PreparedEmail:
        message_record, mailbox, driver, provider_message_id = await self._resolve_message(args, context)
        conversation = await self._conversation(context)
        original = await driver.get_message(mailbox.id, provider_message_id)
        recipients = self._reply_recipients(original, mailbox, reply_all=bool(args.get("reply_all", False)))
        if not recipients.to:
            raise ToolValidationError("reply produced no recipients")
        subject = original.raw_headers.get("Subject") or message_record.subject
        if not subject.lower().startswith("re:"):
            subject = f"Re: {subject}"
        references = [
            *filter(None, original.raw_headers.get("References", "").split()),
            *([original.message_id] if original.message_id else []),
        ]
        resolved = await self._resolve_attachments_detailed(args.get("attachments"), context)
        outbound = await self._outbound_from_args(
            {
                **args,
                "to": recipients.to,
                "cc": recipients.cc,
                "subject": subject,
            },
            context,
            in_reply_to=original.message_id,
            references=references,
            attachments=[item.attachment for item in resolved],
        )
        authored_html = outbound.html_body
        # T05.A2: append the quoted original (attribution + `>`-quoted body) below
        # the user's reply (and signature), unless explicitly suppressed.
        if args.get("include_quoted", True) is not False:
            outbound = outbound.model_copy(
                update={
                    "text_body": self._join_sections(
                        outbound.text_body or "", self._build_reply_quote_text(original)
                    ),
                    "html_body": self._merge_html_sections(
                        outbound.html_body or "", self._build_reply_quote_html(original)
                    ),
                }
            )
        return PreparedEmail(
            action="reply",
            conversation=conversation,
            mailbox=mailbox,
            driver=driver,
            outbound=outbound,
            mode=self._effective_mode(conversation, args.get("mode")),
            attachments=[item.meta for item in resolved],
            pinned_attachment_args=[item.pinned for item in resolved] if args.get("attachments") is not None else None,
            authored_html=authored_html,
            message_record=message_record,
            provider_message_id=provider_message_id,
            original=original,
        )

    async def _prepare_forward(self, args: dict[str, Any], context: ToolExecutionContext) -> PreparedEmail:
        message_record, mailbox, driver, provider_message_id = await self._resolve_message(args, context)
        conversation = await self._conversation(context)
        original = await driver.get_message(mailbox.id, provider_message_id)
        recipients = self._string_list_arg(args.get("to"), field_name="to")
        if not recipients:
            raise ToolValidationError("to must contain at least one recipient")
        subject = original.raw_headers.get("Subject") or message_record.subject
        if not subject.lower().startswith("fwd:"):
            subject = f"Fwd: {subject}"
        user_body = str(args.get("body") or "")
        body_html = args.get("body_html")
        user_html = self._sanitize_html(str(body_html)) if body_html is not None else self._markdown_to_html(user_body)
        # Sign the user-authored portion before the forwarded content is appended,
        # so the signature reads as the sender's, not after the quoted original.
        signature = await self._resolve_signature(args, context)
        user_body, user_html = apply_signature(user_body, user_html, signature)
        forwarded_text = self._build_forward_text(original)
        combined_text = self._join_sections(user_body, forwarded_text)
        combined_html = self._merge_html_sections(user_html, self._build_forward_html(original))
        forwarded_attachments = await self._forwarded_attachments(driver, mailbox.id, provider_message_id, original)
        resolved = await self._resolve_attachments_detailed(args.get("attachments"), context)
        # The original's files ride along; point their chips at the read-only /mail mount.
        agent_id = message_record.agent_message_id or derive_agent_message_id(message_record.message_id)
        forwarded_meta = [
            attachment_meta(attachment, source="forwarded", file_ref=f"/mail/{agent_id}/{attachment.filename}")
            for attachment in forwarded_attachments
        ]
        outbound = OutboundMessage(
            to=recipients,
            cc=self._string_list_arg(args.get("cc"), field_name="cc"),
            bcc=self._string_list_arg(args.get("bcc"), field_name="bcc"),
            subject=subject,
            text_body=combined_text,
            html_body=combined_html,
            references=[original.message_id] if original.message_id else [],
            attachments=[
                *[item.attachment for item in resolved],
                *forwarded_attachments,
            ],
        )
        return PreparedEmail(
            action="forward",
            conversation=conversation,
            mailbox=mailbox,
            driver=driver,
            outbound=outbound,
            mode=self._effective_mode(conversation, args.get("mode")),
            attachments=[*[item.meta for item in resolved], *forwarded_meta],
            pinned_attachment_args=[item.pinned for item in resolved] if args.get("attachments") is not None else None,
            authored_html=user_html,
            message_record=message_record,
            provider_message_id=provider_message_id,
            original=original,
            user_body=user_body,
        )

    async def _save_prepared_draft(
        self,
        prepared: PreparedEmail,
        context: ToolExecutionContext,
        *,
        reply_to: str | None,
        kind: str,
        metadata_updates: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        outbound = prepared.outbound
        artifact = await self._create_draft_artifact(
            prepared.conversation,
            prepared.mailbox,
            outbound,
            reply_to=reply_to,
            kind=kind,
            metadata_updates=metadata_updates,
            attachment_meta=prepared.attachments,
        )
        details = draft_attachment_details(artifact.content)
        await self._emit_event(
            prepared.conversation,
            context,
            EventType.EMAIL_DRAFT_CREATED,
            EmailDraftCreatedPayload(
                draft_id=artifact.id,
                reply_to=reply_to,
                to=list(outbound.to),
                cc=list(outbound.cc),
                bcc=list(outbound.bcc),
                subject=outbound.subject,
                body=outbound.text_body or "",
                body_html=outbound.html_body,
                version=artifact.version,
                origin="agent",
                kind=kind,
                attachments=[detail["filename"] for detail in details],
                attachment_details=details,
            ),
        )
        result: dict[str, Any] = {"draft_id": artifact.id, "mode": "draft"}
        if details:
            # Ids let a later email.update_draft keep these files ({"attachment_id": …}).
            result["attachments"] = [
                {"attachment_id": detail["id"], "filename": detail["filename"]} for detail in details
            ]
        return result

    @staticmethod
    def _sent_attachments(prepared: PreparedEmail) -> list[dict[str, Any]]:
        return [chip_summary({key: value for key, value in meta.items() if key != "source"}) for meta in prepared.attachments]

    # ------------------------------------------------------------------
    # Executors
    # ------------------------------------------------------------------

    async def email_compose(self, args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        prepared = await self._prepare_compose(args, context)
        if prepared.mode == "draft":
            return await self._save_prepared_draft(prepared, context, reply_to=None, kind="standalone")
        conversation, outbound = prepared.conversation, prepared.outbound
        author = self._resolve_author(args, conversation)
        message_id = await prepared.driver.send_message(prepared.mailbox.id, outbound)
        await self._emit_event(
            conversation,
            context,
            EventType.EMAIL_SENT,
            EmailSentPayload(
                message_id=message_id,
                to=list(outbound.to),
                cc=list(outbound.cc),
                bcc=list(outbound.bcc),
                subject=outbound.subject,
                body_preview=self._body_preview(outbound),
                sent_by=context.run_id,
                author=author,
                attachments=self._sent_attachments(prepared),
            ),
        )
        return {"message_id": message_id, "mode": "send", **({"author": author} if author else {})}

    async def email_reply(self, args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        prepared = await self._prepare_reply(args, context)
        if prepared.mode == "draft":
            # reply_to carries the provider message id so the UI surfaces the draft in the
            # original message's reply area; the RFC threading headers live in `outbound`.
            return await self._save_prepared_draft(
                prepared, context, reply_to=prepared.provider_message_id, kind="reply"
            )
        conversation, outbound, original = prepared.conversation, prepared.outbound, prepared.original
        author = self._resolve_author(args, conversation)
        sent_message_id = await prepared.driver.send_reply(
            prepared.mailbox.id, str(prepared.provider_message_id), outbound
        )
        await self._emit_event(
            conversation,
            context,
            EventType.EMAIL_SENT,
            EmailSentPayload(
                message_id=sent_message_id,
                in_reply_to=original.message_id if original is not None else None,
                to=list(outbound.to),
                cc=list(outbound.cc),
                bcc=list(outbound.bcc),
                subject=outbound.subject,
                body_preview=self._body_preview(outbound),
                sent_by=context.run_id,
                author=author,
                attachments=self._sent_attachments(prepared),
            ),
        )
        return {"message_id": sent_message_id, "mode": "send", **({"author": author} if author else {})}

    async def email_forward(self, args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        prepared = await self._prepare_forward(args, context)
        message_record = prepared.message_record
        assert message_record is not None  # set by _prepare_forward
        if prepared.mode == "draft":
            return await self._save_prepared_draft(
                prepared,
                context,
                reply_to=prepared.provider_message_id,
                kind="forward",
                metadata_updates={"forwarded_from": message_record.message_id},
            )
        conversation, outbound = prepared.conversation, prepared.outbound
        author = self._resolve_author(args, conversation)
        message_id = await prepared.driver.send_message(prepared.mailbox.id, outbound)
        await self._emit_event(
            conversation,
            context,
            EventType.EMAIL_SENT,
            EmailSentPayload(
                message_id=message_id,
                to=list(outbound.to),
                cc=list(outbound.cc),
                bcc=list(outbound.bcc),
                subject=outbound.subject,
                body_preview=self._body_preview(outbound),
                sent_by=context.run_id,
                author=author,
                attachments=self._sent_attachments(prepared),
            ),
        )
        await self._emit_event(
            conversation,
            context,
            EventType.EMAIL_FORWARDED,
            EmailForwardedPayload(
                original_message_id=message_record.message_id,
                new_message_id=message_id,
                to=list(outbound.to),
                body_prepended=prepared.user_body or None,
                forwarded_by=context.run_id,
            ),
        )
        return {"message_id": message_id, "mode": "send", **({"author": author} if author else {})}

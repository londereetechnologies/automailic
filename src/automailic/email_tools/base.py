"""Shared state and helpers for EmailToolService."""

from __future__ import annotations

import logging
import html

from automailic.conversation_manager import ConversationManager
from automailic.domain import ArtifactRecord, AutomationMode, ConversationRecord, Mailbox, MessageRecord, OrchestrationMode
from automailic.drivers.manager import AsyncPersistedMailboxDriverManager
from automailic.email import AsyncEmailDriver, EmailNotFoundError, OutboundAttachment, OutboundMessage, RawMessage
from automailic.events import EventSource, EventType, create_event, generate_event_id
from automailic.html_email import render_markdown, sanitize_html
from automailic.message_ids import min_collision_free_length, resolve_agent_message_id
from automailic.persistence.base import AsyncPersistenceDriver, PersistenceNotFoundError
from automailic.signatures import Signature, apply_signature, get_signature
from automailic.tool_framework import ToolExecutionContext, ToolValidationError
from automailic import authz  # Domain 14 — a chat's mail tools resolve to its owner's mailbox
from automailic.visibility import access_for_tool_context, conversation_owner_id, live_roles  # Domain 14
from typing import Any
from automailic.email_tools.attachments import (
    ResolvedAttachmentArg,
    attachment_meta,
    decode_inline_content,
    draft_attachment_details,
    outbound_attachments_from_draft,
    resolve_pinned_file,
    serialize_draft_attachment,
)
from automailic.email_tools.text import QUOTE_MARKER_RE, build_forward_html, build_forward_text, html_to_text, join_text_sections, merge_html_sections, resolve_forwarded_attachments, text_to_html

logger = logging.getLogger(__name__)

class EmailToolServiceBase:
    def __init__(
        self,
        persistence: AsyncPersistenceDriver,
        conversation_manager: ConversationManager,
        driver_manager: AsyncPersistedMailboxDriverManager,
        *,
        vfs: "VirtualFileSystem | None" = None,
    ) -> None:
        self._persistence = persistence
        self._conversation_manager = conversation_manager
        self._driver_manager = driver_manager
        # Optional VFS, used to resolve attach-by-reference ({"file_ref": "/workspace/…"})
        # outbound attachments. Injected by bootstrap; None in lightweight test setups.
        self._vfs = vfs

    async def _resolve_message(
        self, args: dict[str, Any], context: ToolExecutionContext
    ) -> tuple[MessageRecord, Mailbox, AsyncEmailDriver, str]:
        """Resolve a message from args.

        Accepts either:
        - ``agent_message_id``: an 8-hex (or longer) short id displayed in the
          projected turn.  Resolved by scanning the conversation's messages and
          matching via :func:`resolve_agent_message_id`.
        - ``message_id``: the full canonical RFC 2822 message id (back-compat).

        The ``agent_message_id`` key is checked first; ``message_id`` is the
        fallback for callers that have not yet migrated.
        """
        raw_agent_id = args.get("agent_message_id")
        raw_message_id = args.get("message_id")

        if raw_agent_id is not None:
            # --- agent_message_id resolution path ---
            if not isinstance(raw_agent_id, str) or not raw_agent_id:
                raise ToolValidationError("agent_message_id must be a non-empty string")
            all_records = await self._persistence.list_messages_by_conversation(
                context.tenant_id, context.conversation_id
            )
            all_message_ids = [r.message_id for r in all_records]
            length = min_collision_free_length(all_message_ids)
            canonical_id = resolve_agent_message_id(all_message_ids, raw_agent_id, length=length)
            if canonical_id is None:
                raise ToolValidationError(
                    f"no message with agent_message_id {raw_agent_id!r} found in this conversation"
                )
            message_record = next(r for r in all_records if r.message_id == canonical_id)
            # Verify conversation ownership (belt-and-suspenders; should always pass).
            if message_record.conversation_id != context.conversation_id:
                raise ToolValidationError("message is not part of the current conversation")
        else:
            # --- full message_id fallback (back-compat) ---
            if not isinstance(raw_message_id, str) or not raw_message_id:
                raise ToolValidationError("agent_message_id (or message_id) is required")
            message_record = await self._persistence.get_message(context.tenant_id, raw_message_id)
            if message_record.conversation_id != context.conversation_id:
                raise ToolValidationError("message is not part of the current conversation")

        mailbox = await self._persistence.get_mailbox(context.tenant_id, message_record.mailbox_id)
        provider_ref = message_record.provider_refs[0] if message_record.provider_refs else None
        if provider_ref is None:
            raise EmailNotFoundError(
                f"message {message_record.message_id!r} has no provider reference"
            )
        driver = await self._driver_manager.get_driver(context.tenant_id, mailbox.id)
        return message_record, mailbox, driver, provider_ref.provider_message_id

    async def _conversation(self, context: ToolExecutionContext) -> ConversationRecord:
        return await self._persistence.get_conversation(context.tenant_id, context.conversation_id)

    async def resolve_mailbox(self, context: ToolExecutionContext) -> Mailbox:
        """The mailbox a tool call means: the conversation's own, or, from a chat on the
        system mailbox, the user's real one (same rule as every mail tool)."""
        conversation = await self._conversation(context)
        mailbox = await self._persistence.get_mailbox(context.tenant_id, conversation.mailbox_id)
        if mailbox.provider == "system" or mailbox.settings.get("system_mailbox"):
            mailbox = await self._default_real_mailbox(context.tenant_id, conversation)
        return mailbox

    async def _mailbox_and_driver(self, context: ToolExecutionContext) -> tuple[Mailbox, AsyncEmailDriver]:
        conversation = await self._conversation(context)
        mailbox = await self._persistence.get_mailbox(context.tenant_id, conversation.mailbox_id)
        if mailbox.provider == "system" or mailbox.settings.get("system_mailbox"):
            # A chat/config conversation lives on the internal system mailbox, which has no
            # provider. Mail tools there mean "the user's real mailbox": resolve to it so
            # the agent can check folder names etc. while authoring rules.
            mailbox = await self._default_real_mailbox(context.tenant_id, conversation)
        driver = await self._driver_manager.get_driver(context.tenant_id, mailbox.id)
        return mailbox, driver

    async def _default_real_mailbox(self, tenant_id: str, conversation: ConversationRecord | None = None) -> Mailbox:
        real = [
            m for m in await self._persistence.list_mailboxes(tenant_id)
            if m.provider != "system" and not m.settings.get("system_mailbox")
        ]
        if not real:
            raise ToolValidationError("no mailbox is connected yet — connect one first (drivers.configure_mailbox)")
        # --- Domain 14 (automailic/visibility.py): "the user's" mailbox means the chat owner's.
        # An org_admin owner (the operator) keeps the tenant default below; anyone else only
        # ever resolves to a mailbox they own — never another user's.
        if conversation is not None:
            owner = await conversation_owner_id(self._persistence, conversation)
            if owner is None or authz.ROLE_ORG_ADMIN not in await live_roles(self._persistence, tenant_id, owner):
                real = [m for m in real if owner is not None and m.user_id == owner]
                if not real:
                    raise ToolValidationError(
                        "none of your mailboxes is connected yet — connect one first (drivers.configure_mailbox)"
                    )
        # --- end Domain 14
        for candidate in real:
            if candidate.id == "primary":
                return candidate
        return real[0]

    @staticmethod
    def _serialize_draft_attachments(
        attachments: list[OutboundAttachment], meta: list[dict[str, Any]] | None = None
    ) -> list[dict[str, Any]]:
        # Persist resolved attachment bytes as base64 so a local (agent) draft can be
        # sent later without the originals on a live server, alongside the identity the UI
        # needs to show and keep them (id, size, sha256, source file_ref/version).
        return [
            serialize_draft_attachment(attachment, meta[index] if meta and index < len(meta) else None)
            for index, attachment in enumerate(attachments)
        ]

    @staticmethod
    def _draft_attachment_filenames(content: dict[str, Any]) -> list[str]:
        names: list[str] = []
        for item in content.get("attachments", []) or []:
            if isinstance(item, dict) and item.get("filename"):
                names.append(str(item["filename"]))
        return names

    @staticmethod
    def _draft_attachment_details(content: dict[str, Any]) -> list[dict[str, Any]]:
        return draft_attachment_details(content)

    @staticmethod
    def _outbound_from_draft_content(content: dict[str, Any]) -> OutboundMessage:
        # Reconstruct the message from a local draft's stored content (used at send time).
        # Threading headers and the exact stored attachment bytes round-trip from the
        # artifact; a missing/corrupt attachment raises instead of silently vanishing.
        attachments = outbound_attachments_from_draft(content)
        return OutboundMessage(
            to=list(content.get("to", [])),
            cc=list(content.get("cc", [])),
            bcc=list(content.get("bcc", [])),
            subject=str(content.get("subject", "")),
            text_body=content.get("body") or None,
            html_body=content.get("body_html"),
            in_reply_to=content.get("in_reply_to"),
            references=list(content.get("references", []) or []),
            attachments=attachments,
        )

    async def _create_draft_artifact(
        self,
        conversation: ConversationRecord,
        mailbox: Mailbox,
        outbound: OutboundMessage,
        *,
        reply_to: str | None,
        kind: str = "standalone",
        origin: str = "agent",
        metadata_updates: dict[str, Any] | None = None,
        attachment_meta: list[dict[str, Any]] | None = None,
    ) -> ArtifactRecord:
        # Agent drafts stay LOCAL until sent (drafts-design): no provider draft is
        # created, so threading headers + attachment bytes are persisted in the artifact
        # and reconstructed at send time. `attachment_meta` (per attachment, same order)
        # records where each file came from (file_ref + version) next to its bytes.
        metadata = {
            "mailbox_id": mailbox.id,
            "provider_draft_id": None,
            "reply_to": reply_to,
            "origin": origin,
            "kind": kind,
        }
        if metadata_updates:
            metadata.update(metadata_updates)
        artifact = ArtifactRecord(
            id=generate_event_id(),
            tenant_id=conversation.tenant_id,
            conversation_id=conversation.id,
            type="email_draft",
            content={
                "to": list(outbound.to),
                "cc": list(outbound.cc),
                "bcc": list(outbound.bcc),
                "subject": outbound.subject,
                "body": outbound.text_body or "",
                "body_html": outbound.html_body,
                "in_reply_to": outbound.in_reply_to,
                "references": list(outbound.references),
                "attachments": self._serialize_draft_attachments(outbound.attachments, attachment_meta),
            },
            metadata=metadata,
        )
        return await self._persistence.create_artifact(artifact)

    async def _require_draft_artifact(
        self, tenant_id: str, draft_id: str, context: ToolExecutionContext | None = None
    ) -> ArtifactRecord:
        artifact = await self._persistence.get_artifact(tenant_id, draft_id)
        if artifact.type != "email_draft":
            raise ToolValidationError(f"artifact {draft_id!r} is not an email draft")
        # --- Domain 14: a draft from another conversation must be one this conversation's
        # owner may see (automailic/visibility.py) — never another user's draft by its id.
        if context is not None and artifact.conversation_id != context.conversation_id:
            access = await access_for_tool_context(context)
            if access is not None and not access.unrestricted:
                try:
                    owner_conversation = await self._persistence.get_conversation(tenant_id, artifact.conversation_id)
                except PersistenceNotFoundError:
                    owner_conversation = None
                if owner_conversation is None or not await access.can_see(owner_conversation):
                    raise ToolValidationError(f"draft {draft_id!r} is not reachable from this conversation")
        # --- end Domain 14
        return artifact

    async def _outbound_from_args(
        self,
        args: dict[str, Any],
        context: ToolExecutionContext,
        *,
        in_reply_to: str | None = None,
        references: list[str] | None = None,
        attachments: list[OutboundAttachment] | None = None,
    ) -> OutboundMessage:
        # `attachments` lets a caller that already resolved them (with pinning metadata)
        # skip a second resolution; otherwise they're resolved from args["attachments"].
        if attachments is None:
            attachments = await self._resolve_attachments(args.get("attachments"), context)
        text_body = str(args.get("body") or args.get("text_body") or "")
        raw_html = args.get("body_html")
        # T14.H1: sanitize any explicit body_html before it reaches the outbound message.
        # _markdown_to_html already goes through sanitize_html (via render_markdown); the
        # explicit body_html path must too — close the compose/reply bypass.
        html_body = self._sanitize_html(str(raw_html)) if raw_html is not None else self._markdown_to_html(text_body)
        signature = await self._resolve_signature(args, context)
        text_body, html_body = apply_signature(text_body, html_body, signature)
        return OutboundMessage(
            to=self._string_list_arg(args.get("to"), field_name="to"),
            cc=self._string_list_arg(args.get("cc"), field_name="cc"),
            bcc=self._string_list_arg(args.get("bcc"), field_name="bcc"),
            subject=str(args.get("subject", "")),
            text_body=text_body,
            html_body=html_body,
            in_reply_to=in_reply_to,
            references=list(references or args.get("references", [])),
            attachments=attachments,
        )

    async def _resolve_signature(
        self, args: dict[str, Any], context: ToolExecutionContext
    ) -> Signature | None:
        """Resolve the signature to inject (T05.A1).

        Honors a per-call override so a rule (via ``tool_argument_defaults``) or an
        explicit caller can pick or suppress the signature without an engine change:
          - ``signature`` is ``False`` / ``"none"`` → no signature,
          - ``signature`` is a ``{"text", "html"}`` dict → use it verbatim,
          - otherwise → the mailbox's configured signature (if any).
        """
        override = args.get("signature")
        if override is False or override == "none":
            return None
        if isinstance(override, dict):
            return Signature.model_validate(override)
        mailbox, _ = await self._mailbox_and_driver(context)
        return await get_signature(self._persistence, context.tenant_id, mailbox.id)

    async def _resolve_attachments(
        self, items: Any, context: ToolExecutionContext
    ) -> list[OutboundAttachment]:
        return [resolved.attachment for resolved in await self._resolve_attachments_detailed(items, context)]

    async def _resolve_attachments_detailed(
        self, items: Any, context: ToolExecutionContext
    ) -> list[ResolvedAttachmentArg]:
        if items is None:
            return []
        if not isinstance(items, list):
            raise ToolValidationError("attachments must be an array")
        return [await self._resolve_attachment_detail(item, context) for item in items]

    async def _resolve_attachment_arg(
        self, item: Any, context: ToolExecutionContext
    ) -> OutboundAttachment:
        return (await self._resolve_attachment_detail(item, context)).attachment

    async def _resolve_attachment_detail(
        self, item: Any, context: ToolExecutionContext
    ) -> ResolvedAttachmentArg:
        if not isinstance(item, dict):
            raise ToolValidationError("attachments must be objects")
        # Attach-by-reference: a VFS path into this conversation's file system
        # ("/workspace/…" for a generated file, "/mail/<id>/<filename>" for an
        # existing email attachment). An optional `version` selects an exact /workspace
        # version and an optional `sha256` must match the bytes — the pin an approved
        # proposal carries, so the approved bytes are sent or the call fails loudly.
        file_ref = item.get("file_ref")
        if file_ref is not None:
            if self._vfs is None:
                raise ToolValidationError("file_ref attachments are not available in this runtime")
            # Shared with the tool registry's generic file inputs (email_tools.attachments).
            resolved, pin = await resolve_pinned_file(
                self._vfs, context.tenant_id, context.conversation_id, file_ref,
                version=item.get("version"), sha256=item.get("sha256"),
            )
            attachment = OutboundAttachment(
                filename=str(item.get("filename") or resolved.filename),
                mime_type=str(item.get("mime_type") or resolved.mime_type),
                content=resolved.data,
            )
            pinned = {**item, **pin}
            return ResolvedAttachmentArg(
                attachment=attachment,
                meta=attachment_meta(
                    attachment, source="file_ref", file_ref=resolved.path,
                    version=resolved.version, pages=resolved.pages,
                ),
                pinned=pinned,
            )
        filename = item.get("filename")
        mime_type = item.get("mime_type")
        if not isinstance(filename, str) or not filename:
            raise ToolValidationError("attachment filename is required")
        if not isinstance(mime_type, str) or not mime_type:
            raise ToolValidationError("attachment mime_type is required")
        # Inline bytes: `content_base64` (raw bytes as base64 — also how the draft store
        # round-trips resolved files) or `content` decoded per the documented contract
        # (base64 when encoding="base64" or a non-text type carries valid base64, else text).
        payload = decode_inline_content(item, filename=filename, mime_type=mime_type)
        attachment = OutboundAttachment(filename=filename, mime_type=mime_type, content=payload)
        return ResolvedAttachmentArg(
            attachment=attachment,
            meta=attachment_meta(attachment, source="inline"),
            pinned=dict(item),
        )

    async def _forwarded_attachments(
        self,
        driver: AsyncEmailDriver,
        mailbox_id: str,
        provider_message_id: str,
        raw_message: RawMessage,
    ) -> list[OutboundAttachment]:
        return await resolve_forwarded_attachments(driver, mailbox_id, provider_message_id, raw_message)

    def _reply_recipients(self, raw_message: RawMessage, mailbox: Mailbox, *, reply_all: bool) -> list[str]:
        mailbox_address = mailbox.address.lower()
        if not reply_all:
            sender = self._first_address(raw_message.raw_headers.get("From", ""))
            return [sender] if sender and sender.lower() != mailbox_address else []
        candidates = [
            self._first_address(raw_message.raw_headers.get("From", "")),
            *self._addresses(raw_message.raw_headers.get("To", "")),
            *self._addresses(raw_message.raw_headers.get("Cc", "")),
        ]
        recipients: list[str] = []
        seen: set[str] = set()
        for address in candidates:
            normalized = address.lower()
            if not address or normalized == mailbox_address or normalized in seen:
                continue
            seen.add(normalized)
            recipients.append(address)
        return recipients

    def _build_forward_text(self, raw_message: RawMessage) -> str:
        return build_forward_text(raw_message)

    def _build_forward_html(self, raw_message: RawMessage) -> str:
        return build_forward_html(raw_message)

    def _reply_attribution(self, raw_message: RawMessage) -> str:
        """"On <date>, <sender> wrote:" attribution line for a quoted reply."""
        sender = raw_message.raw_headers.get("From", "").strip()
        date = raw_message.raw_headers.get("Date", "").strip()
        if sender and date:
            return f"On {date}, {sender} wrote:"
        if sender:
            return f"{sender} wrote:"
        return "On an earlier message, the sender wrote:"

    def _build_reply_quote_text(self, raw_message: RawMessage) -> str:
        original_body = raw_message.text_body or self._html_to_text(raw_message.html_body or "")
        quoted = "\n".join(f"> {line}" for line in original_body.splitlines())
        return f"{self._reply_attribution(raw_message)}\n{quoted}"

    def _build_reply_quote_html(self, raw_message: RawMessage) -> str:
        original_html = self._sanitize_html(raw_message.html_body or self._text_to_html(raw_message.text_body or ""))
        attribution = html.escape(self._reply_attribution(raw_message))
        return (
            f"<div><p>{attribution}</p>"
            f'<blockquote style="margin:0 0 0 0.8ex;border-left:2px solid #ccc;padding-left:1ex">'
            f"{original_html}</blockquote></div>"
        )

    def _merge_html_sections(self, primary_html: str, secondary_html: str) -> str:
        return merge_html_sections(primary_html, secondary_html)

    def _join_sections(self, first: str, second: str) -> str:
        return join_text_sections(first, second)

    def _header_line(self, name: str, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        return f"{name}: {value}"

    async def _emit_event(
        self,
        conversation: ConversationRecord,
        context: ToolExecutionContext,
        event_type: EventType,
        payload: Any,
    ) -> None:
        await self._conversation_manager.append_event(
            conversation.tenant_id,
            conversation.id,
            create_event(
                conversation.id,
                event_type,
                EventSource(kind="tool", identity=context.tool_name),
                payload,
            ),
            dispatch_wake=False,
        )

    def _effective_mode(self, conversation: ConversationRecord, requested_mode: Any) -> str:
        if requested_mode in {"send", "draft"}:
            return str(requested_mode)
        if conversation.automation_mode == AutomationMode.AUTOMATED:
            return "send"
        return "draft"

    def _resolve_author(self, args: dict[str, Any], conversation: ConversationRecord) -> str | None:
        """T-C.4: Resolve the outbound author identity for a send action.

        Resolution order:
        1. Explicit ``author`` in the tool arguments (caller carries it).
        2. ``default_author`` stored in conversation metadata (set at run-start or by
           a rule, e.g. the shared mailbox's configured default responder name).
        3. None — no author resolved; autonomous send must remain gated.
        """
        explicit = args.get("author")
        if isinstance(explicit, str) and explicit.strip():
            return explicit.strip()
        meta_author = conversation.metadata.get("default_author")
        if isinstance(meta_author, str) and meta_author.strip():
            return meta_author.strip()
        return None

    def approval_required_for_send_action(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        conversation: ConversationRecord,
    ) -> bool:
        """T-C.4 (soft single-reply): Autonomous send requires a resolved author.

        For AUTOMATED conversations, if no author can be resolved the send is
        gated to human review.  This is intentionally soft — no hard one-reply
        enforcement; it is the caller/org's responsibility to ensure at most one
        reply is sent for shared conversations.
        """
        if tool_name == "email.send_draft":
            return conversation.automation_mode != AutomationMode.AUTOMATED
        effective_mode = self._effective_mode(conversation, arguments.get("mode"))
        if effective_mode == "draft":
            return False
        if conversation.automation_mode != AutomationMode.AUTOMATED:
            return True
        # T-C.4: only the shared org run has ambiguous sender identity. A personal /
        # single-mailbox automated send is authored by its own mailbox and proceeds
        # as before (no new gate). Gate the org-shared autonomous case unless an
        # author is resolved (a configured default responder / in-context identity).
        if conversation.orchestration_mode != OrchestrationMode.ORG_SHARED:
            return False
        resolved_author = self._resolve_author(arguments, conversation)
        return resolved_author is None

    def _mime_overview(self, raw_message: RawMessage) -> dict[str, Any]:
        mime_parts: list[str] = []
        if raw_message.text_body:
            mime_parts.append("text/plain")
        if raw_message.html_body:
            mime_parts.append("text/html")
        mime_parts.extend(attachment.mime_type for attachment in raw_message.attachments)
        return {"parts": mime_parts, "attachment_count": len(raw_message.attachments)}

    def _sanitize_html(self, html_body: str) -> str:
        # T05.A2: allowlist sanitizer (parses the tree) replaces the old
        # regex strip, which was bypassable. Backend half of the rich-HTML editor.
        return sanitize_html(html_body)

    def _html_to_text(self, html_body: str) -> str:
        return html_to_text(html_body)

    def _text_to_html(self, text_body: str) -> str:
        return text_to_html(text_body)

    def _markdown_to_html(self, text_body: str) -> str:
        # T05.A2: real Markdown→HTML (lists/links/emphasis/code), sanitized.
        return render_markdown(text_body)

    def _trim_quoted(self, content: str, include_quoted: bool) -> str:
        if include_quoted:
            return content
        match = QUOTE_MARKER_RE.search(content)
        if match is None:
            return content
        return content[: match.start()].rstrip()

    def _body_preview(self, message: OutboundMessage) -> str:
        source = message.text_body or self._html_to_text(message.html_body or "")
        return source[:200]

    def _string_list_arg(self, value: Any, *, field_name: str) -> list[str]:
        if value is None:
            return []
        if not isinstance(value, list) or any(not isinstance(item, str) or not item for item in value):
            raise ToolValidationError(f"{field_name} must be an array of non-empty strings")
        return list(value)

    def _first_address(self, header_value: str) -> str:
        addresses = self._addresses(header_value)
        return addresses[0] if addresses else ""

    def _addresses(self, header_value: str) -> list[str]:
        addresses: list[str] = []
        for part in header_value.split(","):
            segment = part.strip()
            if "<" in segment and ">" in segment:
                addresses.append(segment.split("<", 1)[1].split(">", 1)[0].strip())
            elif segment:
                addresses.append(segment)
        return [address for address in addresses if address]



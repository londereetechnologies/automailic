"""MessageReadMixin for EmailToolService."""

from __future__ import annotations

import logging
import re

from automailic.email_rendering import RenderedBody, render_body
from automailic.message_ids import agent_message_id as compute_agent_message_id, min_collision_free_length
from automailic.tool_framework import ToolExecutionContext, ToolValidationError
from typing import Any

logger = logging.getLogger(__name__)


def _handle(record) -> str:
    """The LLM-safe handle for a message: the short deterministic hash, never the RFC id."""
    from automailic.message_ids import agent_message_id

    return record.agent_message_id or agent_message_id(record.message_id)

class MessageReadMixin:
    async def message_get_metadata(self, args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        """Return the curated metadata for a message.

        Surfaces the agent-useful subset: From, To, Cc, Subject, Date,
        agent_message_id, and the attachment manifest (filename + size).
        Raw headers are *not* included here; use ``message.get_headers``
        explicitly when the raw header block is needed.
        """
        message_record, mailbox, driver, provider_message_id = await self._resolve_message(args, context)
        raw_message = await driver.get_message(mailbox.id, provider_message_id)
        all_records = await self._persistence.list_messages_by_conversation(
            context.tenant_id, context.conversation_id
        )
        all_message_ids = [r.message_id for r in all_records]
        length = min_collision_free_length(all_message_ids)
        short_id = compute_agent_message_id(message_record.message_id)[:length]
        return {
            "agent_message_id": short_id,
            "agent_message_id": _handle(message_record),
            "from": raw_message.raw_headers.get("From", ""),
            "to": raw_message.raw_headers.get("To", ""),
            "cc": raw_message.raw_headers.get("Cc", ""),
            "subject": raw_message.raw_headers.get("Subject", message_record.subject),
            "date": raw_message.raw_headers.get("Date", message_record.date.isoformat()),
            "attachment_count": len(raw_message.attachments),
            "attachments": [
                {
                    "attachment_id": att.id,
                    "filename": att.filename,
                    "mime_type": att.mime_type,
                    "size_bytes": att.size_bytes,
                }
                for att in raw_message.attachments
            ],
            "flags": dict(raw_message.flags),
            "labels": list(raw_message.labels or raw_message.folders),
        }

    async def message_get_body(self, args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        _, mailbox, driver, provider_message_id = await self._resolve_message(args, context)
        raw_message = await driver.get_message(mailbox.id, provider_message_id)
        include_quoted = bool(args.get("include_quoted", False))
        body_format = str(args.get("format", "plain_text"))
        plain_text = self._trim_quoted(
            raw_message.text_body or self._html_to_text(raw_message.html_body or ""),
            include_quoted,
        )
        sanitized_html = self._trim_quoted(
            self._sanitize_html(raw_message.html_body or self._text_to_html(raw_message.text_body or "")),
            include_quoted,
        )
        if body_format == "raw_html":
            body = sanitized_html
        elif body_format == "simplified_html":
            body = sanitized_html
        elif body_format in {"markdown", "plain_text"}:
            body = plain_text
        else:
            raise ToolValidationError(f"unsupported body format: {body_format}")
        return {
            "body": body,
            "format": body_format,
            "char_count": len(body),
            "truncated": False,
        }

    async def message_inspect_body(self, args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        """Inspect a message body slice in the requested format.

        Unlike ``message.get_body``, this tool:
        - Returns the **full** body (including quoted history that the projector
          stripped for brevity) — UI-parity expand.
        - Supports character-level slicing via ``offset`` + ``length`` so the
          agent can page through large bodies without fetching the whole text.
        - Reports ``total_chars``, the ``[offset, end]`` range shown, and a
          truncation notice when the slice does not cover the whole body.

        The ``format`` controls which rendering pipeline is used (markdown,
        simplified_html, or raw_html).  Offsets are format-scoped: chars in
        one format do not correspond to chars in another.
        """
        _, mailbox, driver, provider_message_id = await self._resolve_message(args, context)
        raw_message = await driver.get_message(mailbox.id, provider_message_id)

        body_format_str = str(args.get("format") or "plain_text")
        offset_raw = args.get("offset")
        offset = int(offset_raw) if offset_raw is not None else 0
        length_arg = args.get("length")
        char_budget = int(length_arg) if length_arg is not None else 25_000

        # Map caller-supplied format to the rendering pipeline formats.
        if body_format_str in {"plain_text", "markdown"}:
            render_format = "markdown"
        elif body_format_str == "simplified_html":
            render_format = "simplified_html"
        elif body_format_str == "raw_html":
            # raw_html: return the sanitized HTML directly without further conversion.
            sanitized = self._sanitize_html(raw_message.html_body or "")
            total_chars = len(sanitized)
            # Negative offset counts from the end (footer-first reading); see render_body.
            resolved_offset = total_chars + offset if offset < 0 else offset
            start = max(0, min(resolved_offset, total_chars))
            end = min(total_chars, start + char_budget)
            sliced = sanitized[start:end]
            truncation_notice = (
                f"[body truncated — showing chars {start}–{end} of {total_chars} (raw_html)]"
                if (total_chars > char_budget or start > 0)
                else ""
            )
            return {
                "body": sliced,
                "format": "raw_html",
                "total_chars": total_chars,
                "slice": [start, end],
                "truncation_notice": truncation_notice,
            }
        else:
            raise ToolValidationError(f"unsupported body format: {body_format_str!r}")

        rendered: RenderedBody = render_body(
            raw_message.html_body,
            raw_message.text_body,
            format=render_format,
            char_budget=char_budget,
            offset=offset,
        )
        return {
            "body": rendered.content,
            "format": body_format_str,
            "total_chars": rendered.total_chars,
            "slice": list(rendered.slice),
            "truncation_notice": rendered.truncation_notice,
        }

    async def message_get_headers(self, args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        """Return a message's raw headers, optionally filtered by a search ``pattern``.

        With no ``pattern`` the full header set is returned. With one, only headers whose key
        and/or value matches the (case-insensitive regex) pattern are returned — e.g.
        ``pattern='unsub'`` surfaces ``List-Unsubscribe`` / ``List-Unsubscribe-Post`` from a
        large header block without paging the whole thing. ``match_on`` ('key' | 'value' |
        'both', default 'both') scopes where the pattern is applied.
        """
        _, mailbox, driver, provider_message_id = await self._resolve_message(args, context)
        headers = await driver.get_message_headers(mailbox.id, provider_message_id)

        pattern = args.get("pattern")
        if pattern is not None:
            if not isinstance(pattern, str) or not pattern:
                raise ToolValidationError("pattern must be a non-empty string")
            try:
                regex = re.compile(pattern, re.IGNORECASE)
            except re.error as exc:
                raise ToolValidationError(f"invalid pattern: {exc}")
            match_on = str(args.get("match_on") or "both")
            if match_on not in {"key", "value", "both"}:
                raise ToolValidationError("match_on must be one of: key, value, both")

            def _hit(name: str, value: str) -> bool:
                if match_on == "key":
                    return regex.search(name) is not None
                if match_on == "value":
                    return regex.search(value) is not None
                return regex.search(name) is not None or regex.search(value) is not None

            headers = {name: value for name, value in headers.items() if _hit(name, value)}

        header_block = "\n".join(f"{name}: {value}" for name, value in headers.items())
        return {"headers": headers, "header_block": header_block, "count": len(headers)}


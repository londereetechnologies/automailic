"""Approval previews for outbound email: the reviewer sees exactly what will be sent.

``email_approval_preview`` is the ``ToolDefinition.approval_preview`` hook for the
send-capable email tools. It assembles the message through the SAME ``_prepare_*`` path the
executor uses, then returns:

- ``preview`` — ``{"kind": "email", "action", "mode", "to", "cc", "bcc", "subject",
  "body_html" (sanitized), "body_text", "reply_to_message_id"?, "attachments": [chip, …]}``;
- ``description`` — a human line for the approval request ("Send reply to Jane Smith —
  2 attachments");
- ``arguments`` — the call's arguments with every ``file_ref`` attachment pinned to the
  exact ``version`` + ``sha256`` the reviewer saw (``email.send_draft``: pinned to the
  draft's ``expected_version``), so approval executes exactly the reviewed bytes.
"""

from __future__ import annotations

import json
import logging
from email.utils import getaddresses
from typing import Any

from automailic.email_tools.attachments import chip_summary, draft_attachment_details
from automailic.email_tools.compose import PreparedEmail
from automailic.html_email import sanitize_html
from automailic.persistence.base import PersistenceNotFoundError
from automailic.tool_framework import ApprovalPreview, ToolExecutionContext, ToolValidationError

logger = logging.getLogger(__name__)

# Budgets (JSON-encoded bytes) that keep a preview well inside one event payload.
PREVIEW_HTML_BUDGET = 20 * 1024
PREVIEW_TEXT_BUDGET = 6 * 1024

_ACTION_VERBS = {
    ("reply", "send"): "Send reply to",
    ("compose", "send"): "Send email to",
    ("forward", "send"): "Forward to",
    ("reply", "draft"): "Save reply draft to",
    ("compose", "draft"): "Save draft to",
    ("forward", "draft"): "Save forward draft to",
}


def _json_size(value: str) -> int:
    return len(json.dumps(value))


def _fit(text: str, budget: int) -> tuple[str, bool]:
    """Shrink ``text`` until its JSON encoding fits ``budget`` (True when shortened)."""
    if _json_size(text) <= budget:
        return text, False
    cut = text
    while cut and _json_size(cut) > budget:
        cut = cut[: max(0, int(len(cut) * budget / _json_size(cut) * 0.9))]
    return cut, True


def _display_names(*header_values: str | None) -> dict[str, str]:
    names: dict[str, str] = {}
    for name, address in getaddresses([value for value in header_values if value]):
        if address and name:
            names.setdefault(address.lower(), name)
    return names


def _who(recipients: list[str], names: dict[str, str]) -> str:
    if not recipients:
        return "(no recipients)"
    first_name, first_address = (getaddresses([recipients[0]]) or [("", recipients[0])])[0]
    label = first_name or names.get((first_address or recipients[0]).lower()) or first_address or recipients[0]
    return label if len(recipients) == 1 else f"{label} +{len(recipients) - 1}"


def _with_attachments(text: str, count: int) -> str:
    if not count:
        return text
    return f"{text} — {count} attachment{'s' if count != 1 else ''}"


class ApprovalPreviewMixin:
    async def email_approval_preview(
        self, args: dict[str, Any], context: ToolExecutionContext
    ) -> ApprovalPreview | None:
        tool_name = context.tool_name
        if tool_name == "email.send_draft":
            return await self._send_draft_approval_preview(args, context)
        prepare = {
            "email.reply": self._prepare_reply,
            "email.compose": self._prepare_compose,
            "email.forward": self._prepare_forward,
        }.get(tool_name)
        if prepare is None:
            return None
        prepared: PreparedEmail = await prepare(args, context)
        pinned = dict(args)
        if prepared.pinned_attachment_args is not None:
            pinned["attachments"] = prepared.pinned_attachment_args
        outbound = prepared.outbound
        preview = self._email_preview_body(
            outbound.html_body,
            outbound.text_body,
            authored_html=prepared.authored_html if prepared.action == "reply" else None,
        )
        preview.update(
            {
                "action": prepared.action,
                "mode": prepared.mode,
                "to": list(outbound.to),
                "cc": list(outbound.cc),
                "bcc": list(outbound.bcc),
                "subject": outbound.subject,
                "attachments": [chip_summary(meta) for meta in prepared.attachments],
            }
        )
        names: dict[str, str] = {}
        if prepared.message_record is not None:
            preview["reply_to_message_id"] = prepared.message_record.message_id
        if prepared.original is not None:
            headers = prepared.original.raw_headers
            names = _display_names(headers.get("From"), headers.get("Reply-To"), headers.get("To"), headers.get("Cc"))
            if headers.get("From"):
                preview["reply_to_from"] = headers["From"]
        recipients = [*outbound.to, *outbound.cc]
        verb = _ACTION_VERBS.get((prepared.action, prepared.mode), "Send email to")
        description = _with_attachments(f"{verb} {_who(recipients, names)}", len(prepared.attachments))
        return ApprovalPreview(preview=preview, description=description, arguments=pinned)

    async def _send_draft_approval_preview(
        self, args: dict[str, Any], context: ToolExecutionContext
    ) -> ApprovalPreview | None:
        draft_id = str(args.get("draft_id"))
        try:
            artifact = await self._require_draft_artifact(context.tenant_id, draft_id, context)
        except PersistenceNotFoundError as exc:
            raise ToolValidationError(f"no draft with id {draft_id!r}") from exc
        if artifact.state in {"sent", "discarded"}:
            # Nothing reviewable; the executor answers idempotently / refuses.
            return None
        content = dict(artifact.content)
        kind = str(artifact.metadata.get("kind") or "standalone")
        action = {"reply": "reply", "forward": "forward"}.get(kind, "compose")
        to = [str(address) for address in content.get("to") or []]
        cc = [str(address) for address in content.get("cc") or []]
        bcc = [str(address) for address in content.get("bcc") or []]
        details = draft_attachment_details(content)
        preview = self._email_preview_body(content.get("body_html"), content.get("body"))
        preview.update(
            {
                "action": "send_draft",
                "draft_kind": kind,
                "mode": "send",
                "draft_id": artifact.id,
                "draft_version": artifact.version,
                "to": to,
                "cc": cc,
                "bcc": bcc,
                "subject": str(content.get("subject") or ""),
                "attachments": [
                    {**chip_summary({k: v for k, v in detail.items() if k != "id"}), "draft_id": artifact.id, "attachment_id": detail["id"]}
                    for detail in details
                ],
            }
        )
        if content.get("in_reply_to"):
            preview["reply_to_message_id"] = str(content["in_reply_to"])
        verb = _ACTION_VERBS.get((action, "send"), "Send email to")
        description = _with_attachments(f"{verb} {_who([*to, *cc], {})}", len(details))
        return ApprovalPreview(
            preview=preview,
            description=description,
            arguments={**args, "expected_version": artifact.version},
            target_draft_id=artifact.id,
        )

    def _email_preview_body(
        self, html_body: Any, text_body: Any, *, authored_html: str | None = None
    ) -> dict[str, Any]:
        """Sanitized, size-bounded body fields. When the full reply (with the quoted original)
        is too large, the agent-authored part is shown and the omission is flagged."""
        text = str(text_body or "")
        html = sanitize_html(str(html_body)) if html_body else self._text_to_html(text)
        fields: dict[str, Any] = {"kind": "email"}
        if _json_size(html) > PREVIEW_HTML_BUDGET and authored_html:
            html = sanitize_html(authored_html)
            fields["quote_omitted"] = True
        html, html_cut = _fit(html, PREVIEW_HTML_BUDGET)
        if html_cut:
            html = sanitize_html(html)  # close whatever the cut left open
        text, text_cut = _fit(text or self._html_to_text(html), PREVIEW_TEXT_BUDGET)
        if html_cut or text_cut:
            fields["body_truncated"] = True
        fields["body_html"] = html
        fields["body_text"] = text
        return fields

"""Tool-input models for the built-in email tools."""

from __future__ import annotations

import logging

from automailic.tool_schema import AGENT_HIDDEN, ToolInput
from pydantic import Field
from typing import Any, Literal

logger = logging.getLogger(__name__)

# The outbound-attachment argument contract (see email_tools.attachments), shared by every
# tool that attaches files so the agent sees one precise description.
ATTACHMENTS_DESCRIPTION = (
    "Attachments. Each item is EITHER a file from this conversation's virtual file system "
    '({"file_ref": "/workspace/…" for a generated file, or "/mail/<agent_message_id>/<filename>" for an '
    'existing email attachment; optional "version" to attach an exact /workspace version, optional '
    '"filename"/"mime_type" overrides) OR inline ({"filename", "mime_type", "content", "encoding"?}): '
    "content is decoded as base64 when encoding is \"base64\", or when mime_type is not a text type "
    "(text/*, JSON, XML, …) and content is valid base64; otherwise it is sent as UTF-8 text "
    '(pass encoding "utf-8" to force text). Prefer file_ref for generated documents.'
)

class MessageGetMetadataInput(ToolInput):
    agent_message_id: str | None = Field(
        default=None,
        description=(
            "Short agent-facing message id (8-hex prefix shown in the projected turn, "
            "e.g. '3f9a1c8e').  Preferred over message_id."
        ),
    )
    message_id: str | None = Field(
        json_schema_extra=AGENT_HIDDEN, default=None,
        description="Full canonical RFC 2822 message id.  Use agent_message_id instead when available.",
    )


class MessageGetBodyInput(ToolInput):
    agent_message_id: str | None = Field(
        default=None,
        description="Short agent-facing message id (8-hex prefix).  Preferred over message_id.",
    )
    message_id: str | None = Field(
        json_schema_extra=AGENT_HIDDEN, default=None,
        description="Full canonical RFC 2822 message id (back-compat).  Prefer agent_message_id.",
    )
    format: Literal["plain_text", "markdown", "simplified_html", "raw_html"] | None = Field(
        default=None, description="Body output format."
    )
    include_quoted: bool | None = Field(default=None, description="Include quoted reply text.")


class MessageInspectBodyInput(ToolInput):
    agent_message_id: str | None = Field(
        default=None,
        description=(
            "Short agent-facing message id (8-hex prefix shown in the projected turn). "
            "Preferred over message_id."
        ),
    )
    message_id: str | None = Field(
        json_schema_extra=AGENT_HIDDEN, default=None,
        description="Full canonical RFC 2822 message id (back-compat).  Prefer agent_message_id.",
    )
    format: Literal["plain_text", "markdown", "simplified_html", "raw_html"] | None = Field(
        default=None,
        description=(
            "Rendering format for the body.  "
            "'plain_text' and 'markdown' both produce Markdown output.  "
            "'simplified_html' keeps HTML structure with styling stripped.  "
            "'raw_html' returns sanitized raw HTML.  "
            "Defaults to 'plain_text'."
        ),
    )
    offset: int | None = Field(
        default=None,
        description=(
            "Starting character offset into the rendered body (format-scoped).  "
            "Defaults to 0.  NEGATIVE offsets count from the END — e.g. offset=-2000 "
            "returns the last 2000 chars, the quickest way to read a newsletter footer "
            "(where the unsubscribe link usually is) without first fetching total_chars."
        ),
    )
    length: int | None = Field(
        default=None,
        description=(
            "Maximum number of characters to return.  "
            "Defaults to 25 000.  Use with offset to page through large bodies."
        ),
    )


class MessageGetHeadersInput(ToolInput):
    agent_message_id: str | None = Field(
        default=None,
        description="Short agent-facing message id (8-hex prefix).  Preferred over message_id.",
    )
    message_id: str | None = Field(
        json_schema_extra=AGENT_HIDDEN, default=None,
        description="Full canonical RFC 2822 message id (back-compat).  Prefer agent_message_id.",
    )
    pattern: str | None = Field(
        default=None,
        description=(
            "Optional case-insensitive regex. When set, only headers whose key and/or value "
            "match are returned — e.g. 'unsub' surfaces List-Unsubscribe / List-Unsubscribe-Post "
            "from a large header block. Omit to return all headers."
        ),
    )
    match_on: Literal["key", "value", "both"] | None = Field(
        default=None,
        description="Where to apply `pattern`: 'key', 'value', or 'both' (default).",
    )


class _AttachmentItem(ToolInput):
    filename: str = Field(description="Attachment filename.")
    mime_type: str = Field(description="MIME type of the attachment.")
    content: str | None = Field(default=None, description="Attachment content.")


class EmailComposeInput(ToolInput):
    to: list[str] = Field(description="Recipient email addresses.")
    subject: str = Field(description="Email subject line.")
    body: str = Field(description="Plain-text body content.")
    cc: list[str] | None = Field(default=None, description="CC recipients.")
    bcc: list[str] | None = Field(default=None, description="BCC recipients.")
    body_html: str | None = Field(default=None, description="Optional HTML body.")
    signature: bool | dict[str, Any] | None = Field(
        default=None,
        description="Signature override: false to suppress, or {text, html} to override the mailbox default. Omit to use the configured mailbox signature.",
    )
    mode: Literal["send", "draft"] | None = Field(
        default=None, description="'send' or 'draft'. Defaults to conversation automation mode."
    )
    attachments: list[dict[str, Any]] | None = Field(default=None, description=ATTACHMENTS_DESCRIPTION)
    author: str | None = Field(
        default=None,
        description=(
            "Identity to carry as the outbound author (display name or address). "
            "HITL approver is the default author when not set. "
            "Autonomous send requires a resolved author; omitting it for an autonomous "
            "send gates the action to human review."
        ),
    )


class _MessageRefMixin(ToolInput):
    """Shared agent_message_id / message_id fields for message-selecting tools."""

    agent_message_id: str | None = Field(
        default=None,
        description="Short agent-facing message id (8-hex prefix shown in the projected turn).  Preferred.",
    )
    message_id: str | None = Field(
        json_schema_extra=AGENT_HIDDEN, default=None,
        description="Full canonical RFC 2822 message id (back-compat).  Prefer agent_message_id.",
    )


class EmailReplyInput(_MessageRefMixin):
    body: str = Field(description="Plain-text reply body.")
    body_html: str | None = Field(default=None, description="Optional HTML body.")
    signature: bool | dict[str, Any] | None = Field(
        default=None,
        description="Signature override: false to suppress, or {text, html} to override the mailbox default.",
    )
    mode: Literal["send", "draft"] | None = Field(default=None, description="'send' or 'draft'.")
    reply_all: bool | None = Field(default=None, description="Reply to all recipients.")
    include_quoted: bool | None = Field(
        default=None, description="Append the quoted original below the reply (default true)."
    )
    attachments: list[dict[str, Any]] | None = Field(default=None, description=ATTACHMENTS_DESCRIPTION)
    author: str | None = Field(
        default=None,
        description=(
            "Identity to carry as the outbound author (display name or address). "
            "HITL approver is the default author when not set. "
            "Autonomous send requires a resolved author; omitting it for an autonomous "
            "send gates the action to human review."
        ),
    )


class EmailForwardInput(_MessageRefMixin):
    to: list[str] = Field(description="Forward recipients.")
    cc: list[str] | None = Field(default=None, description="CC recipients.")
    bcc: list[str] | None = Field(default=None, description="BCC recipients.")
    body: str | None = Field(default=None, description="Optional forwarding note.")
    body_html: str | None = Field(default=None, description="Optional HTML forwarding note.")
    signature: bool | dict[str, Any] | None = Field(
        default=None,
        description="Signature override: false to suppress, or {text, html} to override the mailbox default.",
    )
    mode: Literal["send", "draft"] | None = Field(default=None, description="'send' or 'draft'.")
    attachments: list[dict[str, Any]] | None = Field(default=None, description="Additional attachments (the original's files are forwarded automatically). " + ATTACHMENTS_DESCRIPTION)
    author: str | None = Field(
        default=None,
        description=(
            "Identity to carry as the outbound author (display name or address). "
            "HITL approver is the default author when not set. "
            "Autonomous send requires a resolved author; omitting it for an autonomous "
            "send gates the action to human review."
        ),
    )


class EmailArchiveInput(_MessageRefMixin):
    pass


class EmailMoveInput(_MessageRefMixin):
    folder: str = Field(description="Target folder as email.list_folders names it (nested: 'Inbox/Projects').")


class EmailListFoldersInput(ToolInput):
    """List the mailbox's folders (or labels). No arguments."""


class EmailCreateFolderInput(ToolInput):
    name: str = Field(description="Folder (or label) name to create.")
    parent_id: str | None = Field(
        default=None, description="Optional parent folder id for nested folders."
    )


class EmailDeleteFolderInput(ToolInput):
    folder_id: str = Field(description="Provider id of the folder (or label) to delete.")


class ContactsSearchInput(ToolInput):
    query: str = Field(description="Name or address fragment to search the address book for.")
    limit: int | None = Field(default=None, description="Max results (default 10).")


class ContactsResolveInput(ToolInput):
    name: str = Field(description="A name or address to resolve to a single best-match contact.")


class CalendarFreeBusyInput(ToolInput):
    schedules: list[str] = Field(description="Email addresses to check availability for.")
    start: str = Field(description="Window start (ISO-8601 datetime).")
    end: str = Field(description="Window end (ISO-8601 datetime).")


class CalendarRespondInput(ToolInput):
    event_id: str = Field(description="Provider id of the calendar event to RSVP.")
    response: Literal["accept", "tentative", "decline"] = Field(description="The RSVP response.")
    comment: str | None = Field(default=None, description="Optional comment to send with the RSVP.")


class CalendarParseInviteInput(_MessageRefMixin):
    """Parse the ICS invite attached to a message into structured data."""


class EmailLabelInput(_MessageRefMixin):
    add: list[str] | None = Field(default=None, description="Labels to add.")
    remove: list[str] | None = Field(default=None, description="Labels to remove.")


class EmailFlagInput(_MessageRefMixin):
    flags: dict[str, Any] = Field(description="Flag updates, e.g. {'read': true, 'starred': false}.")


class EmailDeleteInput(_MessageRefMixin):
    permanent: bool | None = Field(
        default=None, description="Permanently delete instead of moving to trash."
    )


class EmailUpdateDraftInput(ToolInput):
    draft_id: str = Field(description="The draft artifact ID.")
    to: list[str] | None = Field(default=None, description="Updated recipients.")
    cc: list[str] | None = Field(default=None, description="Updated CC.")
    bcc: list[str] | None = Field(default=None, description="Updated BCC.")
    subject: str | None = Field(default=None, description="Updated subject.")
    body: str | None = Field(default=None, description="Updated plain-text body.")
    body_html: str | None = Field(default=None, description="Updated HTML body.")
    attachments: list[dict[str, Any]] | None = Field(
        default=None,
        description=(
            "Replaces the draft's FULL attachment set (omit to leave attachments unchanged). "
            'Keep a file the draft already has with {"attachment_id": "<id>"} (ids are returned by '
            "email.compose / email.reply / email.forward / email.update_draft); add files with the same "
            "forms as email.compose. " + ATTACHMENTS_DESCRIPTION
        ),
    )


class EmailSendDraftInput(ToolInput):
    draft_id: str = Field(description="The draft artifact ID to send.")
    # Set by the approval gate (never by the model): the draft version the reviewer saw.
    # A send approved for version N refuses to send a draft that has since changed.
    expected_version: int | None = Field(
        default=None,
        json_schema_extra=AGENT_HIDDEN,
        description="Draft version the send was approved for; the send fails if the draft changed.",
    )


class EmailDiscardDraftInput(ToolInput):
    draft_id: str = Field(description="The draft artifact ID.")
    reason: str | None = Field(default=None, description="Optional reason for discarding.")

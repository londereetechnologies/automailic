"""Built-in email tools package (split out of the former email_tools module)."""

from __future__ import annotations

from automailic.email_tools.text import HTML_TAG_RE, LIST_UNSUB_ENTRY_RE, QUOTE_MARKER_RE, _forward_header_line, build_forward_html, build_forward_text, html_to_text, join_text_sections, merge_html_sections, resolve_forwarded_attachments, text_to_html
from automailic.email_tools.models import CalendarFreeBusyInput, CalendarParseInviteInput, CalendarRespondInput, ContactsResolveInput, ContactsSearchInput, EmailArchiveInput, EmailComposeInput, EmailCreateFolderInput, EmailDeleteFolderInput, EmailDeleteInput, EmailDiscardDraftInput, EmailFlagInput, EmailForwardInput, EmailLabelInput, EmailMoveInput, EmailReplyInput, EmailSendDraftInput, EmailUpdateDraftInput, MessageGetBodyInput, MessageGetHeadersInput, MessageGetMetadataInput, MessageInspectBodyInput, _AttachmentItem, _MessageRefMixin
from automailic.email_tools.service import EmailToolService
from automailic.email_tools.registration import register_builtin_email_tools

__all__ = [
    "EmailToolService",
    "register_builtin_email_tools",
    "HTML_TAG_RE",
    "LIST_UNSUB_ENTRY_RE",
    "QUOTE_MARKER_RE",
    "_forward_header_line",
    "build_forward_html",
    "build_forward_text",
    "html_to_text",
    "join_text_sections",
    "merge_html_sections",
    "resolve_forwarded_attachments",
    "text_to_html",
    "CalendarFreeBusyInput",
    "CalendarParseInviteInput",
    "CalendarRespondInput",
    "ContactsResolveInput",
    "ContactsSearchInput",
    "EmailArchiveInput",
    "EmailComposeInput",
    "EmailCreateFolderInput",
    "EmailDeleteFolderInput",
    "EmailDeleteInput",
    "EmailDiscardDraftInput",
    "EmailFlagInput",
    "EmailForwardInput",
    "EmailLabelInput",
    "EmailMoveInput",
    "EmailReplyInput",
    "EmailSendDraftInput",
    "EmailUpdateDraftInput",
    "MessageGetBodyInput",
    "MessageGetHeadersInput",
    "MessageGetMetadataInput",
    "MessageInspectBodyInput",
    "_AttachmentItem",
    "_MessageRefMixin",
]

"""Registration of the built-in email tools."""

from __future__ import annotations

import logging

from automailic.domain import ConversationRecord
from automailic.tool_framework import SKILL_GATED_TAG, ToolApprovalResolver, ToolCategory, ToolDefinition, ToolExecutionContext, ToolRegistry, ToolSource
from automailic.tool_schema import ToolInput
from collections.abc import Callable
from typing import Any
from automailic.email_tools.models import CalendarFreeBusyInput, CalendarParseInviteInput, CalendarRespondInput, ContactsResolveInput, ContactsSearchInput, EmailArchiveInput, EmailComposeInput, EmailCreateFolderInput, EmailDeleteFolderInput, EmailDeleteInput, EmailListFoldersInput, EmailDiscardDraftInput, EmailFlagInput, EmailForwardInput, EmailLabelInput, EmailMoveInput, EmailReplyInput, EmailSendDraftInput, EmailUpdateDraftInput, MessageGetBodyInput, MessageGetHeadersInput, MessageGetMetadataInput, MessageInspectBodyInput

logger = logging.getLogger(__name__)
from automailic.email_tools.service import EmailToolService

async def register_builtin_email_tools(
    tool_registry: ToolRegistry,
    tenant_id: str,
    service: EmailToolService,
    *,
    persist: bool = False,
) -> list[ToolDefinition]:
    def send_action_approval_resolver(
        definition: ToolDefinition,
        args: dict[str, Any],
        context: ToolExecutionContext,
        conversation: ConversationRecord,
    ) -> bool:
        del context
        return service.approval_required_for_send_action(definition.name, args, conversation)

    definitions_and_executors: list[
        tuple[
            ToolDefinition,
            Callable[[dict[str, Any], ToolExecutionContext], Any],
            ToolApprovalResolver | None,
            type[ToolInput],
        ]
    ] = [
        (
            ToolDefinition(
                id="builtin_message_get_metadata",
                tenant_id=tenant_id,
                name="message.get_metadata",
                description=(
                    "Return curated metadata for a conversation message: From, To, Cc, "
                    "Subject, Date, agent_message_id, and the attachment manifest "
                    "(filename + size).  Use this as the first step when inspecting a "
                    "message.  Raw headers are intentionally excluded; call "
                    "message.get_headers only when routing/DKIM/X-header details are "
                    "explicitly needed."
                ),
                source=ToolSource.BUILTIN,
                category=ToolCategory.MEDIA_READING,
            ),
            service.message_get_metadata,
            None,
            MessageGetMetadataInput,
        ),
        (
            ToolDefinition(
                id="builtin_message_get_body",
                tenant_id=tenant_id,
                name="message.get_body",
                description="Return a formatted message body for a conversation message.",
                source=ToolSource.BUILTIN,
                category=ToolCategory.MEDIA_READING,
            ),
            service.message_get_body,
            None,
            MessageGetBodyInput,
        ),
        (
            ToolDefinition(
                id="builtin_message_inspect_body",
                tenant_id=tenant_id,
                name="message.inspect_body",
                requires=['mailbox'],
                description=(
                    "Inspect any slice of a message body in the requested format, "
                    "returning the FULL body (including quoted history stripped by the "
                    "projector for context brevity) — UI-parity expand.  "
                    "Supports character-level paging via offset + length.  "
                    "Reports total_chars, the [offset, end] slice shown, and a "
                    "truncation notice when applicable."
                ),
                source=ToolSource.BUILTIN,
                category=ToolCategory.MEDIA_READING,
            ),
            service.message_inspect_body,
            None,
            MessageInspectBodyInput,
        ),
        (
            ToolDefinition(
                id="builtin_message_get_headers",
                tenant_id=tenant_id,
                name="message.get_headers",
                description=(
                    "Return the raw header block for a conversation message.  "
                    "Not part of default inspection flows — use message.get_metadata "
                    "for the curated subset (From/To/Cc/Subject/Date/attachments).  "
                    "Call this only when routing, DKIM, or X-* headers are explicitly needed."
                ),
                source=ToolSource.BUILTIN,
                category=ToolCategory.MEDIA_READING,
            ),
            service.message_get_headers,
            None,
            MessageGetHeadersInput,
        ),
        (
            ToolDefinition(
                id="builtin_email_compose",
                tenant_id=tenant_id,
                name="email.compose",
                requires=['mailbox'],
                description="Compose a new outbound message as a send or draft action.",
                source=ToolSource.BUILTIN,
                category=ToolCategory.EMAIL_ACTIONS,
                side_effects=True,
                requires_approval=True,
                approval_preview=service.email_approval_preview,
            ),
            service.email_compose,
            send_action_approval_resolver,
            EmailComposeInput,
        ),
        (
            ToolDefinition(
                id="builtin_email_reply",
                tenant_id=tenant_id,
                name="email.reply",
                requires=['mailbox'],
                description="Reply to a conversation message as a send or draft action.",
                source=ToolSource.BUILTIN,
                category=ToolCategory.EMAIL_ACTIONS,
                side_effects=True,
                requires_approval=True,
                approval_preview=service.email_approval_preview,
            ),
            service.email_reply,
            send_action_approval_resolver,
            EmailReplyInput,
        ),
        (
            ToolDefinition(
                id="builtin_email_forward",
                tenant_id=tenant_id,
                name="email.forward",
                requires=['mailbox'],
                description="Forward a conversation message as a send or draft action.",
                source=ToolSource.BUILTIN,
                category=ToolCategory.EMAIL_ACTIONS,
                side_effects=True,
                requires_approval=True,
                approval_preview=service.email_approval_preview,
            ),
            service.email_forward,
            send_action_approval_resolver,
            EmailForwardInput,
        ),
        (
            ToolDefinition(
                id="builtin_email_archive",
                tenant_id=tenant_id,
                name="email.archive",
                requires=['mailbox'],
                description="Archive a conversation message in the backing mailbox.",
                source=ToolSource.BUILTIN,
                category=ToolCategory.EMAIL_ACTIONS,
                side_effects=True,
                requires_approval=False,
            ),
            service.email_archive,
            None,
            EmailArchiveInput,
        ),
        (
            ToolDefinition(
                id="builtin_email_move",
                tenant_id=tenant_id,
                name="email.move",
                requires=['mailbox'],
                description="Move a conversation message to another mailbox folder.",
                source=ToolSource.BUILTIN,
                category=ToolCategory.EMAIL_ACTIONS,
                side_effects=True,
                requires_approval=False,
            ),
            service.email_move,
            None,
            EmailMoveInput,
        ),
        (
            ToolDefinition(
                id="builtin_email_list_folders",
                tenant_id=tenant_id,
                name="email.list_folders",
                requires=['mailbox'],
                description=(
                    "List every folder (or label) in the mailbox by its actual provider name; "
                    "folders nested inside another are listed by path, e.g. 'Inbox/Projects'. "
                    "Use this to discover the real folder tree before moving mail or routing a "
                    "rule — folder names vary by provider (e.g. Microsoft 365 names the junk "
                    "folder 'Junk Email', not 'Junk'), so read them rather than guessing, and "
                    "name a folder exactly as listed."
                ),
                source=ToolSource.BUILTIN,
                category=ToolCategory.MEDIA_READING,
            ),
            service.email_list_folders,
            None,
            EmailListFoldersInput,
        ),
        (
            ToolDefinition(
                id="builtin_email_create_folder",
                tenant_id=tenant_id,
                name="email.create_folder",
                requires=['mailbox'],
                description="Create a mailbox folder (or label) for organizing mail.",
                source=ToolSource.BUILTIN,
                category=ToolCategory.EMAIL_ACTIONS,
                side_effects=True,
                requires_approval=False,
            ),
            service.email_create_folder,
            None,
            EmailCreateFolderInput,
        ),
        (
            ToolDefinition(
                id="builtin_email_delete_folder",
                tenant_id=tenant_id,
                name="email.delete_folder",
                requires=['mailbox'],
                description="Delete a mailbox folder (or label) by its provider id.",
                source=ToolSource.BUILTIN,
                category=ToolCategory.EMAIL_ACTIONS,
                side_effects=True,
                requires_approval=True,
            ),
            service.email_delete_folder,
            None,
            EmailDeleteFolderInput,
        ),
        (
            ToolDefinition(
                id="builtin_contacts_search",
                tenant_id=tenant_id,
                name="contacts.search",
                requires=['mailbox'],
                description="Search the address book (provider contacts + local history) for matching people.",
                source=ToolSource.BUILTIN,
                category=ToolCategory.EMAIL_ACTIONS,
            ),
            service.contacts_search,
            None,
            ContactsSearchInput,
        ),
        (
            ToolDefinition(
                id="builtin_contacts_resolve",
                tenant_id=tenant_id,
                name="contacts.resolve",
                requires=['mailbox'],
                description="Resolve a name or address to a single best-match contact (name → email).",
                source=ToolSource.BUILTIN,
                category=ToolCategory.EMAIL_ACTIONS,
            ),
            service.contacts_resolve,
            None,
            ContactsResolveInput,
        ),
        (
            ToolDefinition(
                id="builtin_calendar_free_busy",
                tenant_id=tenant_id,
                name="calendar.free_busy",
                requires=['mailbox', 'mailbox:calendar'],
                description="Check calendar availability (free/busy) for one or more people over a time window.",
                source=ToolSource.BUILTIN,
                category=ToolCategory.EMAIL_ACTIONS,
            ),
            service.calendar_free_busy,
            None,
            CalendarFreeBusyInput,
        ),
        (
            ToolDefinition(
                id="builtin_calendar_respond",
                tenant_id=tenant_id,
                name="calendar.respond",
                requires=['mailbox', 'mailbox:calendar'],
                description="RSVP to a calendar invite (accept, tentative, or decline).",
                source=ToolSource.BUILTIN,
                category=ToolCategory.EMAIL_ACTIONS,
                side_effects=True,
                requires_approval=True,
            ),
            service.calendar_respond,
            None,
            CalendarRespondInput,
        ),
        (
            ToolDefinition(
                id="builtin_calendar_parse_invite",
                tenant_id=tenant_id,
                name="calendar.parse_invite",
                requires=['mailbox'],
                description="Parse the ICS calendar invite attached to a message into structured time/organizer/attendees.",
                source=ToolSource.BUILTIN,
                category=ToolCategory.EMAIL_ACTIONS,
            ),
            service.calendar_parse_invite,
            None,
            CalendarParseInviteInput,
        ),
        (
            ToolDefinition(
                id="builtin_email_label",
                tenant_id=tenant_id,
                name="email.label",
                requires=['mailbox', 'mailbox:labels'],
                description="Add or remove labels on a conversation message.",
                source=ToolSource.BUILTIN,
                category=ToolCategory.EMAIL_ACTIONS,
                side_effects=True,
                requires_approval=False,
            ),
            service.email_label,
            None,
            EmailLabelInput,
        ),
        (
            ToolDefinition(
                id="builtin_email_flag",
                tenant_id=tenant_id,
                name="email.flag",
                requires=['mailbox'],
                description="Apply normalized flag updates to a conversation message.",
                source=ToolSource.BUILTIN,
                category=ToolCategory.EMAIL_ACTIONS,
                side_effects=True,
                requires_approval=False,
            ),
            service.email_flag,
            None,
            EmailFlagInput,
        ),
        (
            ToolDefinition(
                id="builtin_email_delete",
                tenant_id=tenant_id,
                name="email.delete",
                requires=['mailbox'],
                description="Delete a conversation message from the backing mailbox.",
                source=ToolSource.BUILTIN,
                category=ToolCategory.EMAIL_ACTIONS,
                side_effects=True,
                requires_approval=True,
            ),
            service.email_delete,
            None,
            EmailDeleteInput,
        ),
        (
            ToolDefinition(
                id="builtin_email_update_draft",
                tenant_id=tenant_id,
                name="email.update_draft",
                requires=['mailbox'],
                description="Update a persisted email draft artifact and the backing provider draft.",
                source=ToolSource.BUILTIN,
                category=ToolCategory.EMAIL_ACTIONS,
                side_effects=True,
                requires_approval=False,
            ),
            service.email_update_draft,
            None,
            EmailUpdateDraftInput,
        ),
        (
            ToolDefinition(
                id="builtin_email_send_draft",
                tenant_id=tenant_id,
                name="email.send_draft",
                requires=['mailbox'],
                description="Send a persisted draft artifact through the active mailbox driver.",
                source=ToolSource.BUILTIN,
                category=ToolCategory.EMAIL_ACTIONS,
                side_effects=True,
                requires_approval=True,
                approval_preview=service.email_approval_preview,
            ),
            service.email_send_draft,
            send_action_approval_resolver,
            EmailSendDraftInput,
        ),
        (
            ToolDefinition(
                id="builtin_email_discard_draft",
                tenant_id=tenant_id,
                name="email.discard_draft",
                requires=['mailbox'],
                description="Discard a persisted draft artifact and delete the backing provider draft.",
                source=ToolSource.BUILTIN,
                category=ToolCategory.EMAIL_ACTIONS,
                side_effects=True,
                requires_approval=False,
            ),
            service.email_discard_draft,
            None,
            EmailDiscardDraftInput,
        ),
    ]

    registered: list[ToolDefinition] = []
    for definition, executor, approval_resolver, input_model in definitions_and_executors:
        registered.append(
            await tool_registry.register_tool(
                definition,
                executor=executor,
                approval_resolver=approval_resolver,
                input_model=input_model,
                persist=persist,
            )
        )
    return registered

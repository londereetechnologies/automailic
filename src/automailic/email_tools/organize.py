"""OrganizeMixin for EmailToolService."""

from __future__ import annotations

import logging

from automailic.email import folder_name_of, match_folder
from automailic.events import EmailArchivedPayload, EmailDeletedPayload, EmailFlaggedPayload, EmailLabeledPayload, EmailMovedPayload, EventType
from automailic.tool_framework import ToolExecutionContext, ToolValidationError
from typing import Any

logger = logging.getLogger(__name__)


def _handle(record) -> str:
    """The LLM-safe handle for a message: the short deterministic hash, never the RFC id."""
    from automailic.message_ids import agent_message_id

    return record.agent_message_id or agent_message_id(record.message_id)

class OrganizeMixin:
    async def email_archive(self, args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        message_record, mailbox, driver, provider_message_id = await self._resolve_message(args, context)
        raw_message = await driver.get_message(mailbox.id, provider_message_id)
        previous_folder = folder_name_of(raw_message) or (raw_message.labels or ["unknown"])[0]
        await driver.archive_message(mailbox.id, provider_message_id)
        conversation = await self._conversation(context)
        await self._emit_event(
            conversation,
            context,
            EventType.EMAIL_ARCHIVED,
            EmailArchivedPayload(message_id=message_record.message_id, from_folder=previous_folder),
        )
        return {"archived": True, "agent_message_id": _handle(message_record)}

    async def email_move(self, args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        message_record, mailbox, driver, provider_message_id = await self._resolve_message(args, context)
        target_folder = args.get("folder")
        if not isinstance(target_folder, str) or not target_folder:
            raise ToolValidationError("folder is required")
        available_folders = await driver.list_folders(mailbox.id)
        if available_folders:
            matches = match_folder(target_folder, available_folders)
            if len(matches) > 1:
                raise ToolValidationError(
                    f"folder '{target_folder}' is ambiguous; use its full path: {', '.join(matches)}"
                )
            if not matches:
                raise ToolValidationError(
                    f"unknown folder: {target_folder}. email.list_folders has the real names "
                    "(nested folders are paths, e.g. 'Inbox/Projects')."
                )
            target_folder = matches[0]
        raw_message = await driver.get_message(mailbox.id, provider_message_id)
        previous_folder = folder_name_of(raw_message) or (raw_message.labels or ["unknown"])[0]
        await driver.move_message(mailbox.id, provider_message_id, target_folder)
        conversation = await self._conversation(context)
        await self._emit_event(
            conversation,
            context,
            EventType.EMAIL_MOVED,
            EmailMovedPayload(
                message_id=message_record.message_id,
                from_folder=previous_folder,
                to_folder=target_folder,
            ),
        )
        return {
            "agent_message_id": _handle(message_record),
            "from_folder": previous_folder,
            "to_folder": target_folder,
        }

    async def email_list_folders(self, args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        del args
        mailbox, driver = await self._mailbox_and_driver(context)
        folders = await driver.list_folders(mailbox.id)
        return {"folders": list(folders)}

    async def email_create_folder(self, args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        mailbox, driver = await self._mailbox_and_driver(context)
        name = args.get("name")
        if not isinstance(name, str) or not name:
            raise ToolValidationError("name is required")
        parent_id = args.get("parent_id")
        folder_id = await driver.create_folder(
            mailbox.id, name, parent_id if isinstance(parent_id, str) and parent_id else None
        )
        return {"folder_id": folder_id, "name": name}

    async def email_delete_folder(self, args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        mailbox, driver = await self._mailbox_and_driver(context)
        folder_id = args.get("folder_id")
        if not isinstance(folder_id, str) or not folder_id:
            raise ToolValidationError("folder_id is required")
        await driver.delete_folder(mailbox.id, folder_id)
        return {"folder_id": folder_id, "deleted": True}

    async def email_label(self, args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        message_record, mailbox, driver, provider_message_id = await self._resolve_message(args, context)
        add_labels = self._string_list_arg(args.get("add"), field_name="add")
        remove_labels = self._string_list_arg(args.get("remove"), field_name="remove")
        if not add_labels and not remove_labels:
            raise ToolValidationError("at least one label must be added or removed")
        available_labels = await driver.list_labels(mailbox.id)
        if available_labels:
            unknown_labels = sorted(set([*add_labels, *remove_labels]) - set(available_labels))
            if unknown_labels:
                raise ToolValidationError(f"unknown labels: {', '.join(unknown_labels)}")
        if add_labels:
            await driver.add_labels(mailbox.id, provider_message_id, add_labels)
        if remove_labels:
            await driver.remove_labels(mailbox.id, provider_message_id, remove_labels)
        updated_labels = list((await driver.get_message(mailbox.id, provider_message_id)).labels)
        conversation = await self._conversation(context)
        await self._emit_event(
            conversation,
            context,
            EventType.EMAIL_LABELED,
            EmailLabeledPayload(
                message_id=message_record.message_id,
                labels=updated_labels,
                added=add_labels,
                removed=remove_labels,
            ),
        )
        return {
            "agent_message_id": _handle(message_record),
            "labels": updated_labels,
            "added": add_labels,
            "removed": remove_labels,
        }

    async def email_flag(self, args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        message_record, mailbox, driver, provider_message_id = await self._resolve_message(args, context)
        flags_patch = args.get("flags")
        if not isinstance(flags_patch, dict):
            raise ToolValidationError("flags must be an object")
        previous_flags = await driver.get_flags(mailbox.id, provider_message_id)
        await driver.set_flags(mailbox.id, provider_message_id, flags_patch)
        updated_flags = await driver.get_flags(mailbox.id, provider_message_id)
        conversation = await self._conversation(context)
        await self._emit_event(
            conversation,
            context,
            EventType.EMAIL_FLAGGED,
            EmailFlaggedPayload(
                message_id=message_record.message_id,
                flags_set=updated_flags,
                previous_flags=previous_flags,
            ),
        )
        return {"agent_message_id": _handle(message_record), "flags": updated_flags}

    async def email_delete(self, args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        message_record, mailbox, driver, provider_message_id = await self._resolve_message(args, context)
        permanent = bool(args.get("permanent", False))
        await driver.delete_message(mailbox.id, provider_message_id, permanent=permanent)
        conversation = await self._conversation(context)
        await self._emit_event(
            conversation,
            context,
            EventType.EMAIL_DELETED,
            EmailDeletedPayload(message_id=message_record.message_id, permanent=permanent),
        )
        return {
            "agent_message_id": _handle(message_record),
            "deleted": True,
            "permanent": permanent,
        }


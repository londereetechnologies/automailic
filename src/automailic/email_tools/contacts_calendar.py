"""ContactsCalendarMixin for EmailToolService."""

from __future__ import annotations

import logging

from automailic.calendar_invites import parse_ics
from automailic.contacts import ContactService
from automailic.tool_framework import ToolExecutionContext, ToolValidationError
from datetime import datetime
from typing import Any

logger = logging.getLogger(__name__)

class ContactsCalendarMixin:
    async def contacts_search(self, args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        mailbox, _ = await self._mailbox_and_driver(context)
        query = str(args.get("query") or "")
        limit = int(args.get("limit") or 10)
        service = ContactService(self._persistence, self._driver_manager)
        contacts = await service.search(context.tenant_id, mailbox.id, query, limit=limit)
        return {"contacts": [contact.model_dump(mode="json") for contact in contacts]}

    async def contacts_resolve(self, args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        mailbox, _ = await self._mailbox_and_driver(context)
        needle = args.get("name") or args.get("query")
        if not isinstance(needle, str) or not needle:
            raise ToolValidationError("name is required")
        service = ContactService(self._persistence, self._driver_manager)
        contact = await service.resolve(context.tenant_id, mailbox.id, needle)
        return {"contact": contact.model_dump(mode="json") if contact is not None else None}

    async def calendar_free_busy(self, args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        mailbox, driver = await self._mailbox_and_driver(context)
        schedules = self._string_list_arg(args.get("schedules"), field_name="schedules")
        if not schedules:
            raise ToolValidationError("schedules must contain at least one address")
        try:
            start = datetime.fromisoformat(str(args.get("start")))
            end = datetime.fromisoformat(str(args.get("end")))
        except (TypeError, ValueError) as exc:
            raise ToolValidationError("start and end must be ISO-8601 datetimes") from exc
        availability = await driver.get_free_busy(mailbox.id, schedules, start, end)
        return {"schedules": availability}

    async def calendar_respond(self, args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        mailbox, driver = await self._mailbox_and_driver(context)
        event_id = args.get("event_id")
        response = args.get("response")
        if not isinstance(event_id, str) or not event_id:
            raise ToolValidationError("event_id is required")
        if response not in {"accept", "tentative", "decline"}:
            raise ToolValidationError("response must be accept, tentative, or decline")
        comment = args.get("comment")
        await driver.respond_to_invite(
            mailbox.id, event_id, response, comment=comment if isinstance(comment, str) else None
        )
        return {"event_id": event_id, "response": response}

    async def calendar_parse_invite(self, args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        _, mailbox, driver, provider_message_id = await self._resolve_message(args, context)
        raw_message = await driver.get_message(mailbox.id, provider_message_id)
        ics_attachment = next(
            (
                att
                for att in raw_message.attachments
                if att.mime_type.lower().startswith("text/calendar") or att.filename.lower().endswith(".ics")
            ),
            None,
        )
        if ics_attachment is None:
            return {"invite": None}
        payload = await driver.get_attachment(mailbox.id, provider_message_id, ics_attachment.id)
        invite = parse_ics(payload.decode("utf-8", errors="replace"))
        return {"invite": invite.model_dump(mode="json") if invite is not None else None}


"""A stored provider id is a cached lookup; the Message-ID header is the message's identity.

Every message call to a provider goes through the provider's own id for the message: a
direct lookup, so it is used first. It isn't permanent, though. Microsoft Graph gives a
message a new id when it moves to another folder (Outlook moves included, which automailic
never sees), and an IMAP UID belongs to its folder. The Message-ID header never changes.

So when a message call fails because its id is gone, :class:`MessageIdFallbackDriver` finds
the message again by its Message-ID (the driver's ``find_message_by_message_id``), saves
the new id on the stored message, and retries the call once. Drivers without that lookup
(ids that never move, e.g. Gmail's) behave exactly as before.
"""

from __future__ import annotations

import logging
from collections import OrderedDict
from typing import Any

from automailic.domain import MessageRecord
from automailic.email import EmailNotFoundError
from automailic.persistence.base import PersistenceNotFoundError

logger = logging.getLogger(__name__)

# Driver methods that act on one message, and the name of the parameter holding its
# provider id (always the second, after mailbox_id).
MESSAGE_ID_PARAMS: dict[str, str] = {
    "get_message": "provider_message_id",
    "get_message_body": "provider_message_id",
    "get_message_headers": "provider_message_id",
    "list_attachments": "provider_message_id",
    "get_attachment": "provider_message_id",
    "send_reply": "in_reply_to",
    "create_reply": "in_reply_to",
    "create_forward": "original_message_id",
    "set_flags": "provider_message_id",
    "get_flags": "provider_message_id",
    "move_message": "provider_message_id",
    "archive_message": "provider_message_id",
    "delete_message": "provider_message_id",
    "add_labels": "provider_message_id",
    "remove_labels": "provider_message_id",
}

_MAX_REMEMBERED = 2048


class MessageRefRecovery:
    """Finds a message again by its Message-ID when its stored provider id stops working."""

    def __init__(self, persistence: Any) -> None:
        self._persistence = persistence
        # stale id -> current id, per (tenant, mailbox). A caller may still hold the old id
        # for the rest of its operation (list attachments, then fetch one): translate it
        # without another failed call.
        self._renamed: OrderedDict[tuple[str, str, str], str] = OrderedDict()

    def current(self, tenant_id: str, mailbox_id: str, provider_message_id: str) -> str:
        return self._renamed.get((tenant_id, mailbox_id, provider_message_id), provider_message_id)

    async def recover(self, tenant_id: str, mailbox_id: str, stale_id: str, driver: Any) -> str | None:
        """The message's current provider id, found by its Message-ID, or None when there is
        no stored message for ``stale_id``, the driver can't look one up, or the message is
        really gone. Saves the new id on the stored message."""
        lookup = getattr(driver, "find_message_by_message_id", None)
        if lookup is None:
            return None
        try:
            record = await self._stored_message(tenant_id, mailbox_id, stale_id)
            if record is None:
                return None
            fresh = await lookup(mailbox_id, record.message_id)
        except Exception:  # noqa: BLE001 - the caller re-raises its own not-found error
            logger.debug("could not look up %s by Message-ID", stale_id, exc_info=True)
            return None
        if not fresh or fresh == stale_id:
            return None
        await self._save(record, mailbox_id, stale_id, fresh)
        self._remember(tenant_id, mailbox_id, stale_id, fresh)
        logger.info("message %s moved at the provider; found it again by its Message-ID", record.message_id)
        return fresh

    async def _stored_message(self, tenant_id: str, mailbox_id: str, provider_id: str) -> MessageRecord | None:
        mailbox = await self._persistence.get_mailbox(tenant_id, mailbox_id)
        finder = getattr(self._persistence, "find_message_by_provider_ref", None)
        if finder is not None:
            try:
                return await finder(tenant_id, mailbox.provider, provider_id)
            except (AttributeError, NotImplementedError):
                pass
        # No provider-ref index on this store: scan this mailbox's conversations.
        for conversation in await self._persistence.list_conversations(tenant_id, mailbox_id=mailbox_id):
            for message in await self._persistence.list_messages_by_conversation(tenant_id, conversation.id):
                if any(ref.provider_message_id == provider_id for ref in message.provider_refs):
                    return message
        return None

    async def _save(self, record: MessageRecord, mailbox_id: str, stale_id: str, fresh: str) -> None:
        refs = [
            ref.model_copy(update={"provider_message_id": fresh})
            if ref.provider_message_id == stale_id and ref.mailbox_id in (None, mailbox_id)
            else ref
            for ref in record.provider_refs
        ]
        try:
            latest = await self._persistence.get_message(record.tenant_id, record.message_id)
        except PersistenceNotFoundError:
            return
        await self._persistence.upsert_message(latest.model_copy(update={"provider_refs": refs}))

    def _remember(self, tenant_id: str, mailbox_id: str, stale_id: str, fresh: str) -> None:
        key = (tenant_id, mailbox_id, stale_id)
        self._renamed[key] = fresh
        self._renamed.move_to_end(key)
        while len(self._renamed) > _MAX_REMEMBERED:
            self._renamed.popitem(last=False)


class MessageIdFallbackDriver:
    """Wraps a mailbox driver: a message call whose stored id is gone is retried once with the
    id found by the message's Message-ID. Everything else passes straight through."""

    def __init__(self, driver: Any, *, tenant_id: str, recovery: MessageRefRecovery) -> None:
        self._fallback_driver = driver
        self._fallback_tenant = tenant_id
        self._fallback_recovery = recovery

    @property
    def wrapped_driver(self) -> Any:
        return self._fallback_driver

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_fallback_"):  # not set yet (e.g. mid-copy): don't recurse
            raise AttributeError(name)
        attribute = getattr(self._fallback_driver, name)
        param = MESSAGE_ID_PARAMS.get(name)
        if param is None or not callable(attribute):
            return attribute
        driver = self._fallback_driver
        tenant_id = self._fallback_tenant
        recovery = self._fallback_recovery

        async def invoke(*args: Any, **kwargs: Any) -> Any:
            call = _MessageCall.parse(args, kwargs, param)
            if call is None:
                return await attribute(*args, **kwargs)
            current = recovery.current(tenant_id, call.mailbox_id, call.message_id)
            try:
                return await attribute(*call.args_with(current), **call.kwargs_with(current))
            except EmailNotFoundError:
                fresh = await recovery.recover(tenant_id, call.mailbox_id, current, driver)
                if fresh is None:
                    raise
                return await attribute(*call.args_with(fresh), **call.kwargs_with(fresh))

        return invoke


class _MessageCall:
    """Where a message call carries its mailbox id and provider message id."""

    def __init__(self, args: tuple[Any, ...], kwargs: dict[str, Any], param: str, mailbox_id: str, message_id: str) -> None:
        self._args = args
        self._kwargs = kwargs
        self._param = param
        self.mailbox_id = mailbox_id
        self.message_id = message_id

    @classmethod
    def parse(cls, args: tuple[Any, ...], kwargs: dict[str, Any], param: str) -> "_MessageCall | None":
        mailbox_id = args[0] if args else kwargs.get("mailbox_id")
        message_id = args[1] if len(args) > 1 else kwargs.get(param)
        if not isinstance(mailbox_id, str) or not isinstance(message_id, str) or not message_id:
            return None
        return cls(args, kwargs, param, mailbox_id, message_id)

    def args_with(self, message_id: str) -> tuple[Any, ...]:
        if len(self._args) > 1:
            return (self._args[0], message_id, *self._args[2:])
        return self._args

    def kwargs_with(self, message_id: str) -> dict[str, Any]:
        if len(self._args) > 1:
            return self._kwargs
        return {**self._kwargs, self._param: message_id}

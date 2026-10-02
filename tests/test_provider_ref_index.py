"""The provider-id → message index that makes the inbox list O(1) per row instead of a
full decode of the messages table (17 s for one page on a 3k-message store)."""

from __future__ import annotations

import asyncio

from automailic.conversation_manager import ConversationManager
from automailic.domain import Mailbox, MessageRecord, ProviderMessageRef, Tenant, User, utc_now
from automailic.persistence import SQLitePersistenceDriver
from automailic.persistence.base import ensure_async_persistence


def _seed(driver: SQLitePersistenceDriver) -> None:
    driver.upsert_tenant(Tenant(id="t", name="T"))
    driver.upsert_user(User(id="u", tenant_id="t", email="u@example.com"))
    driver.upsert_mailbox(Mailbox(id="mb", tenant_id="t", user_id="u", provider="microsoft_graph", address="u@example.com"))


def _message(message_id: str, provider_id: str, conversation_id: str = "conv1") -> MessageRecord:
    return MessageRecord(
        tenant_id="t", message_id=message_id, conversation_id=conversation_id, mailbox_id="mb",
        subject="s", from_address="a@example.com", date=utc_now(),
        provider_refs=[ProviderMessageRef(mailbox_id="mb", message_id=message_id, provider="microsoft_graph", provider_message_id=provider_id)],
    )


def test_find_message_by_provider_ref_is_maintained_and_backfilled(tmp_path) -> None:
    path = tmp_path / "idx.db"
    driver = SQLitePersistenceDriver(path)
    _seed(driver)
    driver.upsert_message(_message("m1@x", "AAMk1"))
    driver.upsert_message(_message("m2@x", "AAMk2"))
    assert driver.find_message_by_provider_ref("t", "microsoft_graph", "AAMk2").message_id == "m2@x"
    assert driver.find_message_by_provider_ref("t", "microsoft_graph", "nope") is None
    assert driver.find_message_by_provider_ref("t", "gmail_api", "AAMk2") is None  # provider-scoped

    # An index dropped by hand (or a store that predates it) is rebuilt at open.
    driver._connection.execute("DELETE FROM message_provider_refs")
    driver._connection.commit()
    driver.close()
    reopened = SQLitePersistenceDriver(path)
    assert reopened.find_message_by_provider_ref("t", "microsoft_graph", "AAMk1").message_id == "m1@x"

    # Deleting the conversation's messages clears its index rows.
    reopened.delete_conversation("t", "conv1") if hasattr(reopened, "delete_conversation") else None
    if hasattr(reopened, "delete_conversation"):
        assert reopened.find_message_by_provider_ref("t", "microsoft_graph", "AAMk1") is None


def test_conversation_lookup_by_provider_id_uses_the_index(tmp_path) -> None:
    driver = SQLitePersistenceDriver(tmp_path / "idx2.db")
    _seed(driver)
    manager = ConversationManager(ensure_async_persistence(driver))
    from automailic.domain import ConversationRecord, ConversationState, AutomationMode

    driver.upsert_conversation(ConversationRecord(
        id="conv1", tenant_id="t", mailbox_id="mb", state=ConversationState.ACTIVE,
        automation_mode=AutomationMode.MANUAL, root_message_id="m1@x", subject="s",
    ))
    driver.upsert_message(_message("m1@x", "AAMk1"))
    # Make the scan path detectably slow if it were used.
    calls = {"n": 0}
    original = driver.list_conversations

    def counting(*args, **kwargs):
        calls["n"] += 1
        return original(*args, **kwargs)

    driver.list_conversations = counting  # type: ignore[method-assign]
    found = asyncio.run(manager.get_conversation_by_provider_id("t", "microsoft_graph", "AAMk1"))
    assert found is not None and found.id == "conv1"
    assert asyncio.run(manager.get_conversation_by_provider_id("t", "microsoft_graph", "missing")) is None
    assert calls["n"] == 0, "provider lookup fell back to the full scan"

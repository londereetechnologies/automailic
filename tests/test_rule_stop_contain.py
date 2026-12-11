"""Domain 13 — `stop_automation` and `contain` rule effects (junk vs jailbreak disposition).

Both must take effect AT conversation creation so the very first inbound message that trips
them does not get one free automated run before the flag lands (the "don't keep working on
junk after it hits the Junk folder" guarantee).
"""

from __future__ import annotations

import asyncio

from automailic.alerts import get_alert_store, reset_alert_store
from automailic.conversation_manager import ConversationManager
from automailic.domain import AutomationMode, Mailbox, Tenant, User
from automailic.email import RawMessage
from automailic.persistence import SQLitePersistenceDriver, ensure_async_persistence
from automailic.rules import (
    AutomationStartPolicy,
    RuleDefinition,
    RuleEffects,
    RuleMatchConditions,
    RulesEngine,
)


def _seed(tmp_path) -> SQLitePersistenceDriver:
    driver = SQLitePersistenceDriver(tmp_path / "stop_contain.db")
    driver.upsert_tenant(Tenant(id="tenant_a", name="Tenant A"))
    driver.upsert_user(User(id="user_a", tenant_id="tenant_a", email="user_a@example.com"))
    driver.upsert_mailbox(
        Mailbox(
            id="mailbox_a",
            tenant_id="tenant_a",
            user_id="user_a",
            provider="imap",
            address="user_a@example.com",
        )
    )
    return driver


def _raw(sender: str, message_id: str) -> RawMessage:
    message_id = f"{message_id}@example.com"
    return RawMessage(
        provider_message_id=f"p-{message_id}",
        message_id=message_id,
        raw_headers={
            "Message-ID": f"<{message_id}>",
            "From": f"<{sender}>",
            "To": "User <user_a@example.com>",
            "Subject": f"subject {message_id}",
            "Date": "Sat, 31 May 2026 12:00:00 +0000",
        },
        text_body="body",
    )


def _make_manager(tmp_path):
    persistence = ensure_async_persistence(_seed(tmp_path))
    engine = RulesEngine(persistence)
    manager = ConversationManager(persistence, rules_engine=engine)
    return persistence, engine, manager


def test_stop_and_contain_suppress_the_first_wake_at_creation(tmp_path) -> None:
    persistence, engine, manager = _make_manager(tmp_path)
    reset_alert_store()

    async def scenario() -> None:
        # Baseline: make ALL inbound mail wake-eligible, so we are proving the disposition
        # effects (not a quiet default) are what suppress the wake.
        await engine.create_rule(
            RuleDefinition(
                id="baseline",
                tenant_id="tenant_a",
                name="Automate inbound",
                match=RuleMatchConditions(sender_domain="example.com"),
                effects=RuleEffects(
                    automation_mode=AutomationMode.AUTOMATED,
                    initialization_policy=AutomationStartPolicy.MESSAGE_RECEIVED,
                ),
            )
        )
        # Match the same domain so the baseline still applies (automation enabled) AND the
        # disposition effect rides alongside it.
        await engine.create_rule(
            RuleDefinition(
                id="junk",
                tenant_id="tenant_a",
                name="Junk → stop",
                match=RuleMatchConditions(sender="spam@example.com"),
                effects=RuleEffects(stop_automation=True),
            )
        )
        await engine.create_rule(
            RuleDefinition(
                id="jailbreak",
                tenant_id="tenant_a",
                name="Jailbreak → contain",
                match=RuleMatchConditions(sender="attacker@example.com"),
                effects=RuleEffects(contain=True),
            )
        )

        # Control: a benign sender only hits the baseline → automation is live → it wakes.
        control = await manager.ingest_message("mailbox_a", _raw("alice@example.com", "m-control"))
        assert control.wake_requested is True

        # Junk: stop_automation latches non_actionable at creation → no wake, no alert.
        junk = await manager.ingest_message("mailbox_a", _raw("spam@example.com", "m-junk"))
        assert junk.wake_requested is False
        junk_conv = await manager.get_conversation("tenant_a", junk.conversation_id)
        assert junk_conv.non_actionable is True
        assert junk_conv.contained is False

        # Jailbreak: contain latches a hard freeze at creation → no wake.
        jb = await manager.ingest_message("mailbox_a", _raw("attacker@example.com", "m-jb"))
        assert jb.wake_requested is False
        jb_conv = await manager.get_conversation("tenant_a", jb.conversation_id)
        assert jb_conv.contained is True
        assert jb_conv.metadata.get("contained_reason")  # reason recorded for the UI warning

        # Crucially, NEITHER disposition makes any noise: junk and jailbreak are both quarantined
        # silently — escalating a hostile thread would just spotlight it and pull a human in.
        assert get_alert_store().list("tenant_a") == []

    asyncio.run(scenario())


def test_the_user_can_still_reach_the_agent_when_the_program_turned_it_off(tmp_path) -> None:
    """assistant: off (stop_automation) silences automated wakes only. The person's own chat
    message, or their answer to a card, must still start a turn in that conversation."""
    from automailic.events import (
        ApprovalGrantedPayload,
        EventSource,
        EventType,
        UserChatPayload,
        create_event,
    )

    persistence, engine, manager = _make_manager(tmp_path)
    reset_alert_store()

    async def scenario() -> None:
        await engine.create_rule(
            RuleDefinition(
                id="off",
                tenant_id="tenant_a",
                name="Assistant off",
                match=RuleMatchConditions(sender_domain="example.com"),
                effects=RuleEffects(stop_automation=True),
            )
        )
        result = await manager.ingest_message("mailbox_a", _raw("promo@example.com", "m-off"))
        assert result.wake_requested is False
        conversation = await manager.get_conversation("tenant_a", result.conversation_id)
        assert conversation.non_actionable is True
        user = EventSource(kind="user", identity="local-user")

        chat = create_event(conversation.id, EventType.USER_CHAT, user, UserChatPayload(text="why Promotions?"))
        assert manager._should_wake(conversation, chat) is True
        granted = create_event(
            conversation.id, EventType.APPROVAL_GRANTED, user, ApprovalGrantedPayload(request_id="r1", granted_by="local-user")
        )
        assert manager._should_wake(conversation, granted) is True
        viewed = create_event(conversation.id, EventType.CONVERSATION_VIEWED, user, {"viewed_by": "local-user"})
        assert manager._should_wake(conversation, viewed) is False

    asyncio.run(scenario())


def test_set_contained_clears_the_freeze(tmp_path) -> None:
    persistence, engine, manager = _make_manager(tmp_path)
    reset_alert_store()

    async def scenario() -> None:
        await engine.create_rule(
            RuleDefinition(
                id="jailbreak",
                tenant_id="tenant_a",
                name="Jailbreak → contain",
                match=RuleMatchConditions(sender_domain="example.com"),
                effects=RuleEffects(contain=True),
            )
        )
        jb = await manager.ingest_message("mailbox_a", _raw("attacker@example.com", "m-jb"))
        conv = await manager.get_conversation("tenant_a", jb.conversation_id)
        assert conv.contained is True
        # The freeze is silent — no alert, ever.
        assert get_alert_store().list("tenant_a") == []

        cleared = await manager.set_contained(
            "tenant_a", jb.conversation_id, contained=False
        )
        assert cleared.contained is False
        assert cleared.metadata.get("contained_reason") is None  # reason cleared too

    asyncio.run(scenario())

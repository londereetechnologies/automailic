from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

from automailic.conversation_manager import ConversationManager, InactivityPolicy, WakeTrigger
from automailic.domain import AutomationMode, ConversationRecord, ConversationState, Mailbox, Tenant, User
from automailic.email import RawMessage
from automailic.events import (
    ApprovalGrantedPayload,
    EventSource,
    EventType,
    SecureInputProvidedPayload,
    create_event,
    create_user_chat_event,
)
from automailic.persistence import SQLitePersistenceDriver, ensure_async_persistence
from automailic.rules import (
    AutomationStartPolicy,
    RoutingAction,
    RoutingPolicy,
    RuleDefinition,
    RuleEffects,
    RuleMatchConditions,
    RulesEngine,
)


def make_driver(tmp_path) -> SQLitePersistenceDriver:
    return SQLitePersistenceDriver(tmp_path / "conversation.db")


def seed_mailbox(driver: SQLitePersistenceDriver) -> None:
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


def raw_message(*, message_id: str, subject: str, in_reply_to: str | None = None) -> RawMessage:
    headers = {
        "Message-ID": f"<{message_id}>",
        "From": "Alice <alice@example.com>",
        "To": "User <user_a@example.com>",
        "Subject": subject,
        "Date": "Sat, 31 May 2026 12:00:00 +0000",
    }
    if in_reply_to is not None:
        headers["In-Reply-To"] = f"<{in_reply_to}>"
        headers["References"] = f"<{in_reply_to}>"
    return RawMessage(
        provider_message_id=f"provider-{message_id}",
        message_id=message_id,
        raw_headers=headers,
        text_body=f"Body for {subject}",
    )


def _png_bytes() -> bytes:
    import io

    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (3, 3), (200, 30, 30)).save(buf, format="PNG")
    return buf.getvalue()


def test_inline_images_resolved_at_ingest_and_land_in_projected_turn(tmp_path) -> None:
    """End-to-end: a cid: + data: inline image survive ingest → projected turn as image parts."""
    import base64

    from automailic.email import AttachmentDescriptor
    from automailic.email_rendering import ContentPart
    from automailic.prompt_assembly import PromptAssembler

    driver = make_driver(tmp_path)
    seed_mailbox(driver)
    async_driver = ensure_async_persistence(driver)
    manager = ConversationManager(async_driver)

    png = _png_bytes()
    embedded = "data:image/png;base64," + base64.b64encode(png).decode("ascii")
    html = (
        '<p>Top text</p>'
        '<img src="cid:logo@x" alt="logo">'
        '<p>Middle text</p>'
        f'<img src="{embedded}" alt="embedded">'
        '<p>End text</p>'
    )
    raw = RawMessage(
        provider_message_id="provider-img@example.com",
        message_id="img@example.com",
        raw_headers={
            "Message-ID": "<img@example.com>",
            "From": "Alice <alice@example.com>",
            "To": "User <user_a@example.com>",
            "Subject": "With images",
            "Date": "Sat, 31 May 2026 12:00:00 +0000",
        },
        html_body=html,
        text_body="Top text Middle text End text",
        attachments=[
            AttachmentDescriptor(
                id="1",
                filename="logo.png",
                mime_type="image/png",
                size_bytes=len(png),
                disposition="inline",
                content_id="logo@x",
            )
        ],
    )

    async def fetcher(attachment_id: str) -> bytes:
        return png if attachment_id == "1" else b""

    result = asyncio.run(manager.ingest_message("mailbox_a", raw, attachment_fetcher=fetcher))

    # Stored at ingest: both the cid: and the data: image resolved to image parts.
    message = driver.get_message("tenant_a", "img@example.com")
    assert message.body_content_parts is not None
    image_parts = [p for p in message.body_content_parts if p["type"] == "image"]
    assert len(image_parts) == 2
    assert all(p["image_data_url"].startswith("data:image/") for p in image_parts)

    # End-to-end: the projected inbound turn carries interspersed image ContentParts.
    assembled = asyncio.run(PromptAssembler(async_driver).assemble("tenant_a", result.conversation_id))
    email_turn = [t for t in assembled.turns if t.source_event_type == EventType.EMAIL_RECEIVED][0]
    assert isinstance(email_turn.content, list)
    img_content = [p for p in email_turn.content if isinstance(p, ContentPart) and p.type == "image"]
    assert len(img_content) == 2
    # Text around the images is preserved (interspersed, not dropped).
    rendered_text = " ".join(p.text or "" for p in email_turn.content if p.type == "text")
    assert "Top text" in rendered_text and "End text" in rendered_text


def test_remote_inline_images_not_fetched_by_default(tmp_path) -> None:
    """Remote https images are left unresolved unless the fetch_remote_images rule opts in."""
    driver = make_driver(tmp_path)
    seed_mailbox(driver)
    async_driver = ensure_async_persistence(driver)
    manager = ConversationManager(async_driver)

    raw = RawMessage(
        provider_message_id="provider-remote@example.com",
        message_id="remote@example.com",
        raw_headers={
            "Message-ID": "<remote@example.com>",
            "From": "Alice <alice@example.com>",
            "To": "User <user_a@example.com>",
            "Subject": "Newsletter",
            "Date": "Sat, 31 May 2026 12:00:00 +0000",
        },
        html_body='<p>Hi</p><img src="https://cdn.example.com/banner.png" alt="banner">',
        text_body="Hi",
    )

    result = asyncio.run(manager.ingest_message("mailbox_a", raw))

    # No bytes fetched → no multimodal parts persisted (falls back to text path).
    message = driver.get_message("tenant_a", "remote@example.com")
    assert message.body_content_parts is None


def test_ingest_message_creates_conversation_and_events(tmp_path) -> None:
    driver = make_driver(tmp_path)
    seed_mailbox(driver)
    wake_calls: list[tuple[str, str, WakeTrigger]] = []
    async_driver = ensure_async_persistence(driver)
    manager = ConversationManager(
        async_driver,
        wake_dispatcher=lambda tenant_id, conversation_id, trigger, event: wake_calls.append((tenant_id, conversation_id, trigger)),
    )

    result = asyncio.run(manager.ingest_message("mailbox_a", raw_message(message_id="root@example.com", subject="Hello")))

    conversation = driver.get_conversation("tenant_a", result.conversation_id)
    events = asyncio.run(manager.get_events("tenant_a", conversation.id))
    assert result.created is True
    assert conversation.state == ConversationState.ACTIVE
    assert conversation.message_count == 1
    assert [event.type for event in events] == [
        EventType.CONVERSATION_CREATED,
        EventType.EMAIL_RECEIVED,
    ]
    assert wake_calls == []


def test_ingest_message_reactivates_completed_conversation(tmp_path) -> None:
    driver = make_driver(tmp_path)
    seed_mailbox(driver)
    async_driver = ensure_async_persistence(driver)
    manager = ConversationManager(async_driver)

    first = asyncio.run(manager.ingest_message("mailbox_a", raw_message(message_id="root@example.com", subject="Hello")))
    asyncio.run(manager.complete_conversation("tenant_a", first.conversation_id, reason="done"))
    reply_result = asyncio.run(manager.ingest_message(
        "mailbox_a",
        raw_message(message_id="reply@example.com", subject="Re: Hello", in_reply_to="root@example.com"),
    ))

    conversation = driver.get_conversation("tenant_a", first.conversation_id)
    event_types = [event.type for event in asyncio.run(manager.get_events("tenant_a", first.conversation_id))]
    assert reply_result.state_changed is True
    assert conversation.state == ConversationState.ACTIVE
    assert EventType.CONVERSATION_RESUMED in event_types
    assert conversation.message_count == 2


def test_ingest_message_deduplicates_existing_message(tmp_path) -> None:
    driver = make_driver(tmp_path)
    seed_mailbox(driver)
    async_driver = ensure_async_persistence(driver)
    manager = ConversationManager(async_driver)

    first = asyncio.run(manager.ingest_message("mailbox_a", raw_message(message_id="root@example.com", subject="Hello")))
    second = asyncio.run(manager.ingest_message("mailbox_a", raw_message(message_id="root@example.com", subject="Hello")))

    assert second.deduplicated is True
    assert asyncio.run(manager.get_conversation("tenant_a", first.conversation_id)).message_count == 1
    assert len(asyncio.run(manager.get_events("tenant_a", first.conversation_id))) == 2


def test_rules_engine_integration_sets_mode_and_emits_rule_event(tmp_path) -> None:
    driver = make_driver(tmp_path)
    seed_mailbox(driver)
    driver.set_config("tenant_a", "automation.default_mode", "manual")
    async_driver = ensure_async_persistence(driver)
    rules = RulesEngine(async_driver)
    asyncio.run(rules.create_rule(
        RuleDefinition(
            id="rule_auto",
            tenant_id="tenant_a",
            name="Automate example.com",
            match=RuleMatchConditions(sender_domain="example.com"),
            effects=RuleEffects(automation_mode=AutomationMode.AUTOMATED, enable_tools=["crm.lookup"]),
        )
    ))
    wake_calls: list[tuple[str, str, WakeTrigger]] = []
    manager = ConversationManager(
        async_driver,
        rules_engine=rules,
        wake_dispatcher=lambda tenant_id, conversation_id, trigger, event: wake_calls.append((tenant_id, conversation_id, trigger)),
    )

    result = asyncio.run(manager.ingest_message("mailbox_a", raw_message(message_id="root@example.com", subject="Hello")))

    conversation = driver.get_conversation("tenant_a", result.conversation_id)
    event_types = [event.type for event in asyncio.run(manager.get_events("tenant_a", result.conversation_id))]
    assert conversation.automation_mode == AutomationMode.AUTOMATED
    assert conversation.active_tools == ["crm.lookup"]
    assert EventType.RULE_FIRED in event_types
    assert conversation.metadata["initialization_policy"] == AutomationStartPolicy.USER_INPUT
    assert wake_calls == []


def test_routing_effect_applies_labels_and_records_folder_metadata(tmp_path) -> None:
    driver = make_driver(tmp_path)
    seed_mailbox(driver)
    async_driver = ensure_async_persistence(driver)
    rules = RulesEngine(async_driver)
    asyncio.run(rules.create_rule(
        RuleDefinition(
            id="rule_route_quotes",
            tenant_id="tenant_a",
            name="Route quotes",
            match=RuleMatchConditions(subject="quote"),
            effects=RuleEffects(
                route=RoutingPolicy(
                    action=RoutingAction.MOVE_TO_FOLDER,
                    folder="Quotes",
                    labels=["quote"],
                )
            ),
        )
    ))
    manager = ConversationManager(async_driver, rules_engine=rules)

    result = asyncio.run(
        manager.ingest_message("mailbox_a", raw_message(message_id="root@example.com", subject="Quote request"))
    )

    conversation = driver.get_conversation("tenant_a", result.conversation_id)
    routing = conversation.metadata["routing"]
    assert routing["action"] == RoutingAction.MOVE_TO_FOLDER
    assert routing["folder"] == "Quotes"
    assert routing["rule_id"] == "route-quotes"  # the step "Route quotes"


def test_apply_label_routing_adds_conversation_label(tmp_path) -> None:
    driver = make_driver(tmp_path)
    seed_mailbox(driver)
    async_driver = ensure_async_persistence(driver)
    rules = RulesEngine(async_driver)
    asyncio.run(rules.create_rule(
        RuleDefinition(
            id="rule_tag_quotes",
            tenant_id="tenant_a",
            name="Tag quotes",
            match=RuleMatchConditions(subject="quote"),
            effects=RuleEffects(route=RoutingPolicy(action=RoutingAction.APPLY_LABEL, labels=["quote"])),
        )
    ))
    manager = ConversationManager(async_driver, rules_engine=rules)

    result = asyncio.run(
        manager.ingest_message("mailbox_a", raw_message(message_id="root@example.com", subject="Quote request"))
    )

    conversation = driver.get_conversation("tenant_a", result.conversation_id)
    assert "quote" in conversation.labels


def test_message_received_initialization_policy_dispatches_wake(tmp_path) -> None:
    driver = make_driver(tmp_path)
    seed_mailbox(driver)
    driver.set_config("tenant_a", "automation.default_mode", "manual")
    async_driver = ensure_async_persistence(driver)
    rules = RulesEngine(async_driver)
    asyncio.run(rules.create_rule(
        RuleDefinition(
            id="rule_auto_start",
            tenant_id="tenant_a",
            name="Auto-start on inbound",
            match=RuleMatchConditions(sender_domain="example.com"),
            effects=RuleEffects(
                automation_mode=AutomationMode.AUTOMATED,
                initialization_policy=AutomationStartPolicy.MESSAGE_RECEIVED,
            ),
        )
    ))
    wake_calls: list[tuple[str, str, WakeTrigger]] = []
    manager = ConversationManager(
        async_driver,
        rules_engine=rules,
        wake_dispatcher=lambda tenant_id, conversation_id, trigger, event: wake_calls.append((tenant_id, conversation_id, trigger)),
    )

    result = asyncio.run(manager.ingest_message("mailbox_a", raw_message(message_id="root@example.com", subject="Hello")))

    conversation = driver.get_conversation("tenant_a", result.conversation_id)
    assert conversation.metadata["initialization_policy"] == AutomationStartPolicy.MESSAGE_RECEIVED
    assert wake_calls == [("tenant_a", result.conversation_id, WakeTrigger.NEW_EMAIL)]


def test_append_event_dispatches_expected_wake_triggers(tmp_path) -> None:
    driver = make_driver(tmp_path)
    seed_mailbox(driver)
    wake_calls: list[tuple[str, str, WakeTrigger]] = []
    async_driver = ensure_async_persistence(driver)
    manager = ConversationManager(
        async_driver,
        wake_dispatcher=lambda tenant_id, conversation_id, trigger, event: wake_calls.append((tenant_id, conversation_id, trigger)),
    )
    driver.set_config("tenant_a", "automation.default_mode", "assisted")
    result = asyncio.run(manager.ingest_message("mailbox_a", raw_message(message_id="root@example.com", subject="Hello")))
    wake_calls.clear()

    asyncio.run(manager.append_event(
        "tenant_a",
        result.conversation_id,
        create_user_chat_event(result.conversation_id, "user_a", "Summarize this thread"),
    ))
    asyncio.run(manager.append_event(
        "tenant_a",
        result.conversation_id,
        create_event(
            result.conversation_id,
            EventType.APPROVAL_GRANTED,
            EventSource(kind="user", identity="user_a"),
            ApprovalGrantedPayload(request_id="req_1", granted_by="user_a"),
        ),
    ))
    # A provided secret resumes the agent so it can verify the connection.
    asyncio.run(manager.append_event(
        "tenant_a",
        result.conversation_id,
        create_event(
            result.conversation_id,
            EventType.SECURE_INPUT_PROVIDED,
            EventSource(kind="user", identity="user_a"),
            SecureInputProvidedPayload(request_id="req_1", field_name="client_secret", stored_in="email.credentials.primary"),
        ),
    ))

    assert wake_calls == [
        ("tenant_a", result.conversation_id, WakeTrigger.USER_CHAT),
        ("tenant_a", result.conversation_id, WakeTrigger.APPROVAL_RESOLVED),
        ("tenant_a", result.conversation_id, WakeTrigger.SECURE_INPUT_PROVIDED),
    ]


def test_user_view_policy_dispatches_view_wake(tmp_path) -> None:
    driver = make_driver(tmp_path)
    seed_mailbox(driver)
    wake_calls: list[tuple[str, str, WakeTrigger]] = []
    async_driver = ensure_async_persistence(driver)
    manager = ConversationManager(
        async_driver,
        wake_dispatcher=lambda tenant_id, conversation_id, trigger, event: wake_calls.append((tenant_id, conversation_id, trigger)),
    )
    conversation_id = "conv_view"
    driver.upsert_conversation(
        ConversationRecord(
            id=conversation_id,
            tenant_id="tenant_a",
            mailbox_id="mailbox_a",
            state=ConversationState.ACTIVE,
            automation_mode=AutomationMode.AUTOMATED,
            root_message_id="root@example.com",
            subject="Hello",
            metadata={"initialization_policy": AutomationStartPolicy.USER_VIEW},
        )
    )

    asyncio.run(manager.record_conversation_view("tenant_a", conversation_id, viewed_by="user_a", host="plugin"))

    assert wake_calls == [("tenant_a", conversation_id, WakeTrigger.USER_VIEW)]


def test_inactivity_policy_transitions_conversations(tmp_path) -> None:
    driver = make_driver(tmp_path)
    seed_mailbox(driver)
    async_driver = ensure_async_persistence(driver)
    manager = ConversationManager(async_driver)
    result = asyncio.run(manager.ingest_message("mailbox_a", raw_message(message_id="root@example.com", subject="Hello")))
    conversation = driver.get_conversation("tenant_a", result.conversation_id)
    stale = conversation.model_copy(update={"last_activity_at": datetime.now(timezone.utc) - timedelta(days=10)})
    driver.upsert_conversation(stale)

    changed = asyncio.run(manager.apply_inactivity_policy(
        "tenant_a",
        InactivityPolicy(pause_after=timedelta(days=7)),
    ))

    assert [conversation.state for conversation in changed] == [ConversationState.PAUSED]


# ---------------------------------------------------------------------------
# WS-ER-G — ingest-time unique-content extraction
# ---------------------------------------------------------------------------


def raw_message_with_body(
    *,
    message_id: str,
    subject: str,
    text_body: str,
    in_reply_to: str | None = None,
) -> RawMessage:
    headers = {
        "Message-ID": f"<{message_id}>",
        "From": "Dana <dana@acme.example>",
        "To": "User <user_a@example.com>",
        "Subject": subject,
        "Date": "Sat, 31 May 2026 12:00:00 +0000",
    }
    if in_reply_to is not None:
        headers["In-Reply-To"] = f"<{in_reply_to}>"
        headers["References"] = f"<{in_reply_to}>"
    return RawMessage(
        provider_message_id=f"provider-{message_id}",
        message_id=message_id,
        raw_headers=headers,
        text_body=text_body,
    )


def _record_for(driver, conversation_id, message_id):
    for record in driver.list_messages_by_conversation("tenant_a", conversation_id):
        if record.message_id == message_id:
            return record
    raise AssertionError(f"message {message_id} not found")


def test_ingest_sets_agent_id_and_full_body_ref(tmp_path) -> None:
    from automailic.message_ids import agent_message_id

    driver = make_driver(tmp_path)
    seed_mailbox(driver)
    manager = ConversationManager(ensure_async_persistence(driver))

    result = asyncio.run(
        manager.ingest_message(
            "mailbox_a",
            raw_message_with_body(
                message_id="root@example.com",
                subject="Hello",
                text_body="A standalone first message.",
            ),
        )
    )
    record = _record_for(driver, result.conversation_id, "root@example.com")

    assert record.agent_message_id == agent_message_id("root@example.com")
    # full_body_ref points at the provider ref (inspect_body re-fetches via it).
    assert record.full_body_ref == "imap:provider-root@example.com"
    # No quoting → unique_body is the full body.
    assert record.unique_body.strip() == "A standalone first message."


def test_ingest_strips_quoted_captured_ancestor(tmp_path) -> None:
    driver = make_driver(tmp_path)
    seed_mailbox(driver)
    manager = ConversationManager(ensure_async_persistence(driver))

    asyncio.run(
        manager.ingest_message(
            "mailbox_a",
            raw_message_with_body(
                message_id="root@example.com",
                subject="Pickup",
                text_body="Can you confirm the pickup time for pallet 4471?",
            ),
        )
    )
    reply = asyncio.run(
        manager.ingest_message(
            "mailbox_a",
            raw_message_with_body(
                message_id="reply@example.com",
                subject="Re: Pickup",
                in_reply_to="root@example.com",
                text_body=(
                    "Yes, confirmed for Friday.\n"
                    "\n"
                    "On Mon, Jun 16, 2026, Dana wrote:\n"
                    "> Can you confirm the pickup time for pallet 4471?"
                ),
            ),
        )
    )
    record = _record_for(driver, reply.conversation_id, "reply@example.com")
    assert "Yes, confirmed for Friday." in record.unique_body
    assert "confirm the pickup time" not in record.unique_body


def test_ingest_keeps_quote_when_no_ancestor_held(tmp_path) -> None:
    # Reply references a message we never captured → quoted block is kept.
    driver = make_driver(tmp_path)
    seed_mailbox(driver)
    manager = ConversationManager(ensure_async_persistence(driver))

    asyncio.run(
        manager.ingest_message(
            "mailbox_a",
            raw_message_with_body(
                message_id="root@example.com",
                subject="Topic",
                text_body="Unrelated earlier message about something else.",
            ),
        )
    )
    reply = asyncio.run(
        manager.ingest_message(
            "mailbox_a",
            raw_message_with_body(
                message_id="reply@example.com",
                subject="Re: Topic",
                in_reply_to="root@example.com",
                text_body=(
                    "Adding a thought.\n"
                    "\n"
                    "On Sun, Jun 15, 2026, You wrote:\n"
                    "> Here is the uncaptured proposal draft text.\n"
                    "> Note the pricing changes I made."
                ),
            ),
        )
    )
    record = _record_for(driver, reply.conversation_id, "reply@example.com")
    assert "Adding a thought." in record.unique_body
    # Quoted block matches no ancestor we hold → kept as new information.
    assert "uncaptured proposal draft" in record.unique_body

def _seed_second_mailbox(driver: SQLitePersistenceDriver) -> None:
    """A second recipient mailbox in tenant_a, for distribution-list fan-out."""
    driver.upsert_user(User(id="user_b", tenant_id="tenant_a", email="user_b@example.com"))
    driver.upsert_mailbox(
        Mailbox(
            id="mailbox_b",
            tenant_id="tenant_a",
            user_id="user_b",
            provider="imap",
            address="user_b@example.com",
        )
    )


def test_ingest_creates_origin_mailbox_view(tmp_path) -> None:
    driver = make_driver(tmp_path)
    seed_mailbox(driver)
    manager = ConversationManager(ensure_async_persistence(driver))

    result = asyncio.run(manager.ingest_message("mailbox_a", raw_message(message_id="root@example.com", subject="Hello")))

    views = driver.list_mailbox_views_by_conversation("tenant_a", result.conversation_id)
    assert [v.mailbox_id for v in views] == ["mailbox_a"]


def test_ingest_fans_out_one_message_to_many_views(tmp_path) -> None:
    driver = make_driver(tmp_path)
    seed_mailbox(driver)
    _seed_second_mailbox(driver)
    manager = ConversationManager(ensure_async_persistence(driver))

    # Same Message-ID delivered to two recipient mailboxes (a DL fan-out).
    first = asyncio.run(manager.ingest_message("mailbox_a", raw_message(message_id="rfq@example.com", subject="RFQ")))
    second = asyncio.run(manager.ingest_message("mailbox_b", raw_message(message_id="rfq@example.com", subject="RFQ")))

    # One canonical conversation, not two.
    assert first.conversation_id == second.conversation_id
    assert first.created is True
    assert second.created is False
    assert second.deduplicated is True
    assert second.view_added is True

    # One view per recipient mailbox.
    views = driver.list_mailbox_views_by_conversation("tenant_a", first.conversation_id)
    assert {v.mailbox_id for v in views} == {"mailbox_a", "mailbox_b"}

    # One canonical message, carrying a provider ref attributable to each mailbox.
    conversation = driver.get_conversation("tenant_a", first.conversation_id)
    assert conversation.message_count == 1
    message = driver.get_message("tenant_a", "rfq@example.com")
    assert {ref.mailbox_id for ref in message.provider_refs} == {"mailbox_a", "mailbox_b"}
    assert {ref.provider_message_id for ref in message.provider_refs} == {
        "provider-rfq@example.com",
        "provider-rfq@example.com",
    }

    # The shared run is not re-triggered: still just CONVERSATION_CREATED + EMAIL_RECEIVED.
    events = asyncio.run(manager.get_events("tenant_a", first.conversation_id))
    assert [event.type for event in events] == [
        EventType.CONVERSATION_CREATED,
        EventType.EMAIL_RECEIVED,
    ]


def test_true_duplicate_redelivery_adds_no_view(tmp_path) -> None:
    driver = make_driver(tmp_path)
    seed_mailbox(driver)
    manager = ConversationManager(ensure_async_persistence(driver))

    asyncio.run(manager.ingest_message("mailbox_a", raw_message(message_id="root@example.com", subject="Hello")))
    second = asyncio.run(manager.ingest_message("mailbox_a", raw_message(message_id="root@example.com", subject="Hello")))

    assert second.deduplicated is True
    assert second.view_added is False
    views = driver.list_mailbox_views_by_conversation("tenant_a", second.conversation_id)
    assert [v.mailbox_id for v in views] == ["mailbox_a"]
    message = driver.get_message("tenant_a", "root@example.com")
    assert len(message.provider_refs) == 1


def test_request_automation_start_can_dispatch_the_wake_in_the_background(tmp_path) -> None:
    """The New Chat button waits on /start; the agent's first turn must not run inside
    that request (it left the button disabled for the whole greeting)."""
    import asyncio

    from automailic.conversation_manager import ConversationManager
    from automailic.domain import AutomationMode, ConversationRecord, ConversationState, Mailbox, Tenant, User
    from automailic.persistence import SQLitePersistenceDriver
    from automailic.persistence.base import ensure_async_persistence

    driver = SQLitePersistenceDriver(tmp_path / "bg.db")
    driver.upsert_tenant(Tenant(id="t", name="T"))
    driver.upsert_user(User(id="u", tenant_id="t", email="u@example.com"))
    driver.upsert_mailbox(Mailbox(id="__system__", tenant_id="t", user_id="u", provider="system", address="s@x", settings={"system_mailbox": True}))
    driver.upsert_conversation(ConversationRecord(
        id="c1", tenant_id="t", mailbox_id="__system__", state=ConversationState.ACTIVE,
        automation_mode=AutomationMode.ASSISTED, root_message_id="r", subject="chat",
    ))
    manager = ConversationManager(ensure_async_persistence(driver))
    woke: list[str] = []
    gate = asyncio.Event()

    async def dispatcher(tenant_id, conversation_id, trigger, event):
        await gate.wait()  # simulate a long model turn
        woke.append(conversation_id)

    manager.set_wake_dispatcher(dispatcher)

    async def scenario():
        event = await asyncio.wait_for(
            manager.request_automation_start("t", "c1", requested_by="u", background_wake=True), timeout=1.0
        )
        assert event.type.value == "automation.start_requested"
        assert woke == []  # returned before the run finished
        gate.set()
        await asyncio.sleep(0.05)
        assert woke == ["c1"]

    asyncio.run(scenario())

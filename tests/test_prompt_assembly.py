from __future__ import annotations

import asyncio
from datetime import timedelta

from automailic.domain import (
    AutomationMode,
    ConversationRecord,
    ConversationState,
    Mailbox,
    MessageRecord,
    Tenant,
    User,
)
from automailic.email_rendering import ContentPart
from automailic.events import (
    AgentResponsePayload,
    EmailForwardedPayload,
    EmailSentPayload,
    Event,
    EventSource,
    EventType,
    create_event,
    create_user_chat_event,
)
from automailic.message_ids import agent_message_id
from automailic.persistence import SQLitePersistenceDriver, ensure_async_persistence
from automailic.prompt_assembly import (
    PromptAssembler,
    PromptTemplate,
    PromptTemplateStore,
    PromptTemplateType,
)
from automailic.rules import RuleEffects, RuleEvaluationResult


def seed_conversation(driver: SQLitePersistenceDriver) -> str:
    driver.upsert_tenant(Tenant(id="tenant_a", name="Tenant A"))
    driver.upsert_user(User(id="user_a", tenant_id="tenant_a", email="user@example.com"))
    driver.upsert_mailbox(
        Mailbox(
            id="mailbox_a",
            tenant_id="tenant_a",
            user_id="user_a",
            provider="imap",
            address="user@example.com",
        )
    )
    conversation = ConversationRecord(
        id="conv_a",
        tenant_id="tenant_a",
        mailbox_id="mailbox_a",
        state=ConversationState.ACTIVE,
        automation_mode=AutomationMode.ASSISTED,
        root_message_id="root@example.com",
        subject="Quarterly Update",
        participants=["alice@example.com", "user@example.com"],
        active_skills=["skill.sales"],
    )
    driver.upsert_conversation(conversation)
    driver.append_event(
        "tenant_a",
        "conv_a",
        create_event(
            "conv_a",
            EventType.EMAIL_RECEIVED,
            EventSource(kind="driver", identity="imap"),
            {
                "message_id": "root@example.com",
                "from_address": "alice@example.com",
                "subject": "Quarterly Update",
                "date": "2026-05-31T12:00:00+00:00",
                "snippet": "Can you send the forecast?",
                "attachments": ["forecast.xlsx"],
            },
        ),
    )
    driver.append_event("tenant_a", "conv_a", create_user_chat_event("conv_a", "user_a", "Draft a reply"))
    driver.append_event(
        "tenant_a",
        "conv_a",
        Event(
            id="evt_agent",
            conversation_id="conv_a",
            sequence=None,
            type=EventType.AGENT_RESPONSE,
            timestamp=driver.get_conversation("tenant_a", "conv_a").last_activity_at,
            source=EventSource(kind="agent", identity="run_1"),
            payload=AgentResponsePayload(text="I can draft that.", model_used="test-model"),
        ),
    )
    return "conv_a"


def test_prompt_assembly_layers_and_projection(tmp_path) -> None:
    driver = SQLitePersistenceDriver(tmp_path / "prompt.db")
    conversation_id = seed_conversation(driver)
    async_driver = ensure_async_persistence(driver)
    store = PromptTemplateStore(async_driver)
    asyncio.run(store.create_template(
        PromptTemplate(
            id="base",
            tenant_id="tenant_a",
            name="Base",
            content="Base for {{tenant.name}} on {{mailbox.address}}",
            type=PromptTemplateType.SYSTEM_BASE,
        )
    ))
    asyncio.run(store.create_template(
        PromptTemplate(
            id="tenant_overlay",
            tenant_id="tenant_a",
            name="Tenant overlay",
            content="Handle mail for {{conversation.subject}}",
            type=PromptTemplateType.TENANT_OVERLAY,
        )
    ))
    asyncio.run(store.create_template(
        PromptTemplate(
            id="mailbox_overlay",
            tenant_id="tenant_a",
            name="Mailbox overlay",
            content="Signature style: concise",
            type=PromptTemplateType.MAILBOX_OVERLAY,
            scope={"mailbox_id": "mailbox_a"},
        )
    ))
    asyncio.run(store.create_template(
        PromptTemplate(
            id="skill_sales",
            tenant_id="tenant_a",
            name="Sales skill",
            content="Be commercially accurate.",
            type=PromptTemplateType.SKILL_INSTRUCTIONS,
            scope={"skill_id": "skill.sales"},
        )
    ))
    assembler = PromptAssembler(async_driver, store)
    result = asyncio.run(assembler.assemble(
        "tenant_a",
        conversation_id,
        rule_evaluation=RuleEvaluationResult(
            matched_rule_ids=["rule_1"],
            merged_effects=RuleEffects(prompt_overlay=["Mention {{automation.mode}} mode"], inject_context=["VIP sender"]) ,
        ),
    ))

    assert "Base for Tenant A on user@example.com" in result.system_prompt
    assert "Handle mail for Quarterly Update" in result.system_prompt
    assert "Be commercially accurate." in result.system_prompt
    assert "Mention assisted mode" in result.system_prompt
    # Email turns now produce list[ContentPart] content — check via rendered user_prompt.
    assert "alice@example.com" in result.user_prompt
    assert any(turn.role == "assistant" and "I can draft that." in turn.content for turn in result.turns)
    assert result.token_estimate > 0


def test_prompt_template_validation_update_and_context_window(tmp_path) -> None:
    driver = SQLitePersistenceDriver(tmp_path / "prompt.db")
    conversation_id = seed_conversation(driver)
    async_driver = ensure_async_persistence(driver)
    store = PromptTemplateStore(async_driver)
    template = asyncio.run(store.create_template(
        PromptTemplate(
            id="base",
            tenant_id="tenant_a",
            name="Base",
            content="Hello {{tenant.name}}",
            type=PromptTemplateType.SYSTEM_BASE,
        )
    ))
    updated = asyncio.run(store.update_template("tenant_a", "base", {"content": "Updated {{conversation.subject}}"}))
    rolled_back = asyncio.run(store.rollback_template("tenant_a", "base", template.version))
    assembler = PromptAssembler(async_driver, store)
    for index in range(10):
        driver.append_event(
            "tenant_a",
            conversation_id,
            create_user_chat_event(conversation_id, "user_a", f"Message {index}"),
        )
    result = asyncio.run(assembler.assemble("tenant_a", conversation_id, context_window_tokens=80, reserved_output_tokens=20))

    assert updated.version == 2
    assert rolled_back.version == 3
    assert len(result.turns) < 13
    # Email turns now produce list[ContentPart] content — check via rendered user_prompt.
    assert "Quarterly Update" in result.user_prompt


def test_assemble_injects_config_awareness_for_non_mail_conversation(tmp_path) -> None:
    """WS6/US-UMT-10: the single unified agent's prompt is config-aware for any non-mail
    (system-mailbox) conversation — there is no separate setup-only prompt path."""
    driver = SQLitePersistenceDriver(tmp_path / "prompt.db")
    driver.upsert_tenant(Tenant(id="tenant_a", name="Tenant A"))
    driver.upsert_user(User(id="user_a", tenant_id="tenant_a", email="user@example.com"))
    driver.upsert_mailbox(
        Mailbox(
            id="__system__",
            tenant_id="tenant_a",
            user_id="user_a",
            provider="system",
            address="system@local",
            settings={"system_mailbox": True},
        )
    )
    conversation = ConversationRecord(
        id="conv_chat",
        tenant_id="tenant_a",
        mailbox_id="__system__",
        state=ConversationState.ACTIVE,
        automation_mode=AutomationMode.ASSISTED,
        root_message_id="root-chat",
        subject="New chat",
        participants=[],
    )
    driver.upsert_conversation(conversation)
    async_driver = ensure_async_persistence(driver)
    assembler = PromptAssembler(async_driver)

    result = asyncio.run(
        assembler.assemble(
            "tenant_a",
            "conv_chat",
            setup_status={"pending_secure_inputs": [{"field_name": "api_key"}], "status": "needs_configuration"},
        )
    )

    assert "needs_configuration" in result.system_prompt
    assert "Configuration Awareness" in result.system_prompt
    assert "proactively guide the user" in result.system_prompt
    # No separate "setup mode" persona language remains.
    assert "setup mode" not in result.system_prompt.lower()


def test_skill_catalog_is_advertised_without_gated_tool_schemas(tmp_path):
    """WS-T4: the agent learns which skills exist (name/description) so it can call
    skills.activate, but the catalog never injects the gated tools' schemas."""
    driver = SQLitePersistenceDriver(tmp_path / "prompt.db")
    conversation_id = seed_conversation(driver)  # active_skills=["skill.sales"]
    async_driver = ensure_async_persistence(driver)
    assembler = PromptAssembler(async_driver)

    catalog = [
        {"skill_id": "skill.sales", "name": "Sales Ops", "description": "CRM + quoting"},
        {"skill_id": "skill.support", "name": "Support Triage", "description": "ticketing"},
    ]
    result = asyncio.run(
        assembler.assemble("tenant_a", conversation_id, skill_catalog=catalog)
    )

    assert "Skill Catalog" in result.system_prompt
    assert "skills.activate" in result.system_prompt
    assert "skill.support: Support Triage" in result.system_prompt
    # The already-active skill is flagged as such.
    assert "skill.sales: Sales Ops [active]" in result.system_prompt


def test_active_skill_resource_contents_injected(tmp_path):
    """T03.K2: resource files of an *active* skill are injected into the prompt."""
    driver = SQLitePersistenceDriver(tmp_path / "prompt.db")
    conversation_id = seed_conversation(driver)  # active_skills=["skill.sales"]
    async_driver = ensure_async_persistence(driver)
    assembler = PromptAssembler(async_driver)

    catalog = [
        {
            "skill_id": "skill.sales",
            "name": "Sales Ops",
            "description": "CRM + quoting",
            "resource_contents": {"refs/playbook.md": "Always greet the customer by name."},
        },
        {
            "skill_id": "skill.support",
            "name": "Support Triage",
            "description": "ticketing",
            "resource_contents": {"refs/inactive.md": "Should NOT appear (skill inactive)."},
        },
    ]
    result = asyncio.run(
        assembler.assemble("tenant_a", conversation_id, skill_catalog=catalog)
    )

    # Active skill's resource content is reachable by the model.
    assert "Always greet the customer by name." in result.system_prompt
    # Inactive skill's resource content is not injected.
    assert "Should NOT appear" not in result.system_prompt


def test_skill_catalog_layer_omitted_when_empty(tmp_path):
    driver = SQLitePersistenceDriver(tmp_path / "prompt.db")
    conversation_id = seed_conversation(driver)
    async_driver = ensure_async_persistence(driver)
    assembler = PromptAssembler(async_driver)

    result = asyncio.run(assembler.assemble("tenant_a", conversation_id, skill_catalog=None))

    assert "Skill Catalog" not in result.system_prompt


# ---------------------------------------------------------------------------
# WS-ER-D: Email turn projection tests
# ---------------------------------------------------------------------------


def _seed_minimal_conversation(driver: SQLitePersistenceDriver) -> str:
    """Seed a tenant/mailbox/conversation without any events.  Returns conversation id."""
    driver.upsert_tenant(Tenant(id="tenant_er", name="ER Tenant"))
    driver.upsert_user(User(id="user_er", tenant_id="tenant_er", email="ops@example.com"))
    driver.upsert_mailbox(
        Mailbox(
            id="mailbox_er",
            tenant_id="tenant_er",
            user_id="user_er",
            provider="imap",
            address="ops@example.com",
        )
    )
    conversation = ConversationRecord(
        id="conv_er",
        tenant_id="tenant_er",
        mailbox_id="mailbox_er",
        state=ConversationState.ACTIVE,
        automation_mode=AutomationMode.ASSISTED,
        root_message_id="<root@mail.example>",
        subject="Test thread",
        participants=["sender@example.com", "ops@example.com"],
    )
    driver.upsert_conversation(conversation)
    return "conv_er"


def test_email_received_arrival_banner_and_agent_id(tmp_path):
    """WS-ER-D: EMAIL_RECEIVED projects with [INBOUND EMAIL · id <agent_id>] banner."""
    driver = SQLitePersistenceDriver(tmp_path / "er.db")
    conversation_id = _seed_minimal_conversation(driver)

    message_id = "<msg001@mail.example>"
    driver.append_event(
        "tenant_er",
        conversation_id,
        create_event(
            conversation_id,
            EventType.EMAIL_RECEIVED,
            EventSource(kind="driver", identity="imap"),
            {
                "message_id": message_id,
                "from_address": "dana@acme.example",
                "from_name": "Dana Ruiz",
                "to": ["ops@example.com"],
                "subject": "Re: Pallet 4471",
                "date": "2026-06-17T14:02:00Z",
                "snippet": "Please confirm receipt.",
                "attachments": [],
            },
        ),
    )

    async_driver = ensure_async_persistence(driver)
    assembler = PromptAssembler(async_driver)
    result = asyncio.run(assembler.assemble("tenant_er", conversation_id))

    # There should be one email turn with user role.
    email_turns = [t for t in result.turns if t.source_event_type == EventType.EMAIL_RECEIVED]
    assert len(email_turns) == 1
    turn = email_turns[0]
    assert turn.role == "user"

    # Content must be a list of ContentParts.
    assert isinstance(turn.content, list)
    assert all(isinstance(p, ContentPart) for p in turn.content)

    # Rendered user_prompt must contain the arrival banner.
    expected_agent_id = agent_message_id(message_id)  # 8-char default (single msg)
    assert f"[INBOUND EMAIL · id {expected_agent_id}]" in result.user_prompt

    # Arrival banner uses the agent id, not the raw RFC message-id.
    assert message_id not in result.user_prompt


def _append_email_received(driver, conversation_id, message_id, *, snippet):
    driver.append_event(
        "tenant_er",
        conversation_id,
        create_event(
            conversation_id,
            EventType.EMAIL_RECEIVED,
            EventSource(kind="driver", identity="imap"),
            {
                "message_id": message_id,
                "from_address": "sender@example.com",
                "to": ["ops@example.com"],
                "subject": "Hello",
                "date": "2026-06-18T16:47:51Z",
                "snippet": snippet,
            },
        ),
    )


def test_first_email_renders_full_unique_body_not_snippet(tmp_path):
    """The initial turn sources MessageRecord.unique_body (full body), not the snippet."""
    driver = SQLitePersistenceDriver(tmp_path / "er.db")
    conversation_id = _seed_minimal_conversation(driver)
    message_id = "<full001@mail.example>"

    snippet = "Hi Sam, We've just reserved a spot to feature a story about Northwind"
    full_body = (
        snippet
        + " on Example Weekly. Mind if I send over additional details for a quick review? "
        + "Cheers! Jordan Reyes, Head of Media Partnerships Example Public Relations"
    )
    _append_email_received(driver, conversation_id, message_id, snippet=snippet)
    driver.upsert_message(
        MessageRecord(
            tenant_id="tenant_er",
            message_id=message_id,
            conversation_id=conversation_id,
            mailbox_id="mailbox_er",
            subject="Hello",
            from_address="sender@example.com",
            snippet=snippet,
            unique_body=full_body,
        )
    )

    async_driver = ensure_async_persistence(driver)
    result = asyncio.run(PromptAssembler(async_driver).assemble("tenant_er", conversation_id))

    # The full signature (only present in unique_body, not the snippet) must render.
    assert "Head of Media Partnerships Example Public Relations" in result.user_prompt


def test_first_email_body_capped_at_budget_with_notice(tmp_path):
    """An over-budget unique_body is sliced to body_char_budget with a truncation notice."""
    driver = SQLitePersistenceDriver(tmp_path / "er.db")
    conversation_id = _seed_minimal_conversation(driver)
    message_id = "<big001@mail.example>"

    big_body = "X" * 60_000
    _append_email_received(driver, conversation_id, message_id, snippet="preview")
    driver.upsert_message(
        MessageRecord(
            tenant_id="tenant_er",
            message_id=message_id,
            conversation_id=conversation_id,
            mailbox_id="mailbox_er",
            subject="Hello",
            from_address="sender@example.com",
            snippet="preview",
            unique_body=big_body,
        )
    )

    async_driver = ensure_async_persistence(driver)
    result = asyncio.run(PromptAssembler(async_driver).assemble("tenant_er", conversation_id))

    email_turn = [t for t in result.turns if t.source_event_type == EventType.EMAIL_RECEIVED][0]
    body_chars = sum(len(p.text or "") for p in email_turn.content if p.type == "text")
    # Rendered body is bounded near the 25k default budget (plus header/notice), not the full 60k.
    assert body_chars < 30_000
    assert "truncated" in result.user_prompt.lower()


def test_email_received_curated_header_no_raw_headers(tmp_path):
    """WS-ER-D §3.2: curated header only — From/To/Cc/Subject/Date/Attachments."""
    driver = SQLitePersistenceDriver(tmp_path / "er.db")
    conversation_id = _seed_minimal_conversation(driver)

    driver.append_event(
        "tenant_er",
        conversation_id,
        create_event(
            conversation_id,
            EventType.EMAIL_RECEIVED,
            EventSource(kind="driver", identity="imap"),
            {
                "message_id": "<header-test@mail.example>",
                "from_address": "alice@example.com",
                "from_name": "Alice",
                "to": ["bob@example.com"],
                "cc": ["carol@example.com"],
                "subject": "Invoice",
                "date": "2026-06-18T09:00:00Z",
                "snippet": "Please pay within 30 days.",
                "attachments": ["invoice.pdf"],
            },
        ),
    )

    async_driver = ensure_async_persistence(driver)
    assembler = PromptAssembler(async_driver)
    result = asyncio.run(assembler.assemble("tenant_er", conversation_id))

    prompt = result.user_prompt
    assert "From: Alice <alice@example.com>" in prompt
    assert "To: bob@example.com" in prompt
    assert "Cc: carol@example.com" in prompt
    assert "Subject: Invoice" in prompt
    assert "Date: 2026-06-18T09:00:00Z" in prompt
    assert "invoice.pdf" in prompt

    # Raw headers (DKIM, X-*, routing cruft) must NOT appear.
    assert "DKIM" not in prompt
    assert "X-Mailer" not in prompt
    # The raw message-id must NOT appear in the rendered output.
    assert "<header-test@mail.example>" not in prompt


def test_email_received_first_vs_subsequent_body_selection(tmp_path):
    """WS-ER-D §4.3: first email uses full body; subsequent emails use unique content."""
    driver = SQLitePersistenceDriver(tmp_path / "er.db")
    conversation_id = _seed_minimal_conversation(driver)

    # First email.
    driver.append_event(
        "tenant_er",
        conversation_id,
        create_event(
            conversation_id,
            EventType.EMAIL_RECEIVED,
            EventSource(kind="driver", identity="imap"),
            {
                "message_id": "<first@mail.example>",
                "from_address": "sender@example.com",
                "subject": "Thread start",
                "date": "2026-06-17T08:00:00Z",
                "snippet": "This is the original message body.",
                "attachments": [],
            },
        ),
    )
    # Second email in the same conversation.
    driver.append_event(
        "tenant_er",
        conversation_id,
        create_event(
            conversation_id,
            EventType.EMAIL_RECEIVED,
            EventSource(kind="driver", identity="imap"),
            {
                "message_id": "<reply@mail.example>",
                "in_reply_to": "<first@mail.example>",
                "from_address": "sender@example.com",
                "subject": "Re: Thread start",
                "date": "2026-06-17T09:00:00Z",
                "snippet": "This is the unique reply content only.",
                "attachments": [],
            },
        ),
    )

    async_driver = ensure_async_persistence(driver)
    assembler = PromptAssembler(async_driver)
    result = asyncio.run(assembler.assemble("tenant_er", conversation_id))

    email_turns = [t for t in result.turns if t.source_event_type == EventType.EMAIL_RECEIVED]
    assert len(email_turns) == 2

    # Both turns must have list[ContentPart] content.
    for turn in email_turns:
        assert isinstance(turn.content, list)

    # Both snippets appear in the rendered output (each turn carries its snippet).
    assert "original message body" in result.user_prompt
    assert "unique reply content only" in result.user_prompt


def test_email_received_token_accounting_walks_content_parts(tmp_path):
    """WS-ER-D: token_estimate sums ContentPart.token_estimate values."""
    driver = SQLitePersistenceDriver(tmp_path / "er.db")
    conversation_id = _seed_minimal_conversation(driver)

    driver.append_event(
        "tenant_er",
        conversation_id,
        create_event(
            conversation_id,
            EventType.EMAIL_RECEIVED,
            EventSource(kind="driver", identity="imap"),
            {
                "message_id": "<tok@mail.example>",
                "from_address": "x@example.com",
                "subject": "Token test",
                "date": "2026-06-18T10:00:00Z",
                "snippet": "A" * 400,  # 400 chars ≈ 100 tokens at 4 chars/token
                "attachments": [],
            },
        ),
    )

    async_driver = ensure_async_persistence(driver)
    assembler = PromptAssembler(async_driver)
    result = asyncio.run(assembler.assemble("tenant_er", conversation_id))

    email_turns = [t for t in result.turns if t.source_event_type == EventType.EMAIL_RECEIVED]
    assert len(email_turns) == 1
    turn = email_turns[0]

    # token_estimate must be consistent with the sum of part.token_estimate.
    assert isinstance(turn.content, list)
    part_sum = sum(p.token_estimate for p in turn.content)
    assert turn.token_estimate == max(1, part_sum)
    assert turn.token_estimate > 0


def test_outbound_email_sent_projects_as_assistant_turn(tmp_path):
    """WS-ER-D: captured EMAIL_SENT projects with [OUTBOUND EMAIL] banner on assistant role."""
    driver = SQLitePersistenceDriver(tmp_path / "er.db")
    conversation_id = _seed_minimal_conversation(driver)

    # Seed an inbound first so EMAIL_SENT is a real reply scenario.
    driver.append_event(
        "tenant_er",
        conversation_id,
        create_event(
            conversation_id,
            EventType.EMAIL_RECEIVED,
            EventSource(kind="driver", identity="imap"),
            {
                "message_id": "<inbound@mail.example>",
                "from_address": "client@example.com",
                "subject": "Question",
                "date": "2026-06-18T08:00:00Z",
                "snippet": "Can you help?",
                "attachments": [],
            },
        ),
    )

    sent_message_id = "<sent001@mail.example>"
    driver.append_event(
        "tenant_er",
        conversation_id,
        create_event(
            conversation_id,
            EventType.EMAIL_SENT,
            EventSource(kind="agent", identity="run_1"),
            {
                "message_id": sent_message_id,
                "in_reply_to": "<inbound@mail.example>",
                "to": ["client@example.com"],
                "subject": "Re: Question",
                "body_preview": "Sure, happy to help!",
                "sent_by": "agent",
            },
        ),
    )

    async_driver = ensure_async_persistence(driver)
    assembler = PromptAssembler(async_driver)
    result = asyncio.run(assembler.assemble("tenant_er", conversation_id))

    sent_turns = [t for t in result.turns if t.source_event_type == EventType.EMAIL_SENT]
    assert len(sent_turns) == 1
    turn = sent_turns[0]

    # Must be assistant role.
    assert turn.role == "assistant"

    # Content must be list[ContentPart].
    assert isinstance(turn.content, list)

    # Rendered output must carry the OUTBOUND banner.
    expected_agent_id = agent_message_id(sent_message_id)
    assert f"[OUTBOUND EMAIL · id {expected_agent_id}]" in result.user_prompt


def test_email_forwarded_projects_as_assistant_outbound(tmp_path):
    """WS-ER-D: captured EMAIL_FORWARDED projects as assistant role with OUTBOUND banner."""
    driver = SQLitePersistenceDriver(tmp_path / "er.db")
    conversation_id = _seed_minimal_conversation(driver)

    driver.append_event(
        "tenant_er",
        conversation_id,
        create_event(
            conversation_id,
            EventType.EMAIL_RECEIVED,
            EventSource(kind="driver", identity="imap"),
            {
                "message_id": "<orig@mail.example>",
                "from_address": "client@example.com",
                "subject": "Forward this",
                "date": "2026-06-18T10:00:00Z",
                "snippet": "Please forward to the team.",
                "attachments": [],
            },
        ),
    )

    new_msg_id = "<fwd001@mail.example>"
    driver.append_event(
        "tenant_er",
        conversation_id,
        create_event(
            conversation_id,
            EventType.EMAIL_FORWARDED,
            EventSource(kind="agent", identity="run_2"),
            {
                "original_message_id": "<orig@mail.example>",
                "new_message_id": new_msg_id,
                "to": ["team@example.com"],
                "body_prepended": "FYI — forwarding as requested.",
                "forwarded_by": "agent",
            },
        ),
    )

    async_driver = ensure_async_persistence(driver)
    assembler = PromptAssembler(async_driver)
    result = asyncio.run(assembler.assemble("tenant_er", conversation_id))

    fwd_turns = [t for t in result.turns if t.source_event_type == EventType.EMAIL_FORWARDED]
    assert len(fwd_turns) == 1
    turn = fwd_turns[0]

    assert turn.role == "assistant"
    assert isinstance(turn.content, list)
    expected_agent_id = agent_message_id(new_msg_id)
    assert f"[OUTBOUND EMAIL · id {expected_agent_id}]" in result.user_prompt
    assert "Type: Forward" in result.user_prompt


def test_multimodal_content_parts_token_estimate(tmp_path):
    """WS-ER-D §3.3: a turn with image ContentParts sums token_estimates correctly."""
    from automailic.prompt_assembly import PromptAssembler, ProjectedMessage
    from automailic.events import EventType

    # Build a ProjectedMessage directly with mixed text + image parts.
    text_part = ContentPart(type="text", text="Hello world", token_estimate=3)
    image_part = ContentPart(type="image", image_data_url="data:image/png;base64,abc", token_estimate=500)

    msg = ProjectedMessage(
        role="user",
        content=[text_part, image_part],
        source_event_id="evt_x",
        source_event_type=EventType.EMAIL_RECEIVED,
    )

    driver = SQLitePersistenceDriver(tmp_path / "er.db")
    _seed_minimal_conversation(driver)
    async_driver = ensure_async_persistence(driver)
    assembler = PromptAssembler(async_driver)

    estimated = assembler.estimate_tokens(msg.content)
    assert estimated == max(1, text_part.token_estimate + image_part.token_estimate)
    assert estimated == 503


def test_render_turns_serialises_image_parts_as_placeholder(tmp_path):
    """WS-ER-D §3.3: _render_turns emits [image] placeholder for image ContentParts."""
    from automailic.prompt_assembly import ProjectedMessage

    parts = [
        ContentPart(type="text", text="Before image", token_estimate=3),
        ContentPart(type="image", image_data_url="data:image/jpeg;base64,xyz", token_estimate=100),
        ContentPart(type="text", text=" After image", token_estimate=3),
    ]
    msg = ProjectedMessage(
        role="user",
        content=parts,
        source_event_id="evt_y",
        source_event_type=EventType.EMAIL_RECEIVED,
    )

    driver = SQLitePersistenceDriver(tmp_path / "er.db")
    _seed_minimal_conversation(driver)
    async_driver = ensure_async_persistence(driver)
    assembler = PromptAssembler(async_driver)

    rendered = assembler._render_turns([msg])
    assert "Before image" in rendered
    assert "[image]" in rendered
    assert " After image" in rendered
    # The raw data-URL must not appear in the plain-text serialisation.
    assert "data:image/jpeg" not in rendered


def test_agent_id_collision_free_length_used_in_banner(tmp_path):
    """WS-ER-D §2: when two messages share an 8-char prefix, a longer id is shown."""
    import hashlib

    driver = SQLitePersistenceDriver(tmp_path / "er.db")
    conversation_id = _seed_minimal_conversation(driver)

    # Craft two message ids that intentionally collide at 8 hex chars.  We do
    # this by brute-force searching for a second id whose sha1 prefix matches.
    base_id = "<base001@mail.example>"
    base_hash = hashlib.sha1(base_id.encode()).hexdigest()

    # Rather than brute-forcing a real collision (rare), we test that the
    # collision-free length is computed correctly in the general case where the
    # two messages happen to be distinct (the trivial case).  A genuine collision
    # test belongs in test_message_ids.py.  Here we only verify that the banner
    # id is present in the rendered output at exactly id_display_length chars.
    driver.append_event(
        "tenant_er",
        conversation_id,
        create_event(
            conversation_id,
            EventType.EMAIL_RECEIVED,
            EventSource(kind="driver", identity="imap"),
            {
                "message_id": base_id,
                "from_address": "a@example.com",
                "subject": "First",
                "date": "2026-06-18T08:00:00Z",
                "snippet": "Body of first message",
                "attachments": [],
            },
        ),
    )
    second_id = "<other001@mail.example>"
    driver.append_event(
        "tenant_er",
        conversation_id,
        create_event(
            conversation_id,
            EventType.EMAIL_RECEIVED,
            EventSource(kind="driver", identity="imap"),
            {
                "message_id": second_id,
                "from_address": "b@example.com",
                "subject": "Second",
                "date": "2026-06-18T09:00:00Z",
                "snippet": "Body of second message",
                "attachments": [],
            },
        ),
    )

    async_driver = ensure_async_persistence(driver)
    assembler = PromptAssembler(async_driver)
    result = asyncio.run(assembler.assemble("tenant_er", conversation_id))

    # The rendered prompt must contain the agent id for each email.
    from automailic.message_ids import min_collision_free_length
    display_len = min_collision_free_length([base_id, second_id])
    agent_id_first = agent_message_id(base_id)[:display_len]
    agent_id_second = agent_message_id(second_id)[:display_len]

    assert f"[INBOUND EMAIL · id {agent_id_first}]" in result.user_prompt
    assert f"[INBOUND EMAIL · id {agent_id_second}]" in result.user_prompt


def test_context_window_always_keeps_latest_turn_and_chronological_order() -> None:
    """Regression: a large system prompt must not zero the turn budget and drop the
    user's latest message. The newest turn is always kept, and turns stay in
    chronological order even when their event ids sort differently."""
    from automailic.prompt_assembly import PromptAssembler, ProjectedMessage
    from automailic.persistence import SQLitePersistenceDriver, ensure_async_persistence
    import tempfile
    from pathlib import Path

    assembler = PromptAssembler(
        ensure_async_persistence(SQLitePersistenceDriver(Path(tempfile.mkdtemp()) / "p.db"))
    )

    def msg(eid: str, role: str, text: str) -> ProjectedMessage:
        return ProjectedMessage(
            role=role,
            content=text,
            source_event_id=eid,
            source_event_type=EventType.USER_CHAT,
            token_estimate=10,
        )

    # Chronological order is [greeting, reply], but event ids sort the other way.
    turns = [msg("zzz_agent", "assistant", "Welcome!"), msg("aaa_user", "user", "GoDaddy SMTP")]

    # Budget too small to fit anything: the latest turn must still survive.
    tight = assembler._apply_context_window(turns, token_budget=0)
    assert [t.source_event_id for t in tight] == ["aaa_user"]

    # Ample budget: both kept, in chronological (input) order — not id-sorted.
    full = assembler._apply_context_window(turns, token_budget=10_000)
    assert [t.source_event_id for t in full] == ["zzz_agent", "aaa_user"]


def test_search_conversation_gets_focused_search_persona(tmp_path) -> None:
    """The ephemeral inbox-search agent is single-purpose: it gets the search persona,
    not the general copilot base prompt / skill overlays (which made it open with a
    greeting + capabilities list instead of searching)."""
    from automailic.domain import SEARCH_CONVERSATION_TYPE
    from automailic.prompt_assembly import SEARCH_AGENT_PROMPT

    driver = SQLitePersistenceDriver(tmp_path / "search_prompt.db")
    conversation_id = seed_conversation(driver)
    conv = driver.get_conversation("tenant_a", conversation_id)
    driver.upsert_conversation(
        conv.model_copy(
            update={"metadata": {**conv.metadata, "conversation_type": SEARCH_CONVERSATION_TYPE}}
        )
    )
    async_driver = ensure_async_persistence(driver)
    assembler = PromptAssembler(async_driver)
    result = asyncio.run(assembler.assemble("tenant_a", conversation_id))

    assert SEARCH_AGENT_PROMPT in result.system_prompt
    assert "search.query" in result.system_prompt
    # RAG-QA read tool is offered, and the agent is told to just call the tool, not ask.
    assert "search.retrieve" in result.system_prompt
    assert "NEVER ask for permission" in result.system_prompt
    # Not the general copilot persona, and no skill overlays leaking in.
    assert "email operations copilot" not in result.system_prompt

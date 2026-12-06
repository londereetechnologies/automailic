from __future__ import annotations

import asyncio

import pytest

from automailic.events import EventSource, EventType, RuleFiredPayload, create_event
from automailic.prompt_assembly import PromptTemplateStore
from automailic.runtime_bootstrap import AgentRuntimeProvider
from automailic.setup_tools import SkillDefinition
from automailic.tool_framework import (
    SKILL_GATED_TAG,
    ToolCategory,
    conversation_admin_mode_active,
    ToolDefinition,
    ToolHealth,
    ToolInvocationStatus,
    ToolSource,
    ToolValidationError,
)

from tests.support_setup_runtime import invoke_with_approval, seed_setup_runtime


def _register_tool(runtime, name: str, **kwargs) -> None:
    asyncio.run(
        runtime.tool_registry.register_tool(
            ToolDefinition(
                id=name.replace(".", "_"),
                tenant_id="tenant_a",
                name=name,
                description=kwargs.pop("description", ""),
                source=ToolSource.CUSTOM,
                **kwargs,
            ),
            executor=lambda args, context: {"ok": True},
            persist=True,
        )
    )


def test_config_agent_gates_consequential_tools_by_default(tmp_path) -> None:
    runtime, _, conversation_id = seed_setup_runtime(tmp_path)
    asyncio.run(runtime.setup_service.activate_skill("tenant_a", conversation_id, "builtin.integrations", actor="test"))
    _register_tool(runtime, "crm.lookup", description="Look up a customer")
    _register_tool(runtime, "travel.book_trip", description="Book a flight and hotel")

    assessments = {
        item["tool_name"]: item
        for item in asyncio.run(runtime.setup_service.assess_tool_risk("tenant_a"))
    }
    assert assessments["crm.lookup"]["recommend_requires_approval"] is False
    assert assessments["travel.book_trip"]["recommend_requires_approval"] is True
    assert assessments["travel.book_trip"]["changes_default"] is True

    applied = asyncio.run(
        runtime.setup_service.apply_risk_approval_defaults("tenant_a", actor="config-agent")
    )
    gated = {item["tool_name"] for item in applied["applied"]}
    assert "travel.book_trip" in gated
    assert "crm.lookup" not in gated

    booking = runtime.tool_registry.get_tool("tenant_a", "travel.book_trip")
    assert booking.requires_approval is True
    assert booking.default_requires_approval is True
    audit = asyncio.run(
        runtime.persistence.get_config("tenant_a", "tool.approval_audit.travel_book_trip")
    )
    assert audit["requires_approval"] is True
    assert audit["actor"] == "config-agent"

    # Agent-facing config tool returns the same assessments.
    assess_outcome = invoke_with_approval(
        runtime,
        conversation_id,
        "run_x",
        "tools.assess_risk",
        {"tool_ids": ["crm.lookup", "travel.book_trip"]},
    )
    assert assess_outcome.status == ToolInvocationStatus.COMPLETED
    names = {item["tool_name"] for item in assess_outcome.result.data["assessments"]}
    assert names == {"crm.lookup", "travel.book_trip"}


def test_secure_mailbox_setup_rejects_plaintext_secrets_and_unlocks_attachment_tools(tmp_path) -> None:
    runtime, fake_driver, conversation_id = seed_setup_runtime(tmp_path)

    rejected = invoke_with_approval(
        runtime,
        conversation_id,
        "run_1",
        "drivers.configure_mailbox",
        {
            "mailbox_id": "mailbox_a",
            "provider": "fake",
            "credential_kind": "password",
            "credential_values": {"password": "dont-put-secrets-here"},
        },
    )
    assert rejected.status == ToolInvocationStatus.FAILED
    assert "must be collected through secure input" in (rejected.result.message or "")

    configured = invoke_with_approval(
        runtime,
        conversation_id,
        "run_1",
        "drivers.configure_mailbox",
        {
            "mailbox_id": "mailbox_a",
            "provider": "fake",
            "driver_config": {"mailbox_id": "mailbox_a", "email_address": "ops@example.com"},
            "credential_kind": "password",
            "credential_values": {"username": "ops@example.com"},
            "secret_fields": [{"name": "password", "description": "Mailbox password"}],
        },
    )

    assert configured.status == ToolInvocationStatus.COMPLETED
    secure_request = configured.result.data["pending_secure_inputs"][0]
    assert "dont-put-secrets-here" not in str(configured.result.data)
    assert configured.result.data["configured"] is False

    provided = asyncio.run(runtime.setup_service.provide_secure_input(
        "tenant_a",
        secure_request["request_id"],
        "super-secret-password",
    ))
    assert provided["completed"] is True

    attachment_list = asyncio.run(runtime.tool_registry.invoke_tool(
        conversation_id,
        "run_2",
        "attachment.list",
        {"message_id": "root@example.com"},
    ))
    attachment_content = asyncio.run(runtime.tool_registry.invoke_tool(
        conversation_id,
        "run_2",
        "attachment.get_content",
        {"message_id": "root@example.com", "attachment_id": "att-1", "output_format": "structured_json"},
    ))
    attachment_preview = asyncio.run(runtime.tool_registry.invoke_tool(
        conversation_id,
        "run_2",
        "attachment.preview",
        {"message_id": "root@example.com", "attachment_id": "att-1", "max_characters": 12},
    ))

    credentials = asyncio.run(runtime.persistence.get_config("tenant_a", configured.result.data["credential_ref"]))
    assert credentials["values"]["password"] == "super-secret-password"
    assert attachment_list.status == ToolInvocationStatus.COMPLETED
    assert attachment_list.result.data["attachments"][0]["filename"] == "expenses.csv"
    assert attachment_content.result.data["content"] == [{"name": "travel", "amount": "1200"}]
    assert attachment_preview.result.data["truncated"] is True
    assert fake_driver.connected is True


def test_skill_synthesis_and_change_set_proposal(tmp_path) -> None:
    runtime, _, conversation_id = seed_setup_runtime(tmp_path)
    asyncio.run(runtime.setup_service.activate_skill("tenant_a", conversation_id, "builtin.skill_authoring", actor="test"))
    service = runtime.setup_service

    draft = service.synthesize_skill_proposal(
        "tenant_a",
        skill_id="book_travel",
        name="Book Travel",
        instructions="Follow the agency booking procedure.",
        activation_match={"intent": "book_travel"},
        source={"document": "training.pdf"},
    )
    assert draft["skill"]["id"] == "book_travel"
    assert draft["skill"]["metadata"]["source"] == {"document": "training.pdf"}
    assert draft["activation_rule"]["effects"]["assign_skill"] == ["book_travel"]
    assert draft["activation_rule"]["match"]["intent"] == "book_travel"

    change_set = {
        "id": "cs_quotes",
        "tenant_id": "tenant_a",
        "name": "Quote automation",
        "provenance": {"example_conversation_id": conversation_id},
        "rules": [
            {
                "id": "rule_quote_route",
                "tenant_id": "tenant_a",
                "name": "Route quotes",
                "match": {"subject": "quote"},
                "effects": {"set_label": ["quote"]},
            }
        ],
        "skills": [draft],
        "approval_defaults": [
            {"tool_id": "travel.book_trip", "requires_approval": True, "rationale": "booking"}
        ],
    }
    summary = asyncio.run(service.propose_change_set("tenant_a", change_set, actor="config-agent"))
    assert summary["status"] == "draft"
    # A step's identity is its name: draft ids are normalized to the id the engine derives.
    assert summary["rule_ids"] == ["route-quotes"]
    assert summary["skill_ids"] == ["book_travel"]
    assert summary["activation_rule_ids"] == ["activate-book-travel"]

    fetched = asyncio.run(service.get_change_set("tenant_a", "cs_quotes"))
    assert fetched.status.value == "draft"
    assert fetched.skills[0].activation_rule.effects.assign_skill == ["book_travel"]

    # Proposing does not apply: the draft rule is not live in the rules engine.
    live_rule_ids = {item["id"] for item in asyncio.run(service.list_rule_summaries("tenant_a"))}
    assert "route-quotes" not in live_rule_ids

    summaries = asyncio.run(service.list_change_set_summaries("tenant_a"))
    assert any(item["change_set_id"] == "cs_quotes" for item in summaries)

    # Agent-facing synthesis tool returns the same shape.
    synth = invoke_with_approval(
        runtime,
        conversation_id,
        "run_s",
        "skills.synthesize",
        {"skill_id": "x", "name": "X", "instructions": "do it", "activation_match": {"label": "vip"}},
    )
    assert synth.status == ToolInvocationStatus.COMPLETED
    assert synth.result.data["activation_rule"]["effects"]["assign_skill"] == ["x"]


def test_change_set_commit_applies_atomically_and_rolls_back(tmp_path) -> None:
    runtime, _, _ = seed_setup_runtime(tmp_path)
    service = runtime.setup_service
    _register_tool(runtime, "travel.book_trip", description="Book a flight and hotel")

    draft = service.synthesize_skill_proposal(
        "tenant_a",
        skill_id="book_travel",
        name="Book Travel",
        instructions="Follow the agency booking procedure.",
        activation_match={"intent": "book_travel"},
    )
    change_set = {
        "id": "cs_booking",
        "tenant_id": "tenant_a",
        "name": "Booking automation",
        "rules": [
            {
                "id": "rule_tag_booking",
                "tenant_id": "tenant_a",
                "name": "Tag booking",
                "match": {"subject": "book"},
                "effects": {"set_label": ["booking"]},
            }
        ],
        "skills": [draft],
        "approval_defaults": [
            {"tool_id": "travel.book_trip", "requires_approval": True, "rationale": "booking commits funds"}
        ],
    }
    asyncio.run(service.propose_change_set("tenant_a", change_set, actor="config-agent"))

    # Before commit nothing is live.
    booking_tool = runtime.tool_registry.get_tool("tenant_a", "travel.book_trip")
    assert booking_tool.requires_approval is None

    committed = asyncio.run(service.commit_change_set("tenant_a", "cs_booking", actor="config-agent"))
    assert committed["status"] == "committed"

    live_rules = {item["id"] for item in asyncio.run(service.list_rule_summaries("tenant_a"))}
    # Committed steps are identified by their names ("Tag booking", "Activate Book Travel").
    assert {"tag-booking", "activate-book-travel"} <= live_rules
    assert runtime.tool_registry.get_tool("tenant_a", "travel.book_trip").requires_approval is True
    assert asyncio.run(service.get_skill("tenant_a", "book_travel")).name == "Book Travel"

    # Committing again is rejected.
    try:
        asyncio.run(service.commit_change_set("tenant_a", "cs_booking", actor="config-agent"))
    except Exception as exc:  # noqa: BLE001
        assert "expected draft" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("expected double-commit to fail")

    rolled = asyncio.run(service.rollback_change_set("tenant_a", "cs_booking", actor="config-agent"))
    assert rolled["status"] == "rolled_back"

    live_rules_after = {item["id"] for item in asyncio.run(service.list_rule_summaries("tenant_a"))}
    assert "tag-booking" not in live_rules_after
    assert "activate-book-travel" not in live_rules_after
    # Approval default restored to its prior value (None).
    assert runtime.tool_registry.get_tool("tenant_a", "travel.book_trip").requires_approval is None


def test_admin_mode_handoff_gates_config_tools(tmp_path) -> None:
    runtime, _, conversation_id = seed_setup_runtime(tmp_path, admin_mode=False)
    registry = runtime.tool_registry
    service = runtime.setup_service

    def tool_names() -> set[str]:
        return {
            tool.name
            for tool in asyncio.run(registry.get_tools_for_conversation("tenant_a", conversation_id))
        }

    names = tool_names()
    assert "program.put" not in names  # program tools hidden by default (skill-gated)
    assert "admin.enter" in names  # handoff tool available pre-admin

    # Entering admin mode alone does NOT expose program.put — it is skill-gated, not
    # admin-gated (progressive disclosure happens via the automation_rules skill).
    asyncio.run(service.enter_admin_mode("tenant_a", conversation_id, actor="agent", reason="refine prompt"))
    assert "program.put" not in tool_names()
    asyncio.run(service.activate_skill("tenant_a", conversation_id, "builtin.automation_rules", actor="test"))
    assert "program.put" in tool_names()  # exposed by skill activation
    assert {"program.get", "program.upsert_step", "program.explain"} <= tool_names()

    # Exiting admin mode does NOT re-hide program.put: the skill is still active, and
    # program editing is gated by SCOPE AUTHORITY at execution (your own mailbox program
    # is yours; the org program and other mailboxes require the admin role), not by hiding
    # the tool behind admin mode. A non-admin can hold the skill and edit only their own program.
    asyncio.run(service.exit_admin_mode("tenant_a", conversation_id, actor="user_a"))
    assert "program.put" in tool_names()  # skill-gated, not admin-gated — stays visible
    # admin.enter remains available so the actor can still escalate when they need to
    # write a shared/tenant-wide rule.
    assert "admin.enter" in tool_names()


def test_admin_handoff_offered_only_on_user_initiated_triggers(tmp_path) -> None:
    """The admin-mode handoff is a human decision: `admin.enter` is advertised only when a
    user is acting in the conversation right now. On an automated wake (inbound email, forced
    rule pass) it is withheld so the agent can neither call nor mention it — you never escalate
    into configuration mode off the back of an email."""
    from automailic.conversation_manager import WakeTrigger

    runtime, _, conversation_id = seed_setup_runtime(tmp_path, admin_mode=False)
    registry = runtime.tool_registry

    def names_for(trigger) -> set[str]:
        return {
            tool.name
            for tool in asyncio.run(
                registry.get_tools_for_conversation("tenant_a", conversation_id, trigger=trigger)
            )
        }

    # User-initiated turns: the handoff is on offer.
    assert "admin.enter" in names_for(WakeTrigger.USER_CHAT)
    assert "admin.enter" in names_for(WakeTrigger.BUTTON)
    # Continuations of a user turn keep it (so an approved admin.enter still resolves).
    assert "admin.enter" in names_for(WakeTrigger.APPROVAL_RESOLVED)
    # Automated wakes withhold it entirely.
    assert "admin.enter" not in names_for(WakeTrigger.NEW_EMAIL)
    assert "admin.enter" not in names_for(WakeTrigger.RULE_FORCED)
    # No trigger supplied (e.g. the invoke-time enablement check) stays permissive.
    assert "admin.enter" in names_for(None)


def test_remote_image_mode_default_and_admin_set(tmp_path) -> None:
    """Remote images default to "proxy" so emails render as intended (via the privacy proxy),
    and admin chat can change the policy through the mail.set_remote_images tool."""
    runtime, _, conversation_id = seed_setup_runtime(tmp_path)  # admin_mode=True (system mailbox)
    service = runtime.setup_service
    registry = runtime.tool_registry

    # Default with nothing configured: show images via the proxy.
    assert asyncio.run(service.get_remote_image_mode("tenant_a")) == "proxy"

    # The get/set tools are exposed once admin mode is active.
    names = {
        tool.name
        for tool in asyncio.run(registry.get_tools_for_conversation("tenant_a", conversation_id))
    }
    assert {"mail.get_remote_images", "mail.set_remote_images"} <= names

    # Tenant-wide opt-out, then read back.
    asyncio.run(service.set_remote_image_mode("tenant_a", "block"))
    assert asyncio.run(service.get_remote_image_mode("tenant_a")) == "block"

    # A mailbox-scoped value overrides the tenant default for just that mailbox.
    asyncio.run(service.set_remote_image_mode("tenant_a", "proxy", mailbox_id="mailbox_a"))
    assert asyncio.run(service.get_remote_image_mode("tenant_a", mailbox_id="mailbox_a")) == "proxy"
    assert asyncio.run(service.get_remote_image_mode("tenant_a")) == "block"  # tenant default unchanged

    # An unknown mode is rejected.
    with pytest.raises(ValueError):
        asyncio.run(service.set_remote_image_mode("tenant_a", "direct"))


def test_skill_activation_does_not_require_admin_mode(tmp_path) -> None:
    """Regression: a mail-thread agent must be able to load a mail-action skill WITHOUT
    entering admin mode. ``skills.activate`` was once admin-tagged like every other config
    tool, so the only path to it was ``admin.enter`` — the agent escalated to admin mode
    just to unsubscribe. ``skills.activate`` stays reachable; activating Unsubscribe exposes
    the (non-admin, skill-gated) ``web.call_url`` tool with no admin handoff."""
    runtime, _, conversation_id = seed_setup_runtime(tmp_path, admin_mode=False)
    registry = runtime.tool_registry
    service = runtime.setup_service

    def tool_names() -> set[str]:
        return {
            tool.name
            for tool in asyncio.run(registry.get_tools_for_conversation("tenant_a", conversation_id))
        }

    names = tool_names()
    assert "skills.activate" in names  # reachable in a normal mail thread (no admin needed)
    assert "web.call_url" not in names  # skill-gated: hidden until the skill is activated

    # Activation runs straight through — no approval gate (it's an internal state change).
    activated = asyncio.run(
        registry.invoke_tool(
            conversation_id, "run_activate", "skills.activate", {"skill_id": "builtin.unsubscribe"}
        )
    )
    assert activated.status == ToolInvocationStatus.COMPLETED  # not PENDING_APPROVAL

    after = tool_names()
    assert "web.call_url" in after  # unlocked by activation, still no admin mode
    conversation = asyncio.run(runtime.persistence.get_conversation("tenant_a", conversation_id))
    assert not conversation_admin_mode_active(conversation)  # never entered admin mode


def test_admin_enter_is_approval_gated_and_activates_on_approval(tmp_path) -> None:
    runtime, _, conversation_id = seed_setup_runtime(tmp_path, admin_mode=False)

    # admin.enter rides the standard tool-approval gate: a bare call blocks for approval.
    probe = asyncio.run(
        runtime.tool_registry.invoke_tool(conversation_id, "run_probe", "admin.enter", {"reason": "refine prompt"})
    )
    assert probe.status == ToolInvocationStatus.PENDING_APPROVAL

    # Approving the blocked call activates admin mode — approval is the consent, no
    # separate request/grant handshake.
    outcome = invoke_with_approval(
        runtime, conversation_id, "run_admin", "admin.enter", {"reason": "refine prompt"}
    )
    assert outcome.status == ToolInvocationStatus.COMPLETED
    conversation = asyncio.run(runtime.conversation_manager.get_conversation("tenant_a", conversation_id))
    assert conversation.metadata["admin_mode"]["active"] is True


def test_non_email_conversation_is_inherently_privileged(tmp_path) -> None:
    """Non-email (system mailbox) chats are already privileged: core config tools are exposed
    without an admin-mode handoff, and the handoff tools themselves are hidden.
    Progressive disclosure: gated tool families still require skill activation even on the
    system surface — they just skip the admin handoff step."""
    from automailic.domain import AutomationMode, ConversationRecord, ConversationState, Mailbox

    runtime, _, _ = seed_setup_runtime(tmp_path, admin_mode=False)
    persistence = runtime.persistence.sync_driver

    persistence.upsert_mailbox(
        Mailbox(
            id="__system__",
            tenant_id="tenant_a",
            user_id="user_a",
            provider="system",
            address="system@automailic.local",
            settings={"system_mailbox": True},
        )
    )
    persistence.upsert_conversation(
        ConversationRecord(
            id="conv_system",
            tenant_id="tenant_a",
            mailbox_id="__system__",
            state=ConversationState.ACTIVE,
            automation_mode=AutomationMode.ASSISTED,
            root_message_id="seed",
            subject="Setup",
        )
    )

    names = {
        tool.name
        for tool in asyncio.run(runtime.tool_registry.get_tools_for_conversation("tenant_a", "conv_system"))
    }
    # Core config tools are available with no handoff on the system surface.
    assert "drivers.configure_mailbox" in names
    assert "config.get_status" in names
    assert "skills.list" in names
    assert "skills.activate" in names
    # Gated families are not visible until their skill is activated.
    assert "program.put" not in names
    # Handoff tools are hidden — the system surface is already privileged.
    assert "admin.enter" not in names
    assert "admin.exit" not in names

    # After activating builtin.automation_rules, program.put becomes visible.
    asyncio.run(
        runtime.setup_service.activate_skill("tenant_a", "conv_system", "builtin.automation_rules", actor="test")
    )
    names_after = {
        tool.name
        for tool in asyncio.run(runtime.tool_registry.get_tools_for_conversation("tenant_a", "conv_system"))
    }
    assert "program.put" in names_after


def test_debrief_is_scoped_to_responsible_rules(tmp_path) -> None:
    runtime, _, conversation_id = seed_setup_runtime(tmp_path)
    service = runtime.setup_service
    asyncio.run(service.create_rule(
        "tenant_a",
        {
            "id": "r_quote",
            "tenant_id": "tenant_a",
            "name": "Quote",
            "match": {"subject": "quote"},
            "effects": {"set_label": ["quote"]},
        },
        actor="config-agent",
    ))
    # Simulate the rule firing in this conversation.
    asyncio.run(runtime.conversation_manager.append_event(
        "tenant_a",
        conversation_id,
        create_event(
            conversation_id,
            EventType.RULE_FIRED,
            EventSource(kind="system", identity="rules"),
            RuleFiredPayload(
                rule_id="quote",
                rule_name="Quote",
                match_reason="subject matched",
                effects_applied=["set_label"],
            ),
        ),
        dispatch_wake=False,
    ))

    provenance = asyncio.run(service.summarize_run_provenance("tenant_a", conversation_id))
    assert any(rule["rule_id"] == "quote" for rule in provenance["fired_rules"])

    summary = asyncio.run(service.propose_debrief_changeset(
        "tenant_a",
        conversation_id,
        rule_updates=[{"rule_id": "quote", "changes": {"effects": {"set_label": ["quote", "priority"]}}}],
        actor="config-agent",
    ))
    assert summary["rule_ids"] == ["quote"]

    # Editing a rule that did not drive this run is rejected.
    try:
        asyncio.run(service.propose_debrief_changeset(
            "tenant_a",
            conversation_id,
            rule_updates=[{"rule_id": "r_other", "changes": {}}],
            actor="config-agent",
        ))
    except Exception as exc:  # noqa: BLE001
        assert "did not fire" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("expected out-of-scope rule edit to be rejected")


def test_teach_by_example_inputs(tmp_path) -> None:
    runtime, _, conversation_id = seed_setup_runtime(tmp_path)
    service = runtime.setup_service

    # R1 — load an example conversation by id, then by subject search.
    by_id = asyncio.run(service.load_example_conversation("tenant_a", conversation_id=conversation_id))
    assert by_id["conversation_id"] == conversation_id
    assert by_id["message_count"] >= 1
    assert "email.received" in by_id["event_types"]
    corpus = asyncio.run(service.get_example("tenant_a", by_id["example_id"]))
    assert corpus.messages[0]["from_address"]

    by_subject = asyncio.run(service.load_example_conversation("tenant_a", subject="expense"))
    assert by_subject["conversation_id"] == conversation_id

    # R2 — requirements artifact versions on update.
    first = asyncio.run(
        service.save_requirements(
            "tenant_a",
            "Quote process",
            {"counterparty": "returning?", "sourcing": "GDS"},
            requirements_id="req_quotes",
            source={"example_id": by_id["example_id"]},
        )
    )
    assert first["version"] == 1
    assert first["field_keys"] == ["counterparty", "sourcing"]
    second = asyncio.run(
        service.save_requirements(
            "tenant_a",
            "Quote process",
            {"counterparty": "returning?", "sourcing": "GDS", "quote_tool": "DocsMCP"},
            requirements_id="req_quotes",
        )
    )
    assert second["version"] == 2
    stored = asyncio.run(service.get_requirements("tenant_a", "req_quotes"))
    assert stored.fields["quote_tool"] == "DocsMCP"
    assert stored.source["example_id"] == by_id["example_id"]  # source preserved across versions

    # R3 — document ingestion with truncation.
    ingested = asyncio.run(
        service.ingest_document(
            "tenant_a",
            content="x" * 50,
            filename="training.txt",
            max_chars=10,
        )
    )
    assert ingested["char_count"] == 50
    assert ingested["truncated"] is True
    document = asyncio.run(service.get_document("tenant_a", ingested["document_id"]))
    assert len(document.content) == 10


def test_practice_change_set_predicts_effects_without_applying(tmp_path) -> None:
    runtime, _, _ = seed_setup_runtime(tmp_path)
    service = runtime.setup_service
    change_set = {
        "id": "cs_try",
        "tenant_id": "tenant_a",
        "name": "Try routing",
        "rules": [
            {
                "id": "r1",
                "tenant_id": "tenant_a",
                "name": "Route quotes",
                "match": {"subject": "quote"},
                "effects": {
                    "route": {"action": "move_to_folder", "folder": "Quotes"},
                    "set_label": ["quote"],
                },
            }
        ],
    }

    result = asyncio.run(
        service.practice_change_set(
            "tenant_a",
            change_set,
            context={"subject": "Quote please"},
            expected={"set_label": ["quote"]},
        )
    )
    assert result["side_effect_free"] is True
    assert result["predicted"]["fired_rule_ids"] == ["r1"]
    assert result["predicted"]["route"]["folder"] == "Quotes"
    assert result["expectations"]["met"] is True

    # Practice applies nothing: the draft rule never becomes live.
    live = {item["id"] for item in asyncio.run(service.list_rule_summaries("tenant_a"))}
    assert "r1" not in live

    # Iterate: a non-matching example predicts no fire.
    miss = asyncio.run(
        service.practice_change_set("tenant_a", change_set, context={"subject": "hello there"})
    )
    assert miss["predicted"]["fired_rule_ids"] == []


def test_entity_resolution_changeset_authoring_and_commit(tmp_path) -> None:
    runtime, _, _ = seed_setup_runtime(tmp_path)
    service = runtime.setup_service
    _register_tool(runtime, "crm.resolve", description="Resolve customer from email")
    _register_tool(runtime, "crm.search_orgs", description="Search organizations")

    summary = asyncio.run(
        service.author_entity_resolution_changeset(
            "tenant_a",
            resolver_tool="crm.resolve",
            search_tool="crm.search_orgs",
            actor="config-agent",
        )
    )
    assert summary["status"] == "draft"
    assert summary["rule_ids"] == ["resolve-counterparty-on-new-conversation"]  # normalized from the name
    assert summary["skill_ids"] == ["cs_entity_resolution_skill"]

    asyncio.run(service.commit_change_set("tenant_a", "cs_entity_resolution", actor="config-agent"))

    force_rule = asyncio.run(service._rules_engine.get_rule("tenant_a", "Resolve counterparty on new conversation"))
    assert force_rule.effects.force_tool["tool_name"] == "crm.resolve"
    assert force_rule.effects.force_tool["capture_as"] == "customer"
    assert force_rule.effects.initialization_policy.value == "message_received"
    assert force_rule.match.thread_length == 1
    skill = asyncio.run(service.get_skill("tenant_a", "cs_entity_resolution_skill"))
    assert "crm.search_orgs" in skill.instructions


def test_skill_and_mcp_registration_persist_redacted_setup_state(tmp_path) -> None:
    runtime, _, conversation_id = seed_setup_runtime(tmp_path)
    asyncio.run(runtime.setup_service.activate_skill("tenant_a", conversation_id, "builtin.skill_authoring", actor="test"))
    asyncio.run(runtime.setup_service.activate_skill("tenant_a", conversation_id, "builtin.integrations", actor="test"))

    skill = invoke_with_approval(
        runtime,
        conversation_id,
        "run_1",
        "skills.register",
        {
            "id": "triage",
            "name": "Triage",
            "instructions": "Always summarize the inbox request before acting.",
            "triggers": ["email.received"],
            "steps": [{"tool": "message.get_metadata"}],
        },
    )
    activated = invoke_with_approval(
        runtime,
        conversation_id,
        "run_1",
        "skills.activate",
        {"skill_id": "triage"},
    )
    registered = invoke_with_approval(
        runtime,
        conversation_id,
        "run_1",
        "tools.register",
        {
            "manifest": {
                "type": "mcp_server",
                "server": {
                    "id": "crm",
                    "name": "CRM Server",
                    "transport": "stdio",
                    "command": "npx",
                    "args": ["-y", "example-crm-mcp"],
                    "env": {
                        "CRM_REGION": {"value": "us-east-1"},
                        "CRM_API_TOKEN": {
                            "secure_field": {"name": "api_token", "description": "CRM API token"}
                        },
                    },
                    "tools": [
                        {
                            "id": "crm_search",
                            "name": "crm.search",
                            "description": "Search CRM records.",
                            "parameters": {
                                "type": "object",
                                "properties": {"query": {"type": "string"}},
                                "required": ["query"],
                            },
                        }
                    ],
                }
            }
        },
    )

    prompt_template = asyncio.run(PromptTemplateStore(runtime.persistence).get_template("tenant_a", "skill.instructions.triage"))
    conversation = asyncio.run(runtime.persistence.get_conversation("tenant_a", conversation_id))
    mcp_server = asyncio.run(runtime.persistence.get_config("tenant_a", "mcp.server.crm"))
    tool_definition = runtime.tool_registry.get_tool("tenant_a", "crm.search")
    event_types = [event.type for event in asyncio.run(runtime.conversation_manager.get_events("tenant_a", conversation_id))]

    assert skill.status == ToolInvocationStatus.COMPLETED
    assert "triage" in activated.result.data["active_skills"]
    assert prompt_template.scope == {"skill_id": "triage"}
    assert "triage" in conversation.active_skills
    assert registered.status == ToolInvocationStatus.COMPLETED
    assert registered.result.data["pending_secure_inputs"][0]["field_name"] == "api_token"
    assert mcp_server["env"]["CRM_REGION"]["value"] == "us-east-1"
    assert mcp_server["env"]["CRM_API_TOKEN"]["secret_ref"] == "mcp.secret.crm.crm_api_token"
    assert tool_definition.source == "mcp_server"
    assert tool_definition.health == "unavailable"
    assert EventType.SKILL_ACTIVATED in event_types
    assert EventType.TOOL_REGISTERED in event_types


def _step_names(runtime, scope: str | None = None) -> list[str]:
    document = asyncio.run(runtime.setup_service.get_program_document("tenant_a", scope=scope, actor_user_id="user_a"))
    return [step["name"] for step in document["steps"]]


def test_program_tools_step_lifecycle(tmp_path) -> None:
    """The step lifecycle through the agent tools: program.upsert_step adds a step by name,
    a second upsert with the same name replaces it (reporting what changed), and
    program.remove_step deletes it, each emitting the matching rule event."""
    runtime, _, conversation_id = seed_setup_runtime(tmp_path)
    asyncio.run(runtime.setup_service.activate_skill("tenant_a", conversation_id, "builtin.automation_rules", actor="test"))

    # The name is the step's identity: an `id:` key is refused with the reason.
    with_id = invoke_with_approval(
        runtime, conversation_id, "run_1", "program.upsert_step",
        {"name": "Ops approval", "scope": "org", "step": "id: ops_approval\ndo:\n  - set: {approval: required}\n"},
    )
    assert with_id.result.data["applied"] is False
    assert with_id.result.data["errors"] == ["'Ops approval': remove 'id:': a step's name (its ## heading) is its identity"]

    created = invoke_with_approval(
        runtime,
        conversation_id,
        "run_1",
        "program.upsert_step",
        {
            "name": "Ops approval",
            # Orchestration-plane effects shape the shared agentic run, so this is an org step.
            "scope": "org",
            "step": {
                "description": "Require review for example.org senders",
                "when": {"sender_domain": "example.org"},
                "do": [{"set": {"approval": "required", "auto_approve_tools": ["program.*"]}}],
            },
        },
    )
    assert created.status == ToolInvocationStatus.COMPLETED, created.result
    assert created.result.data["applied"] is True
    assert created.result.data["created"] == ["Ops approval"]
    assert "auto_approve_tools: [program.*]" in created.result.data["step"]
    assert _step_names(runtime, "org") == ["Ops approval"]

    explained = asyncio.run(
        runtime.tool_registry.invoke_tool(
            conversation_id, "run_1", "program.explain", {"context": {"sender": "client@example.org"}}
        )
    )
    assert explained.status == ToolInvocationStatus.COMPLETED
    assert explained.result.data["trace"][0]["status"] == "ran"
    assert explained.result.data["outcome"] == [{"set": {"approval": "required", "auto_approve_tools": ["program.*"]}}]

    updated = invoke_with_approval(
        runtime,
        conversation_id,
        "run_1",
        "program.upsert_step",
        {
            "name": "ops approval",
            "scope": "org",
            "step": "description: Updated\nwhen:\n  sender_domain: example.org\ndo:\n  - set:\n      approval: required\n",
        },
    )
    assert updated.status == ToolInvocationStatus.COMPLETED, updated.result
    assert updated.result.data["created"] == [] and updated.result.data["updated"] == ["Ops approval"]
    assert updated.result.data["changes"] == {
        "Ops approval": [
            "description: Require review for example.org senders -> Updated",
            "do.set.auto_approve_tools removed (was [program.*])",
        ]
    }

    deleted = invoke_with_approval(
        runtime, conversation_id, "run_1", "program.remove_step", {"scope": "org", "name": "Ops approval"}
    )
    assert deleted.status == ToolInvocationStatus.COMPLETED, deleted.result
    assert deleted.result.data["applied"] is True
    assert deleted.result.data["deleted"] == ["Ops approval"]
    assert _step_names(runtime, "org") == []

    event_types = [event.type for event in asyncio.run(runtime.conversation_manager.get_events("tenant_a", conversation_id))]
    assert EventType.RULE_CREATED in event_types
    assert EventType.RULE_UPDATED in event_types
    assert EventType.RULE_DELETED in event_types


def test_blocking_a_sender_is_a_sender_list_step(tmp_path) -> None:
    """There is no block-sender tool: a junk list is an ordinary step whose `sender:` list
    routes to Junk and stops the program. Blocking one more sender is program.upsert_step
    on that same step (replace by name), so the list stays one step."""
    runtime, _, conversation_id = seed_setup_runtime(tmp_path)
    asyncio.run(runtime.setup_service.activate_skill("tenant_a", conversation_id, "builtin.automation_rules", actor="test"))

    # Block one exact sender.
    blocked = invoke_with_approval(
        runtime,
        conversation_id,
        "run_1",
        "program.upsert_step",
        {
            "name": "blocked senders",
            "step": "when:\n  sender: ['noreply@spammer.example']\ndo:\n  - move: Junk\n  - set: {assistant: off}\n  - stop\n",
        },
    )
    assert blocked.status == ToolInvocationStatus.COMPLETED, blocked.result
    assert blocked.result.data["applied"] is True
    assert blocked.result.data["created"] == ["blocked senders"]

    # The step runs for that sender, routing to Junk and ending the program.
    tested = asyncio.run(
        runtime.tool_registry.invoke_tool(
            conversation_id, "run_1", "program.explain", {"context": {"sender": "noreply@spammer.example"}}
        )
    )
    assert tested.status == ToolInvocationStatus.COMPLETED, tested.result
    assert tested.result.data["outcome"] == [{"move": "Junk"}, {"set": {"assistant": "off"}}, "stop"]
    assert tested.result.data["final_folder"] == "Junk"
    assert tested.result.data["stopped_at"] == ["blocked senders (mailbox program)"]

    # Block a whole domain too (the wildcard form): replace the same step with a longer list.
    domain_blocked = invoke_with_approval(
        runtime,
        conversation_id,
        "run_2",
        "program.upsert_step",
        {
            "name": "blocked senders",
            "step": {
                "when": {"sender": ["noreply@spammer.example", "*@bulk.example"]},
                "do": [{"move": "Junk"}, {"set": {"assistant": "off"}}, "stop"],
            },
        },
    )
    assert domain_blocked.status == ToolInvocationStatus.COMPLETED, domain_blocked.result
    assert domain_blocked.result.data["updated"] == ["blocked senders"]
    assert domain_blocked.result.data["created"] == []
    assert domain_blocked.result.data["changes"] == {"blocked senders": ["when.sender: +*@bulk.example"]}

    domain_test = asyncio.run(
        runtime.tool_registry.invoke_tool(
            conversation_id, "run_2", "program.explain", {"context": {"sender": "anyone@bulk.example"}}
        )
    )
    assert domain_test.result.data["trace"][-1]["status"] == "ran, then stopped this program"
    # Still one step in the program, not two.
    assert _step_names(runtime) == ["blocked senders"]


def test_agent_runtime_bootstrap_uses_secure_input_for_api_key(tmp_path) -> None:
    runtime, _, _ = seed_setup_runtime(tmp_path)

    configured = asyncio.run(
        runtime.setup_service.configure_agent_runtime_bootstrap(
            "tenant_a",
            enabled=True,
            provider=AgentRuntimeProvider.OPENAI_COMPATIBLE,
            model="gpt-4o-mini",
            base_url="https://api.openai.com/v1",
            actor="test.setup",
            source_kind="system",
        )
    )

    assert configured.status == "awaiting_secret"
    assert configured.pending_secure_inputs[0]["field_name"] == "api_key"

    ready = asyncio.run(runtime.setup_service.provide_agent_runtime_secret("tenant_a", "sk-bootstrap-test"))

    assert ready.status == "ready"
    assert ready.secret_configured is True
    assert ready.pending_secure_inputs == []
    assert asyncio.run(runtime.persistence.get_config("tenant_a", ready.secret_ref)) == "sk-bootstrap-test"

def test_classify_step_declares_tags_for_the_steps_below(tmp_path) -> None:
    """Classifiers are steps, not generated tools: a `classify` action declares its tags in
    the program, and a step that reads a tag must sit below the step that declares it (the
    compiler refuses otherwise)."""
    runtime, _, conversation_id = seed_setup_runtime(tmp_path)
    asyncio.run(runtime.setup_service.activate_skill("tenant_a", conversation_id, "builtin.automation_rules", actor="test"))

    classify = invoke_with_approval(
        runtime,
        conversation_id,
        "run_c",
        "program.upsert_step",
        {
            "name": "classify intent",
            "step": (
                "when:\n  folder: INBOX\n"
                "do:\n  - classify:\n      name: intent\n      classes:\n"
                "        quote: Wants a price\n        complaint: Unhappy\n"
            ),
        },
    )
    assert classify.status == ToolInvocationStatus.COMPLETED, classify.result
    assert classify.result.data["applied"] is True
    # Nothing reads the tags yet: accepted, with a warning saying so.
    assert any("no step reads" in warning for warning in classify.result.data["warnings"])
    # No classifier tool was generated.
    assert not any(tool.name.startswith("classify.") for tool in runtime.tool_registry.list_tools("tenant_a"))

    reader = invoke_with_approval(
        runtime,
        conversation_id,
        "run_c",
        "program.upsert_step",
        {"name": "quotes", "step": "when:\n  tag: quote\ndo:\n  - label: [quote]\n"},
    )
    assert reader.status == ToolInvocationStatus.COMPLETED, reader.result
    assert reader.result.data["applied"] is True
    assert not any("no step reads" in warning for warning in reader.result.data["warnings"])

    document = asyncio.run(
        runtime.setup_service.get_program_document("tenant_a", actor_user_id="user_a")
    )
    steps = document["steps"]
    assert [step["name"] for step in steps] == ["classify intent", "quotes"]
    assert steps[0]["declares_tags"] == ["quote", "complaint"] and steps[1]["reads_tags"] == ["quote"]

    # Placing the reader ABOVE its classifier is refused; nothing changes.
    misplaced = invoke_with_approval(
        runtime,
        conversation_id,
        "run_c",
        "program.upsert_step",
        {
            "name": "complaints",
            "before": "classify intent",
            "step": "when:\n  tag: complaint\ndo:\n  - label: [complaint]\n",
        },
    )
    assert misplaced.status == ToolInvocationStatus.COMPLETED, misplaced.result
    assert misplaced.result.data["applied"] is False
    assert any("'complaints'" in error and "'classify intent'" in error for error in misplaced.result.data["errors"])
    assert _step_names(runtime) == ["classify intent", "quotes"]


def test_generate_simple_custom_tool(tmp_path) -> None:
    runtime, _, conversation_id = seed_setup_runtime(tmp_path)
    service = runtime.setup_service

    spec = {
        "tool_id": "greet_customer",
        "name": "format.greeting",
        "description": "Format a greeting line",
        "kind": "template",
        "parameters": {
            "type": "object",
            "properties": {"name": {"type": "string"}},
            "required": ["name"],
            "additionalProperties": False,
        },
        "template": "Hello {{name}}, thanks for reaching out.",
        "source_description": "make a greeting formatter",
    }

    # Propose first (review): nothing registered.
    manifest = asyncio.run(service.generate_simple_tool("tenant_a", spec, register=False))
    assert manifest["registered"] is False
    try:
        runtime.tool_registry.get_tool("tenant_a", "format.greeting")
    except Exception:
        pass
    else:  # pragma: no cover
        raise AssertionError("tool should not be registered before approval")

    # Register, then invoke — the declarative template runs.
    registered = asyncio.run(service.generate_simple_tool("tenant_a", spec, register=True, actor="config-agent"))
    assert registered["registered"] is True
    definition = runtime.tool_registry.get_tool("tenant_a", "format.greeting")
    assert "generated" in definition.tags
    assert "admin" not in definition.tags

    outcome = asyncio.run(
        runtime.tool_registry.invoke_tool(conversation_id, "run_g", "format.greeting", {"name": "Dana"})
    )
    assert outcome.status == ToolInvocationStatus.COMPLETED
    assert outcome.result.data == {"result": "Hello Dana, thanks for reaching out."}

    provenance = asyncio.run(runtime.persistence.get_config("tenant_a", "tool.generated.greet_customer"))
    assert provenance["generated_by"] == "config-agent"
    assert provenance["source_description"] == "make a greeting formatter"

    # Too-complex requests are rejected with a recommendation to integrate instead.
    try:
        asyncio.run(service.generate_simple_tool("tenant_a", {"tool_id": "x", "name": "x", "description": "x", "kind": "python"}))
    except Exception as exc:  # noqa: BLE001
        assert "too complex" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("expected complex tool generation to be rejected")


def test_configure_mailbox_accepts_driver_alias_for_provider(tmp_path) -> None:
    """Regression: models often pass 'driver' instead of 'provider'; it must not
    hard-fail with 'unexpected argument: driver'."""
    runtime, fake_driver, conversation_id = seed_setup_runtime(tmp_path)

    configured = invoke_with_approval(
        runtime,
        conversation_id,
        "run_1",
        "drivers.configure_mailbox",
        {
            "mailbox_id": "mailbox_a",
            "driver": "imap_smtp",  # alias for provider
            "driver_config": {"mailbox_id": "mailbox_a", "email_address": "ops@example.com"},
            "credential_kind": "password",
            "secret_fields": [{"name": "password", "description": "Mailbox password"}],
        },
    )

    assert configured.status == ToolInvocationStatus.COMPLETED


def test_secure_field_spec_accepts_label_and_defaults_description() -> None:
    from automailic.setup_tools import SecureFieldSpec

    assert SecureFieldSpec.model_validate({"name": "client_secret", "label": "Client secret"}).description == (
        "Client secret"
    )
    assert SecureFieldSpec.model_validate({"name": "refresh_token"}).description == "Refresh token"
    explicit = SecureFieldSpec.model_validate({"name": "password", "description": "Mailbox password", "label": "x"})
    assert explicit.description == "Mailbox password"


def test_configure_mailbox_accepts_label_on_secret_fields(tmp_path) -> None:
    """Regression: the tool schema used to advertise `label` while the model required
    `description` and forbade extras, so the agent's first Gmail configure call failed."""
    runtime, _fake_driver, conversation_id = seed_setup_runtime(tmp_path)

    configured = invoke_with_approval(
        runtime,
        conversation_id,
        "run_1",
        "drivers.configure_mailbox",
        {
            "mailbox_id": "mailbox_a",
            "provider": "gmail_api",
            "credential_kind": "gmail_api",
            "driver_config": {"client_id": "abc.apps.googleusercontent.com", "email_address": "me@gmail.com"},
            "secret_fields": [
                {"name": "client_secret", "label": "Google OAuth client secret"},
                {"name": "refresh_token", "label": "Google OAuth refresh token"},
            ],
        },
    )

    assert configured.status == ToolInvocationStatus.COMPLETED
    pending = asyncio.run(runtime.setup_service.list_secure_input_requests("tenant_a"))
    descriptions = {item.field_name: item.description for item in pending}
    assert descriptions["client_secret"] == "Google OAuth client secret"
    assert descriptions["refresh_token"] == "Google OAuth refresh token"


def test_configure_mailbox_schema_advertises_description_for_secret_fields(tmp_path) -> None:
    runtime, _fake_driver, _conversation_id = seed_setup_runtime(tmp_path)
    tool = runtime.tool_registry.get_tool("tenant_a", "drivers.configure_mailbox")
    item_schema = tool.parameters["properties"]["secret_fields"]["items"]
    assert "description" in item_schema["properties"]
    assert "label" not in item_schema["properties"]


def test_gmail_skill_leads_with_app_password_route() -> None:
    from automailic.builtin_skills import BUILTIN_SKILL_BUNDLES

    skill = next(item for item in BUILTIN_SKILL_BUNDLES if item.id == "builtin.connect_gmail")
    text = skill.instructions
    assert text.index("ROUTE A: APP PASSWORD") < text.index("ROUTE B")
    for needle in ("imap.gmail.com", "smtp.gmail.com", "myaccount.google.com/apppasswords", "[Gmail]/Drafts"):
        assert needle in text
    # The app has no Google OAuth callback; the Playground is the only redirect URI to add.
    assert "https://developers.google.com/oauthplayground" in text
    assert "BOTH client_secret AND refresh_token" in text


def test_mcp_refresh_discovers_live_tools_that_execute_through_gateway(tmp_path, monkeypatch) -> None:
    """WS-T3: a registered MCP server's tools, after refresh, become callable governed
    tools — they route through the invocation gateway (approval + events) and reach the
    live server via call_mcp_tool."""
    import automailic.mcp_runtime as mcp
    from automailic.mcp_runtime import McpToolInfo

    runtime, _fake_driver, conversation_id = seed_setup_runtime(tmp_path)
    asyncio.run(runtime.setup_service.activate_skill("tenant_a", conversation_id, "builtin.integrations", actor="test"))

    invoke_with_approval(
        runtime,
        conversation_id,
        "run_1",
        "tools.register",
        {"manifest": {"type": "mcp_server", "server": {
            "id": "crm", "name": "CRM", "transport": "stdio",
            "command": "npx", "args": ["-y", "crm-mcp"]}}},
    )

    # Mock the MCP transport so no real subprocess/network is touched.
    monkeypatch.setattr(mcp, "build_mcp_server", lambda manifest, *, secret_resolver: object())

    async def fake_list(server):
        return [McpToolInfo(
            name="search",
            description="Search CRM",
            input_schema={"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]},
        )]

    calls: dict = {}

    # Tool calls go over an open session's raw protocol call (fastmcp client
    # call_tool_mcp -> the full CallToolResult), pooled or one-shot.
    from unittest.mock import AsyncMock, MagicMock

    from mcp import types as mcp_types

    async def fake_call_tool_mcp(tool_name, arguments, timeout=None):
        calls["call"] = (tool_name, arguments)
        return mcp_types.CallToolResult(content=[mcp_types.TextContent(type="text", text='{"results": ["acme"]}')])

    session = MagicMock()
    session.client.call_tool_mcp = fake_call_tool_mcp
    fake_toolset = MagicMock()
    fake_toolset.__aenter__ = AsyncMock(return_value=session)
    fake_toolset.__aexit__ = AsyncMock(return_value=False)

    monkeypatch.setattr(mcp, "list_mcp_tools", fake_list)
    monkeypatch.setattr(mcp, "build_mcp_toolset", lambda manifest, *, secret_resolver: fake_toolset)

    result = asyncio.run(runtime.setup_service.refresh_mcp_server("tenant_a", "crm"))
    assert result["connected"] is True

    tool = runtime.tool_registry.get_tool("tenant_a", "crm.search")
    assert tool.source == "mcp_server"
    assert tool.health == "healthy"
    assert tool.requires_approval is True  # external side effects gated by default

    # MCP tools are skill-gated: enable it for the conversation (as a skill/rule would).
    conv = asyncio.run(runtime.persistence.get_conversation("tenant_a", conversation_id))
    asyncio.run(runtime.persistence.upsert_conversation(conv.model_copy(update={"active_tools": ["crm.*"]})))

    # Executes through the gateway (approval handled by the helper) and hits the live server.
    outcome = invoke_with_approval(runtime, conversation_id, "run_1", "crm.search", {"q": "acme"})
    assert outcome.status == ToolInvocationStatus.COMPLETED
    assert outcome.result.data == {"results": ["acme"]}
    assert calls["call"] == ("search", {"q": "acme"})


def test_skill_activation_enables_its_gated_tools(tmp_path) -> None:
    """WS-T4: a skill-gated tool is hidden on a non-privileged conversation until a
    skill that `activates` it is activated; then it's advertised."""
    runtime, _fake_driver, conversation_id = seed_setup_runtime(tmp_path)

    # A skill-gated tool starts hidden on this (non-privileged) conversation.
    asyncio.run(runtime.tool_registry.register_tool(
        ToolDefinition(
            id="crm_lookup",
            tenant_id="tenant_a",
            name="crm.lookup",
            description="Look up a CRM record",
            source=ToolSource.MCP_SERVER,
            category=ToolCategory.CUSTOM,
            tags=[SKILL_GATED_TAG, "mcp_server:crm"],
            health=ToolHealth.HEALTHY,
        ),
        executor=lambda args, ctx: {"ok": True},
        persist=False,
    ))

    def advertised() -> set[str]:
        tools = asyncio.run(runtime.tool_registry.get_tools_for_conversation("tenant_a", conversation_id))
        return {t.name for t in tools}

    assert "crm.lookup" not in advertised()

    asyncio.run(runtime.setup_service.register_skill(
        "tenant_a",
        SkillDefinition(
            id="crm-skill",
            tenant_id="tenant_a",
            name="CRM skill",
            instructions="Use the CRM tools to enrich contacts.",
            activates=["crm.*"],
        ),
        actor="test",
    ))
    asyncio.run(runtime.setup_service.activate_skill("tenant_a", conversation_id, "crm-skill", actor="test"))

    assert "crm.lookup" in advertised()


def test_import_skill_md_registers_with_first_class_activates(tmp_path) -> None:
    """WS-T5: skills.import parses a SKILL.md and registers it; its `activates` globs
    are first-class so activation enables the matching tools."""
    runtime, _fake_driver, conversation_id = seed_setup_runtime(tmp_path)

    skill_md = (
        "---\n"
        "name: CRM Enrichment\n"
        "description: Enrich contacts using the CRM tools.\n"
        "activates:\n"
        "  - crm.*\n"
        "---\n"
        "When a contact emails, look them up and enrich the thread.\n"
    )

    summary = asyncio.run(
        runtime.setup_service.import_skill("tenant_a", markdown=skill_md, actor="test")
    )
    assert summary["name"] == "CRM Enrichment"

    skill = asyncio.run(runtime.setup_service.get_skill("tenant_a", summary["skill_id"]))
    assert skill.activates == ["crm.*"]
    assert skill.instructions.startswith("When a contact emails")

    # Activation enables the declared tool glob on the conversation.
    asyncio.run(
        runtime.setup_service.activate_skill("tenant_a", conversation_id, summary["skill_id"], actor="test")
    )
    conversation = runtime.persistence  # async driver
    conv = asyncio.run(conversation.get_conversation("tenant_a", conversation_id))
    assert "crm.*" in conv.active_tools


def test_import_skill_requires_exactly_one_source(tmp_path) -> None:
    runtime, _fake_driver, _conversation_id = seed_setup_runtime(tmp_path)
    with pytest.raises(ToolValidationError):
        asyncio.run(runtime.setup_service.import_skill("tenant_a", actor="test"))
    with pytest.raises(ToolValidationError):
        asyncio.run(
            runtime.setup_service.import_skill(
                "tenant_a", markdown="x", path="/tmp/y", actor="test"
            )
        )


def _system_only_runtime(tmp_path):
    """A runtime whose only mailbox is the hidden system mailbox (the real bootstrap state)."""
    from automailic.bootstrap import build_encrypting_persistence, build_runtime_services
    from automailic.domain import Mailbox, Tenant, User
    from automailic.persistence import SQLitePersistenceDriver

    persistence = SQLitePersistenceDriver(tmp_path / "system_only.db")
    persistence.upsert_tenant(Tenant(id="tenant_a", name="Tenant A"))
    persistence.upsert_user(User(id="user_a", tenant_id="tenant_a", email="alex@example.com"))
    persistence.upsert_mailbox(
        Mailbox(
            id="__system__",
            tenant_id="tenant_a",
            user_id="user_a",
            provider="system",
            address="system@automailic.local",
            settings={"system_mailbox": True},
        )
    )
    # Return the wrapped (decrypting) handle so tests that inspect credential config read plaintext.
    persistence = build_encrypting_persistence(persistence)
    return build_runtime_services(persistence), persistence


def test_configure_mailbox_provisions_real_mailbox_instead_of_system(tmp_path) -> None:
    """The connection must land on the active user's own mailbox, never the hidden
    system mailbox — otherwise the UI (which filters __system__ out) can never enable
    the Inbox no matter how completely the connection is set up."""
    from automailic.persistence import PersistenceNotFoundError
    from automailic.setup_tools import MailboxConfigurationRequest, SecureFieldSpec

    runtime, persistence = _system_only_runtime(tmp_path)
    service = runtime.setup_service

    result = asyncio.run(
        service.configure_mailbox(
            "tenant_a",
            MailboxConfigurationRequest(
                mailbox_id="__system__",  # only id the agent could see
                provider="imap_smtp",
                driver_config={
                    "email_address": "alex@example.com",
                    "imap": {"host": "imap.secureserver.net", "port": 993, "use_tls": True},
                    "smtp": {"host": "smtpout.secureserver.net", "port": 465, "use_tls": True},
                },
                credential_kind="password",
                secret_fields=[SecureFieldSpec(name="password", description="Email password")],
            ),
            conversation_id=None,
            actor="agent",
        )
    )

    # A real mailbox was created and the connection landed there, not on __system__.
    assert result["mailbox_id"] == "primary"
    real = persistence.get_mailbox("tenant_a", "primary")
    assert real.address == "alex@example.com"
    assert real.connection_config_ref == "email.connection.primary"
    assert real.user_id == "user_a"
    # The system mailbox is left pristine — no connection settings leaked onto it.
    system = persistence.get_mailbox("tenant_a", "__system__")
    assert system.connection_config_ref is None
    assert persistence.get_config("tenant_a", "email.connection.__system__") is None
    # And it shows up as a real (non-system) mailbox the UI will count.
    status = asyncio.run(service.get_status("tenant_a"))
    assert any(item["mailbox_id"] == "primary" for item in status.mailboxes)


def test_secure_input_bundle_collects_multiple_secrets_at_once(tmp_path) -> None:
    """Microsoft Graph app credentials (tenant_id + client_id + client_secret) are
    collected together as one bundle and written into a single CredentialBundle."""
    from automailic.setup_tools import MailboxConfigurationRequest, SecureFieldSpec

    runtime, persistence = _system_only_runtime(tmp_path)
    service = runtime.setup_service

    configured = asyncio.run(
        service.configure_mailbox(
            "tenant_a",
            MailboxConfigurationRequest(
                mailbox_id="__system__",
                provider="microsoft_graph",
                driver_config={"email_address": "alex@example.com"},
                credential_kind="microsoft_graph",
                secret_fields=[
                    SecureFieldSpec(name="tenant_id", description="Directory (tenant) ID"),
                    SecureFieldSpec(name="client_id", description="Application (client) ID"),
                    SecureFieldSpec(name="client_secret", description="Client secret"),
                ],
            ),
            conversation_id=None,
            actor="agent",
        )
    )
    assert configured["configured"] is False
    pending = configured["pending_secure_inputs"]
    assert len(pending) == 3
    # All three fields share one bundle_key (surfaced in the request summary).
    bundle_keys = {item["bundle_key"] for item in pending}
    assert len(bundle_keys) == 1 and None not in bundle_keys
    bundle_key = next(iter(bundle_keys))

    # Submit all three secrets in a single call.
    result = asyncio.run(
        service.provide_secure_input_bundle(
            "tenant_a",
            bundle_key,
            {"tenant_id": "tid", "client_id": "cid", "client_secret": "secret"},
        )
    )
    assert result["completed"] is True
    assert result["pending_fields"] == []

    credentials = persistence.get_config("tenant_a", configured["credential_ref"])
    assert credentials["kind"] == "microsoft_graph"
    assert credentials["values"] == {"tenant_id": "tid", "client_id": "cid", "client_secret": "secret"}


def test_graph_app_config_keeps_identifiers_non_secret(tmp_path) -> None:
    """tenant_id / client_id are non-secret connection settings the agent fills
    directly in driver_config; only client_secret is requested via secure input."""
    from automailic.setup_tools import MailboxConfigurationRequest, SecureFieldSpec

    runtime, _persistence = _system_only_runtime(tmp_path)
    service = runtime.setup_service

    configured = asyncio.run(
        service.configure_mailbox(
            "tenant_a",
            MailboxConfigurationRequest(
                mailbox_id="__system__",
                provider="microsoft_graph",
                driver_config={"email_address": "alex@example.com", "tenant_id": "tid", "client_id": "cid"},
                credential_kind="microsoft_graph",
                secret_fields=[SecureFieldSpec(name="client_secret", description="Client secret")],
            ),
            conversation_id=None,
            actor="agent",
        )
    )
    # Only the client secret is requested securely — not the identifiers.
    pending = configured["pending_secure_inputs"]
    assert [item["field_name"] for item in pending] == ["client_secret"]

    # The SSO descriptor finds the app registration from driver_config (no secret needed).
    descriptor = asyncio.run(service.sso_descriptor("tenant_a"))
    assert descriptor["ready"] is True
    assert descriptor["client_id"] == "cid"
    assert descriptor["authority"].endswith("/tid")


def test_complete_sso_stores_delegated_token_and_healthchecks(tmp_path) -> None:
    """The SSO callback stores the browser MSAL access token as the delegated group
    (keeping the app registration identity) and verifies the live connection."""
    from automailic.bootstrap import build_runtime_services
    from automailic.domain import Mailbox, Tenant, User
    from automailic.drivers.manager import PersistedMailboxDriverManager
    from automailic.persistence import SQLitePersistenceDriver
    from automailic.setup_tools import MailboxConfigurationRequest, SecureFieldSpec

    class _FakeGraphDriver:
        def __init__(self) -> None:
            self._connected = False

        def connect(self, credentials) -> None:
            self._connected = True

        def disconnect(self) -> None:
            self._connected = False

        def is_connected(self) -> bool:
            return self._connected

    from automailic.bootstrap import build_encrypting_persistence

    persistence = SQLitePersistenceDriver(tmp_path / "sso.db")
    persistence.upsert_tenant(Tenant(id="tenant_a", name="A"))
    persistence.upsert_user(User(id="user_a", tenant_id="tenant_a", email="alex@example.com"))
    persistence.upsert_mailbox(
        Mailbox(
            id="__system__",
            tenant_id="tenant_a",
            user_id="user_a",
            provider="system",
            address="system@automailic.local",
            settings={"system_mailbox": True},
        )
    )
    persistence = build_encrypting_persistence(persistence)
    runtime = build_runtime_services(
        persistence,
        driver_manager=PersistedMailboxDriverManager(
            persistence,
            provider_builders={"microsoft_graph": lambda mailbox, connection, cp: _FakeGraphDriver()},
        ),
    )
    service = runtime.setup_service

    # App registration (client_id + tenant_id) configured as secrets; no client_secret
    # means delegated (user) sign-in is the path.
    configured = asyncio.run(
        service.configure_mailbox(
            "tenant_a",
            MailboxConfigurationRequest(
                mailbox_id="__system__",
                provider="microsoft_graph",
                driver_config={"email_address": "alex@example.com"},
                credential_kind="microsoft_graph",
                secret_fields=[
                    SecureFieldSpec(name="tenant_id", description="Tenant"),
                    SecureFieldSpec(name="client_id", description="Client"),
                ],
            ),
            conversation_id=None,
            actor="agent",
        )
    )
    bundle_key = configured["pending_secure_inputs"][0]["bundle_key"]
    asyncio.run(service.provide_secure_input_bundle("tenant_a", bundle_key, {"tenant_id": "tid", "client_id": "cid"}))

    descriptor = asyncio.run(service.sso_descriptor("tenant_a"))
    assert descriptor["ready"] is True
    assert descriptor["client_id"] == "cid"
    assert descriptor["authority"].endswith("/tid")
    assert "offline_access" in descriptor["scopes"]

    result = asyncio.run(
        service.complete_sso(
            "tenant_a",
            None,
            access_token="deleg-access",
            expires_at="2026-06-18T13:00:00+00:00",
            account_username="alex@example.com",
        )
    )
    assert result["ok"] is True

    credentials = persistence.get_config("tenant_a", configured["credential_ref"])
    assert credentials["values"]["delegated"]["access_token"] == "deleg-access"
    assert credentials["values"]["delegated"]["account_username"] == "alex@example.com"
    # The app registration identity is preserved alongside the new delegated group.
    assert credentials["values"]["client_id"] == "cid"


def test_complete_sso_wakes_agent_on_successful_connection(tmp_path) -> None:
    """When SSO completes against a live mailbox, a MAILBOX_CONNECTED event is posted
    into the originating chat and the agent is woken — so it can confirm/celebrate
    rather than waiting for the user to prod it."""
    from automailic.bootstrap import build_runtime_services
    from automailic.conversation_manager import WakeTrigger
    from automailic.domain import ConversationRecord, ConversationState, Mailbox, Tenant, User
    from automailic.drivers.manager import PersistedMailboxDriverManager
    from automailic.events import EventType
    from automailic.domain import AutomationMode
    from automailic.persistence import SQLitePersistenceDriver
    from automailic.setup_tools import MailboxConfigurationRequest, SecureFieldSpec

    class _FakeGraphDriver:
        def __init__(self) -> None:
            self._connected = False

        def connect(self, credentials) -> None:
            self._connected = True

        def disconnect(self) -> None:
            self._connected = False

        def is_connected(self) -> bool:
            return self._connected

    from automailic.bootstrap import build_encrypting_persistence

    persistence = SQLitePersistenceDriver(tmp_path / "sso_wake.db")
    persistence.upsert_tenant(Tenant(id="tenant_a", name="A"))
    persistence.upsert_user(User(id="user_a", tenant_id="tenant_a", email="alex@example.com"))
    persistence.upsert_mailbox(
        Mailbox(
            id="__system__",
            tenant_id="tenant_a",
            user_id="user_a",
            provider="system",
            address="system@automailic.local",
            settings={"system_mailbox": True},
        )
    )
    persistence = build_encrypting_persistence(persistence)
    runtime = build_runtime_services(
        persistence,
        driver_manager=PersistedMailboxDriverManager(
            persistence,
            provider_builders={"microsoft_graph": lambda mailbox, connection, cp: _FakeGraphDriver()},
        ),
    )
    service = runtime.setup_service

    wakes: list[tuple[str, WakeTrigger]] = []
    runtime.conversation_manager.set_wake_dispatcher(
        lambda tenant_id, conversation_id, trigger, event: wakes.append((conversation_id, trigger))
    )

    # An ACTIVE chat the user is onboarding in.
    conversation_id = "chat_onboarding"
    persistence.upsert_conversation(
        ConversationRecord(
            id=conversation_id,
            tenant_id="tenant_a",
            mailbox_id="__system__",
            state=ConversationState.ACTIVE,
            automation_mode=AutomationMode.ASSISTED,
            root_message_id="root",
            subject="New chat",
            participants=[],
            labels=[],
        )
    )

    configured = asyncio.run(
        service.configure_mailbox(
            "tenant_a",
            MailboxConfigurationRequest(
                mailbox_id="__system__",
                provider="microsoft_graph",
                driver_config={"email_address": "alex@example.com"},
                credential_kind="microsoft_graph",
                secret_fields=[
                    SecureFieldSpec(name="tenant_id", description="Tenant"),
                    SecureFieldSpec(name="client_id", description="Client"),
                ],
            ),
            conversation_id=None,
            actor="agent",
        )
    )
    bundle_key = configured["pending_secure_inputs"][0]["bundle_key"]
    asyncio.run(service.provide_secure_input_bundle("tenant_a", bundle_key, {"tenant_id": "tid", "client_id": "cid"}))

    result = asyncio.run(
        service.complete_sso(
            "tenant_a",
            None,
            access_token="deleg-access",
            account_username="alex@example.com",
            conversation_id=conversation_id,
        )
    )
    assert result["ok"] is True

    events = asyncio.run(runtime.conversation_manager.get_events("tenant_a", conversation_id))
    connected = [e for e in events if e.type == EventType.MAILBOX_CONNECTED]
    assert len(connected) == 1
    assert connected[0].payload.account_username == "alex@example.com"
    assert (conversation_id, WakeTrigger.MAILBOX_CONNECTED) in wakes

    # Heartbeat idempotency: repeated confirm_connection polls after the rising edge do
    # NOT re-celebrate — the persisted notified flag holds the celebration to once.
    asyncio.run(service.confirm_connection("tenant_a", None, conversation_id=conversation_id))
    asyncio.run(service.confirm_connection("tenant_a", None, conversation_id=conversation_id))
    events_after = asyncio.run(runtime.conversation_manager.get_events("tenant_a", conversation_id))
    assert len([e for e in events_after if e.type == EventType.MAILBOX_CONNECTED]) == 1


def test_confirm_connection_celebrates_on_rising_edge_without_token(tmp_path) -> None:
    """The heartbeat fires the celebration on the configured→authorized transition even
    when no auth token was posted here (e.g. consent already granted, MSAL silent) — the
    transition itself is the trigger, not any one callback."""
    runtime, fake_driver, conversation_id = seed_setup_runtime(tmp_path)
    service = runtime.setup_service

    from automailic.conversation_manager import WakeTrigger
    from automailic.events import EventType
    from automailic.setup_tools import MailboxConfigurationRequest, SecureFieldSpec

    wakes: list[tuple[str, WakeTrigger]] = []
    runtime.conversation_manager.set_wake_dispatcher(
        lambda tenant_id, cid, trigger, event: wakes.append((cid, trigger))
    )

    configured = asyncio.run(
        service.configure_mailbox(
            "tenant_a",
            MailboxConfigurationRequest(
                mailbox_id="mailbox_a",
                provider="fake",
                driver_config={"mailbox_id": "mailbox_a", "email_address": "ops@example.com"},
                credential_kind="password",
                secret_fields=[SecureFieldSpec(name="password", description="Mailbox password")],
            ),
            conversation_id=conversation_id,
            actor="agent",
        )
    )

    # Before authorization: a heartbeat tick reports not-ok and does NOT celebrate.
    before = asyncio.run(service.confirm_connection("tenant_a", "mailbox_a", conversation_id=conversation_id))
    assert before["ok"] is False
    events_pre = asyncio.run(runtime.conversation_manager.get_events("tenant_a", conversation_id))
    assert not [e for e in events_pre if e.type == EventType.MAILBOX_CONNECTED]

    # Authorize out-of-band (the password lands), then the next heartbeat tick detects the
    # rising edge and celebrates — no token was ever passed to confirm_connection.
    bundle_key = configured["pending_secure_inputs"][0]["bundle_key"]
    asyncio.run(service.provide_secure_input_bundle("tenant_a", bundle_key, {"password": "hunter2"}))

    after = asyncio.run(service.confirm_connection("tenant_a", "mailbox_a", conversation_id=conversation_id))
    assert after["ok"] is True
    events_post = asyncio.run(runtime.conversation_manager.get_events("tenant_a", conversation_id))
    assert len([e for e in events_post if e.type == EventType.MAILBOX_CONNECTED]) == 1
    assert (conversation_id, WakeTrigger.MAILBOX_CONNECTED) in wakes


def test_healthcheck_reports_missing_credential_then_live_connection(tmp_path) -> None:
    runtime, fake_driver, _conversation_id = seed_setup_runtime(tmp_path)
    service = runtime.setup_service

    # Configure the (already-real) mailbox but don't provide the password yet.
    from automailic.setup_tools import MailboxConfigurationRequest, SecureFieldSpec

    configured = asyncio.run(
        service.configure_mailbox(
            "tenant_a",
            MailboxConfigurationRequest(
                mailbox_id="mailbox_a",
                provider="fake",
                driver_config={"mailbox_id": "mailbox_a", "email_address": "ops@example.com"},
                credential_kind="password",
                secret_fields=[SecureFieldSpec(name="password", description="Mailbox password")],
            ),
            conversation_id=None,
            actor="agent",
        )
    )

    before = asyncio.run(service.healthcheck_mailbox("tenant_a"))
    assert before["ok"] is False
    assert before["reason"] == "no_credential"
    assert fake_driver.connected is False

    # Provide the password, then the healthcheck opens a live connection.
    asyncio.run(
        service.provide_secure_input(
            "tenant_a",
            configured["pending_secure_inputs"][0]["request_id"],
            "super-secret-password",
        )
    )
    after = asyncio.run(service.healthcheck_mailbox("tenant_a"))
    assert after["ok"] is True
    assert after["mailbox_id"] == "mailbox_a"
    assert fake_driver.connected is True

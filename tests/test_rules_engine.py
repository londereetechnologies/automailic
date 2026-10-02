from __future__ import annotations

import asyncio
from datetime import datetime, timezone

from automailic.domain import AutomationMode, RuleScope, Tenant
from automailic.persistence import SQLitePersistenceDriver, ensure_async_persistence
import pytest
from pydantic import ValidationError

from automailic.program.model import Program
from automailic.rules import (
    ClassifySpec,
    NumericRange,
    RoutingAction,
    RoutingPolicy,
    RuleDefinition,
    RuleEffects,
    RuleEvaluationContext,
    RuleMatchConditions,
    RulesEngine,
    ToolPolicy,
)


def test_routing_policy_requires_action_specific_fields() -> None:
    with pytest.raises(ValidationError):
        RoutingPolicy(action=RoutingAction.MOVE_TO_FOLDER)
    with pytest.raises(ValidationError):
        RoutingPolicy(action=RoutingAction.REDIRECT_TO)
    # str labels are coerced to a list.
    policy = RoutingPolicy(action=RoutingAction.APPLY_LABEL, labels="quotes")
    assert policy.labels == ["quotes"]
    assert policy.applied_labels() == ["quotes"]
    assert RoutingPolicy(action=RoutingAction.CLASSIFY_ONLY).applied_labels() == []


def test_routing_effect_later_step_wins(tmp_path) -> None:
    """route is a scalar: the step lower in the program overwrites the one above it."""
    driver = SQLitePersistenceDriver(tmp_path / "rules.db")
    driver.upsert_tenant(Tenant(id="tenant_a", name="Tenant A"))
    engine = RulesEngine(ensure_async_persistence(driver))
    asyncio.run(engine.create_rule(
        RuleDefinition(
            id="rule_label",
            tenant_id="tenant_a",
            name="Tag quotes",
            match=RuleMatchConditions(subject="quote"),
            effects=RuleEffects(route=RoutingPolicy(action=RoutingAction.APPLY_LABEL, labels=["quote"])),
        )
    ))
    asyncio.run(engine.create_rule(
        RuleDefinition(
            id="rule_folder",
            tenant_id="tenant_a",
            name="Move quotes",
            match=RuleMatchConditions(subject="quote"),
            effects=RuleEffects(route=RoutingPolicy(action=RoutingAction.MOVE_TO_FOLDER, folder="Quotes")),
        )
    ))

    result = asyncio.run(engine.evaluate_rules(
        RuleEvaluationContext(tenant_id="tenant_a", subject="Quote request")
    ))

    assert result.merged_effects.route is not None
    assert result.merged_effects.route.action is RoutingAction.MOVE_TO_FOLDER
    assert result.merged_effects.route.folder == "Quotes"


def test_assign_model_effect_later_step_wins(tmp_path) -> None:
    driver = SQLitePersistenceDriver(tmp_path / "rules.db")
    driver.upsert_tenant(Tenant(id="tenant_a", name="Tenant A"))
    engine = RulesEngine(ensure_async_persistence(driver))
    asyncio.run(engine.create_rule(
        RuleDefinition(
            id="rule_cheap",
            tenant_id="tenant_a",
            name="Cheap model for routine mail",
            match=RuleMatchConditions(subject="quote"),
            effects=RuleEffects(assign_model="gpt-5.4-mini"),
        )
    ))
    asyncio.run(engine.create_rule(
        RuleDefinition(
            id="rule_premium",
            tenant_id="tenant_a",
            name="Premium model for VIP",
            match=RuleMatchConditions(subject="quote"),
            effects=RuleEffects(assign_model="claude-sonnet-4-6"),
        )
    ))

    result = asyncio.run(engine.evaluate_rules(
        RuleEvaluationContext(tenant_id="tenant_a", subject="Quote request")
    ))

    assert result.merged_effects.assign_model == "claude-sonnet-4-6"

    # With no matching assign_model rule, the effect stays unset (default model).
    none_result = asyncio.run(engine.evaluate_rules(
        RuleEvaluationContext(tenant_id="tenant_a", subject="unrelated")
    ))
    assert none_result.merged_effects.assign_model is None


def test_rules_engine_matches_and_merges_effects_in_program_order(tmp_path) -> None:
    driver = SQLitePersistenceDriver(tmp_path / "rules.db")
    driver.upsert_tenant(Tenant(id="tenant_a", name="Tenant A"))
    engine = RulesEngine(ensure_async_persistence(driver))
    asyncio.run(engine.create_rule(
        RuleDefinition(
            id="sender-rule-first-step",
            tenant_id="tenant_a",
            name="Sender rule (first step)",
            match=RuleMatchConditions(sender_domain="example.com"),
            effects=RuleEffects(automation_mode=AutomationMode.ASSISTED, enable_tools=["crm.lookup"]),
        )
    ))
    asyncio.run(engine.create_rule(
        RuleDefinition(
            id="subject-rule-second-step",
            tenant_id="tenant_a",
            name="Subject rule (second step)",
            match=RuleMatchConditions(subject="urgent"),
            effects=RuleEffects(automation_mode=AutomationMode.AUTOMATED, inject_context="VIP message"),
        )
    ))

    result = asyncio.run(engine.evaluate_rules(
        RuleEvaluationContext(
            tenant_id="tenant_a",
            sender="ceo@example.com",
            recipients=["user@example.com"],
            subject="Urgent: action needed",
        )
    ))

    # Steps fire in program order; the later scalar assignment wins.
    assert result.matched_rule_ids == ["sender-rule-first-step", "subject-rule-second-step"]
    assert result.merged_effects.automation_mode == AutomationMode.AUTOMATED
    assert result.merged_effects.enable_tools == ["crm.lookup"]
    assert result.merged_effects.inject_context == ["VIP message"]


def test_rules_engine_skips_rule_when_exception_matches(tmp_path) -> None:
    driver = SQLitePersistenceDriver(tmp_path / "rules.db")
    driver.upsert_tenant(Tenant(id="tenant_a", name="Tenant A"))
    engine = RulesEngine(ensure_async_persistence(driver))
    asyncio.run(engine.create_rule(
        RuleDefinition(
            id="rule_exception",
            tenant_id="tenant_a",
            name="Exception rule",
            match=RuleMatchConditions(sender_domain="example.com"),
            effects=RuleEffects(require_approval=True),
            exceptions=[RuleMatchConditions(subject="confidential")],
        )
    ))

    result = asyncio.run(engine.evaluate_rules(
        RuleEvaluationContext(
            tenant_id="tenant_a",
            sender="ceo@example.com",
            subject="Confidential notes",
        )
    ))

    assert result.matched_rule_ids == []
    assert result.trace[0].skipped_by_exception is True


def test_rules_engine_update_and_numeric_range_matching(tmp_path) -> None:
    driver = SQLitePersistenceDriver(tmp_path / "rules.db")
    driver.upsert_tenant(Tenant(id="tenant_a", name="Tenant A"))
    engine = RulesEngine(ensure_async_persistence(driver))
    asyncio.run(engine.create_rule(
        RuleDefinition(
            id="long-thread",
            tenant_id="tenant_a",
            name="Long thread",
            match=RuleMatchConditions(thread_length=NumericRange(gte=3)),
            effects=RuleEffects(prompt_overlay="Be concise"),
        )
    ))
    updated = asyncio.run(engine.update_rule(
        "tenant_a",
        "long-thread",
        {"description": "Updated description"},
    ))
    result = asyncio.run(engine.evaluate_rules(
        RuleEvaluationContext(
            tenant_id="tenant_a",
            thread_length=4,
            event_timestamp=datetime.now(timezone.utc),
        )
    ))

    assert updated.description == "Updated description"
    assert result.matched_rule_ids == ["long-thread"]
    assert result.merged_effects.prompt_overlay == ["Be concise"]


def test_tag_and_missing_tag_matching(tmp_path) -> None:
    driver = SQLitePersistenceDriver(tmp_path / "rules.db")
    driver.upsert_tenant(Tenant(id="t", name="T"))
    engine = RulesEngine(ensure_async_persistence(driver))
    asyncio.run(engine.create_rule(
        RuleDefinition(
            id="r_tag",
            tenant_id="t",
            name="Quote tag activates skill",
            match=RuleMatchConditions(tag="quote"),
            effects=RuleEffects(assign_skill=["quoting"]),
        )
    ))
    asyncio.run(engine.create_rule(
        RuleDefinition(
            id="r_missing",
            tenant_id="t",
            name="No VIP tag",
            match=RuleMatchConditions(missing_tag="vip"),
            effects=RuleEffects(set_label=["needs-vip"]),
        )
    ))

    present = asyncio.run(engine.evaluate_rules(RuleEvaluationContext(tenant_id="t", tags=["quote"])))
    assert "quoting" in present.merged_effects.assign_skill  # tag present -> matches
    assert "needs-vip" in present.merged_effects.set_label  # vip absent -> missing_tag matches

    other = asyncio.run(engine.evaluate_rules(RuleEvaluationContext(tenant_id="t", tags=["vip"])))
    assert other.merged_effects.assign_skill == []  # quote absent -> no match
    assert other.merged_effects.set_label == []  # vip present -> missing_tag skipped


def test_skill_active_matching(tmp_path) -> None:
    """A rule can match on a currently-active skill (story E: scoped addendum)."""
    driver = SQLitePersistenceDriver(tmp_path / "rules.db")
    driver.upsert_tenant(Tenant(id="t", name="T"))
    engine = RulesEngine(ensure_async_persistence(driver))
    asyncio.run(engine.create_rule(
        RuleDefinition(
            id="r_addendum",
            tenant_id="t",
            name="Quoting skill addendum",
            match=RuleMatchConditions(skill_active="quoting"),
            effects=RuleEffects(prompt_overlay=["Always include a 30-day validity clause."]),
        )
    ))

    active = asyncio.run(
        engine.evaluate_rules(RuleEvaluationContext(tenant_id="t", active_skills=["quoting"]))
    )
    assert active.merged_effects.prompt_overlay == ["Always include a 30-day validity clause."]

    inactive = asyncio.run(
        engine.evaluate_rules(RuleEvaluationContext(tenant_id="t", active_skills=["triage"]))
    )
    assert inactive.merged_effects.prompt_overlay == []


def test_routing_policy_tool_call_mapping() -> None:
    move = RoutingPolicy(action=RoutingAction.MOVE_TO_FOLDER, folder="Quotes").tool_call("m1")
    assert move == ("email.move", {"message_id": "m1", "folder": "Quotes"})
    label = RoutingPolicy(action=RoutingAction.APPLY_LABEL, labels=["quote"]).tool_call("m1")
    assert label == ("email.label", {"message_id": "m1", "add": ["quote"]})
    forward = RoutingPolicy(action=RoutingAction.REDIRECT_TO, targets=["dl@x.com"]).tool_call("m1")
    assert forward == ("email.forward", {"message_id": "m1", "to": ["dl@x.com"]})
    assert RoutingPolicy(action=RoutingAction.CLASSIFY_ONLY).tool_call("m1") is None


# ---------------------------------------------------------------------------
# WS-ER-B: body_char_budget, inline_image_limit, signature_policy
# ---------------------------------------------------------------------------

def test_email_repr_effects_round_trip() -> None:
    """Three new fields survive model_validate / model_dump."""
    raw = {
        "body_char_budget": 10000,
        "inline_image_limit": 5,
        "signature_policy": "strip",
        "fetch_remote_images": True,
        "remote_image_max_bytes": 1_000_000,
    }
    effects = RuleEffects.model_validate(raw)
    assert effects.body_char_budget == 10000
    assert effects.inline_image_limit == 5
    assert effects.signature_policy == "strip"
    assert effects.fetch_remote_images is True
    assert effects.remote_image_max_bytes == 1_000_000

    dumped = effects.model_dump()
    assert dumped["body_char_budget"] == 10000
    assert dumped["inline_image_limit"] == 5
    assert dumped["signature_policy"] == "strip"
    assert dumped["fetch_remote_images"] is True
    assert dumped["remote_image_max_bytes"] == 1_000_000


def test_email_repr_effects_defaults_are_none() -> None:
    """Fields default to None; empty() also leaves them None."""
    effects = RuleEffects()
    assert effects.body_char_budget is None
    assert effects.inline_image_limit is None
    assert effects.signature_policy is None

    empty = RuleEffects.empty()
    assert empty.body_char_budget is None
    assert empty.inline_image_limit is None
    assert empty.signature_policy is None


def test_email_repr_effects_later_step_wins(tmp_path) -> None:
    """All three are plain assignments: the later step overwrites the earlier one
    (there is no min-clamp any more)."""
    driver = SQLitePersistenceDriver(tmp_path / "rules.db")
    driver.upsert_tenant(Tenant(id="t", name="T"))
    engine = RulesEngine(ensure_async_persistence(driver))

    # First step sets a conservative budget and strip policy.
    asyncio.run(engine.create_rule(
        RuleDefinition(
            id="first",
            tenant_id="t",
            name="First email repr step",
            match=RuleMatchConditions(sender_domain="example.com"),
            effects=RuleEffects(
                body_char_budget=5000,
                inline_image_limit=2,
                signature_policy="strip",
            ),
        )
    ))
    # Second step sets a looser budget and compress policy.
    asyncio.run(engine.create_rule(
        RuleDefinition(
            id="second",
            tenant_id="t",
            name="Second email repr step",
            match=RuleMatchConditions(sender_domain="example.com"),
            effects=RuleEffects(
                body_char_budget=20000,
                inline_image_limit=8,
                signature_policy="compress",
            ),
        )
    ))

    ctx = RuleEvaluationContext(tenant_id="t", sender="alice@example.com")
    result = asyncio.run(engine.evaluate_rules(ctx))
    merged = result.merged_effects

    assert merged.signature_policy == "compress"
    assert merged.body_char_budget == 20000
    assert merged.inline_image_limit == 8


def test_email_repr_effects_unset_fields_stay_none(tmp_path) -> None:
    """A rule that sets only some email-repr fields leaves the others None."""
    driver = SQLitePersistenceDriver(tmp_path / "rules.db")
    driver.upsert_tenant(Tenant(id="t", name="T"))
    engine = RulesEngine(ensure_async_persistence(driver))

    asyncio.run(engine.create_rule(
        RuleDefinition(
            id="partial",
            tenant_id="t",
            name="Only sets signature_policy",
            match=RuleMatchConditions(sender_domain="example.com"),
            effects=RuleEffects(signature_policy="keep"),
        )
    ))

    ctx = RuleEvaluationContext(tenant_id="t", sender="bob@example.com")
    result = asyncio.run(engine.evaluate_rules(ctx))
    merged = result.merged_effects

    assert merged.signature_policy == "keep"
    assert merged.body_char_budget is None
    assert merged.inline_image_limit is None


def test_email_repr_signature_policy_validates_literal() -> None:
    """Invalid signature_policy values are rejected by pydantic."""
    import pytest
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        RuleEffects(signature_policy="unknown")


# ---------------------------------------------------------------------------
# T04.1 — Dead-letter effects: notify, escalate, set_priority, set_response_policy
# ---------------------------------------------------------------------------

def test_t04_1_notify_effect_round_trips_in_merge(tmp_path) -> None:
    """notify entries survive rule merge and appear in merged_effects (not silently dropped)."""
    driver = SQLitePersistenceDriver(tmp_path / "rules.db")
    driver.upsert_tenant(Tenant(id="t", name="T"))
    engine = RulesEngine(ensure_async_persistence(driver))
    asyncio.run(engine.create_rule(
        RuleDefinition(
            id="r_notify",
            tenant_id="t",
            name="Notify on VIP",
            match=RuleMatchConditions(sender_domain="vip.com"),
            effects=RuleEffects(notify=[{"channel": "slack", "target": "#vip-alerts"}]),
        )
    ))
    result = asyncio.run(engine.evaluate_rules(
        RuleEvaluationContext(tenant_id="t", sender="ceo@vip.com")
    ))
    assert result.merged_effects.notify == [{"channel": "slack", "target": "#vip-alerts"}]


def test_t04_1_escalate_effect_round_trips_in_merge(tmp_path) -> None:
    """escalate dict survives rule merge and appears in merged_effects (not silently dropped)."""
    driver = SQLitePersistenceDriver(tmp_path / "rules.db")
    driver.upsert_tenant(Tenant(id="t", name="T"))
    engine = RulesEngine(ensure_async_persistence(driver))
    asyncio.run(engine.create_rule(
        RuleDefinition(
            id="r_escalate",
            tenant_id="t",
            name="Escalate urgent",
            match=RuleMatchConditions(subject="urgent"),
            effects=RuleEffects(escalate={"target": "oncall", "reason": "urgent subject"}),
        )
    ))
    result = asyncio.run(engine.evaluate_rules(
        RuleEvaluationContext(tenant_id="t", subject="Urgent matter")
    ))
    assert result.merged_effects.escalate == {"target": "oncall", "reason": "urgent subject"}


def test_t04_1_set_priority_effect_round_trips_in_merge(tmp_path) -> None:
    """set_priority survives rule merge and appears in merged_effects."""
    driver = SQLitePersistenceDriver(tmp_path / "rules.db")
    driver.upsert_tenant(Tenant(id="t", name="T"))
    engine = RulesEngine(ensure_async_persistence(driver))
    asyncio.run(engine.create_rule(
        RuleDefinition(
            id="r_prio",
            tenant_id="t",
            name="High priority VIP",
            match=RuleMatchConditions(sender_domain="vip.com"),
            effects=RuleEffects(set_priority="high"),
        )
    ))
    result = asyncio.run(engine.evaluate_rules(
        RuleEvaluationContext(tenant_id="t", sender="boss@vip.com")
    ))
    assert result.merged_effects.set_priority == "high"


def test_t04_1_set_response_policy_effect_round_trips_in_merge(tmp_path) -> None:
    """set_response_policy dict survives rule merge and appears in merged_effects."""
    driver = SQLitePersistenceDriver(tmp_path / "rules.db")
    driver.upsert_tenant(Tenant(id="t", name="T"))
    engine = RulesEngine(ensure_async_persistence(driver))
    asyncio.run(engine.create_rule(
        RuleDefinition(
            id="r_resp",
            tenant_id="t",
            name="Formal response policy",
            match=RuleMatchConditions(sender_domain="legal.com"),
            effects=RuleEffects(set_response_policy={"tone": "formal", "max_length": 200}),
        )
    ))
    result = asyncio.run(engine.evaluate_rules(
        RuleEvaluationContext(tenant_id="t", sender="attorney@legal.com")
    ))
    assert result.merged_effects.set_response_policy == {"tone": "formal", "max_length": 200}


# ---------------------------------------------------------------------------
# T04.3 — dry_run enforcement
# ---------------------------------------------------------------------------

def test_t04_3_dry_run_rule_does_not_apply_effects(tmp_path) -> None:
    """A dry_run rule's effects are excluded from merged_effects."""
    driver = SQLitePersistenceDriver(tmp_path / "rules.db")
    driver.upsert_tenant(Tenant(id="t", name="T"))
    engine = RulesEngine(ensure_async_persistence(driver))
    asyncio.run(engine.create_rule(
        RuleDefinition(
            id="dry-run-label-rule",
            tenant_id="t",
            name="Dry-run label rule",
            dry_run=True,
            match=RuleMatchConditions(sender_domain="example.com"),
            effects=RuleEffects(set_label=["dry-run-label"], automation_mode=AutomationMode.AUTOMATED),
        )
    ))
    result = asyncio.run(engine.evaluate_rules(
        RuleEvaluationContext(tenant_id="t", sender="alice@example.com")
    ))
    # dry_run rule must NOT appear in matched_rules or matched_rule_ids
    assert result.matched_rule_ids == []
    assert result.matched_rules == []
    # effects must NOT be in merged_effects
    assert result.merged_effects.set_label == []
    assert result.merged_effects.automation_mode is None
    # but it IS reported in dry_run_rules
    assert len(result.dry_run_rules) == 1
    assert result.dry_run_rules[0].id == "dry-run-label-rule"
    # and the trace records it as matched (so fire_count can be incremented)
    trace_entry = next((t for t in result.trace if t.rule_id == "dry-run-label-rule"), None)
    assert trace_entry is not None
    assert trace_entry.matched is True


def test_t04_3_dry_run_false_applies_effects_normally(tmp_path) -> None:
    """Flipping dry_run=False makes effects apply normally."""
    driver = SQLitePersistenceDriver(tmp_path / "rules.db")
    driver.upsert_tenant(Tenant(id="t", name="T"))
    engine = RulesEngine(ensure_async_persistence(driver))
    asyncio.run(engine.create_rule(
        RuleDefinition(
            id="live-label-rule",
            tenant_id="t",
            name="Live label rule",
            dry_run=False,
            match=RuleMatchConditions(sender_domain="example.com"),
            effects=RuleEffects(set_label=["live-label"]),
        )
    ))
    result = asyncio.run(engine.evaluate_rules(
        RuleEvaluationContext(tenant_id="t", sender="bob@example.com")
    ))
    assert result.matched_rule_ids == ["live-label-rule"]
    assert result.merged_effects.set_label == ["live-label"]
    assert result.dry_run_rules == []


def test_t04_3_mixed_live_and_dry_run_rules(tmp_path) -> None:
    """Live and dry_run rules can coexist; only live effects are merged."""
    driver = SQLitePersistenceDriver(tmp_path / "rules.db")
    driver.upsert_tenant(Tenant(id="t", name="T"))
    engine = RulesEngine(ensure_async_persistence(driver))
    asyncio.run(engine.create_rule(
        RuleDefinition(
            id="live-enable-tool",
            tenant_id="t",
            name="Live: enable tool",
            match=RuleMatchConditions(sender_domain="example.com"),
            effects=RuleEffects(enable_tools=["crm.lookup"]),
        )
    ))
    asyncio.run(engine.create_rule(
        RuleDefinition(
            id="dry-run-different-tool",
            tenant_id="t",
            name="Dry-run: different tool",
            dry_run=True,
            match=RuleMatchConditions(sender_domain="example.com"),
            effects=RuleEffects(enable_tools=["billing.lookup"]),
        )
    ))
    result = asyncio.run(engine.evaluate_rules(
        RuleEvaluationContext(tenant_id="t", sender="alice@example.com")
    ))
    assert result.matched_rule_ids == ["live-enable-tool"]
    assert result.merged_effects.enable_tools == ["crm.lookup"]
    # dry_run tool must NOT leak into merged effects
    assert "billing.lookup" not in result.merged_effects.enable_tools
    assert len(result.dry_run_rules) == 1
    assert result.dry_run_rules[0].id == "dry-run-different-tool"


# ---------------------------------------------------------------------------
# T04.6 — fire_count increment and persistence
# ---------------------------------------------------------------------------

def test_t04_6_fire_count_increments_on_match(tmp_path) -> None:
    """fire_count increments each time a rule matches and survives a reload."""
    driver = SQLitePersistenceDriver(tmp_path / "rules.db")
    driver.upsert_tenant(Tenant(id="t", name="T"))
    async_driver = ensure_async_persistence(driver)
    engine = RulesEngine(async_driver)
    asyncio.run(engine.create_rule(
        RuleDefinition(
            id="count-me",
            tenant_id="t",
            name="Count me",
            match=RuleMatchConditions(sender_domain="example.com"),
            effects=RuleEffects(set_label=["counted"]),
        )
    ))
    # Initial fire_count is 0.
    rule = asyncio.run(engine.get_rule("t", "count-me"))
    assert rule.fire_count == 0

    # Increment once.
    asyncio.run(engine.increment_fire_count("t", "count-me"))
    rule = asyncio.run(engine.get_rule("t", "count-me"))
    assert rule.fire_count == 1

    # Increment again — count accumulates.
    asyncio.run(engine.increment_fire_count("t", "count-me"))
    rule = asyncio.run(engine.get_rule("t", "count-me"))
    assert rule.fire_count == 2

    # Reload via a fresh engine to confirm persistence survives restart.
    engine2 = RulesEngine(async_driver)
    rule_reloaded = asyncio.run(engine2.get_rule("t", "count-me"))
    assert rule_reloaded.fire_count == 2


def test_t04_6_fire_count_increments_for_dry_run_rules(tmp_path) -> None:
    """dry_run rules still count as matched, so increment_fire_count applies to them too."""
    driver = SQLitePersistenceDriver(tmp_path / "rules.db")
    driver.upsert_tenant(Tenant(id="t", name="T"))
    engine = RulesEngine(ensure_async_persistence(driver))
    asyncio.run(engine.create_rule(
        RuleDefinition(
            id="dry-run-counter",
            tenant_id="t",
            name="Dry-run counter",
            dry_run=True,
            match=RuleMatchConditions(sender_domain="example.com"),
            effects=RuleEffects(set_label=["dry-label"]),
        )
    ))
    # Simulate what conversation_manager does: evaluate then increment for dry_run rules.
    result = asyncio.run(engine.evaluate_rules(
        RuleEvaluationContext(tenant_id="t", sender="test@example.com")
    ))
    assert len(result.dry_run_rules) == 1
    asyncio.run(engine.increment_fire_count("t", "dry-run-counter"))
    rule = asyncio.run(engine.get_rule("t", "dry-run-counter"))
    assert rule.fire_count == 1


# ---------------------------------------------------------------------------
# T04.2 — Custom predicate evaluator
# ---------------------------------------------------------------------------

def test_t04_2_custom_predicate_matches_when_condition_met() -> None:
    """A custom predicate that should match does match."""
    from automailic.rules import _evaluate_custom_predicate

    ctx = RuleEvaluationContext(
        tenant_id="t",
        subject="Invoice #1234",
        sender="billing@acme.com",
        thread_length=3,
    )
    assert _evaluate_custom_predicate({"field": "subject", "op": "contains", "value": "invoice"}, ctx)
    assert _evaluate_custom_predicate({"field": "subject", "op": "startswith", "value": "invoice"}, ctx)
    assert _evaluate_custom_predicate({"field": "thread_length", "op": "gte", "value": 3}, ctx)


def test_t04_2_custom_predicate_does_not_match_when_condition_unmet() -> None:
    """A custom predicate that should NOT match returns False."""
    from automailic.rules import _evaluate_custom_predicate

    ctx = RuleEvaluationContext(
        tenant_id="t",
        subject="Hello world",
        thread_length=1,
    )
    assert not _evaluate_custom_predicate({"field": "subject", "op": "contains", "value": "invoice"}, ctx)
    assert not _evaluate_custom_predicate({"field": "thread_length", "op": "gt", "value": 5}, ctx)


def test_t04_2_custom_predicate_and_or_not_composition() -> None:
    """AND / OR / NOT composition evaluates correctly."""
    from automailic.rules import _evaluate_custom_predicate

    ctx = RuleEvaluationContext(
        tenant_id="t",
        subject="Urgent Invoice",
        sender="cfo@bigcorp.com",
        thread_length=2,
    )
    # AND — both sub-predicates true
    assert _evaluate_custom_predicate(
        {
            "all": [
                {"field": "subject", "op": "contains", "value": "urgent"},
                {"field": "subject", "op": "contains", "value": "invoice"},
            ]
        },
        ctx,
    )
    # AND — second sub-predicate false
    assert not _evaluate_custom_predicate(
        {
            "all": [
                {"field": "subject", "op": "contains", "value": "urgent"},
                {"field": "subject", "op": "contains", "value": "foobar"},
            ]
        },
        ctx,
    )
    # OR — first sub-predicate true
    assert _evaluate_custom_predicate(
        {
            "any": [
                {"field": "subject", "op": "contains", "value": "urgent"},
                {"field": "subject", "op": "contains", "value": "foobar"},
            ]
        },
        ctx,
    )
    # NOT
    assert _evaluate_custom_predicate(
        {"not": {"field": "subject", "op": "contains", "value": "foobar"}},
        ctx,
    )
    assert not _evaluate_custom_predicate(
        {"not": {"field": "subject", "op": "contains", "value": "urgent"}},
        ctx,
    )


def test_t04_2_custom_predicate_metadata_key_lookup() -> None:
    """metadata.<key> lookups work via the evaluator."""
    from automailic.rules import _evaluate_custom_predicate

    ctx = RuleEvaluationContext(
        tenant_id="t",
        subject="Hello",
        metadata={"account_tier": "premium", "score": 95},
    )
    assert _evaluate_custom_predicate(
        {"field": "metadata.account_tier", "op": "eq", "value": "premium"}, ctx
    )
    assert _evaluate_custom_predicate(
        {"field": "metadata.score", "op": "gte", "value": 90}, ctx
    )
    assert not _evaluate_custom_predicate(
        {"field": "metadata.missing_key", "op": "exists"}, ctx
    )
    assert _evaluate_custom_predicate(
        {"field": "metadata.account_tier", "op": "exists"}, ctx
    )


def test_t04_2_custom_predicate_wired_into_conditions_match(tmp_path) -> None:
    """A rule with a valid custom predicate matches / does-not-match correctly via evaluate_rules."""
    driver = SQLitePersistenceDriver(tmp_path / "rules.db")
    driver.upsert_tenant(Tenant(id="t", name="T"))
    engine = RulesEngine(ensure_async_persistence(driver))
    asyncio.run(engine.create_rule(
        RuleDefinition(
            id="r_custom",
            tenant_id="t",
            name="Custom predicate rule",
            match=RuleMatchConditions(
                custom={"field": "subject", "op": "contains", "value": "invoice"}
            ),
            effects=RuleEffects(set_label=["invoice-detected"]),
        )
    ))

    hit = asyncio.run(engine.evaluate_rules(
        RuleEvaluationContext(tenant_id="t", subject="Invoice #999")
    ))
    assert "invoice-detected" in hit.merged_effects.set_label

    miss = asyncio.run(engine.evaluate_rules(
        RuleEvaluationContext(tenant_id="t", subject="Hello world")
    ))
    assert miss.merged_effects.set_label == []


def test_t04_2_malformed_custom_predicate_rejected_at_create_time() -> None:
    """Creating a rule with a malformed custom predicate raises a descriptive error."""
    with pytest.raises((ValueError, ValidationError)) as exc_info:
        RuleMatchConditions(custom={"field": "UNKNOWN_FIELD", "op": "eq", "value": "x"})
    assert "unknown field" in str(exc_info.value).lower() or "UNKNOWN_FIELD" in str(exc_info.value)

    with pytest.raises((ValueError, ValidationError)) as exc_info:
        RuleMatchConditions(custom={"field": "subject", "op": "BOGUS_OP", "value": "x"})
    assert "unknown op" in str(exc_info.value).lower() or "BOGUS_OP" in str(exc_info.value)

    # Missing "op" key
    with pytest.raises((ValueError, ValidationError)):
        RuleMatchConditions(custom={"field": "subject", "value": "x"})

    # Missing "value" for a non-exists op
    with pytest.raises((ValueError, ValidationError)):
        RuleMatchConditions(custom={"field": "subject", "op": "contains"})




# ---------------------------------------------------------------------------
# Program semantics: order, stop, fired, assignment, tool policies, classifiers
# ---------------------------------------------------------------------------

def _engine(tmp_path) -> RulesEngine:
    driver = SQLitePersistenceDriver(tmp_path / "rules.db")
    driver.upsert_tenant(Tenant(id="t", name="T"))
    return RulesEngine(ensure_async_persistence(driver))


def _step(rule_id: str, match: RuleMatchConditions, effects: RuleEffects, **overrides) -> RuleDefinition:
    kwargs = dict(id=rule_id, tenant_id="t", name=rule_id, match=match, effects=effects)
    kwargs.update(overrides)
    return RuleDefinition(**kwargs)


def test_stop_ends_the_program_for_later_steps(tmp_path) -> None:
    """A step with ``stop`` short-circuits: steps below it are not evaluated at all,
    and the trace says so."""
    engine = _engine(tmp_path)
    asyncio.run(engine.create_rule(_step(
        "blocked", RuleMatchConditions(sender="spam@example.com"),
        RuleEffects(route=RoutingPolicy(action=RoutingAction.MOVE_TO_FOLDER, folder="Junk"), stop=True),
    )))
    asyncio.run(engine.create_rule(_step(
        "label-everything", RuleMatchConditions(), RuleEffects(set_label=["seen"]),
    )))

    stopped = asyncio.run(engine.evaluate_rules(RuleEvaluationContext(tenant_id="t", sender="spam@example.com")))
    assert stopped.matched_rule_ids == ["blocked"]
    assert stopped.stopped_at == "blocked"
    assert stopped.merged_effects.set_label == []
    by_id = {t.rule_id: t for t in stopped.trace}
    assert by_id["blocked"].stopped is True
    assert by_id["label-everything"].matched is False
    assert "stopped at 'blocked'" in (by_id["label-everything"].not_reached or "")

    # A sender that does not trip the stop step reaches the always-step.
    passed = asyncio.run(engine.evaluate_rules(RuleEvaluationContext(tenant_id="t", sender="alice@example.com")))
    assert passed.matched_rule_ids == ["label-everything"]
    assert passed.stopped_at is None
    assert passed.merged_effects.set_label == ["seen"]


def test_fired_condition_reads_an_earlier_step(tmp_path) -> None:
    """``fired`` names a step above (by id or name) that must have fired in this run."""
    engine = _engine(tmp_path)
    asyncio.run(engine.create_rule(_step(
        "vip", RuleMatchConditions(sender_domain="acme.com"), RuleEffects(set_label=["vip"]),
        name="VIP sender",
    )))
    asyncio.run(engine.create_rule(_step(
        "vip-followup", RuleMatchConditions(fired="VIP sender"), RuleEffects(set_priority="high"),
    )))

    hit = asyncio.run(engine.evaluate_rules(RuleEvaluationContext(tenant_id="t", sender="ceo@acme.com")))
    assert hit.matched_rule_ids == ["vip-sender", "vip-followup"]
    assert hit.merged_effects.set_priority == "high"

    miss = asyncio.run(engine.evaluate_rules(RuleEvaluationContext(tenant_id="t", sender="bob@other.com")))
    assert miss.matched_rule_ids == []
    assert miss.merged_effects.set_priority is None


def test_assignment_semantics_scalar_later_step_wins(tmp_path) -> None:
    """Scalars are assignments: the later step overwrites, no min-clamp, no priority."""
    engine = _engine(tmp_path)
    asyncio.run(engine.create_rule(_step(
        "tight", RuleMatchConditions(sender_domain="example.com"),
        RuleEffects(body_char_budget=500, signature_policy="strip"),
    )))
    asyncio.run(engine.create_rule(_step(
        "loose", RuleMatchConditions(sender_domain="example.com"),
        RuleEffects(body_char_budget=2000, signature_policy="keep"),
    )))

    merged = asyncio.run(engine.evaluate_rules(
        RuleEvaluationContext(tenant_id="t", sender="alice@example.com")
    )).merged_effects
    assert merged.body_char_budget == 2000
    assert merged.signature_policy == "keep"


def test_assignment_semantics_false_overwrites_true(tmp_path) -> None:
    engine = _engine(tmp_path)
    asyncio.run(engine.create_rule(_step("gate", RuleMatchConditions(), RuleEffects(require_approval=True))))
    asyncio.run(engine.create_rule(_step("ungate", RuleMatchConditions(), RuleEffects(require_approval=False))))
    merged = asyncio.run(engine.evaluate_rules(RuleEvaluationContext(tenant_id="t"))).merged_effects
    assert merged.require_approval is False


def test_assignment_semantics_mapping_merges_per_key_later_wins(tmp_path) -> None:
    """Mapping effects merge per (glob, key): distinct keys are both kept, the same
    key is overwritten by the later step. No conflict log."""
    engine = _engine(tmp_path)
    asyncio.run(engine.create_rule(_step(
        "first", RuleMatchConditions(sender_domain="example.com"),
        RuleEffects(tool_argument_defaults={"crm.lookup": {"mode": "strict", "limit": 10}}),
    )))
    asyncio.run(engine.create_rule(_step(
        "second", RuleMatchConditions(sender_domain="example.com"),
        RuleEffects(tool_argument_defaults={"crm.lookup": {"mode": "fuzzy"}, "email.*": {"tone": "formal"}}),
    )))

    merged = asyncio.run(engine.evaluate_rules(
        RuleEvaluationContext(tenant_id="t", sender="alice@example.com")
    )).merged_effects
    assert merged.tool_argument_defaults["crm.lookup"] == {"mode": "fuzzy", "limit": 10}
    assert merged.tool_argument_defaults["email.*"] == {"tone": "formal"}


def test_tool_policy_overlay_applies_at_call_time(tmp_path) -> None:
    """``policies`` are not steps: they overlay the result only when the context names
    the tool about to run, and only the globs that match it."""
    engine = _engine(tmp_path)
    asyncio.run(engine.put_program(
        "t",
        Program(
            tenant_id="t",
            scope=RuleScope.global_(),
            steps=[_step("baseline", RuleMatchConditions(), RuleEffects(assign_model="cheap"))],
            policies=[
                ToolPolicy(tool="email.send*", approval="required", permission="mail.send"),
                ToolPolicy(tool="crm.*", approval="auto"),
            ],
        ),
    ))

    send = asyncio.run(engine.evaluate_rules(RuleEvaluationContext(tenant_id="t", tool_name="email.send")))
    assert send.merged_effects.assign_model == "cheap"  # steps still ran
    assert send.merged_effects.require_approval is True
    assert send.merged_effects.required_permission == "mail.send"
    assert send.merged_effects.auto_approve_tools == []

    lookup = asyncio.run(engine.evaluate_rules(RuleEvaluationContext(tenant_id="t", tool_name="crm.lookup")))
    assert lookup.merged_effects.require_approval is None
    assert lookup.merged_effects.auto_approve_tools == ["crm.*"]

    # On message arrival (no tool_name) the policy table is inert.
    arrival = asyncio.run(engine.evaluate_rules(RuleEvaluationContext(tenant_id="t")))
    assert arrival.merged_effects.require_approval is None
    assert arrival.merged_effects.required_permission is None


def test_run_programs_inline_classifier_tags_feed_later_steps(tmp_path) -> None:
    """A ``classify`` step produces tags that the steps below it read in the same run."""
    engine = _engine(tmp_path)
    asyncio.run(engine.create_rule(_step(
        "classify-inbound", RuleMatchConditions(),
        RuleEffects(classify=[ClassifySpec(
            name="inbound-triage",
            classes={"rfq": "A customer asking for a quote.", "junk": "Unsolicited bulk mail."},
        )]),
    )))
    asyncio.run(engine.create_rule(_step(
        "quote-requests", RuleMatchConditions(tag="rfq"), RuleEffects(assign_skill=["freight-quoting"]),
    )))
    asyncio.run(engine.create_rule(_step(
        "junk", RuleMatchConditions(tag="junk"),
        RuleEffects(route=RoutingPolicy(action=RoutingAction.MOVE_TO_FOLDER, folder="Junk"), stop=True),
    )))

    seen: list[tuple[str, str]] = []

    async def classify(spec: ClassifySpec, text: str) -> list[str]:
        seen.append((spec.name, text))
        # "bogus" is not a declared class and must be dropped.
        return ["rfq", "bogus"] if "quote" in text.lower() else ["junk"]

    rfq = asyncio.run(engine.run_programs(
        RuleEvaluationContext(tenant_id="t", message_text="Can I get a quote for 3 pallets?"),
        classify=classify,
    ))
    assert seen == [("inbound-triage", "Can I get a quote for 3 pallets?")]
    assert rfq.produced_tags == ["rfq"]
    assert rfq.matched_rule_ids == ["classify-inbound", "quote-requests"]
    assert rfq.merged_effects.assign_skill == ["freight-quoting"]
    assert rfq.trace[0].produced_tags == ["rfq"]

    spam = asyncio.run(engine.run_programs(
        RuleEvaluationContext(tenant_id="t", message_text="BUY NOW!!!"), classify=classify,
    ))
    assert spam.produced_tags == ["junk"]
    assert spam.matched_rule_ids == ["classify-inbound", "junk"]
    assert spam.stopped_at == "junk"
    assert spam.merged_effects.assign_skill == []

    # The deterministic re-evaluation never calls the classifier; tags come from the context.
    seen.clear()
    replay = asyncio.run(engine.evaluate_rules(RuleEvaluationContext(tenant_id="t", tags=["rfq"])))
    assert seen == []
    assert replay.merged_effects.assign_skill == ["freight-quoting"]
    assert any("not re-run" in r for r in replay.trace[0].reasons)


def test_org_program_runs_before_mailbox_program(tmp_path) -> None:
    """Org steps run first; the mailbox program sees their facts and a later mailbox
    assignment overwrites an org one. Without a mailbox context only the org program runs."""
    engine = _engine(tmp_path)
    asyncio.run(engine.create_rule(_step(
        "org-model", RuleMatchConditions(), RuleEffects(assign_model="org-default", set_label=["org"]),
    )))
    asyncio.run(engine.create_rule(_step(
        "mine", RuleMatchConditions(fired="org-model"), RuleEffects(assign_model="my-model", set_label=["mine"]),
        scope=RuleScope.mailbox("m1"),
    )))

    with_mailbox = asyncio.run(engine.evaluate_rules(RuleEvaluationContext(tenant_id="t", mailbox_id="m1")))
    assert with_mailbox.matched_rule_ids == ["org-model", "mine"]
    assert with_mailbox.merged_effects.assign_model == "my-model"
    assert with_mailbox.merged_effects.set_label == ["org", "mine"]

    org_only = asyncio.run(engine.evaluate_rules(RuleEvaluationContext(tenant_id="t")))
    assert org_only.matched_rule_ids == ["org-model"]
    assert org_only.merged_effects.assign_model == "org-default"

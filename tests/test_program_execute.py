"""Program execution (src/automailic/rules.py): ``run_rule_set`` / ``evaluate_rule_set``,
assignment semantics, inline classifiers, call-time tool policies, and the ``RulesEngine``
program store on SQLite.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest

from automailic.domain import Mailbox, RuleScope, Tenant, User
from automailic.events import utc_now
from automailic.persistence import SQLitePersistenceDriver, ensure_async_persistence
from automailic.program import parse_program
from automailic.rules import (
    PROGRAM_ORG_KEY,
    ClassifySpec,
    RoutingAction,
    RuleDefinition,
    RuleEffects,
    RuleEvaluationContext,
    RuleEvaluationResult,
    RuleMatchConditions,
    RulesEngine,
    ToolPolicy,
    apply_effects,
    apply_tool_policies,
    evaluate_rule_set,
    program_config_key,
    run_rule_set,
)

TENANT = "tenant_a"
ORG = RuleScope.global_()
MAILBOX = RuleScope.mailbox("mb_1")


def _step(step_id: str, *, when: dict | None = None, unless: list[dict] | None = None, do: dict | None = None,
          scope: RuleScope = ORG, **overrides) -> RuleDefinition:
    kwargs = dict(
        id=step_id,
        tenant_id=TENANT,
        name=step_id.replace("-", " "),
        scope=scope,
        match=RuleMatchConditions.model_validate(when or {}),
        exceptions=[RuleMatchConditions.model_validate(e) for e in (unless or [])],
        effects=RuleEffects.model_validate(do or {"notify": [{"message": step_id}]}),
    )
    kwargs.update(overrides)
    return RuleDefinition(**kwargs)


def _ctx(**overrides) -> RuleEvaluationContext:
    data = dict(tenant_id=TENANT, sender="sales@acme.com", subject="Quote please", folder="Inbox")
    data.update(overrides)
    return RuleEvaluationContext(**data)


TRIAGE = ClassifySpec(name="triage", classes={"junk": "Bulk mail.", "rfq": "A quote request."})


async def _fake_classifier(spec: ClassifySpec, text: str) -> list[str]:
    """Emits ``rfq`` for quote-like text, ``junk`` for anything mentioning 'lottery', plus a
    tag the spec does not declare (which the engine must filter out)."""
    tags: list[str] = ["undeclared"]
    if "quote" in text.lower():
        tags.append("rfq")
    if "lottery" in text.lower():
        tags.append("junk")
    return tags


def _trace_by_id(result: RuleEvaluationResult) -> dict:
    return {entry.rule_id: entry for entry in result.trace}


# ---------------------------------------------------------------------------
# Order, stop, reachability
# ---------------------------------------------------------------------------


def test_steps_run_top_to_bottom_and_every_step_gets_a_trace_entry() -> None:
    steps = [_step("a"), _step("b", when={"sender_domain": "other.example"}), _step("c")]
    result = evaluate_rule_set(_ctx(), steps)
    assert result.matched_rule_ids == ["a", "c"]
    assert [entry.rule_id for entry in result.trace] == ["a", "b", "c"]
    trace = _trace_by_id(result)
    assert trace["a"].matched and trace["a"].reasons == ["always"]
    # Every reason names the value that decided it.
    assert not trace["b"].matched and trace["b"].reasons == ["sender_domain did not match (acme.com)"]
    assert trace["c"].matched
    assert result.stopped_at is None


def test_stop_ends_the_run_and_later_steps_are_not_reached() -> None:
    steps = [
        _step("first"),
        _step("halt", do={"route": {"action": "move_to_folder", "folder": "Junk"}, "stop": True}),
        _step("never"),
        _step("never-either"),
    ]
    result = evaluate_rule_set(_ctx(), steps)
    assert result.matched_rule_ids == ["first", "halt"]
    assert result.stopped_at == "halt"
    trace = _trace_by_id(result)
    assert trace["halt"].stopped is True
    assert trace["halt"].matched is True
    for step_id in ("never", "never-either"):
        assert trace[step_id].matched is False
        assert trace[step_id].not_reached == "program stopped at 'halt'"
    # Effects from before the stop are kept; the stop itself is recorded.
    assert result.merged_effects.route.folder == "Junk"
    assert result.merged_effects.stop is True


def test_stop_on_a_step_that_does_not_match_does_not_stop() -> None:
    steps = [_step("maybe", when={"sender_domain": "other.example"}, do={"stop": True}), _step("after")]
    result = evaluate_rule_set(_ctx(), steps)
    assert result.matched_rule_ids == ["after"]
    assert result.stopped_at is None


def test_disabled_expired_and_one_shot_steps_are_not_reached_with_reasons() -> None:
    now = utc_now()
    steps = [
        _step("off", enabled=False),
        _step("expired", expires_at=now - timedelta(minutes=1)),
        _step("spent", one_shot=True, fire_count=1),
        _step("fresh", one_shot=True, fire_count=0),
        _step("future", expires_at=now + timedelta(hours=1)),
    ]
    result = evaluate_rule_set(_ctx(), steps, now=now)
    assert result.matched_rule_ids == ["fresh", "future"]
    trace = _trace_by_id(result)
    assert trace["off"].not_reached == "disabled"
    assert trace["expired"].not_reached == "expired"
    assert trace["spent"].not_reached == "one-shot already fired"
    assert trace["fresh"].not_reached is None
    assert trace["future"].not_reached is None


def test_unless_skips_the_step_with_skipped_by_exception() -> None:
    steps = [
        _step("guarded", when={"subject": "quote"}, unless=[{"sender_domain": "acme.com"}]),
        _step("open", when={"subject": "quote"}, unless=[{"sender_domain": "other.example"}]),
    ]
    result = evaluate_rule_set(_ctx(), steps)
    assert result.matched_rule_ids == ["open"]
    trace = _trace_by_id(result)
    assert trace["guarded"].matched is False
    assert trace["guarded"].skipped_by_exception is True
    assert "subject matched (Quote please)" in trace["guarded"].reasons  # the when held; the unless suppressed it
    assert trace["open"].skipped_by_exception is False


def test_fired_condition_names_steps_that_ran_ignoring_case_and_punctuation() -> None:
    steps = [
        _step("acme-check", when={"sender_domain": "acme.com"}),
        _step("by-id", when={"fired": "acme-check"}),
        _step("by-name", when={"fired": "acme check"}),
        _step("not-fired", when={"fired": "by-nobody"}),
    ]
    result = evaluate_rule_set(_ctx(), steps)
    assert result.matched_rule_ids == ["acme-check", "by-id", "by-name"]
    assert _trace_by_id(result)["not-fired"].reasons == [
        "fired did not match (steps that ran: acme check, by id, by name)"
    ]
    # Nothing fired for a non-matching sender, so the dependents do not fire either.
    other = evaluate_rule_set(_ctx(sender="x@other.example"), steps)
    assert other.matched_rule_ids == []


def test_fired_seed_lets_a_later_program_depend_on_an_earlier_one() -> None:
    steps = [_step("dependent", when={"fired": "org-step"})]
    assert evaluate_rule_set(_ctx(), steps).matched_rule_ids == []
    assert evaluate_rule_set(_ctx(), steps, fired=["org-step"]).matched_rule_ids == ["dependent"]


def test_dry_run_step_is_traced_as_matched_but_applies_nothing() -> None:
    steps = [_step("preview", dry_run=True, do={"assign_model": "gpt-5.4", "stop": True}), _step("after")]
    result = evaluate_rule_set(_ctx(), steps)
    assert result.matched_rule_ids == ["after"]
    assert [r.id for r in result.dry_run_rules] == ["preview"]
    assert _trace_by_id(result)["preview"].matched is True
    assert result.merged_effects.assign_model is None
    assert result.stopped_at is None  # a dry-run stop does not stop


# ---------------------------------------------------------------------------
# Assignment semantics
# ---------------------------------------------------------------------------


def test_scalar_assignments_later_wins() -> None:
    steps = [
        _step("one", do={"assign_model": "small", "set_priority": "low", "body_char_budget": 500}),
        _step("two", do={"assign_model": "large", "body_char_budget": 100}),
    ]
    effects = evaluate_rule_set(_ctx(), steps).merged_effects
    assert effects.assign_model == "large"
    assert effects.body_char_budget == 100  # no min-clamp: plain overwrite
    assert effects.set_priority == "low"  # untouched by the later step


def test_list_assignments_append_and_deduplicate() -> None:
    steps = [
        _step("one", do={"enable_tools": ["crm.*", "email.send"], "set_label": ["a"], "notify": [{"message": "x"}]}),
        _step("two", do={"enable_tools": ["email.send", "tms.*"], "set_label": ["b", "a"], "notify": [{"message": "x"}, {"message": "y"}]}),
    ]
    effects = evaluate_rule_set(_ctx(), steps).merged_effects
    assert effects.enable_tools == ["crm.*", "email.send", "tms.*"]
    assert effects.set_label == ["a", "b"]
    assert effects.notify == [{"message": "x"}, {"message": "y"}]


def test_mapping_assignments_merge_per_key() -> None:
    steps = [
        _step("one", do={"tool_argument_defaults": {"email.send": {"cc": "ops@example.com", "bcc": "x"}}}),
        _step("two", do={"tool_argument_defaults": {"email.send": {"bcc": "y"}, "crm.lookup": {"limit": 5}}}),
    ]
    effects = evaluate_rule_set(_ctx(), steps).merged_effects
    assert effects.tool_argument_defaults == {
        "email.send": {"cc": "ops@example.com", "bcc": "y"},
        "crm.lookup": {"limit": 5},
    }


def test_apply_effects_skips_unset_values_and_classify() -> None:
    accumulated: dict = {"assign_model": "keep"}
    apply_effects(accumulated, RuleEffects(classify=[TRIAGE], set_label=["x"]))
    assert accumulated == {"assign_model": "keep", "set_label": ["x"]}
    apply_effects(accumulated, RuleEffects(assign_model="new", require_approval=False))
    # Only None / [] / {} mean "not set". False IS a value: `set: {approval: auto}` on a
    # later step must be able to overwrite an earlier `approval: required`.
    assert accumulated["assign_model"] == "new"
    assert accumulated["require_approval"] is False
    apply_effects(accumulated, RuleEffects(require_approval=True))
    assert accumulated["require_approval"] is True
    apply_effects(accumulated, RuleEffects(require_approval=False))
    assert accumulated["require_approval"] is False


# ---------------------------------------------------------------------------
# Inline classifiers
# ---------------------------------------------------------------------------


def test_inline_classify_produces_tags_consumed_by_later_steps() -> None:
    steps = [
        _step("classify", do={"classify": [TRIAGE]}),
        _step("quote", when={"tag": "rfq"}, do={"assign_skill": ["freight-quoting"]}),
        _step("junk", when={"tag": "junk"}, do={"stop": True}),
    ]
    result = asyncio.run(run_rule_set(_ctx(message_text="Please send a quote for 3 pallets"), steps, classify=_fake_classifier))
    assert result.matched_rule_ids == ["classify", "quote"]
    assert result.produced_tags == ["rfq"]
    trace = _trace_by_id(result)
    assert trace["classify"].produced_tags == ["rfq"]
    assert "classify 'triage' -> ['rfq']" in trace["classify"].reasons
    assert trace["quote"].reasons == ["tag matched (rfq)"]
    assert result.merged_effects.assign_skill == ["freight-quoting"]
    # Classify specs never land in the merged effects.
    assert result.merged_effects.classify == []


def test_classifier_output_is_filtered_to_declared_tags() -> None:
    steps = [_step("classify", do={"classify": [TRIAGE]}), _step("leak", when={"tag": "undeclared"})]
    result = asyncio.run(run_rule_set(_ctx(message_text="win the lottery"), steps, classify=_fake_classifier))
    assert result.produced_tags == ["junk"]
    assert result.matched_rule_ids == ["classify"]  # 'undeclared' was dropped


def test_classifier_does_not_mutate_the_caller_context() -> None:
    ctx = _ctx(message_text="quote")
    asyncio.run(run_rule_set(ctx, [_step("classify", do={"classify": [TRIAGE]})], classify=_fake_classifier))
    assert ctx.tags == []


def test_classifier_skipped_with_a_note_when_no_classifier() -> None:
    steps = [_step("classify", do={"classify": [TRIAGE]}), _step("quote", when={"tag": "rfq"})]
    result = asyncio.run(run_rule_set(_ctx(message_text="quote"), steps, classify=None))
    assert result.matched_rule_ids == ["classify"]
    assert result.produced_tags == []
    assert "classify 'triage' skipped: no model is configured" in _trace_by_id(result)["classify"].reasons


def test_classifier_skipped_with_a_note_when_message_text_is_empty() -> None:
    steps = [_step("classify", do={"classify": [TRIAGE]})]
    result = asyncio.run(run_rule_set(_ctx(message_text=""), steps, classify=_fake_classifier))
    assert result.produced_tags == []
    assert "classify 'triage' skipped: no model is configured" in _trace_by_id(result)["classify"].reasons


def test_evaluate_rule_set_is_deterministic_and_skips_classifiers() -> None:
    steps = [_step("classify", do={"classify": [TRIAGE]}), _step("quote", when={"tag": "rfq"})]
    # No classifier call: the tag must already be on the context.
    assert evaluate_rule_set(_ctx(message_text="quote"), steps).matched_rule_ids == ["classify"]
    assert evaluate_rule_set(_ctx(tags=["rfq"]), steps).matched_rule_ids == ["classify", "quote"]


def test_classifier_exception_does_not_abort_the_program() -> None:
    async def broken(spec: ClassifySpec, text: str) -> list[str]:
        raise RuntimeError("model down")

    steps = [_step("classify", do={"classify": [TRIAGE], "set_label": ["seen"]}), _step("after")]
    result = asyncio.run(run_rule_set(_ctx(message_text="quote"), steps, classify=broken))
    assert result.matched_rule_ids == ["classify", "after"]
    assert result.produced_tags == []
    assert "classify 'triage' failed" in _trace_by_id(result)["classify"].reasons
    assert result.merged_effects.set_label == ["seen"]  # the step's other effects still apply


def test_two_classifiers_on_one_step_run_in_order() -> None:
    second = ClassifySpec(name="urgency", classes={"urgent": "Needs a reply today."})

    async def classifier(spec: ClassifySpec, text: str) -> list[str]:
        return ["rfq"] if spec.name == "triage" else ["urgent"]

    steps = [_step("classify", do={"classify": [TRIAGE, second]}), _step("both", when={"tag": ["rfq"], "missing_tag": "junk"})]
    result = asyncio.run(run_rule_set(_ctx(message_text="x"), steps, classify=classifier))
    assert result.produced_tags == ["rfq", "urgent"]
    assert _trace_by_id(result)["classify"].produced_tags == ["rfq", "urgent"]
    assert result.matched_rule_ids == ["classify", "both"]


# ---------------------------------------------------------------------------
# Call-time tool policies
# ---------------------------------------------------------------------------


def _base_result(**effects) -> RuleEvaluationResult:
    return RuleEvaluationResult(merged_effects=RuleEffects.model_validate(effects))


def test_apply_tool_policies_required() -> None:
    policies = [ToolPolicy(tool="email.*", approval="required")]
    out = apply_tool_policies(_base_result(assign_model="m"), policies, "email.send")
    assert out.merged_effects.require_approval is True
    assert out.merged_effects.assign_model == "m"  # existing effects are kept
    assert out.merged_effects.auto_approve_tools == []


def test_apply_tool_policies_auto() -> None:
    policies = [ToolPolicy(tool="crm.*", approval="auto")]
    out = apply_tool_policies(_base_result(), policies, "crm.lookup")
    assert out.merged_effects.auto_approve_tools == ["crm.*"]
    assert out.merged_effects.require_approval is None


def test_apply_tool_policies_permission_and_later_policy_wins() -> None:
    policies = [
        ToolPolicy(tool="*", approval="auto"),
        ToolPolicy(tool="email.send", approval="required", permission="org_admin"),
    ]
    out = apply_tool_policies(_base_result(), policies, "email.send")
    assert out.merged_effects.require_approval is True
    assert out.merged_effects.required_permission == "org_admin"
    assert out.merged_effects.auto_approve_tools == ["*"]  # lists append; the earlier policy still contributed


def test_apply_tool_policies_only_matching_policies_apply() -> None:
    policies = [ToolPolicy(tool="email.send", approval="required")]
    out = apply_tool_policies(_base_result(), policies, "crm.lookup")
    assert out.merged_effects.require_approval is None


def test_apply_tool_policies_without_tool_name_returns_result_unchanged() -> None:
    base = _base_result(assign_model="m")
    policies = [ToolPolicy(tool="*", approval="required")]
    assert apply_tool_policies(base, policies, None) is base
    assert apply_tool_policies(base, policies, "") is base
    assert apply_tool_policies(base, [], "email.send") is base


# ---------------------------------------------------------------------------
# RulesEngine: the program store
# ---------------------------------------------------------------------------


def _engine(tmp_path) -> tuple[RulesEngine, SQLitePersistenceDriver]:
    driver = SQLitePersistenceDriver(tmp_path / "programs.db")
    driver.upsert_tenant(Tenant(id=TENANT, name="Tenant A"))
    # Mailboxes reference their owner; SQLite enforces the foreign key.
    driver.upsert_user(User(id="u1", tenant_id=TENANT, email="u1@example.com"))
    driver.upsert_user(User(id="__system__", tenant_id=TENANT, email="system@local"))
    driver.upsert_mailbox(Mailbox(id="mb_1", tenant_id=TENANT, user_id="u1", provider="fake", address="u1@example.com"))
    driver.upsert_mailbox(
        Mailbox(id="__system__", tenant_id=TENANT, user_id="__system__", provider="system", address="system@local")
    )
    return RulesEngine(ensure_async_persistence(driver)), driver


ORG_TEXT = """# Organization program

## classify inbound
```yaml
do:
  - classify: { name: triage, classes: { junk: "Bulk mail.", rfq: "A quote request." } }
```

## junk
```yaml
when: { tag: junk }
do: [move: Junk, stop]
```
"""

MAILBOX_TEXT = """# Mailbox program: u1

## quotes
```yaml
when: { tag: rfq }
do:
  - set: { skills: [freight-quoting] }
```

## acme
```yaml
when: { sender_domain: acme.com }
do: [label: acme]
```
"""


def test_program_config_key_only_for_org_and_mailbox() -> None:
    assert program_config_key(ORG) == PROGRAM_ORG_KEY == "program.org"
    assert program_config_key(MAILBOX) == "program.mailbox.mb_1"
    with pytest.raises(ValueError):
        program_config_key(RuleScope.user("u1"))


def test_put_and_get_program_text(tmp_path) -> None:
    engine, driver = _engine(tmp_path)
    assert asyncio.run(engine.get_program_text(TENANT, ORG)) is None
    asyncio.run(engine.put_program_text(TENANT, ORG, ORG_TEXT))
    assert asyncio.run(engine.get_program_text(TENANT, ORG)) == ORG_TEXT
    assert driver.get_config(TENANT, PROGRAM_ORG_KEY) == ORG_TEXT
    program = asyncio.run(engine.get_program(TENANT, ORG))
    assert [s.id for s in program.steps] == ["classify-inbound", "junk"]
    assert program.title == "Organization program"
    # An absent program reads as an empty program, not an error.
    empty = asyncio.run(engine.get_program(TENANT, MAILBOX))
    assert empty.steps == [] and empty.scope == MAILBOX


def test_put_program_text_fires_change_hook(tmp_path) -> None:
    engine, _ = _engine(tmp_path)
    seen: list[str] = []
    engine.set_change_hook(seen.append)
    asyncio.run(engine.put_program_text(TENANT, ORG, ORG_TEXT))
    assert seen == [TENANT]


def test_create_rule_appends_and_preserves_order(tmp_path) -> None:
    engine, _ = _engine(tmp_path)
    for step_id in ("first", "second", "third"):
        asyncio.run(engine.create_rule(_step(step_id, scope=MAILBOX)))
    program = asyncio.run(engine.get_program(TENANT, MAILBOX))
    assert [s.id for s in program.steps] == ["first", "second", "third"]
    assert [s.id for s in asyncio.run(engine.list_rules(TENANT))] == ["first", "second", "third"]
    # A dict is accepted too, and a duplicate id is refused.
    asyncio.run(engine.create_rule(_step("fourth", scope=MAILBOX).model_dump(mode="json")))
    assert [s.id for s in asyncio.run(engine.list_rules(TENANT))][-1] == "fourth"
    with pytest.raises(ValueError, match="already exists"):
        asyncio.run(engine.create_rule(_step("second", scope=MAILBOX)))


def test_update_rule_keeps_position_and_fire_count(tmp_path) -> None:
    engine, _ = _engine(tmp_path)
    for step_id in ("a", "b", "c"):
        asyncio.run(engine.create_rule(_step(step_id, scope=ORG)))
    asyncio.run(engine.increment_fire_count(TENANT, "b", by=3))
    updated = asyncio.run(engine.update_rule(TENANT, "b", {"description": "changed", "fire_count": 99, "scope": {"kind": "mailbox", "ref": "x"}}))
    assert updated.description == "changed"
    assert updated.fire_count == 3  # fire_count and scope changes are ignored
    assert updated.scope == ORG
    program = asyncio.run(engine.get_program(TENANT, ORG))
    assert [s.id for s in program.steps] == ["a", "b", "c"]
    assert program.step("b").description == "changed"
    assert program.step("b").fire_count == 3


def test_delete_rule_removes_the_step(tmp_path) -> None:
    engine, _ = _engine(tmp_path)
    for step_id in ("a", "b", "c"):
        asyncio.run(engine.create_rule(_step(step_id, scope=MAILBOX)))
    assert asyncio.run(engine.delete_rule(TENANT, "b")) is True
    assert [s.id for s in asyncio.run(engine.get_program(TENANT, MAILBOX)).steps] == ["a", "c"]
    assert asyncio.run(engine.delete_rule(TENANT, "b")) is False
    from automailic.persistence.base import PersistenceNotFoundError

    with pytest.raises(PersistenceNotFoundError):
        asyncio.run(engine.get_rule(TENANT, "b"))


def test_list_rules_in_scope_resolves_user_to_their_mailbox(tmp_path) -> None:
    engine, _ = _engine(tmp_path)
    asyncio.run(engine.put_program_text(TENANT, ORG, ORG_TEXT))
    asyncio.run(engine.put_program_text(TENANT, MAILBOX, MAILBOX_TEXT))
    by_user = asyncio.run(engine.list_rules_in_scope(TENANT, user_id="u1"))
    assert [s.id for s in by_user] == ["classify-inbound", "junk", "quotes", "acme"]
    by_mailbox = asyncio.run(engine.list_rules_in_scope(TENANT, mailbox_id="mb_1"))
    assert [s.id for s in by_mailbox] == [s.id for s in by_user]
    # A user without a mailbox sees only the org program.
    assert [s.id for s in asyncio.run(engine.list_rules_in_scope(TENANT, user_id="nobody"))] == ["classify-inbound", "junk"]
    assert asyncio.run(engine.mailbox_for_user(TENANT, "u1")) == "mb_1"
    assert asyncio.run(engine.mailbox_for_user(TENANT, "__system__")) is None  # system mailboxes never count


def test_user_scope_writes_go_to_the_users_mailbox_program(tmp_path) -> None:
    engine, _ = _engine(tmp_path)
    created = asyncio.run(engine.create_rule(_step("watch", scope=RuleScope.user("u1"))))
    assert created.scope == MAILBOX
    assert [s.id for s in asyncio.run(engine.get_program(TENANT, MAILBOX)).steps] == ["watch"]
    assert asyncio.run(engine.get_program_text(TENANT, RuleScope.user("u1"))) is not None


def test_user_scope_without_a_mailbox_raises(tmp_path) -> None:
    engine, _ = _engine(tmp_path)
    with pytest.raises(ValueError, match="has no mailbox"):
        asyncio.run(engine.resolve_scope(TENANT, RuleScope.user("nobody")))
    with pytest.raises(ValueError, match="has no mailbox"):
        asyncio.run(engine.create_rule(_step("watch", scope=RuleScope.user("nobody"))))


def test_program_scopes_lists_org_then_each_non_system_mailbox(tmp_path) -> None:
    engine, _ = _engine(tmp_path)
    assert asyncio.run(engine.program_scopes(TENANT)) == [ORG, MAILBOX]


def test_evaluate_rules_runs_org_then_mailbox_with_org_tags_visible(tmp_path) -> None:
    engine, _ = _engine(tmp_path)
    asyncio.run(engine.put_program_text(TENANT, ORG, ORG_TEXT))
    asyncio.run(engine.put_program_text(TENANT, MAILBOX, MAILBOX_TEXT))
    # evaluate_rules is deterministic (no classifier), so the org-declared tag comes from the context.
    result = asyncio.run(engine.evaluate_rules(_ctx(mailbox_id="mb_1", tags=["rfq"])))
    assert result.matched_rule_ids == ["classify-inbound", "quotes", "acme"]
    assert [e.rule_id for e in result.trace] == ["classify-inbound", "junk", "quotes", "acme"]
    assert result.merged_effects.assign_skill == ["freight-quoting"]
    assert result.merged_effects.set_label == ["acme"]
    trace = _trace_by_id(result)
    # A replay never re-runs a classifier: it says so, and names the tags the message has.
    assert trace["classify-inbound"].reasons[-1] == "classify 'triage' not re-run; the message's tags from arrival: rfq"
    assert trace["quotes"].scope == MAILBOX and trace["junk"].scope == ORG


def test_org_stop_does_not_stop_the_mailbox_program(tmp_path) -> None:
    engine, _ = _engine(tmp_path)
    asyncio.run(engine.put_program_text(TENANT, ORG, ORG_TEXT))
    asyncio.run(engine.put_program_text(TENANT, MAILBOX, MAILBOX_TEXT))
    result = asyncio.run(engine.evaluate_rules(_ctx(mailbox_id="mb_1", tags=["junk"])))
    assert result.matched_rule_ids == ["classify-inbound", "junk", "acme"]
    assert result.stopped_at == "junk"
    assert result.merged_effects.route.action is RoutingAction.MOVE_TO_FOLDER
    assert result.merged_effects.set_label == ["acme"]


def test_evaluate_rules_without_mailbox_runs_only_the_org_program(tmp_path) -> None:
    engine, _ = _engine(tmp_path)
    asyncio.run(engine.put_program_text(TENANT, ORG, ORG_TEXT))
    asyncio.run(engine.put_program_text(TENANT, MAILBOX, MAILBOX_TEXT))
    result = asyncio.run(engine.evaluate_rules(_ctx(mailbox_id=None, tags=["rfq"])))
    assert [e.rule_id for e in result.trace] == ["classify-inbound", "junk"]


def test_evaluate_rules_overlays_policies_from_both_programs(tmp_path) -> None:
    engine, _ = _engine(tmp_path)
    org_text = ORG_TEXT + "\n## policies\n```yaml\n- { tool: \"email.*\", approval: required }\n```\n"
    mailbox_text = MAILBOX_TEXT + "\n## policies\n```yaml\n- { tool: email.send, permission: mailbox_owner }\n```\n"
    asyncio.run(engine.put_program_text(TENANT, ORG, org_text))
    asyncio.run(engine.put_program_text(TENANT, MAILBOX, mailbox_text))
    result = asyncio.run(engine.evaluate_rules(_ctx(mailbox_id="mb_1", tool_name="email.send")))
    assert result.merged_effects.require_approval is True
    assert result.merged_effects.required_permission == "mailbox_owner"
    untouched = asyncio.run(engine.evaluate_rules(_ctx(mailbox_id="mb_1", tool_name="crm.lookup")))
    assert untouched.merged_effects.require_approval is None


def test_run_programs_end_to_end_with_a_classifier(tmp_path) -> None:
    engine, _ = _engine(tmp_path)
    asyncio.run(engine.put_program_text(TENANT, ORG, ORG_TEXT))
    asyncio.run(engine.put_program_text(TENANT, MAILBOX, MAILBOX_TEXT))
    ctx = _ctx(mailbox_id="mb_1", message_text="Quote please: 3 pallets to Denver")
    result = asyncio.run(engine.run_programs(ctx, classify=_fake_classifier))
    assert result.produced_tags == ["rfq"]
    # The org classifier's tag drove the mailbox step.
    assert result.matched_rule_ids == ["classify-inbound", "quotes", "acme"]
    assert result.merged_effects.assign_skill == ["freight-quoting"]
    assert _trace_by_id(result)["classify-inbound"].produced_tags == ["rfq"]

    junk = asyncio.run(engine.run_programs(_ctx(message_text="You won the lottery"), mailbox_id="mb_1", classify=_fake_classifier))
    assert junk.produced_tags == ["junk"]
    assert junk.stopped_at == "junk"
    assert junk.matched_rule_ids == ["classify-inbound", "junk", "acme"]


def test_fire_counts_are_reflected_in_get_program(tmp_path) -> None:
    engine, _ = _engine(tmp_path)
    asyncio.run(engine.put_program_text(TENANT, ORG, ORG_TEXT))
    asyncio.run(engine.increment_fire_count(TENANT, "junk"))
    asyncio.run(engine.increment_fire_count(TENANT, "junk"))
    asyncio.run(engine.increment_fire_count(TENANT, "classify-inbound", by=5))
    program = asyncio.run(engine.get_program(TENANT, ORG))
    assert program.step("junk").fire_count == 2
    assert program.step("classify-inbound").fire_count == 5
    assert asyncio.run(engine.get_rule(TENANT, "junk")).fire_count == 2
    # Counts survive a rewrite of the program text (they live in their own config key).
    asyncio.run(engine.put_program(TENANT, program))
    assert asyncio.run(engine.get_program(TENANT, ORG)).step("junk").fire_count == 2


def test_sweep_expired_disables_expired_and_spent_one_shot_steps(tmp_path) -> None:
    engine, _ = _engine(tmp_path)
    now = utc_now()
    asyncio.run(engine.create_rule(_step("keep", scope=MAILBOX)))
    asyncio.run(engine.create_rule(_step("gone", scope=MAILBOX, expires_at=now - timedelta(minutes=1))))
    asyncio.run(engine.create_rule(_step("later", scope=ORG, expires_at=now + timedelta(days=1))))
    asyncio.run(engine.create_rule(_step("once", scope=ORG, one_shot=True)))
    asyncio.run(engine.increment_fire_count(TENANT, "once"))
    swept = asyncio.run(engine.sweep_expired(TENANT, now=now))
    assert sorted(swept) == ["gone", "once"]
    remaining = asyncio.run(engine.list_rules(TENANT, enabled_only=True))
    assert {r.id for r in remaining} == {"keep", "later"}
    # Disabled, not deleted: the step is still in the file, and the order is intact.
    assert [s.id for s in asyncio.run(engine.get_program(TENANT, MAILBOX)).steps] == ["keep", "gone"]
    assert asyncio.run(engine.get_rule(TENANT, "gone")).enabled is False
    assert asyncio.run(engine.sweep_expired(TENANT, now=now)) == []


def test_get_program_parses_the_stored_text(tmp_path) -> None:
    """Sanity: what the engine returns is exactly what parse_program returns for the text."""
    engine, _ = _engine(tmp_path)
    asyncio.run(engine.put_program_text(TENANT, MAILBOX, MAILBOX_TEXT))
    expected = parse_program(MAILBOX_TEXT, tenant_id=TENANT, scope=MAILBOX).program
    got = asyncio.run(engine.get_program(TENANT, MAILBOX))
    assert [s.model_dump(exclude={"created_at", "updated_at"}) for s in got.steps] == [
        s.model_dump(exclude={"created_at", "updated_at"}) for s in expected.steps
    ]

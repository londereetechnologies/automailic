"""Classify steps that know how sure they are, and policy checks (docs/automation-program.md §10).

Covers the program words ``min_confidence`` / ``uncertain`` / ``model`` on classify, the
mapping of a classify step to decision-model questions and back (classifier.py), the
executor's handling of outcomes, failures and replays (rules.run_rule_set), the compiler's
checks, and ``check`` on tool policies.
"""

from __future__ import annotations

import asyncio

import pytest

from automailic.classifier import classifier_questions, outcome_from_decision
from automailic.decision_models import Answer, Choice, Decision, Noul
from automailic.domain import RuleScope
from automailic.program import compile_program, parse_program, render_program, render_step
from automailic.rules import (
    ClassifierFailedError,
    ClassifierUnavailableError,
    ClassifyOutcome,
    ClassifySpec,
    RuleDefinition,
    RuleEffects,
    RuleEvaluationContext,
    RuleEvaluationResult,
    RuleMatchConditions,
    ToolPolicy,
    apply_tool_policies,
    run_rule_set,
)

TENANT = "tenant_a"
ORG = RuleScope.global_()
MAILBOX = RuleScope.mailbox("mailbox_a")

TRIAGE = ClassifySpec(
    name="triage",
    classes={"junk": "Bulk mail or scams.", "rfq": "A customer asking for a quote."},
    min_confidence=0.8,
    uncertain="needs-review",
)


def _step(step_id: str, *, when: dict | None = None, do: dict | None = None) -> RuleDefinition:
    return RuleDefinition(
        id=step_id,
        tenant_id=TENANT,
        name=step_id,
        scope=ORG,
        match=RuleMatchConditions.model_validate(when or {}),
        effects=RuleEffects.model_validate(do or {"notify": [{"message": step_id}]}),
    )


def _ctx(**overrides) -> RuleEvaluationContext:
    data = dict(tenant_id=TENANT, sender="sales@acme.com", subject="Quote please", folder="Inbox", message_text="x")
    data.update(overrides)
    return RuleEvaluationContext(**data)


def _trace(result: RuleEvaluationResult) -> dict:
    return {entry.rule_id: entry for entry in result.trace}


def _decision(**answers: Answer) -> Decision:
    return Decision(answers=answers, model="jev-latest", latency_ms=140)


# ---------------------------------------------------------------------------
# A classify step as decision-model questions, and back
# ---------------------------------------------------------------------------


def test_a_multi_label_classifier_asks_one_yes_no_question_per_class() -> None:
    asked = classifier_questions(TRIAGE)
    assert not asked.single_choice
    assert asked.class_for == {"c0": "junk", "c1": "rfq"}
    assert asked.questions["c1"] == Noul("Does the label 'rfq' (A customer asking for a quote.) apply to this email message?")


def test_a_single_label_classifier_asks_one_choice_and_a_one_class_one_is_yes_no() -> None:
    single = TRIAGE.model_copy(update={"multi_label": False, "description": "Triage for the sales inbox."})
    asked = classifier_questions(single)
    assert asked.single_choice
    choice = asked.questions["class"]
    assert isinstance(choice, Choice)
    assert choice.options == {"junk": "Bulk mail or scams.", "rfq": "A customer asking for a quote."}
    assert choice.instructions.startswith("Triage for the sales inbox.\n")
    lonely = ClassifySpec(name="x", classes={"urgent": "Needs a reply today."}, multi_label=False)
    assert isinstance(classifier_questions(lonely).questions["c0"], Noul)


def test_single_label_tags_the_most_likely_class_only_when_sure_enough() -> None:
    single = TRIAGE.model_copy(update={"multi_label": False})
    asked = classifier_questions(single)
    sure = outcome_from_decision(
        single, asked, _decision(**{"class": Answer(kind="choice", choice="rfq", probabilities={"rfq": 0.93, "junk": 0.07})})
    )
    assert (sure.tags, sure.uncertain, sure.model) == (["rfq"], False, "jev-latest")
    unsure = outcome_from_decision(
        single, asked, _decision(**{"class": Answer(kind="choice", choice="rfq", probabilities={"rfq": 0.6, "junk": 0.4})})
    )
    assert (unsure.tags, unsure.uncertain) == ([], True)
    assert unsure.probabilities == {"junk": 0.4, "rfq": 0.6}


def test_multi_label_is_uncertain_when_any_class_is_in_the_unsure_band() -> None:
    asked = classifier_questions(TRIAGE)
    clear = outcome_from_decision(TRIAGE, asked, _decision(c0=Answer(kind="noul", noul=0.03), c1=Answer(kind="noul", noul=0.95)))
    assert (clear.tags, clear.uncertain) == (["rfq"], False)
    # 0.5 is neither a confident yes (>= 0.8) nor a confident no (<= 0.2).
    muddled = outcome_from_decision(TRIAGE, asked, _decision(c0=Answer(kind="noul", noul=0.5), c1=Answer(kind="noul", noul=0.95)))
    assert (muddled.tags, muddled.uncertain) == (["rfq"], True)


def test_without_min_confidence_a_class_is_tagged_when_more_likely_than_not() -> None:
    plain = TRIAGE.model_copy(update={"min_confidence": None})
    asked = classifier_questions(plain)
    outcome = outcome_from_decision(plain, asked, _decision(c0=Answer(kind="noul", noul=0.55), c1=Answer(kind="noul", noul=0.45)))
    assert (outcome.tags, outcome.uncertain) == (["junk"], False)


# ---------------------------------------------------------------------------
# The executor
# ---------------------------------------------------------------------------

STEPS = [
    _step("classify", do={"classify": [TRIAGE]}),
    _step("review", when={"tag": "needs-review"}, do={"notify": [{"message": "check this one"}]}),
    _step("quote", when={"tag": "rfq"}, do={"assign_skill": ["freight-quoting"]}),
]


def test_an_unsure_answer_tags_uncertain_and_the_step_below_hands_it_to_a_person() -> None:
    async def classify(spec: ClassifySpec, text: str) -> ClassifyOutcome:
        return ClassifyOutcome(tags=[], probabilities={"rfq": 0.6, "junk": 0.02}, uncertain=True, model="jev-latest")

    result = asyncio.run(run_rule_set(_ctx(), STEPS, classify=classify))
    assert result.produced_tags == ["needs-review"]
    assert result.matched_rule_ids == ["classify", "review"]
    reasons = _trace(result)["classify"].reasons
    assert "classify 'triage' -> ['needs-review'] (rfq 60%, junk 2%, not sure enough; jev-latest)" in reasons
    assert result.classifications["triage"].tags == ["needs-review"]
    assert result.classifications["triage"].probabilities == {"rfq": 0.6, "junk": 0.02}


def test_a_sure_answer_says_how_sure_in_the_trace() -> None:
    async def classify(spec: ClassifySpec, text: str) -> ClassifyOutcome:
        return ClassifyOutcome(tags=["rfq", "undeclared"], probabilities={"rfq": 0.97, "junk": 0.01}, model="jev-latest")

    result = asyncio.run(run_rule_set(_ctx(), STEPS, classify=classify))
    assert result.produced_tags == ["rfq"]  # undeclared tags are still dropped
    assert result.matched_rule_ids == ["classify", "quote"]
    assert "classify 'triage' -> ['rfq'] (rfq 97%, junk 1%; jev-latest)" in _trace(result)["classify"].reasons


def test_a_failed_call_is_no_answer_so_the_message_gets_the_uncertain_tag() -> None:
    async def classify(spec: ClassifySpec, text: str) -> ClassifyOutcome:
        raise ClassifierFailedError("decision model jev-latest (systemone): the decision model refused the API key (HTTP 401)")

    result = asyncio.run(run_rule_set(_ctx(), STEPS, classify=classify))
    assert result.produced_tags == ["needs-review"]
    reasons = _trace(result)["classify"].reasons
    assert "classify 'triage' failed" in reasons
    assert any("no answer: decision model jev-latest (systemone): the decision model refused the API key" in r for r in reasons)
    assert result.classifications["triage"].error is not None


def test_a_failed_call_without_an_uncertain_tag_adds_nothing() -> None:
    plain = TRIAGE.model_copy(update={"uncertain": None})

    async def classify(spec: ClassifySpec, text: str) -> ClassifyOutcome:
        raise RuntimeError("boom")

    result = asyncio.run(run_rule_set(_ctx(), [_step("classify", do={"classify": [plain]})], classify=classify))
    assert result.produced_tags == []
    assert "classify 'triage' -> no tags (no answer: the model call failed)" in _trace(result)["classify"].reasons


def test_no_model_at_all_skips_the_step_as_before() -> None:
    async def classify(spec: ClassifySpec, text: str) -> ClassifyOutcome:
        raise ClassifierUnavailableError("no model can run classify steps")

    result = asyncio.run(run_rule_set(_ctx(), STEPS, classify=classify))
    assert result.produced_tags == []
    assert "classify 'triage' skipped: no model is configured" in _trace(result)["classify"].reasons
    assert result.classifications == {}


def test_a_replay_says_how_sure_the_model_was_when_the_message_arrived() -> None:
    recorded = {"triage": {"tags": ["rfq"], "probabilities": {"rfq": 0.93}, "model": "jev-latest"}}
    result = asyncio.run(
        run_rule_set(_ctx(tags=["rfq"], metadata={"classifications": recorded}), STEPS, classify=None, replay=True)
    )
    assert _trace(result)["classify"].reasons[-1] == (
        "classify 'triage' not re-run; the message's tags from arrival: rfq; on arrival it said rfq (rfq 93%; jev-latest)"
    )


# ---------------------------------------------------------------------------
# The program language
# ---------------------------------------------------------------------------

SURE_STEP = """## Classify inbound
```yaml
when: {folder: Inbox}
do:
  - classify:
      name: inbound-triage
      min_confidence: 80%
      uncertain: needs-review
      classes:
        junk: Unsolicited bulk mail or scams.
        rfq: A customer asking for a freight quote.
```

## Needs review
```yaml
when: {tag: needs-review}
do:
  - notify: {message: The classifier was not sure about this one}
```
"""


def _program(text: str, scope: RuleScope = ORG):
    parsed = parse_program(text, tenant_id=TENANT, scope=scope)
    assert parsed.errors == [], parsed.errors
    return parsed.program


def test_the_new_classify_words_parse_render_and_declare_the_uncertain_tag() -> None:
    program = _program(SURE_STEP)
    [spec] = program.steps[0].effects.classify
    assert (spec.min_confidence, spec.uncertain, spec.model) == (0.8, "needs-review", None)
    assert program.steps[0].effects.tags_declared() == ["junk", "rfq", "needs-review"]
    rendered = render_program(program)
    assert "min_confidence: 0.8" in rendered and "uncertain: needs-review" in rendered
    again = _program(rendered)
    assert again.steps[0].effects.classify[0] == spec
    # Reading the uncertain tag below the classifier compiles cleanly.
    assert compile_program(program).errors == []


def test_classify_text_without_the_new_words_renders_exactly_as_before() -> None:
    text = """## Classify inbound
```yaml
do:
  - classify:
      name: triage
      classes:
        junk: Bulk mail.
```
"""
    rendered = render_step(_program(text).steps[0])
    assert rendered == (
        "## Classify inbound\n\n```yaml\ndo:\n  - classify:\n      name: triage\n      classes:\n"
        "        junk: Bulk mail.\n```\n"
    )


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ("model: gpt-5", "classify.model is 'assistant'"),
        ("min_confidence: 1.5", "min_confidence is a number above 0 and at most 1"),
        ("uncertain: junk", "uncertain tag 'junk' must differ from the classes"),
        ("threshold: 0.8", "classify takes name, classes, multi_label, description, min_confidence, uncertain, model"),
    ],
)
def test_mistakes_in_the_new_words_are_refused_with_the_fix(body: str, message: str) -> None:
    text = f"""## Classify
```yaml
do:
  - classify:
      name: triage
      {body}
      classes:
        junk: Bulk mail.
```
"""
    parsed = parse_program(text, tenant_id=TENANT, scope=ORG)
    assert any(message in error for error in parsed.errors), parsed.errors


def test_min_confidence_warns_when_the_model_cannot_say_how_sure_it_is() -> None:
    program = _program(SURE_STEP)
    runs_on = "the assistant's model (no decision model is connected), which does not report how sure it is"
    warned = compile_program(program, classify_model=(runs_on, False)).warnings
    assert any("sets min_confidence on classify 'inbound-triage'" in w and "every answer counts as sure" in w for w in warned)
    assert not any("min_confidence" in w for w in compile_program(program, classify_model=("jev", True)).warnings)
    pinned = _program(SURE_STEP.replace("      uncertain: needs-review\n", "      uncertain: needs-review\n      model: assistant\n"))
    assert any("Remove `model: assistant`" in w for w in compile_program(pinned, classify_model=("jev", True)).warnings)


def test_a_mailbox_program_may_not_redeclare_the_org_uncertain_tag() -> None:
    mailbox = _program(SURE_STEP.replace("name: inbound-triage", "name: mine"), scope=MAILBOX)
    result = compile_program(mailbox, org_tags={"needs-review": "Org triage"})
    assert any("declares tag 'needs-review', which the organization program already declares" in e for e in result.errors)


# ---------------------------------------------------------------------------
# Policy checks
# ---------------------------------------------------------------------------

POLICY_PROGRAM = """## policies
```yaml
- {tool: email.reply, approval: auto, check: 'The reply only confirms the order and promises nothing new', min_confidence: 0.95}
- {tool: 'email.*', check: 'The action touches only this conversation'}
```

## Orders
```yaml
when: {subject: order}
do:
  - set: {replies: send}
```
"""


def test_policy_checks_parse_render_and_collect_for_the_called_tool() -> None:
    program = _program(POLICY_PROGRAM)
    assert [policy.check for policy in program.policies] == [
        "The reply only confirms the order and promises nothing new",
        "The action touches only this conversation",
    ]
    assert _program(render_program(program)).policies == program.policies
    result = apply_tool_policies(RuleEvaluationResult(merged_effects=RuleEffects()), program.policies, "email.reply")
    assert [(check.statement[:14], check.min_confidence) for check in result.tool_checks] == [
        ("The reply only", 0.95),
        ("The action tou", 0.9),  # the default
    ]
    assert result.merged_effects.auto_approve_tools == ["email.reply"]
    other = apply_tool_policies(RuleEvaluationResult(merged_effects=RuleEffects()), program.policies, "calendar.create")
    assert other.tool_checks == []


def test_a_policy_check_warns_without_a_decision_model_and_min_confidence_needs_a_check() -> None:
    program = _program(POLICY_PROGRAM)
    warned = compile_program(program, classify_model=("the assistant's model", False)).warnings
    assert any("The policy for 'email.reply' has a check" in w for w in warned)
    with pytest.raises(ValueError, match="min_confidence belongs with a check"):
        ToolPolicy(tool="email.reply", min_confidence=0.9)
    parsed = parse_program(
        "## policies\n```yaml\n- {tool: email.reply, check: '  '}\n```\n", tenant_id=TENANT, scope=ORG
    )
    assert any("check is a statement" in error for error in parsed.errors), parsed.errors

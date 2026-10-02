"""Program document parsing and rendering (src/automailic/program/{parse,render,model}.py).

A program is a Markdown document: `## policies` (optional) plus one `## step` heading with
one yaml block per step. Parsing never raises — every problem lands in ``ParseResult.errors``
with a line number — and ``render_program`` must produce a document that parses back to the
same steps.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone

import pytest

from automailic.domain import AutomationMode, RuleScope, RuleScopeKind
from automailic.program import parse_program, parse_scope_ref, render_program, scope_to_ref
from automailic.program.render import render_step
from automailic.rules import AutomationStartPolicy, RoutingAction, RuleDefinition

TENANT = "tenant_a"
ORG = RuleScope.global_()
MAILBOX = RuleScope.mailbox("mailbox_a")

# A document that exercises every action verb, every step key, and the policies block.
FULL_PROGRAM = """<!-- header comment: ignored by the parser -->
# Organization program

## policies

```yaml
- tool: email.send
  approval: required
  permission: org_admin
- tool: crm.*
  approval: auto
```

## blocked senders

```yaml
description: Senders we never want to hear from.
when:
  sender: ["*@spammy.example", "noreply@newsletter.example"]
do:
  - move: Junk
  - stop
```

## classify inbound

```yaml
when: { folder: Inbox }
unless:
  - sender_domain: acme.com
do:
  - classify:
      name: inbound-triage
      classes:
        junk: "Unsolicited bulk mail or scams."
        rfq: "A customer asking for a freight quote."
```

## quote requests

```yaml
when: { tag: rfq }
do:
  - label: [quote, sales]
  - run: { tool: tms.lookup_customer, args: { email: "{{ sender }}" }, as: customer }
  - set:
      model: gpt-5.4
      skills: [freight-quoting]
      tools: [tms.*]
      approval: required
      replies: send
  - notify: { message: "Quote request from {{ sender }}" }
  - escalate: { message: "Big customer", severity: high }
meta: [sales, watched]
```

## contain jailbreaks

```yaml
when: { tag: junk }
do:
  - forward: security@example.com
  - contain
```

## newsletters

```yaml
enabled: false
when: { subject: newsletter }
do:
  - set: { assistant: off }
```

## temporary watch

```yaml
when: { sender_domain: acme.com }
do:
  - notify: { message: "Acme replied" }
expires_at: "2030-01-01T00:00:00+00:00"
one_shot: true
```
"""


def _parse(text: str, scope: RuleScope = ORG):
    return parse_program(text, tenant_id=TENANT, scope=scope)


def _step_view(step: RuleDefinition) -> dict:
    """Everything that should survive a render/parse round trip."""
    return step.model_dump(mode="json", exclude={"created_at", "updated_at"})


# ---------------------------------------------------------------------------
# Parsing a full document
# ---------------------------------------------------------------------------


def test_full_program_parses_without_errors() -> None:
    result = _parse(FULL_PROGRAM)
    assert result.errors == []
    assert result.ok
    program = result.program
    assert program.title == "Organization program"
    assert program.scope == ORG
    assert program.is_org
    assert [step.name for step in program.steps] == [
        "blocked senders",
        "classify inbound",
        "quote requests",
        "contain jailbreaks",
        "newsletters",
        "temporary watch",
    ]


def test_policies_section_parses_into_tool_policies() -> None:
    program = _parse(FULL_PROGRAM).program
    assert [(p.tool, p.approval, p.permission) for p in program.policies] == [
        ("email.send", "required", "org_admin"),
        ("crm.*", "auto", None),
    ]
    assert program.policies[0].matches("email.send")
    assert program.policies[1].matches("crm.lookup")
    assert not program.policies[1].matches("email.send")


def test_description_when_move_and_stop() -> None:
    step = _parse(FULL_PROGRAM).program.step("blocked senders")
    assert step is not None
    assert step.id == "blocked-senders"  # the name is the identity
    assert step.description == "Senders we never want to hear from."
    assert step.match.sender == ["*@spammy.example", "noreply@newsletter.example"]
    assert step.exceptions == []
    assert step.effects.route is not None
    assert step.effects.route.action is RoutingAction.MOVE_TO_FOLDER
    assert step.effects.route.folder == "Junk"
    assert step.effects.stop is True
    assert step.scope == ORG
    assert step.tenant_id == TENANT
    assert step.line == 14  # the line of its heading


def test_default_id_is_slug_of_heading() -> None:
    program = _parse(FULL_PROGRAM).program
    assert program.step("classify inbound").id == "classify-inbound"
    assert program.step("quote requests").id == "quote-requests"
    # step() resolves by id as well as by name
    assert program.step("quote-requests") is program.step("quote requests")


def test_classify_step_with_unless_exception() -> None:
    step = _parse(FULL_PROGRAM).program.step("classify inbound")
    assert step.match.folder == "Inbox"
    assert len(step.exceptions) == 1
    assert step.exceptions[0].sender_domain == "acme.com"
    assert len(step.effects.classify) == 1
    spec = step.effects.classify[0]
    assert spec.name == "inbound-triage"
    assert spec.tags == ["junk", "rfq"]
    assert spec.classes["rfq"] == "A customer asking for a freight quote."
    assert spec.multi_label is True
    assert step.effects.tags_declared() == ["junk", "rfq"]


def test_label_run_set_notify_escalate_and_set_aliases() -> None:
    step = _parse(FULL_PROGRAM).program.step("quote requests")
    effects = step.effects
    assert step.match.tag == "rfq"
    assert step.match.tags_read() == ["rfq"]
    assert effects.set_label == ["quote", "sales"]
    assert effects.force_tool == {
        "tool_name": "tms.lookup_customer",
        "arguments": {"email": "{{ sender }}"},
        "capture_as": "customer",
    }
    # set: aliases
    assert effects.assign_model == "gpt-5.4"  # model -> assign_model
    assert effects.assign_skill == ["freight-quoting"]  # skills -> assign_skill
    assert effects.enable_tools == ["tms.*"]  # tools -> enable_tools
    assert effects.require_approval is True  # approval: required -> require_approval True
    assert effects.automation_mode is AutomationMode.AUTOMATED  # replies: send
    assert effects.stop_automation is None
    assert effects.notify == [{"message": "Quote request from {{ sender }}"}]
    assert effects.escalate == {"message": "Big customer", "severity": "high"}
    assert step.tags == ["sales", "watched"]  # meta


def test_forward_and_contain() -> None:
    step = _parse(FULL_PROGRAM).program.step("contain jailbreaks")
    assert step.effects.route.action is RoutingAction.REDIRECT_TO
    assert step.effects.route.targets == ["security@example.com"]
    assert step.effects.contain is True
    assert step.effects.stop is None


def test_disabled_step_and_assistant_off() -> None:
    step = _parse(FULL_PROGRAM).program.step("newsletters")
    assert step.enabled is False
    assert step.effects.stop_automation is True  # assistant: off
    assert step.effects.automation_mode is None


def test_expires_at_and_one_shot() -> None:
    step = _parse(FULL_PROGRAM).program.step("temporary watch")
    assert step.one_shot is True
    assert step.expires_at == datetime(2030, 1, 1, tzinfo=timezone.utc)
    assert step.in_force(now=datetime(2029, 12, 31, tzinfo=timezone.utc))
    assert not step.in_force(now=datetime(2030, 1, 2, tzinfo=timezone.utc))


def test_set_approval_auto_assistant_on_and_instructions() -> None:
    text = """## relax
```yaml
do:
  - set: { approval: auto, assistant: on, replies: draft, instructions: "Be brief" }
```
"""
    # Bare `on` is a YAML 1.1 boolean; the language takes it at its word.
    result = _parse(text)
    assert result.errors == []
    step = result.program.step("relax")
    assert step.effects.require_approval is False
    assert step.effects.initialization_policy is AutomationStartPolicy.MESSAGE_RECEIVED
    assert step.effects.automation_mode is AutomationMode.ASSISTED
    assert step.effects.prompt_overlay == ["Be brief"]


def test_legacy_settings_are_read_from_stored_text_but_refused_in_new_writes() -> None:
    text = """## relax
```yaml
do:
  - set: { automation: "on", prompt: "tmpl_1", priority: low }
```
"""
    legacy = parse_program(text, tenant_id=TENANT, scope=ORG, strict=False)
    assert legacy.errors == []
    effects = legacy.program.step("relax").effects
    assert effects.initialization_policy is AutomationStartPolicy.MESSAGE_RECEIVED
    assert effects.assign_prompt == "tmpl_1"
    assert effects.set_priority == "low"
    strict = _parse(text)
    assert len(strict.errors) == 1
    assert "set.automation is not a setting: use `assistant:`" in strict.errors[0]


def test_bare_verbs_and_single_item_do_are_accepted() -> None:
    text = """## stopper
```yaml
do: stop
```
"""
    result = _parse(text)
    assert result.errors == []
    assert result.program.step("stopper").effects.stop is True


def test_empty_document_yields_empty_program() -> None:
    result = _parse("")
    assert result.errors == []
    assert result.program.steps == []
    assert result.program.policies == []


# ---------------------------------------------------------------------------
# Render -> parse round trip
# ---------------------------------------------------------------------------


def test_render_then_parse_reproduces_every_step() -> None:
    original = _parse(FULL_PROGRAM).program
    rendered = render_program(original)
    reparsed = parse_program(rendered, tenant_id=TENANT, scope=ORG)
    assert reparsed.errors == []
    assert reparsed.program.title == original.title
    assert len(reparsed.program.steps) == len(original.steps)
    for before, after in zip(original.steps, reparsed.program.steps):
        assert _step_view(after) == _step_view(before), before.name
    assert [p.model_dump() for p in reparsed.program.policies] == [p.model_dump() for p in original.policies]


def test_render_is_stable_across_a_second_round_trip() -> None:
    first = render_program(_parse(FULL_PROGRAM).program)
    second = render_program(parse_program(first, tenant_id=TENANT, scope=ORG).program)
    assert first == second


def test_render_never_writes_an_id_and_calls_step_notes_meta() -> None:
    program = _parse(FULL_PROGRAM).program
    rendered = render_program(program)
    assert "\nid:" not in rendered
    assert "meta: [sales, watched]" in render_step(program.step("quote requests"))
    assert "replies: send" in rendered and "assistant: off" in rendered


def test_render_without_header_and_with_mailbox_label() -> None:
    program = _parse("", MAILBOX).program
    text = render_program(program, include_header=False, mailbox_label="ops@example.com")
    assert text.startswith("# Mailbox program: ops@example.com\n")
    assert "<!--" not in text
    assert "_(no steps yet)_" in text


# ---------------------------------------------------------------------------
# Parse errors (collected, never raised)
# ---------------------------------------------------------------------------


def test_unknown_action_verb_is_an_error_with_line() -> None:
    text = """## zap it
```yaml
do:
  - zap: now
```
"""
    result = _parse(text)
    assert len(result.errors) == 1
    assert result.errors[0].startswith("line 1:")
    assert "unknown action 'zap'" in result.errors[0]
    assert result.program.steps == []


def test_unknown_step_key_is_an_error() -> None:
    text = """## odd
```yaml
priority: 10
do: [stop]
```
"""
    result = _parse(text)
    assert len(result.errors) == 1
    assert "unknown key 'priority'" in result.errors[0]
    assert "'odd'" in result.errors[0]
    assert "A step has: when, unless, do" in result.errors[0]


def test_two_steps_with_the_same_name_are_rejected() -> None:
    text = """## dup
```yaml
do: [stop]
```

## dup
```yaml
do: [stop]
```
"""
    result = _parse(text)
    assert len(result.errors) == 1
    assert result.errors[0].startswith("line 6:")
    assert "two steps are named 'dup'" in result.errors[0]
    # The first one is kept.
    assert [s.name for s in result.program.steps] == ["dup"]


def test_two_steps_whose_names_slug_to_the_same_id_are_rejected() -> None:
    text = """## Junk mail
```yaml
do: [stop]
```

## junk-mail
```yaml
do: [stop]
```
"""
    result = _parse(text)
    assert len(result.errors) == 1
    assert "two steps are named 'Junk mail' and 'junk-mail'" in result.errors[0]
    assert "ignoring case and punctuation" in result.errors[0]


def test_invalid_yaml_reports_a_line_number() -> None:
    text = """## broken

```yaml
when: { sender: "a@b.example"
do: [stop]
```
"""
    result = _parse(text)
    assert len(result.errors) == 1
    message = result.errors[0]
    assert re.match(r"^line \d+: 'broken': yaml is not valid: ", message), message
    line = int(re.match(r"^line (\d+):", message).group(1))
    # The reported line points into the yaml block (which starts on line 4), not at line 1.
    assert line >= 4


def test_match_and_effects_keys_are_rejected() -> None:
    text = """## old style
```yaml
match: { sender: "a@b.example" }
effects: { stop: true }
```
"""
    result = _parse(text)
    assert len(result.errors) == 1
    assert "'old style'" in result.errors[0]
    assert "match" in result.errors[0] and "effects" in result.errors[0]
    assert result.program.steps == []


def test_missing_do_is_an_error() -> None:
    text = """## no actions
```yaml
when: { sender: "a@b.example" }
```
"""
    result = _parse(text)
    assert len(result.errors) == 1
    assert "needs a 'do' list" in result.errors[0]


def test_step_without_yaml_block_is_an_error() -> None:
    result = _parse("## empty\n\nnothing here\n")
    assert len(result.errors) == 1
    assert "has no yaml block" in result.errors[0]


def test_empty_unless_is_rejected() -> None:
    text = """## always suppressed
```yaml
unless: [{}]
do: [stop]
```
"""
    result = _parse(text)
    assert len(result.errors) == 1
    assert "empty unless" in result.errors[0]


def test_unterminated_fence_is_reported() -> None:
    result = _parse("## open\n```yaml\ndo: [stop]\n")
    assert any("unterminated" in error for error in result.errors)


def test_errors_are_collected_not_raised() -> None:
    text = """## one
```yaml
do: [zap]
```

## two
```yaml
bogus: 1
do: [stop]
```

## three
```yaml
do: [stop]
```
"""
    result = _parse(text)
    assert len(result.errors) == 2
    assert [s.name for s in result.program.steps] == ["three"]


# ---------------------------------------------------------------------------
# Scope refs
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("scope", "ref"),
    [
        (RuleScope.global_(), "org"),
        (RuleScope.mailbox("mailbox_a"), "mailbox:mailbox_a"),
        (RuleScope.user("user_a"), "user:user_a"),
    ],
)
def test_scope_ref_round_trip(scope: RuleScope, ref: str) -> None:
    assert scope_to_ref(scope) == ref
    assert parse_scope_ref(ref) == scope
    assert scope_to_ref(parse_scope_ref(ref)) == ref


def test_parse_scope_ref_aliases_and_whitespace() -> None:
    assert parse_scope_ref("global").kind == RuleScopeKind.GLOBAL
    assert parse_scope_ref("  Organization ").kind == RuleScopeKind.GLOBAL
    assert parse_scope_ref("MAILBOX: mb_1 ") == RuleScope.mailbox("mb_1")


@pytest.mark.parametrize("bad", ["", "org:x", "mailbox", "mailbox:", "user", "me", "team:x"])
def test_parse_scope_ref_rejects_malformed_refs(bad: str) -> None:
    with pytest.raises(ValueError):
        parse_scope_ref(bad)

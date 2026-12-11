"""THE RECOMMENDED PATTERN: rules for well-known senders say what mail is with `tag:`, a
classify step gated on those tags tags the rest by content, and workflow steps filter on
tags. Tagging can run in phases. Other shapes (filing by sender) stay allowed."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

from automailic.domain import RuleScope
from automailic.program import parse_program
from automailic.program.compile import compile_program
from automailic.program.model import effects_to_actions
from automailic.program_backlog import describe, follow
from automailic.rules import RuleEvaluationContext, run_rule_set

DOC = """## Chase alerts
```yaml
when: {sender: no.reply.alerts@chase.com}
do:
  - tag: alert
```

## Classify inbound
```yaml
when: {folder: INBOX}
unless:
  - tag: alert
do:
  - classify: {name: kinds, classes: {alert: 'a notification about activity on any account or app', promotion: marketing}}
```

## Alerts
```yaml
when: {tag: alert}
do:
  - copy: Alerts
  - later: {after: 4h, do: [remove]}
  - stop
```
"""


def _program(doc: str = DOC):
    result = parse_program(doc, tenant_id="t", scope=RuleScope.mailbox("m"))
    assert not result.errors, result.errors
    return result.program


def _run(sender: str, calls: list[str]):
    async def classify(spec, text):
        calls.append(spec.name)
        return ["alert"]

    ctx = RuleEvaluationContext(tenant_id="t", mailbox_id="m", sender=sender, subject="x", folder="INBOX",
                                message_text="someone replied to your post on a network nobody listed")
    return asyncio.run(run_rule_set(ctx, _program().steps, classify=classify))


def test_tag_parses_and_renders() -> None:
    step = _program().steps[0]
    assert step.effects.add_tags == ["alert"]
    assert {"tag": "alert"} in effects_to_actions(step.effects)
    assert "alert" in step.effects.tags_declared()


def test_a_tagging_rule_with_a_gated_classifier_saves_the_call_and_the_workflow_files_it() -> None:
    calls: list[str] = []
    result = _run("no.reply.alerts@chase.com", calls)
    assert calls == []  # the gate skipped the model call for the well-known sender
    assert result.stopped_at == "Alerts"
    assert "Alerts" in result.merged_effects.copy_to
    classify_trace = next(t for t in result.trace if t.rule_name == "Classify inbound")
    assert classify_trace.skipped_by_exception


def test_mail_no_rule_anticipated_is_classified_and_gets_the_same_workflow() -> None:
    calls: list[str] = []
    result = _run("notify@new-network.example", calls)
    assert calls == ["kinds"]
    assert result.stopped_at == "Alerts"


def test_backlog_replay_files_tagged_senders_without_a_model() -> None:
    row = {"from_address": "no.reply.alerts@chase.com", "subject": "x", "folder": "INBOX",
           "provider_message_id": "INBOX:1", "date": datetime.now(timezone.utc).isoformat()}
    outcome = follow(row, _program().steps, tenant_id="t", mailbox_id="m", now=datetime.now(timezone.utc))
    assert outcome.kind != "model"
    assert "Alerts" in describe(outcome, gmail=True)
    other = dict(row, from_address="someone@else.example")
    assert follow(other, _program().steps, tenant_id="t", mailbox_id="m", now=datetime.now(timezone.utc)).kind == "model"


NESTED = """## Classify inbound
```yaml
do:
  - classify: {name: kinds, classes: {alert: 'any notification', promotion: marketing}}
```

## Kind of alert
```yaml
when: {tag: alert}
do:
  - classify: {name: alert-kinds, classes: {social: 'social network activity', bank: 'bank account alert'}}
```

## Social alerts
```yaml
when: {tag: social}
do:
  - copy: Social
  - stop
```
"""


def test_tagging_can_run_in_phases() -> None:
    calls: list[str] = []

    async def classify(spec, text):
        calls.append(spec.name)
        return ["alert"] if spec.name == "kinds" else ["social"]

    ctx = RuleEvaluationContext(tenant_id="t", mailbox_id="m", sender="a@new.example", subject="x",
                                folder="INBOX", message_text="someone mentioned you")
    result = asyncio.run(run_rule_set(ctx, _program(NESTED).steps, classify=classify))
    assert calls == ["kinds", "alert-kinds"]
    assert result.stopped_at == "Social alerts"
    assert compile_program(_program(NESTED)).errors == []


FILE_BY_SENDER = """## Social media alerts
```yaml
when: {sender: ['*@redditmail.com'], subject: [replied to your post]}
do:
  - copy: Alerts
  - stop
```
"""


def test_filing_by_sender_is_still_allowed() -> None:
    result = compile_program(_program(FILE_BY_SENDER))
    assert result.errors == [] and result.warnings == []


def test_a_rule_and_the_classifier_giving_the_same_tag_is_not_a_duplicate() -> None:
    result = compile_program(_program())
    assert not [w for w in result.warnings if "again" in w]

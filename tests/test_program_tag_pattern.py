"""THE PATTERN: rules for well-known senders say what mail is with `tag:` (and so skip the
classifier), one classify step tags the rest by content, and workflow steps filter on tags.
A step that files mail by sender or subject alone is refused when written."""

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


def test_a_tagging_rule_preempts_the_classifier_and_the_tag_workflow_files_it() -> None:
    calls: list[str] = []
    result = _run("no.reply.alerts@chase.com", calls)
    assert calls == []  # no model call for the well-known sender
    assert result.stopped_at == "Alerts"
    assert "Alerts" in result.merged_effects.copy_to
    classify_trace = next(t for t in result.trace if t.rule_name == "Classify inbound")
    assert any("skipped: already tagged alert" in r for r in classify_trace.reasons)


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


SOCIAL_BY_PATTERN = """## Social media alerts
```yaml
when: {sender: ['*@redditmail.com', '*@facebookmail.com'], subject: [replied to your post, mentioned you]}
do:
  - copy: Alerts
  - stop
```
"""


def test_filing_by_sender_and_subject_alone_is_refused_when_written() -> None:
    result = compile_program(_program(SOCIAL_BY_PATTERN))
    assert any("files mail by sender and subject alone" in e for e in result.errors)


def test_a_step_already_saved_only_gets_a_warning() -> None:
    result = compile_program(_program(SOCIAL_BY_PATTERN), strict_steps=set())
    assert not result.errors
    assert any("files mail by sender and subject alone" in w for w in result.warnings)


def test_block_lists_and_narrowed_tag_steps_are_fine() -> None:
    doc = DOC + """
## Blocked senders
```yaml
when: {sender: '*@spammer.example'}
do:
  - move: '[Gmail]/Spam'
  - stop
```

## Swim school about the girls
```yaml
when: {tag: alert, subject: [Olivia, Sofia]}
do:
  - copy: Family
```
"""
    result = compile_program(_program(doc))
    assert not [e for e in result.errors if "files mail" in e], result.errors

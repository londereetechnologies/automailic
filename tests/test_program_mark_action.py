"""`mark:` sets read/flagged on mail as it arrives, renders back as written, and a backlog
replay turns it into mark_read / star batch steps."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from automailic.domain import RuleScope
from automailic.program import parse_program
from automailic.program.model import effects_to_actions
from automailic.program_backlog import describe, follow, plan_entries

DOC = """## Read receipts quietly
```yaml
when: {sender: shop@example.com}
do:
  - mark: [read, flagged]
  - move: Receipts
```
"""


def _steps(doc: str):
    return parse_program(doc, tenant_id="t", scope=RuleScope.mailbox("m")).program.steps


def test_mark_parses_renders_and_replays() -> None:
    step = _steps(DOC)[0]
    assert step.effects.mark == ["read", "flagged"]
    assert {"mark": ["read", "flagged"]} in effects_to_actions(step.effects)
    row = {"from_address": "shop@example.com", "subject": "x", "folder": "INBOX", "provider_message_id": "INBOX:1"}
    outcome = follow(row, _steps(DOC), tenant_id="t", mailbox_id="m", now=datetime.now(timezone.utc))
    assert describe(outcome, gmail=True) == "mark read, then flag, then move to Receipts"
    assert [e["action"] for e in plan_entries(outcome, "sel", gmail=True)] == ["mark_read", "star", "move"]


@pytest.mark.parametrize("value", ["maybe", "[read, unread]"])
def test_mark_rejects_unknown_or_contradictory_flags(value: str) -> None:
    result = parse_program(DOC.replace("mark: [read, flagged]", f"mark: {value}"), tenant_id="t", scope=RuleScope.mailbox("m"))
    assert any("mark" in str(error) for error in result.errors)

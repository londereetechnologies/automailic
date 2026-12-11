"""The automation-program surface of ``SetupService`` (src/automailic/setup/programs.py)
and the ``program.*`` tools it backs, driven through a fully bootstrapped runtime.

``seed_setup_runtime`` gives tenant_a one real mailbox (``mailbox_a`` owned by
``user_a``, who holds the owner roles) and one ingested conversation whose root
message is from client@example.com. No mailbox can be reached in this runtime, so a
write reports folder names as unchecked (a warning) instead of refusing them; the live
tool and skill checks are on (``_service`` registers the freight-quoting skill).
"""

from __future__ import annotations

import asyncio

import pytest

from automailic.program import parse_program
from automailic.setup.models import SkillDefinition

from automailic.domain import RuleScope
from automailic.setup.programs import PROGRAM_PREVIOUS_KEY_PREFIX
from automailic.tool_framework import ToolInvocationStatus, ToolUnavailableError, ToolValidationError

from tests.support_setup_runtime import invoke_with_approval, seed_setup_runtime

TENANT = "tenant_a"
ACTOR = "user_a"
MAILBOX_SCOPE = RuleScope.mailbox("mailbox_a")

MAILBOX_V1 = """# Mailbox program: ops@example.com

## blocked senders
```yaml
when: { sender: ["*@spammy.example"] }
do: [move: Archive, stop]
```

## old notice
```yaml
when: { subject: "legacy" }
do: [label: old]
```

## classify inbound
```yaml
do:
  - classify:
      name: triage
      classes: { rfq: "A quote request.", newsletter: "Periodic mail." }
```

## quotes
```yaml
when: { tag: rfq }
do:
  - set: { skills: [freight-quoting], approval: required }
```
"""

# V2 relative to V1: 'old notice' deleted, 'newsletters' added, 'quotes' changed,
# 'blocked senders' moved to the end.
MAILBOX_V2 = """# Mailbox program: ops@example.com

## classify inbound
```yaml
do:
  - classify:
      name: triage
      classes: { rfq: "A quote request.", newsletter: "Periodic mail." }
```

## newsletters
```yaml
when: { tag: newsletter }
do: [move: Archive]
```

## quotes
```yaml
when: { tag: rfq }
do:
  - label: [quote]
  - set: { skills: [freight-quoting], approval: required }
```

## blocked senders
```yaml
when: { sender: ["*@spammy.example"] }
do: [move: Archive, stop]
```
"""

V1_IDS = ["blocked-senders", "old-notice", "classify-inbound", "quotes"]
V2_IDS = ["classify-inbound", "newsletters", "quotes", "blocked-senders"]
V1_NAMES = ["blocked senders", "old notice", "classify inbound", "quotes"]
UNCHECKED_ARCHIVE = (
    "Folder names were not checked (no connected mailbox could be reached): 'Archive'. "
    "Confirm they exist with email.list_folders."
)

ORG_TEXT = """# Organization program

## org classify
```yaml
do:
  - classify: { name: org-triage, classes: { junk: "Bulk mail or scams." } }
```

## org junk
```yaml
when: { tag: junk }
do: [move: Archive, stop]
```
"""

# A tag read above the classify step that declares it: the compiler must refuse it.
BAD_ORDER = """# Mailbox program

## quotes
```yaml
when: { tag: rfq }
do: [label: quote]
```

## classify inbound
```yaml
do:
  - classify: { name: triage, classes: { rfq: "A quote request." } }
```
"""


def _service(tmp_path):
    runtime, _, conversation_id = seed_setup_runtime(tmp_path)
    asyncio.run(
        runtime.setup_service.register_skill(
            TENANT,
            SkillDefinition(id="freight-quoting", tenant_id=TENANT, name="Freight quoting", instructions="Quote freight."),
            actor="test",
        )
    )
    return runtime, runtime.setup_service, conversation_id


def _get(service, **kwargs):
    return asyncio.run(service.get_program_document(TENANT, actor_user_id=ACTOR, **kwargs))


def _put(service, text, **kwargs):
    return asyncio.run(service.put_program_document(TENANT, text, actor="test", actor_user_id=ACTOR, **kwargs))


def _step_ids(document) -> list[str]:
    return [step["id"] for step in document["steps"]]


# ---------------------------------------------------------------------------
# get / list
# ---------------------------------------------------------------------------


def test_get_program_document_defaults_to_the_actors_mailbox(tmp_path) -> None:
    _, service, _ = _service(tmp_path)
    document = _get(service)
    assert document["scope"] == "mailbox:mailbox_a"
    assert document["title"] == "Mailbox program: ops@example.com"
    assert document["can_edit"] is True
    assert document["step_count"] == 0
    assert document["steps"] == []
    assert document["errors"] == [] and document["warnings"] == []
    # The document opens with the language reference, then says what runs before it.
    text = document["text"]
    assert text.startswith("<!--\nTHE RECOMMENDED PATTERN")
    assert "HOW AUTOMATION RUNS" in text
    assert "# Mailbox program: ops@example.com" in text
    assert "BEFORE this program: the organization program has no steps." in text
    assert "_(no steps yet)_" in text
    assert [entry["scope"] for entry in document["programs"]] == ["org", "mailbox:mailbox_a"]


def test_get_program_document_accepts_scope_refs(tmp_path) -> None:
    _, service, _ = _service(tmp_path)
    assert _get(service, scope="org")["scope"] == "org"
    assert _get(service, scope="org")["title"] == "Organization program"
    assert _get(service, scope="mailbox:mailbox_a")["scope"] == "mailbox:mailbox_a"
    assert _get(service, scope="user:user_a")["scope"] == "mailbox:mailbox_a"
    assert _get(service, scope=RuleScope.global_())["scope"] == "org"
    # No actor and a single real mailbox: that mailbox's program.
    anonymous = asyncio.run(service.get_program_document(TENANT))
    assert anonymous["scope"] == "mailbox:mailbox_a"


def test_get_program_document_is_canonical_and_round_trips(tmp_path) -> None:
    _, service, _ = _service(tmp_path)
    assert _put(service, MAILBOX_V1)["applied"] is True
    document = _get(service)
    # Whoever wrote it, the reader gets the same canonical words back...
    assert document["text"] != MAILBOX_V1
    assert "## blocked senders" in document["text"]
    assert "sender: ['*@spammy.example']" in document["text"]
    # ...and that text is itself a valid (strict) program with the same steps.
    reparsed = parse_program(document["text"], tenant_id=TENANT, scope=MAILBOX_SCOPE)
    assert reparsed.errors == []
    assert [step.id for step in reparsed.program.steps] == V1_IDS
    assert _step_ids(document) == V1_IDS
    by_id = {step["id"]: step for step in document["steps"]}
    assert by_id["classify-inbound"]["declares_tags"] == ["rfq", "newsletter"]
    assert by_id["quotes"]["reads_tags"] == ["rfq"]
    assert by_id["quotes"]["do"] == [{"set": {"approval": "required", "skills": ["freight-quoting"]}}]
    assert by_id["blocked-senders"]["do"] == [{"move": "Archive"}, "stop"]
    assert by_id["quotes"]["scope"] == {"kind": "mailbox", "ref": "mailbox_a"}


def test_get_mailbox_program_shows_what_the_org_program_does_first(tmp_path) -> None:
    _, service, _ = _service(tmp_path)
    _put(service, ORG_TEXT, scope="org")
    document = _get(service)
    assert document["runs_after"] == [
        "1. org classify: every message -> classify -> junk (model call)",
        "2. org junk: when tag junk -> move Archive; stop",
    ]
    assert "BEFORE this program, the organization program runs for every message" in document["text"]
    assert "Tags it declares, usable here: junk." in document["text"]
    org = _get(service, scope="org")
    assert org["runs_after"] == []
    assert "AFTER this program, each mailbox runs its own program:" in org["text"]
    assert "mailbox:mailbox_a (ops@example.com): 0 steps" in org["text"]


def test_list_program_scopes(tmp_path) -> None:
    _, service, _ = _service(tmp_path)
    _put(service, MAILBOX_V1)
    scopes = asyncio.run(service.list_program_scopes(TENANT))
    assert scopes == [
        {"scope": "org", "title": "Organization program", "step_count": 0},
        {"scope": "mailbox:mailbox_a", "title": "Mailbox program: ops@example.com", "step_count": 4},
    ]


# ---------------------------------------------------------------------------
# put
# ---------------------------------------------------------------------------


def test_put_dry_run_reports_the_changes_and_writes_nothing(tmp_path) -> None:
    _, service, _ = _service(tmp_path)
    result = _put(service, MAILBOX_V1, dry_run=True)
    assert result["applied"] is False
    assert result["dry_run"] is True
    assert result["scope"] == "mailbox:mailbox_a"
    assert result["created"] == V1_NAMES
    assert result["updated"] == [] and result["deleted"] == []
    assert result["changes"] == {name: ["added"] for name in V1_NAMES}
    assert result["order"] == V1_NAMES
    assert result["reordered"] is False
    assert result["errors"] == []
    assert _get(service)["step_count"] == 0


def test_put_applies_and_reports_per_step_changes(tmp_path) -> None:
    _, service, _ = _service(tmp_path)
    first = _put(service, MAILBOX_V1)
    assert first["applied"] is True
    assert first["created"] == V1_NAMES

    second = _put(service, MAILBOX_V2, remove_steps=["old notice"])
    assert second["applied"] is True
    assert second["created"] == ["newsletters"]
    assert second["updated"] == ["quotes"]
    assert second["deleted"] == ["old notice"]
    assert second["reordered"] is True
    assert second["changes"] == {
        "newsletters": ["added"],
        "quotes": ["do.label added: [quote]"],
        "old notice": ["removed"],
    }
    assert second["errors"] == []
    assert _step_ids(_get(service)) == V2_IDS

    # Writing the same program again changes nothing.
    third = _put(service, MAILBOX_V2)
    assert third["applied"] is True
    assert third["created"] == [] and third["updated"] == [] and third["deleted"] == []
    assert third["changes"] == {}
    assert third["reordered"] is False


def test_put_that_would_delete_steps_must_name_them(tmp_path) -> None:
    _, service, _ = _service(tmp_path)
    _put(service, MAILBOX_V1)
    # An agent that sends only the step it meant to add must not wipe the rest.
    partial = "# Mailbox program\n\n## newsletters\n```yaml\nwhen: { subject: newsletter }\ndo: [move: Archive]\n```\n"
    refused = _put(service, partial)
    assert refused["applied"] is False
    assert refused["would_remove"] == V1_NAMES
    assert refused["errors"][0].startswith(
        "This would delete 4 steps: 'blocked senders', 'old notice', 'classify inbound', 'quotes'. "
        "program.put replaces the WHOLE program"
    )
    assert "pass remove_steps:" in refused["errors"][0]
    # A dry run tells the same story.
    assert _put(service, partial, dry_run=True)["would_remove"] == V1_NAMES
    assert _step_ids(_get(service)) == V1_IDS
    # Naming them (in any case) is the deliberate delete.
    applied = _put(service, partial, remove_steps=["Blocked Senders", "old notice", "classify inbound", "quotes"])
    assert applied["applied"] is True
    assert _step_ids(_get(service)) == ["newsletters"]


def test_put_refuses_a_program_that_does_not_compile(tmp_path) -> None:
    _, service, _ = _service(tmp_path)
    result = _put(service, BAD_ORDER)
    assert result["applied"] is False
    assert result["scope"] == "mailbox:mailbox_a"
    assert len(result["errors"]) == 1
    error = result["errors"][0]
    assert error.startswith("line 3: 'quotes' reads tag 'rfq' before any step declares it.")
    assert "'classify inbound' (line 9) declares 'rfq'" in error
    assert "program.upsert_step with after: 'classify inbound'" in error
    assert "created" not in result  # no diff is computed for a refused program
    assert _get(service)["step_count"] == 0


def test_put_refuses_a_parse_error_before_compiling(tmp_path) -> None:
    _, service, _ = _service(tmp_path)
    text = "# Mailbox program\n\n## bad\n```yaml\ndo: [teleport: Mars]\n```\n"
    result = _put(service, text)
    assert result["applied"] is False
    assert result["errors"] == [
        "line 3: 'bad': unknown action 'teleport'. Actions: move, copy, mark, later, forward, label, tag, classify, run, set, notify, "
        "escalate, contain, stop"
    ]
    assert _get(service)["step_count"] == 0


def test_put_refuses_an_unregistered_tool_and_an_unknown_skill(tmp_path) -> None:
    _, service, _ = _service(tmp_path)
    tool = "# Mailbox program\n\n## lookup\n```yaml\ndo:\n  - run: { tool: crm.no_such_tool, as: customer }\n```\n"
    result = _put(service, tool)
    assert result["applied"] is False
    assert result["errors"][0].startswith("line 3: 'lookup' runs tool 'crm.no_such_tool', which is not registered.")
    skill = "# Mailbox program\n\n## quotes\n```yaml\ndo:\n  - set: { skills: [freight-quotes] }\n```\n"
    result = _put(service, skill)
    assert result["applied"] is False
    assert result["errors"][0].startswith(
        "line 3: 'quotes' loads skill 'freight-quotes', which does not exist. Did you mean 'freight-quoting'?"
    )


def test_put_refuses_legacy_words_with_their_replacement(tmp_path) -> None:
    _, service, _ = _service(tmp_path)
    text = "# Mailbox program\n\n## news\n```yaml\nwhen: { subject: news }\ndo:\n  - set: { automation: automated }\n```\n"
    result = _put(service, text)
    assert result["applied"] is False
    assert result["errors"] == [
        "line 3: 'news': set.automation is not a setting: use `assistant:` for when the assistant starts "
        "(off | on-arrival | on-open | on-request) and `replies:` for draft | send"
    ]


def test_put_reports_warnings_but_still_applies(tmp_path) -> None:
    _, service, _ = _service(tmp_path)
    text = (
        "# Mailbox program\n\n"
        "## everything\n```yaml\ndo: [move: Archive, stop]\n```\n\n"
        "## never\n```yaml\ndo: [label: x]\n```\n"
    )
    result = _put(service, text)
    assert result["applied"] is True
    never = "line 8: 'never' can never run: 'everything' above it matches every message and stops."
    # No mailbox is reachable here, so the folder is reported unchecked rather than refused.
    assert result["warnings"] == [never, UNCHECKED_ARCHIVE]
    # A read does not try the live folder check, so it does not repeat that warning. (Its line
    # numbers point into the canonical document program.get returns.)
    warnings = _get(service)["warnings"]
    assert len(warnings) == 1
    assert warnings[0].endswith("'never' can never run: 'everything' above it matches every message and stops.")


def test_put_keeps_a_snapshot_of_the_previous_document(tmp_path) -> None:
    runtime, service, _ = _service(tmp_path)
    assert asyncio.run(service.get_previous_program_document(TENANT, MAILBOX_SCOPE)) is None
    _put(service, MAILBOX_V1)
    # Nothing was stored before the first put, so there is nothing to snapshot.
    assert asyncio.run(service.get_previous_program_document(TENANT, MAILBOX_SCOPE)) is None
    stored_v1 = asyncio.run(runtime.rules_engine.get_program_text(TENANT, MAILBOX_SCOPE))
    _put(service, MAILBOX_V2, remove_steps=["old notice"])
    assert asyncio.run(service.get_previous_program_document(TENANT, MAILBOX_SCOPE)) == stored_v1
    stored = asyncio.run(runtime.persistence.get_config(TENANT, f"{PROGRAM_PREVIOUS_KEY_PREFIX}mailbox:mailbox_a"))
    assert stored == stored_v1
    # A dry run does not touch the snapshot.
    _put(service, MAILBOX_V1, dry_run=True)
    assert asyncio.run(service.get_previous_program_document(TENANT, MAILBOX_SCOPE)) == stored_v1


def test_put_org_program_by_the_owner(tmp_path) -> None:
    _, service, _ = _service(tmp_path)
    result = _put(service, ORG_TEXT, scope="org")
    assert result["applied"] is True
    assert result["scope"] == "org"
    assert result["created"] == ["org classify", "org junk"]
    assert [step["id"] for step in _get(service, scope="org")["steps"]] == ["org-classify", "org-junk"]
    # The mailbox program is a separate document.
    assert _get(service)["step_count"] == 0


def test_mailbox_program_may_read_org_tags_but_not_redeclare_them(tmp_path) -> None:
    _, service, _ = _service(tmp_path)
    _put(service, ORG_TEXT, scope="org")
    reads = "# Mailbox program\n\n## my junk\n```yaml\nwhen: { tag: junk }\ndo: [label: junk]\n```\n"
    assert _put(service, reads)["applied"] is True
    redeclares = (
        "# Mailbox program\n\n## mine\n```yaml\ndo:\n"
        "  - classify: { name: mine, classes: { junk: 'again' } }\n```\n"
    )
    result = _put(service, redeclares, remove_steps=["my junk"])
    assert result["applied"] is False
    assert result["errors"] == [
        "line 3: 'mine' declares tag 'junk', which the organization program already declares (in 'org classify'); "
        "use that tag as it is, or pick another name."
    ]


# ---------------------------------------------------------------------------
# upsert_program_step / remove_program_step
# ---------------------------------------------------------------------------


def _upsert(service, name, step, **kwargs):
    return asyncio.run(
        service.upsert_program_step(TENANT, name=name, step=step, actor="test", actor_user_id=ACTOR, **kwargs)
    )


def _remove(service, name, **kwargs):
    return asyncio.run(service.remove_program_step(TENANT, name=name, actor="test", actor_user_id=ACTOR, **kwargs))


def test_upsert_adds_a_new_step_at_the_end(tmp_path) -> None:
    _, service, _ = _service(tmp_path)
    _put(service, MAILBOX_V1)
    result = _upsert(service, "newsletters", "when: { tag: newsletter }\ndo: [move: Archive]\n")
    assert result["applied"] is True
    assert result["created"] == ["newsletters"]
    assert result["updated"] == [] and result["deleted"] == []
    # The result shows the step exactly as the program now holds it.
    assert result["step"].startswith("## newsletters\n\n```yaml\nwhen:\n  tag: newsletter\ndo:\n  - move: Archive\n")
    assert _step_ids(_get(service)) == [*V1_IDS, "newsletters"]


def test_upsert_takes_the_step_as_a_mapping(tmp_path) -> None:
    _, service, _ = _service(tmp_path)
    result = _upsert(
        service, "Blocked senders",
        {"when": {"sender": ["*@spam.example"]}, "do": [{"move": "Junk Email"}, {"set": {"assistant": "off"}}, "stop"]},
    )
    assert result["applied"] is True
    step = {s["id"]: s for s in _get(service)["steps"]}["blocked-senders"]
    assert step["do"] == [{"move": "Junk Email"}, {"set": {"assistant": "off"}}, "stop"]


def test_upsert_places_a_new_step_after_or_before_a_neighbour(tmp_path) -> None:
    _, service, _ = _service(tmp_path)
    _put(service, MAILBOX_V1)
    after = _upsert(service, "newsletters", {"when": {"tag": "newsletter"}, "do": [{"move": "Archive"}]},
                    after="classify inbound")
    assert after["applied"] is True
    assert _step_ids(_get(service)) == ["blocked-senders", "old-notice", "classify-inbound", "newsletters", "quotes"]

    before = _upsert(service, "vip", "when: { sender_domain: acme.com }\ndo: [label: vip]\n", before="old-notice")
    assert before["applied"] is True
    assert _step_ids(_get(service)) == [
        "blocked-senders", "vip", "old-notice", "classify-inbound", "newsletters", "quotes",
    ]


def test_upsert_moves_an_existing_step_when_given_a_neighbour(tmp_path) -> None:
    _, service, _ = _service(tmp_path)
    _put(service, MAILBOX_V1)
    body = "when: { sender: ['*@spammy.example'] }\ndo: [move: Archive, stop]\n"
    moved = _upsert(service, "blocked senders", body, after="classify inbound")
    assert moved["applied"] is True
    assert moved["reordered"] is True
    assert moved["changes"] == {"blocked senders": ["moved after 'classify inbound'"]}
    assert _step_ids(_get(service)) == ["old-notice", "classify-inbound", "blocked-senders", "quotes"]


def test_upsert_replaces_in_place_keeps_name_and_fire_count_and_reports_drops(tmp_path) -> None:
    runtime, service, _ = _service(tmp_path)
    _put(service, MAILBOX_V1)
    asyncio.run(runtime.rules_engine.increment_fire_count(TENANT, "quotes", by=3))
    assert {s["id"]: s["fire_count"] for s in _get(service)["steps"]}["quotes"] == 3

    # Matching ignores case; the step keeps its exact name.
    result = _upsert(service, "Quotes", "when: { tag: rfq }\ndo:\n  - label: [quote]\n  - set: { skills: [freight-quoting] }\n")
    assert result["applied"] is True
    assert result["created"] == [] and result["deleted"] == []
    assert result["updated"] == ["quotes"]
    assert result["reordered"] is False
    # What changed is spelled out, including what was dropped.
    assert result["changes"] == {
        "quotes": ["do.label added: [quote]", "do.set.approval removed (was required)"]
    }

    document = _get(service)
    assert _step_ids(document) == V1_IDS  # same position
    quotes = {s["id"]: s for s in document["steps"]}["quotes"]
    assert quotes["name"] == "quotes"
    assert quotes["do"] == [{"label": ["quote"]}, {"set": {"skills": ["freight-quoting"]}}]
    assert quotes["fire_count"] == 3


def test_upsert_dry_run_previews_without_writing(tmp_path) -> None:
    _, service, _ = _service(tmp_path)
    _put(service, MAILBOX_V1)
    result = _upsert(service, "newsletters", "when: { tag: newsletter }\ndo: [move: Archive]\n", dry_run=True)
    assert result["applied"] is False and result["dry_run"] is True
    assert result["created"] == ["newsletters"]
    assert _step_ids(_get(service)) == V1_IDS


def test_upsert_refuses_a_step_that_breaks_the_order(tmp_path) -> None:
    _, service, _ = _service(tmp_path)
    _put(service, MAILBOX_V1)
    before = _get(service)["text"]
    # Reading 'rfq' above the classifier that declares it.
    result = _upsert(service, "early quotes", "when: { tag: rfq }\ndo: [label: q]\n", before="classify inbound")
    assert result["applied"] is False
    assert len(result["errors"]) == 1
    assert "'early quotes' reads tag 'rfq' before any step declares it" in result["errors"][0]
    assert "move 'early quotes' below it (program.upsert_step with after: 'classify inbound')" in result["errors"][0]
    assert _get(service)["text"] == before


def test_upsert_reports_bad_input(tmp_path) -> None:
    _, service, _ = _service(tmp_path)
    _put(service, MAILBOX_V1)
    before = _get(service)["text"]
    missing_anchor = _upsert(service, "x", "do: [label: x]\n", after="nope")
    assert missing_anchor == {
        "applied": False,
        "errors": [
            "no step called 'nope' to place 'x' next to. Steps: 'blocked senders', 'old notice', "
            "'classify inbound', 'quotes'"
        ],
    }

    bad_yaml = _upsert(service, "x", "do: [label: x\n")
    assert bad_yaml["applied"] is False
    assert bad_yaml["errors"][0].startswith("step yaml is not valid:")

    unquoted_glob = _upsert(service, "x", "when: { sender: *@spam.example }\ndo: [stop]\n")
    assert unquoted_glob["errors"][0].endswith("Quote values that start with *, e.g. sender: '*@example.com'.")

    bad_step = _upsert(service, "x", "when: { sender: a }\n")  # no do
    assert bad_step == {"applied": False, "errors": ["'x': a step needs a 'do' list with at least one action"]}

    unknown_key = _upsert(service, "x", {"do": [{"label": "x"}], "priority": 5})
    assert unknown_key["applied"] is False
    assert unknown_key["errors"][0].startswith("'x': unknown key 'priority'.")

    unknown_condition = _upsert(service, "x", {"when": {"senders": "a@b.c"}, "do": ["stop"]})
    assert unknown_condition["errors"][0].startswith("'x': unknown condition 'senders' in when. Did you mean 'sender'?")
    assert _get(service)["text"] == before


def test_remove_step_deletes_one_step_by_name(tmp_path) -> None:
    _, service, _ = _service(tmp_path)
    _put(service, MAILBOX_V1)
    result = _remove(service, "Old Notice")
    assert result["applied"] is True
    assert result["deleted"] == ["old notice"]
    assert _step_ids(_get(service)) == ["blocked-senders", "classify-inbound", "quotes"]
    missing = _remove(service, "old notice")
    assert missing["applied"] is False
    assert missing["errors"][0].startswith("no step called 'old notice' in mailbox:mailbox_a.")


def test_remove_step_refuses_to_orphan_a_dependent_step(tmp_path) -> None:
    _, service, _ = _service(tmp_path)
    _put(service, MAILBOX_V1)
    result = _remove(service, "classify inbound")
    assert result["applied"] is False
    assert result["errors"][0].startswith("line ")
    assert "'quotes' reads tag 'rfq', which no classify step above it declares." in result["errors"][0]
    assert _step_ids(_get(service)) == V1_IDS


# ---------------------------------------------------------------------------
# explain
# ---------------------------------------------------------------------------

EXPLAIN_MAILBOX = MAILBOX_V1 + """
## vip
```yaml
when: { sender_domain: acme.com }
unless: [{ subject: unsubscribe }]
do: [label: vip]
```
"""
NOT_REACHED = "not reached (an earlier step stopped this program)"


def _explain(service, **kwargs):
    return asyncio.run(service.explain_program(TENANT, actor_user_id=ACTOR, **kwargs))


def _statuses(explanation) -> dict[str, str]:
    return {entry["step"]: entry["status"] for entry in explanation["trace"]}


def test_explain_with_a_context_reports_ran_stopped_and_not_reached(tmp_path) -> None:
    _, service, _ = _service(tmp_path)
    _put(service, ORG_TEXT, scope="org")
    _put(service, EXPLAIN_MAILBOX)

    explanation = _explain(service, context={"sender": "bot@spammy.example", "subject": "buy now", "tags": ["rfq"]})
    assert explanation["message"]["sender"] == "bot@spammy.example"
    assert "message_text" not in explanation["message"]
    # Org program first, then the mailbox program.
    assert [entry["step"] for entry in explanation["trace"]] == [
        "org classify", "org junk", "blocked senders", "old notice", "classify inbound", "quotes", "vip",
    ]
    assert _statuses(explanation) == {
        "org classify": "ran",
        "org junk": "skipped",
        "blocked senders": "ran, then stopped this program",
        "old notice": NOT_REACHED,
        "classify inbound": NOT_REACHED,
        "quotes": NOT_REACHED,
        "vip": NOT_REACHED,
    }
    by_step = {entry["step"]: entry for entry in explanation["trace"]}
    assert by_step["org classify"]["program"] == "organization"
    assert by_step["blocked senders"]["program"] == "mailbox"
    assert by_step["org junk"]["why"] == "tag did not match (rfq)"
    assert by_step["blocked senders"]["why"] == "sender matched (bot@spammy.example)"
    assert by_step["old notice"]["why"] == "program stopped at 'blocked senders'"
    # The result speaks program words, not engine fields.
    assert explanation["outcome"] == [{"move": "Archive"}, "stop"]
    assert explanation["final_folder"] == "Archive"
    assert explanation["model_calls"] == ["org classify (organization program)"]
    assert explanation["stopped_at"] == ["blocked senders (mailbox program)"]


def test_explain_reports_skipped_by_unless_and_classifier_not_rerun(tmp_path) -> None:
    _, service, _ = _service(tmp_path)
    _put(service, ORG_TEXT, scope="org")
    _put(service, EXPLAIN_MAILBOX)

    explanation = _explain(
        service, context={"sender": "buyer@acme.com", "subject": "please unsubscribe me", "tags": ["rfq"]}
    )
    assert _statuses(explanation) == {
        "org classify": "ran",
        "org junk": "skipped",
        "blocked senders": "skipped",
        "old notice": "skipped",
        "classify inbound": "ran",
        "quotes": "ran",
        "vip": "skipped (an unless condition held)",
    }
    by_step = {entry["step"]: entry for entry in explanation["trace"]}
    # Explain is a replay: the inline classifier is not called, the message's tags are used.
    assert by_step["classify inbound"]["why"] == "always; classify 'triage' not re-run; the message's tags from arrival: rfq"
    assert by_step["quotes"]["why"] == "tag matched (rfq)"
    assert explanation["stopped_at"] == []
    assert explanation["outcome"] == [{"set": {"approval": "required", "skills": ["freight-quoting"]}}]
    assert explanation["model_calls"] == [
        "org classify (organization program)", "classify inbound (mailbox program)",
    ]


def test_explain_defaults_to_the_conversations_latest_message(tmp_path) -> None:
    _, service, conversation_id = _service(tmp_path)
    _put(service, EXPLAIN_MAILBOX)
    explanation = _explain(service, conversation_id=conversation_id)
    assert explanation["message"]["sender"] == "client@example.com"
    assert explanation["message"]["subject"] == "Need expense review"
    assert explanation["message"]["folder"] == "INBOX"
    assert _statuses(explanation)["blocked senders"] == "skipped"
    assert _statuses(explanation)["classify inbound"] == "ran"

    by_handle = _explain(service, message_id="root@example.com", conversation_id=conversation_id)
    assert by_handle["message"]["sender"] == "client@example.com"


def test_explain_needs_something_to_explain(tmp_path) -> None:
    _, service, conversation_id = _service(tmp_path)
    with pytest.raises(ToolValidationError, match="explain needs a message_id, a conversation_id, or a context"):
        _explain(service)
    with pytest.raises(ToolValidationError, match="no message 'nope'"):
        _explain(service, message_id="nope", conversation_id=conversation_id)


# ---------------------------------------------------------------------------
# The program.* tools through the registry
# ---------------------------------------------------------------------------


def _activate_program_skill(runtime, conversation_id: str) -> None:
    asyncio.run(
        runtime.setup_service.activate_skill(TENANT, conversation_id, "builtin.automation_rules", actor="test")
    )


def _invoke(runtime, conversation_id: str, name: str, args: dict):
    return asyncio.run(runtime.tool_registry.invoke_tool(conversation_id, "run_program", name, args))


def test_program_tools_are_skill_gated(tmp_path) -> None:
    runtime, _, conversation_id = _service(tmp_path)
    # Until the Automation Program skill is active the tool is not in the conversation's set.
    with pytest.raises(ToolUnavailableError, match="program.get is not enabled for conversation"):
        _invoke(runtime, conversation_id, "program.get", {})
    _activate_program_skill(runtime, conversation_id)
    after = _invoke(runtime, conversation_id, "program.get", {})
    assert after.status == ToolInvocationStatus.COMPLETED


def test_program_get_returns_the_document_not_the_ui_model(tmp_path) -> None:
    runtime, _, conversation_id = _service(tmp_path)
    _activate_program_skill(runtime, conversation_id)
    fetched = _invoke(runtime, conversation_id, "program.get", {})
    assert set(fetched.result.data) == {"scope", "title", "can_edit", "text", "errors", "warnings", "programs"}


def test_program_get_put_upsert_remove_and_explain_tools(tmp_path) -> None:
    runtime, _, conversation_id = _service(tmp_path)
    _activate_program_skill(runtime, conversation_id)

    fetched = _invoke(runtime, conversation_id, "program.get", {})
    assert fetched.status == ToolInvocationStatus.COMPLETED
    assert fetched.result.data["scope"] == "mailbox:mailbox_a"

    put = invoke_with_approval(runtime, conversation_id, "run_program", "program.put", {"text": MAILBOX_V1})
    assert put.status == ToolInvocationStatus.COMPLETED
    assert put.result.data["applied"] is True
    assert put.result.data["created"] == V1_NAMES

    upserted = invoke_with_approval(
        runtime, conversation_id, "run_program", "program.upsert_step",
        {"name": "newsletters", "step": {"when": {"tag": "newsletter"}, "do": [{"move": "Archive"}]},
         "after": "classify inbound"},
    )
    assert upserted.status == ToolInvocationStatus.COMPLETED
    assert upserted.result.data["applied"] is True
    assert upserted.result.data["created"] == ["newsletters"]
    text = _invoke(runtime, conversation_id, "program.get", {}).result.data["text"]
    assert text.index("## classify inbound") < text.index("## newsletters") < text.index("## quotes")

    removed = invoke_with_approval(
        runtime, conversation_id, "run_program", "program.remove_step", {"name": "old notice"}
    )
    assert removed.result.data["applied"] is True
    assert removed.result.data["deleted"] == ["old notice"]

    explained = _invoke(
        runtime, conversation_id, "program.explain",
        {"context": {"sender": "bot@spammy.example", "subject": "buy now"}},
    )
    assert explained.status == ToolInvocationStatus.COMPLETED
    assert _statuses(explained.result.data)["blocked senders"] == "ran, then stopped this program"
    assert _statuses(explained.result.data)["quotes"] == NOT_REACHED

    # Omitting message/context explains the latest message of the current conversation.
    latest = _invoke(runtime, conversation_id, "program.explain", {})
    assert latest.status == ToolInvocationStatus.COMPLETED
    assert latest.result.data["message"]["sender"] == "client@example.com"


def test_program_put_tool_dry_run_and_refusal(tmp_path) -> None:
    runtime, service, conversation_id = _service(tmp_path)
    _activate_program_skill(runtime, conversation_id)

    preview = invoke_with_approval(
        runtime, conversation_id, "run_program", "program.put", {"text": MAILBOX_V1, "dry_run": True}
    )
    assert preview.status == ToolInvocationStatus.COMPLETED
    assert preview.result.data["applied"] is False
    assert preview.result.data["dry_run"] is True
    assert preview.result.data["created"] == V1_NAMES
    assert _get(service)["step_count"] == 0

    refused = invoke_with_approval(runtime, conversation_id, "run_program", "program.put", {"text": BAD_ORDER})
    assert refused.status == ToolInvocationStatus.COMPLETED
    assert refused.result.data["applied"] is False
    assert refused.result.data["errors"][0].startswith("line 3: 'quotes' reads tag 'rfq' before any step declares it.")
    assert _get(service)["step_count"] == 0

    missing_text = _invoke(runtime, conversation_id, "program.put", {})
    assert missing_text.status != ToolInvocationStatus.COMPLETED


def test_program_tools_reach_the_org_program_by_scope(tmp_path) -> None:
    runtime, service, conversation_id = _service(tmp_path)
    _activate_program_skill(runtime, conversation_id)
    put = invoke_with_approval(
        runtime, conversation_id, "run_program", "program.put", {"text": ORG_TEXT, "scope": "org"}
    )
    assert put.status == ToolInvocationStatus.COMPLETED
    assert put.result.data["applied"] is True
    assert put.result.data["scope"] == "org"

    org = _invoke(runtime, conversation_id, "program.get", {"scope": "org"})
    assert org.result.data["scope"] == "org"
    assert "## org classify" in org.result.data["text"] and "## org junk" in org.result.data["text"]
    assert _get(service)["step_count"] == 0

    # The org program's tags are visible to the mailbox program, org steps run first.
    reads = "# Mailbox program\n\n## my junk\n```yaml\nwhen: { tag: junk }\ndo: [label: junk]\n```\n"
    assert invoke_with_approval(runtime, conversation_id, "run_program", "program.put", {"text": reads}).result.data["applied"] is True
    explained = _invoke(runtime, conversation_id, "program.explain", {"context": {"sender": "a@b.c", "tags": ["junk"]}})
    assert [entry["step"] for entry in explained.result.data["trace"]] == ["org classify", "org junk", "my junk"]
    assert _statuses(explained.result.data) == {
        "org classify": "ran",
        "org junk": "ran, then stopped this program",
        # The org program's stop does not stop the mailbox program.
        "my junk": "ran",
    }


def test_program_get_reaches_the_model_as_a_readable_document(tmp_path) -> None:
    """The program is a readable document, but program.get handed the model a JSON object whose
    `text` showed every newline as an escape, headed by a 5 KB reference the skill already has."""
    from automailic.tool_framework import _document_for_model

    runtime, _, conversation_id = _service(tmp_path)
    _activate_program_skill(runtime, conversation_id)
    assert invoke_with_approval(runtime, conversation_id, "run_program", "program.put", {"text": MAILBOX_V1}).status == ToolInvocationStatus.COMPLETED

    plain = _invoke(runtime, conversation_id, "program.get", {}).result.data
    assert "HOW AUTOMATION RUNS" not in plain["text"] and "## classify inbound" in plain["text"]
    full = _invoke(runtime, conversation_id, "program.get", {"reference": True}).result.data
    assert "HOW AUTOMATION RUNS" in full["text"]

    shown = _document_for_model(plain)
    assert shown.startswith("scope: mailbox:mailbox_a\n") and "errors: none" in shown
    assert shown.endswith(plain["text"]) and "\\n" not in shown


def test_admin_mode_raises_the_output_budget_per_request(tmp_path) -> None:
    """Admin mode gets 128k output tokens (with a timeout, which the Anthropic SDK needs for a
    non-streaming request that large); otherwise the default. Checked before every request,
    because admin.enter turns it on partway through a run."""
    import dataclasses as _dc

    from automailic.agent_runtime.model_runners import (
        ADMIN_MAX_TOKENS,
        DEFAULT_AGENT_MAX_TOKENS,
        _OutputBudget,
    )

    runtime, _, conversation_id = _service(tmp_path)
    budget = _OutputBudget(runtime.tool_registry._persistence, TENANT, conversation_id)

    @_dc.dataclass
    class _Request:
        model_settings: dict | None = None

    asyncio.run(runtime.setup_service.exit_admin_mode(TENANT, conversation_id, actor="test"))
    before = asyncio.run(budget.before_model_request(None, _Request({})))
    assert before.model_settings["max_tokens"] == DEFAULT_AGENT_MAX_TOKENS and "timeout" not in before.model_settings
    asyncio.run(runtime.setup_service.enter_admin_mode(TENANT, conversation_id, actor="test", reason="test"))
    during = asyncio.run(budget.before_model_request(None, _Request({})))
    assert during.model_settings["max_tokens"] == ADMIN_MAX_TOKENS and during.model_settings["timeout"] > 600

"""The agent contract for automation programs (docs/automation-program.md §9).

What an agent reads in a program is what happens to mail, and the language refuses
what it cannot honour at the moment it is written, not when the first message arrives:

- every word the reference teaches is one the parser accepts;
- YAML's traps (bare `on`/`off`, 17:30 as base-60) mean what the author wrote;
- legacy spellings in stored programs load, and come back in current words;
- facts follow actions: a step below a `move` sees the new folder, in the next program too;
- a `move` happens when the message arrives, whether or not the assistant ever runs;
- `folder:` is judged against folder NAMES, even where the provider reports ids;
- `approval: required` holds actions that change something, never reads;
- a step's name is its identity.
"""

from __future__ import annotations

import asyncio
import re

import pytest

from automailic.conversation_manager import ConversationManager
from automailic.domain import AutomationMode, Mailbox, RuleScope, Tenant, User
from automailic.email import RawMessage, folder_name_of
from automailic.persistence import SQLitePersistenceDriver, ensure_async_persistence
from automailic.program import LANGUAGE_REFERENCE, parse_program, render_program
from automailic.program.model import ACTION_KEYS, ADVANCED_SET_KEYS, SET_KEYS
from automailic.program.parse import CONDITION_KEYS
from automailic.rules import (
    AutomationStartPolicy,
    RuleDefinition,
    RuleEffects,
    RuleEvaluationContext,
    RuleMatchConditions,
    RulesEngine,
    evaluate_rule_set,
)
from automailic.tool_framework import ToolInvocationStatus

from tests.support_setup_runtime import seed_setup_runtime

TENANT = "tenant_a"
ORG = RuleScope.global_()
MAILBOX = RuleScope.mailbox("mailbox_a")


def _doc(*steps: tuple[str, str]) -> str:
    return "\n".join(f"## {name}\n```yaml\n{body}```\n" for name, body in steps)


def _parse(text: str, scope: RuleScope = ORG, *, strict: bool = True):
    return parse_program(text, tenant_id=TENANT, scope=scope, strict=strict)


def _section(title: str, following: str) -> str:
    """The body of one reference section (sections start at the beginning of a line)."""
    return LANGUAGE_REFERENCE.split(f"\n{title}", 1)[1].split(f"\n{following}", 1)[0]


# ---------------------------------------------------------------------------
# The reference and the parser agree
# ---------------------------------------------------------------------------


def test_every_condition_the_reference_teaches_is_one_the_parser_accepts() -> None:
    taught = set(re.findall(r"\b([a-z_]+):", _section("CONDITIONS", "ACTIONS"))) - {"between", "gte"}
    assert taught and taught <= set(CONDITION_KEYS), taught - set(CONDITION_KEYS)


def test_every_action_and_setting_is_in_the_reference() -> None:
    actions = _section("ACTIONS", "SETTINGS")
    for verb in ACTION_KEYS:
        assert f"- {verb}" in actions, verb
    settings = _section("SETTINGS", "THE ORDERING LAW")
    for key in SET_KEYS:
        assert f"{key}:" in settings, key
    taught = set(re.findall(r"\b([a-z_]+):", settings)) - {"set"}  # the heading says "under set:"
    assert taught <= set(SET_KEYS) | set(ADVANCED_SET_KEYS), taught


# ---------------------------------------------------------------------------
# Writing mistakes are refused at write time, with the fix
# ---------------------------------------------------------------------------


def test_bare_yaml_booleans_and_clock_times_mean_what_the_author_wrote() -> None:
    text = _doc(
        ("evenings", "when:\n  time_of_day: {between: [17:30, 23:00]}\n  day_of_week: [sat, sunday]\ndo:\n  - set: {assistant: on}\n"),
        ("quiet", "do:\n  - set: {assistant: off}\n"),
    )
    result = _parse(text)
    assert result.errors == []
    evenings, quiet = result.program.steps
    assert evenings.match.time_of_day.between == ("17:30", "23:00")
    assert evenings.effects.initialization_policy is AutomationStartPolicy.MESSAGE_RECEIVED
    assert quiet.effects.stop_automation is True


def test_bad_day_names_fail_when_written_not_when_mail_arrives() -> None:
    result = _parse(_doc(("weekend", "when: {day_of_week: [Sa]}\ndo: [stop]\n")))
    assert len(result.errors) == 1
    assert "day_of_week takes day names like 'sat' or 'saturday' (got 'Sa')" in result.errors[0]


def test_an_unquoted_glob_gets_a_quoting_hint() -> None:
    result = _parse(_doc(("block", "when:\n  sender: *@spam.example\ndo: [stop]\n")))
    assert result.errors[0].endswith("Quote values that start with *, e.g. sender: '*@example.com'.")


def test_unknown_words_are_answered_with_the_right_ones() -> None:
    result = _parse(_doc(("a", "when: {senders: a@b.c}\ndo: [stop]\n"), ("b", "do:\n  - set: {skill_list: [x]}\n")))
    assert "unknown condition 'senders' in when. Did you mean 'sender'?" in result.errors[0]
    assert "unknown setting 'skill_list'" in result.errors[1]
    assert "Settings: assistant, replies, approval, skills, tools" in result.errors[1]


@pytest.mark.parametrize(
    ("body", "hint"),
    [
        ("do:\n  - set: {priority: high}\n", "there is no priority: steps run in the order they are written"),
        ("do:\n  - set: {prompt: 'Be brief'}\n", "use `instructions: '...'` for text"),
        ("do:\n  - set: {automation: automated}\n", "use `assistant:` for when the assistant starts"),
        ("do:\n  - set: {prompt_overlay: 'Be brief'}\n", "use `instructions:`"),
        ("when: {intent: quote}\ndo: [stop]\n", "nothing sets 'intent'"),
    ],
)
def test_dead_and_legacy_words_are_refused_with_their_replacement(body: str, hint: str) -> None:
    result = _parse(_doc(("s", body)))
    assert len(result.errors) == 1
    assert hint in result.errors[0]


LEGACY = """## Blocked senders
```yaml
id: block-1725fd1d8f4d
when:
  sender: [a@spam.example]
do:
- move: Junk Email
- set:
    automation: 'off'
tags:
- blocklist
```
"""


def test_legacy_stored_text_loads_and_comes_back_in_current_words() -> None:
    legacy = _parse(LEGACY, MAILBOX, strict=False)
    assert legacy.errors == []
    step = legacy.program.steps[0]
    assert step.id == "blocked-senders"  # the name is the identity; the old id is gone
    assert step.effects.stop_automation is True
    assert step.tags == ["blocklist"]
    rendered = render_program(legacy.program, include_header=False)
    assert "id:" not in rendered and "tags:" not in rendered and "automation" not in rendered
    assert re.search(r"assistant: '?off'?", rendered) and "meta: [blocklist]" in rendered
    # The rewrite is valid in the strict, agent-facing language...
    assert _parse(rendered, MAILBOX).errors == []
    # ...while an agent writing the legacy words today is told what to write instead.
    assert "remove 'id:'" in _parse(LEGACY, MAILBOX).errors[0]


# ---------------------------------------------------------------------------
# Facts follow the actions
# ---------------------------------------------------------------------------

FACTS = _doc(
    ("junk", "when: {sender: 'x@spam.example'}\ndo: [move: Junk Email]\n"),
    ("inbox only", "when: {folder: Inbox}\ndo: [label: [sorted]]\n"),
    ("sorted mail", "when: {label: sorted}\ndo:\n  - set: {replies: draft}\n"),
)


def test_steps_below_a_move_or_label_see_the_new_folder_and_labels() -> None:
    steps = _parse(FACTS).program.steps
    spam = evaluate_rule_set(RuleEvaluationContext(tenant_id=TENANT, sender="x@spam.example", folder="Inbox"), steps)
    assert [entry.rule_name for entry in spam.trace if entry.matched] == ["junk"]
    assert spam.trace[1].reasons == ["folder did not match (Junk Email)"]
    assert spam.final_folder == "Junk Email"

    ham = evaluate_rule_set(RuleEvaluationContext(tenant_id=TENANT, sender="ann@ok.example", folder="Inbox"), steps)
    assert [entry.rule_name for entry in ham.trace if entry.matched] == ["inbox only", "sorted mail"]
    assert ham.final_labels == ["sorted"]
    assert ham.merged_effects.automation_mode is AutomationMode.ASSISTED


def _engine(tmp_path) -> RulesEngine:
    driver = SQLitePersistenceDriver(tmp_path / "rules.db")
    driver.upsert_tenant(Tenant(id=TENANT, name="Tenant A"))
    return RulesEngine(ensure_async_persistence(driver))


def test_the_mailbox_program_sees_where_the_org_program_moved_the_message(tmp_path) -> None:
    engine = _engine(tmp_path)
    asyncio.run(engine.put_program_text(TENANT, ORG, _doc(("org junk", "when: {sender: 'x@spam.example'}\ndo: [move: Junk Email]\n"))))
    asyncio.run(engine.put_program_text(TENANT, MAILBOX, _doc(("my inbox", "when: {folder: Inbox}\ndo: [label: [mine]]\n"))))
    context = RuleEvaluationContext(tenant_id=TENANT, mailbox_id="mailbox_a", sender="x@spam.example", folder="Inbox")
    result = asyncio.run(engine.evaluate_rules(context))
    mine = next(entry for entry in result.trace if entry.rule_name == "my inbox")
    assert mine.matched is False
    assert mine.reasons == ["folder did not match (Junk Email)"]
    assert result.final_folder == "Junk Email"


# ---------------------------------------------------------------------------
# A move happens as the message arrives
# ---------------------------------------------------------------------------


def _ingest_setup(tmp_path, mailbox_program: str, *, router_fails: bool = False):
    driver = SQLitePersistenceDriver(tmp_path / "conversation.db")
    driver.upsert_tenant(Tenant(id=TENANT, name="Tenant A"))
    driver.upsert_user(User(id="user_a", tenant_id=TENANT, email="user_a@example.com"))
    driver.upsert_mailbox(Mailbox(id="mailbox_a", tenant_id=TENANT, user_id="user_a", provider="imap", address="user_a@example.com"))
    async_driver = ensure_async_persistence(driver)
    rules = RulesEngine(async_driver)
    asyncio.run(rules.put_program_text(TENANT, MAILBOX, mailbox_program))
    manager = ConversationManager(async_driver, rules_engine=rules)
    moves: list[tuple[str, str, str, str]] = []

    async def route(tenant_id: str, mailbox_id: str, provider_message_id: str, folder: str) -> None:
        if router_fails:
            raise RuntimeError("provider unavailable")
        moves.append((tenant_id, mailbox_id, provider_message_id, folder))

    manager.set_router(route)
    return driver, manager, moves


def _raw(message_id: str, *, sender: str = "alice@example.com", folders=("Inbox",), metadata=None) -> RawMessage:
    return RawMessage(
        provider_message_id=f"provider-{message_id}",
        message_id=message_id,
        raw_headers={
            "Message-ID": f"<{message_id}>",
            "From": f"Sender <{sender}>",
            "To": "User <user_a@example.com>",
            "Subject": "Hello",
            "Date": "Sat, 31 May 2026 12:00:00 +0000",
        },
        text_body="Hello there",
        folders=list(folders),
        provider_metadata=dict(metadata or {}),
    )


JUNK = _doc(("junk", "when: {sender: 'alice@example.com'}\ndo:\n  - move: Junk Email\n  - set: {assistant: off}\n  - stop\n"))


def test_a_move_happens_on_arrival_even_when_the_assistant_never_runs(tmp_path) -> None:
    driver, manager, moves = _ingest_setup(tmp_path, JUNK)
    result = asyncio.run(manager.ingest_message("mailbox_a", _raw("m1@example.com")))
    assert moves == [(TENANT, "mailbox_a", "provider-m1@example.com", "Junk Email")]
    conversation = driver.get_conversation(TENANT, result.conversation_id)
    assert conversation.non_actionable is True  # the assistant is off for this thread...
    # ...and the agent run's routing fallback knows the move is already done.
    assert conversation.metadata["applied_routing"] == ["route:m1@example.com:move_to_folder"]
    assert driver.get_message(TENANT, "m1@example.com").metadata["folder"] == "Junk Email"


def test_no_move_for_backfill_or_mail_already_in_place(tmp_path) -> None:
    _, manager, moves = _ingest_setup(tmp_path, JUNK)
    asyncio.run(manager.ingest_message("mailbox_a", _raw("old@example.com"), backfill=True))
    asyncio.run(manager.ingest_message("mailbox_a", _raw("there@example.com", folders=("Junk Email",))))
    assert moves == []


def test_a_provider_failure_leaves_the_move_to_the_next_agent_run(tmp_path) -> None:
    driver, manager, moves = _ingest_setup(tmp_path, JUNK, router_fails=True)
    result = asyncio.run(manager.ingest_message("mailbox_a", _raw("m2@example.com")))
    conversation = driver.get_conversation(TENANT, result.conversation_id)
    assert "applied_routing" not in conversation.metadata
    assert conversation.metadata["routing"]["folder"] == "Junk Email"


def test_folder_conditions_use_the_folder_name_when_the_provider_reports_an_id(tmp_path) -> None:
    graph_like = _raw("m3@example.com", folders=("AAMkADk0ZmEyOWIzLTRmYjYtNGUwYS1hNTU2LTA3OA==",), metadata={"folder_name": "Inbox"})
    assert folder_name_of(graph_like) == "Inbox"
    assert folder_name_of(_raw("m4@example.com", folders=("INBOX",))) == "INBOX"

    program = _doc(("inbox mail", "when: {folder: Inbox}\ndo: [label: [seen-in-inbox]]\n"))
    driver, manager, _ = _ingest_setup(tmp_path, program)
    result = asyncio.run(manager.ingest_message("mailbox_a", graph_like))
    conversation = driver.get_conversation(TENANT, result.conversation_id)
    assert "seen-in-inbox" in conversation.labels
    # The stored message says where it is by name, so replays judge `folder:` the same way.
    assert driver.get_message(TENANT, "m3@example.com").metadata["folder"] == "Inbox"


# ---------------------------------------------------------------------------
# Approval holds actions, not reads
# ---------------------------------------------------------------------------


def test_approval_required_holds_actions_that_change_something_but_never_reads(tmp_path) -> None:
    runtime, _, conversation_id = seed_setup_runtime(tmp_path)
    asyncio.run(runtime.rules_engine.put_program_text(TENANT, ORG, _doc(("careful", "do:\n  - set: {approval: required}\n"))))

    def invoke(name: str, args: dict):
        return asyncio.run(runtime.tool_registry.invoke_tool(conversation_id, "run_approval", name, args))

    read = invoke("email.list_folders", {})
    assert read.status != ToolInvocationStatus.PENDING_APPROVAL
    change = invoke("email.create_folder", {"name": "Quotes"})
    assert change.status == ToolInvocationStatus.PENDING_APPROVAL


# ---------------------------------------------------------------------------
# A step's name is its identity
# ---------------------------------------------------------------------------


def _watch(name: str) -> RuleDefinition:
    return RuleDefinition(
        id="ignored",
        tenant_id=TENANT,
        name=name,
        match=RuleMatchConditions(sender_domain="bank.example"),
        effects=RuleEffects(notify=[{"message": "Bank mail"}]),
    )


def test_create_rule_derives_the_id_from_the_name_and_can_pick_a_free_one(tmp_path) -> None:
    engine = _engine(tmp_path)
    first = asyncio.run(engine.create_rule(_watch("Watch: invoices")))
    assert first.id == "watch-invoices"
    with pytest.raises(ValueError, match="a step named 'Watch: invoices' already exists"):
        asyncio.run(engine.create_rule(_watch("Watch: invoices")))
    second = asyncio.run(engine.create_rule(_watch("Watch: invoices"), unique_name=True))
    assert (second.name, second.id) == ("Watch: invoices (2)", "watch-invoices-2")
    assert asyncio.run(engine.get_rule(TENANT, "watch: Invoices (2)")).id == "watch-invoices-2"


def test_the_engine_refuses_to_store_a_program_it_could_not_read_back(tmp_path) -> None:
    engine = _engine(tmp_path)
    # A step called "policies" would be read back as the policies section and vanish.
    with pytest.raises(ValueError):
        asyncio.run(engine.create_rule(_watch("policies")))
    assert asyncio.run(engine.list_rules(TENANT)) == []


def test_assistant_is_one_setting_and_a_later_step_replaces_it() -> None:
    """`assistant:` reads as one setting, so it behaves as one: the later step wins, in
    either direction, like every other `set:` value."""
    steps = _parse(_doc(
        ("quiet by default", "do:\n  - set: {assistant: off}\n"),
        ("but quotes start at once", "when: {subject: quote}\ndo:\n  - set: {assistant: on-arrival}\n"),
        ("except from this sender", "when: {sender: 'nope@x.example'}\ndo:\n  - set: {assistant: off}\n"),
    )).program.steps

    quote = evaluate_rule_set(RuleEvaluationContext(tenant_id=TENANT, sender="ann@ok.example", subject="quote please"), steps)
    assert quote.merged_effects.stop_automation is None
    assert quote.merged_effects.initialization_policy is AutomationStartPolicy.MESSAGE_RECEIVED

    other = evaluate_rule_set(RuleEvaluationContext(tenant_id=TENANT, sender="ann@ok.example", subject="hello"), steps)
    assert other.merged_effects.stop_automation is True

    blocked = evaluate_rule_set(RuleEvaluationContext(tenant_id=TENANT, sender="nope@x.example", subject="quote"), steps)
    assert blocked.merged_effects.stop_automation is True
    assert blocked.merged_effects.initialization_policy is None

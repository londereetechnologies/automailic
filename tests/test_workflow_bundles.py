"""Workflow bundles: a skill + automation-program steps proposed as ONE draft change-set,
switched on by ONE operator approval (``workflow.activate``), rolled back in one action.

``seed_setup_runtime`` gives tenant_a one mailbox (``mailbox_a``, ops@example.com, owned
by ``user_a`` who holds the owner roles) and one conversation on it, in admin mode. The
travel agency's integrations are registered as plain tools: a read-only resort search and
a side-effecting PDF renderer.
"""

from __future__ import annotations

import asyncio
import copy

import pytest

from automailic.domain import RuleScope
from automailic.events import EventType
from automailic.persistence.base import PersistenceNotFoundError
from automailic.setup.workflows import ChangeSetRejected, canonical_step_body
from automailic.tool_framework import ToolDefinition, ToolInvocationStatus, ToolSource

from tests.support_setup_runtime import grant_tool_approval, invoke_with_approval, seed_setup_runtime

TENANT = "tenant_a"
ACTOR = "user_a"
MAILBOX = RuleScope.mailbox("mailbox_a")

PRIOR_PROGRAM = """# Mailbox program: ops@example.com

## blocked senders
```yaml
description: Known spam senders go straight to the archive.
when: { sender: ['*@spammy.example'] }
do: [move: Archive, stop]
```
"""

QUOTE_WORKFLOW = {
    "name": "Quote requests",
    "summary": [
        "When a customer asks us to price or plan a trip, the assistant prices it with our resort tools.",
        "It builds 2-3 options, adds our planning fee and makes the PDF with our quote template.",
        "It attaches the brochure and drafts the reply to the customer.",
        "Every reply waits for your approval before it is sent.",
    ],
    "skill": {
        "id": "travel-quote",
        "name": "Travel quote",
        "description": "Price a trip request and reply with 2-3 options as a PDF quote.",
        "instructions": (
            "1. Read the request: destination, dates, travellers, budget.\n"
            "2. Price 2-3 options with pricing.search_resorts (prices only from its results).\n"
            "3. Add the planning fee of $150 per booking to each option.\n"
            "4. Render the quote with pdf.render_quote and attach it with the brochure.\n"
            "5. Reply with email.reply; never send without the user's approval."
        ),
        "activates": ["pricing.*", "pdf.render_quote"],
    },
    "steps": [
        {
            "name": "Spot quote requests",
            "step": {
                "description": "One model call on new threads: is this a request for a trip quote?",
                "when": {"thread_length": 1},
                "do": [
                    {
                        "classify": {
                            "name": "quote_request",
                            "classes": {
                                "quote_request": "A customer asking us to price or plan a new trip",
                                "other": "Anything else: bookings in progress, vendor notices, newsletters",
                            },
                        }
                    }
                ],
            },
        },
        {
            "name": "Quote workflow",
            "step": {
                "description": "Price it, build the options, make the PDF, draft the reply.",
                "when": {"tag": "quote_request"},
                "do": [{"set": {"skills": ["travel-quote"], "auto_approve_tools": ["pricing.*", "pdf.render_quote"]}}],
            },
        },
    ],
}


def _register_tool(runtime, name: str, *, side_effects: bool) -> None:
    asyncio.run(
        runtime.tool_registry.register_tool(
            ToolDefinition(
                id=name.replace(".", "_"),
                tenant_id=TENANT,
                name=name,
                description=f"{name} (test integration)",
                source=ToolSource.CUSTOM,
                side_effects=side_effects,
            ),
            executor=lambda args, context: {"ok": True},
            persist=True,
        )
    )


@pytest.fixture
def agency(tmp_path):
    """(runtime, conversation_id) with the agency's tools, a seeded mailbox program, and the
    Automate-a-Business-Workflow skill active on the conversation."""
    runtime, _, conversation_id = seed_setup_runtime(tmp_path)
    _register_tool(runtime, "pricing.search_resorts", side_effects=False)
    _register_tool(runtime, "pdf.render_quote", side_effects=True)
    service = runtime.setup_service
    asyncio.run(service.activate_skill(TENANT, conversation_id, "builtin.workflow_automation", actor="test"))
    put = asyncio.run(service.put_program_document(TENANT, PRIOR_PROGRAM, actor="test", actor_user_id=ACTOR))
    assert put["applied"] is True, put
    return runtime, conversation_id


def _invoke(runtime, conversation_id, tool: str, arguments: dict):
    outcome = asyncio.run(runtime.tool_registry.invoke_tool(conversation_id, "run_wf", tool, arguments))
    assert outcome.status == ToolInvocationStatus.COMPLETED, outcome.result
    return outcome.result.data


def _program_text(runtime) -> str | None:
    return asyncio.run(runtime.rules_engine.get_program_text(TENANT, MAILBOX))


def _prior(runtime) -> str:
    """The stored program text before any workflow (the engine stores the canonical rendering)."""
    text = _program_text(runtime)
    assert text is not None and "## blocked senders" in text
    return text


def _propose(runtime, conversation_id, payload=None) -> dict:
    return _invoke(runtime, conversation_id, "workflow.propose", copy.deepcopy(payload or QUOTE_WORKFLOW))


def _activate(runtime, conversation_id, change_set_id: str):
    outcome = invoke_with_approval(runtime, conversation_id, "run_wf", "workflow.activate", {"change_set_id": change_set_id})
    assert outcome.status == ToolInvocationStatus.COMPLETED, outcome.result
    return outcome.result.data


def _explain(runtime, conversation_id, **context) -> dict:
    return _invoke(runtime, conversation_id, "program.explain", {"context": context})


def _trace(explained: dict) -> dict[str, str]:
    return {entry["step"]: entry["status"] for entry in explained["trace"]}


def _settings(outcome: list) -> dict:
    merged: dict = {}
    for action in outcome:
        if isinstance(action, dict) and "set" in action:
            merged.update(action["set"])
    return merged


# ---------------------------------------------------------------------------
# propose
# ---------------------------------------------------------------------------


def test_workflow_tools_are_reached_through_the_workflow_automation_skill(agency) -> None:
    runtime, conversation_id = agency
    prior = _prior(runtime)
    names = {tool.name for tool in asyncio.run(runtime.tool_registry.get_tools_for_conversation(TENANT, conversation_id))}
    assert {
        "workflow.propose", "workflow.activate", "workflow.list", "workflow.get",
        "workflow.test", "workflow.pause", "workflow.resume", "workflow.rollback",
    } <= names
    assert runtime.tool_registry.get_tool(TENANT, "workflow.activate").default_requires_approval is True
    assert runtime.tool_registry.get_tool(TENANT, "workflow.rollback").default_requires_approval is True
    assert runtime.tool_registry.get_tool(TENANT, "workflow.propose").default_requires_approval is False
    assert runtime.tool_registry.get_tool(TENANT, "workflow.pause").default_requires_approval is False


def test_propose_surfaces_compiler_errors_and_stores_nothing(agency) -> None:
    runtime, conversation_id = agency
    prior = _prior(runtime)
    payload = copy.deepcopy(QUOTE_WORKFLOW)
    payload["steps"] = payload["steps"][1:]  # the tag is read, but no classifier declares it
    result = _propose(runtime, conversation_id, payload)
    assert result["proposed"] is False
    assert any(
        "'Quote workflow' reads tag 'quote_request', which no classify step above it declares" in error
        for error in result["errors"]
    ), result["errors"]
    assert _invoke(runtime, conversation_id, "workflow.list", {})["workflows"] == []
    assert asyncio.run(runtime.persistence.get_config(TENANT, "changeset.wf-quote-requests")) is None
    assert _program_text(runtime) == prior


def test_propose_refuses_a_skill_that_is_neither_registered_nor_in_the_bundle(agency) -> None:
    runtime, conversation_id = agency
    prior = _prior(runtime)
    payload = copy.deepcopy(QUOTE_WORKFLOW)
    payload["steps"][1]["step"]["do"][0]["set"]["skills"] = ["travel-quote", "no-such-skill"]
    result = _propose(runtime, conversation_id, payload)
    assert result["proposed"] is False
    assert any("loads skill 'no-such-skill', which does not exist" in error for error in result["errors"])


def test_propose_chains_a_new_classifier_and_the_step_reading_its_tag(agency) -> None:
    runtime, conversation_id = agency
    prior = _prior(runtime)
    result = _propose(runtime, conversation_id)
    assert result["proposed"] is True, result
    assert result["change_set_id"] == "wf-quote-requests"
    assert result["status"] == "draft"
    assert result["replies"] == "Each reply waits for your approval"
    steps = {step["name"]: step for step in result["compiled_steps"]}
    assert list(steps) == ["Spot quote requests", "Quote workflow"]
    assert all(step["change"] == "adds a new step" and step["scope"] == "mailbox:mailbox_a" for step in steps.values())
    workflow_text = steps["Quote workflow"]["text"]
    # reply_mode sugar (approve_each by default): start on arrival, replies are drafts.
    for words in ("skills: [travel-quote]", "assistant: on-arrival", "replies: draft", "auto_approve_tools: [pricing.*, pdf.render_quote]"):
        assert words in workflow_text, workflow_text
    # Proposing applies nothing: the program and the skill registry are untouched.
    assert _program_text(runtime) == prior
    with pytest.raises(PersistenceNotFoundError):
        asyncio.run(runtime.setup_service.get_skill(TENANT, "travel-quote"))
    listed = _invoke(runtime, conversation_id, "workflow.list", {})["workflows"]
    assert [(item["change_set_id"], item["status"]) for item in listed] == [("wf-quote-requests", "draft")]
    # The classifier keeps the author's class order through storage.
    detail = _invoke(runtime, conversation_id, "workflow.get", {"change_set_id": "wf-quote-requests"})
    spot = next(step for step in detail["steps"] if step["name"] == "Spot quote requests")
    assert spot["text"].index("quote_request: A customer") < spot["text"].index("other: ")


def test_reply_mode_sugar_and_old_spellings(agency) -> None:
    runtime, conversation_id = agency
    prior = _prior(runtime)
    automatic = copy.deepcopy(QUOTE_WORKFLOW)
    automatic["reply_mode"] = "automatic"
    text = {s["name"]: s["text"] for s in _propose(runtime, conversation_id, automatic)["compiled_steps"]}["Quote workflow"]
    assert "assistant: on-arrival" in text and "replies: send" in text

    # A step that already says when it starts keeps its own word.
    on_open = copy.deepcopy(QUOTE_WORKFLOW)
    on_open["steps"][1]["step"]["do"][0]["set"]["assistant"] = "on-open"
    text = {s["name"]: s["text"] for s in _propose(runtime, conversation_id, on_open)["compiled_steps"]}["Quote workflow"]
    assert "assistant: on-open" in text and "replies: draft" in text

    # Older spellings are written in the current words, with a note saying so.
    legacy = copy.deepcopy(QUOTE_WORKFLOW)
    legacy["steps"][1]["step"]["do"][0]["set"].update(
        {"initialization_policy": "message_received", "automation_mode": "assisted"}
    )
    result = _propose(runtime, conversation_id, legacy)
    text = {s["name"]: s["text"] for s in result["compiled_steps"]}["Quote workflow"]
    assert "assistant: on-arrival" in text and "replies: draft" in text
    assert "initialization_policy" not in text and "automation_mode" not in text
    assert any("set.initialization_policy is an old spelling" in warning for warning in result["warnings"])

    body, notes = canonical_step_body({"do": [{"set": {"assign_skill": ["a"], "skills": ["b"]}}]})
    assert body["do"] == [{"set": {"skills": ["a", "b"]}}] and len(notes) == 1


def test_workflow_policy_checks_on_the_trigger_step(agency) -> None:
    runtime, conversation_id = agency
    prior = _prior(runtime)
    payload = copy.deepcopy(QUOTE_WORKFLOW)
    payload["steps"][1]["step"]["do"][0]["set"]["auto_approve_tools"] = ["pricing.*", "email.*"]
    result = _propose(runtime, conversation_id, payload)
    assert result["proposed"] is False
    assert any("auto-approves email.compose, email.forward, email.reply, email.send_draft" in e for e in result["errors"])

    no_skill = copy.deepcopy(QUOTE_WORKFLOW)
    no_skill["steps"][1]["step"]["do"][0]["set"]["skills"] = []
    no_skill["steps"][1]["step"]["do"][0]["set"]["tools"] = ["pricing.*"]
    result = _propose(runtime, conversation_id, no_skill)
    assert result["proposed"] is False
    assert any("no step loads the workflow's skill" in error for error in result["errors"])

    # `assistant:` is later-wins, so an unguarded trigger would start on every email.
    unguarded = copy.deepcopy(QUOTE_WORKFLOW)
    del unguarded["steps"][1]["step"]["when"]
    result = _propose(runtime, conversation_id, unguarded)
    assert result["proposed"] is False
    assert any("'Quote workflow' loads the workflow's skill but has no `when:`" in e for e in result["errors"])


def test_workflow_test_dry_runs_the_draft_without_applying_it(agency) -> None:
    runtime, conversation_id = agency
    prior = _prior(runtime)
    change_set_id = _propose(runtime, conversation_id)["change_set_id"]
    matching = _invoke(
        runtime, conversation_id, "workflow.test",
        {"change_set_id": change_set_id, "context": {"sender": "ann@client.example", "subject": "Maldives in May?", "tags": ["quote_request"]}},
    )
    assert matching["workflow_runs"] is True
    assert matching["workflow_steps_ran"] == ["Spot quote requests", "Quote workflow"]
    assert _settings(matching["outcome"])["skills"] == ["travel-quote"]
    look_alike = _invoke(
        runtime, conversation_id, "workflow.test",
        {"change_set_id": change_set_id, "context": {"sender": "ann@client.example", "subject": "Re: my booking", "tags": ["other"]}},
    )
    assert look_alike["workflow_runs"] is False
    assert {entry["step"]: entry["status"] for entry in look_alike["trace"]}["Quote workflow"] == "skipped"
    assert _program_text(runtime) == prior


# ---------------------------------------------------------------------------
# activate (the go-live approval)
# ---------------------------------------------------------------------------


def test_activate_waits_for_approval_with_a_plain_language_card_then_goes_live(agency) -> None:
    runtime, conversation_id = agency
    prior = _prior(runtime)
    change_set_id = _propose(runtime, conversation_id)["change_set_id"]

    blocked = asyncio.run(
        runtime.tool_registry.invoke_tool(conversation_id, "run_wf", "workflow.activate", {"change_set_id": change_set_id})
    )
    assert blocked.status == ToolInvocationStatus.PENDING_APPROVAL
    events = asyncio.run(runtime.persistence.list_events(TENANT, conversation_id))
    blocked_event = next(e for e in events if e.type == EventType.TOOL_CALL_BLOCKED and e.payload.tool_name == "workflow.activate")
    requested = next(e for e in events if e.type == EventType.APPROVAL_REQUESTED and e.payload.request_id == blocked.approval_request_id)
    card = blocked_event.payload.preview
    assert card is not None and requested.payload.preview == card
    assert card["kind"] == "summary"
    assert card["title"] == "Turn on workflow: Quote requests"
    assert requested.payload.description == "Turn on workflow: Quote requests"
    assert card["summary"] == QUOTE_WORKFLOW["summary"]
    details = {item["label"]: item["value"] for item in card["details"]}
    assert list(details) == ["Runs when", "Replies", "Runs without asking", "Tools used", "Applies to"]
    assert "A customer asking us to price or plan a new trip" in details["Runs when"]
    assert details["Replies"] == "Each reply waits for your approval"
    assert details["Runs without asking"].startswith("pricing.search_resorts, pdf.render_quote")
    assert details["Tools used"] == "pricing.search_resorts, pdf.render_quote"
    assert details["Applies to"] == "Mailbox ops@example.com"

    # Nothing is live while the approval is pending.
    assert _program_text(runtime) == prior
    with pytest.raises(PersistenceNotFoundError):
        asyncio.run(runtime.setup_service.get_skill(TENANT, "travel-quote"))

    grant_tool_approval(runtime, conversation_id, blocked.approval_request_id or "")
    done = asyncio.run(
        runtime.tool_registry.invoke_tool(
            conversation_id, "run_wf", "workflow.activate", {"change_set_id": change_set_id},
            approval_request_id=blocked.approval_request_id, call_id=blocked.call_id,
        )
    )
    assert done.status == ToolInvocationStatus.COMPLETED, done.result
    live = done.result.data
    assert live["status"] == "live"
    assert live["approved_by"] == "user_a"
    assert live["live_since"] is not None

    # The skill and the steps are live.
    skill = asyncio.run(runtime.setup_service.get_skill(TENANT, "travel-quote"))
    assert skill.activates == ["pricing.*", "pdf.render_quote"]
    assert skill.metadata["workflow"] == change_set_id
    text = _program_text(runtime) or ""
    assert text.startswith(prior.split("## blocked senders")[0])
    assert "## blocked senders" in text and "## Spot quote requests" in text and "## Quote workflow" in text
    assert text.index("## Spot quote requests") < text.index("## Quote workflow")

    explained = _explain(runtime, conversation_id, sender="ann@client.example", subject="Maldives in May?", tags=["quote_request"])
    assert _trace(explained)["Quote workflow"] == "ran"
    settings = _settings(explained["outcome"])
    assert settings["skills"] == ["travel-quote"]
    assert settings["assistant"] == "on-arrival"
    assert settings["replies"] == "draft"
    assert settings["auto_approve_tools"] == ["pricing.*", "pdf.render_quote"]
    look_alike = _explain(runtime, conversation_id, sender="ann@client.example", subject="Re: my booking", tags=["other"])
    assert _trace(look_alike)["Quote workflow"] == "skipped"
    assert "skills" not in _settings(look_alike["outcome"])

    # Provenance: who approved it, on which request.
    stored = asyncio.run(runtime.setup_service.get_change_set(TENANT, change_set_id))
    assert stored.approved_by == "user_a"
    assert stored.approval_request_id == blocked.approval_request_id
    record = asyncio.run(runtime.persistence.get_config(TENANT, f"changeset.commit.{change_set_id}"))
    assert record["approved_by"] == "user_a"
    assert record["approval_request_id"] == blocked.approval_request_id
    assert record["programs"][0]["prior_text"] == prior
    detail = _invoke(runtime, conversation_id, "workflow.get", {"change_set_id": change_set_id})
    assert {(s["name"], s["in_program"], s["enabled"]) for s in detail["live_steps"]} == {
        ("Spot quote requests", True, True), ("Quote workflow", True, True),
    }

    # A live workflow cannot be activated twice: the approval card refuses before asking anyone.
    again = asyncio.run(
        runtime.tool_registry.invoke_tool(conversation_id, "run_wf", "workflow.activate", {"change_set_id": change_set_id})
    )
    assert again.status == ToolInvocationStatus.FAILED
    assert "not a draft" in (again.result.message or "")


def test_activate_is_all_or_nothing(agency) -> None:
    runtime, conversation_id = agency
    prior = _prior(runtime)
    payload = copy.deepcopy(QUOTE_WORKFLOW)
    payload["steps"][0]["after"] = "blocked senders"
    change_set_id = _propose(runtime, conversation_id, payload)["change_set_id"]
    # The program changes under the draft: its anchor step is gone by activation time.
    removed = asyncio.run(
        runtime.setup_service.remove_program_step(TENANT, name="blocked senders", actor="test", actor_user_id=ACTOR)
    )
    assert removed["applied"] is True
    before = _program_text(runtime)
    outcome = invoke_with_approval(runtime, conversation_id, "run_wf", "workflow.activate", {"change_set_id": change_set_id})
    assert outcome.status == ToolInvocationStatus.FAILED
    assert "no step called 'blocked senders'" in (outcome.result.message or "")
    # Everything was undone: no skill, same program, still a draft.
    assert _program_text(runtime) == before
    with pytest.raises(PersistenceNotFoundError):
        asyncio.run(runtime.setup_service.get_skill(TENANT, "travel-quote"))
    assert asyncio.run(runtime.setup_service.get_change_set(TENANT, change_set_id)).status.value == "draft"


# ---------------------------------------------------------------------------
# rollback / pause
# ---------------------------------------------------------------------------


def test_rollback_restores_the_exact_prior_program_text_and_the_skill(agency) -> None:
    runtime, conversation_id = agency
    prior = _prior(runtime)
    change_set_id = _propose(runtime, conversation_id)["change_set_id"]
    _activate(runtime, conversation_id, change_set_id)
    assert _program_text(runtime) != prior

    blocked = asyncio.run(
        runtime.tool_registry.invoke_tool(conversation_id, "run_wf", "workflow.rollback", {"change_set_id": change_set_id})
    )
    assert blocked.status == ToolInvocationStatus.PENDING_APPROVAL
    events = asyncio.run(runtime.persistence.list_events(TENANT, conversation_id))
    card = next(
        e.payload.preview for e in events
        if e.type == EventType.TOOL_CALL_BLOCKED and e.payload.approval_request_id == blocked.approval_request_id
    )
    assert card["title"] == "Remove workflow: Quote requests"
    assert "Removes the steps it added: Spot quote requests, Quote workflow." in card["summary"]

    rolled = invoke_with_approval(runtime, conversation_id, "run_wf", "workflow.rollback", {"change_set_id": change_set_id})
    assert rolled.status == ToolInvocationStatus.COMPLETED, rolled.result
    assert rolled.result.data["status"] == "rolled_back"
    assert rolled.result.data["programs_restored"] == [
        {"scope": "mailbox:mailbox_a", "restored": "the program exactly as it was before"}
    ]
    assert _program_text(runtime) == prior
    with pytest.raises(PersistenceNotFoundError):
        asyncio.run(runtime.setup_service.get_skill(TENANT, "travel-quote"))


def test_rollback_after_later_edits_removes_only_the_workflow_steps(agency) -> None:
    runtime, conversation_id = agency
    prior = _prior(runtime)
    change_set_id = _propose(runtime, conversation_id)["change_set_id"]
    _activate(runtime, conversation_id, change_set_id)
    later = asyncio.run(
        runtime.setup_service.upsert_program_step(
            TENANT, name="vip", step={"when": {"sender_domain": "acme.example"}, "do": [{"label": ["VIP"]}]},
            actor="test", actor_user_id=ACTOR,
        )
    )
    assert later["applied"] is True
    rolled = asyncio.run(
        runtime.setup_service.rollback_change_set(TENANT, change_set_id, actor="test", actor_user_id=ACTOR)
    )
    assert rolled["programs_restored"][0]["removed"] == ["Quote workflow", "Spot quote requests"]
    names = [step.name for step in asyncio.run(runtime.rules_engine.get_program(TENANT, MAILBOX)).steps]
    assert names == ["blocked senders", "vip"]


def test_pause_and_resume_toggle_the_workflow_steps(agency) -> None:
    runtime, conversation_id = agency
    prior = _prior(runtime)
    change_set_id = _propose(runtime, conversation_id)["change_set_id"]
    _activate(runtime, conversation_id, change_set_id)

    paused = _invoke(runtime, conversation_id, "workflow.pause", {"change_set_id": change_set_id})
    assert paused["status"] == "paused"
    assert paused["changed"] == ["Spot quote requests", "Quote workflow"]
    steps = {step.name: step for step in asyncio.run(runtime.rules_engine.get_program(TENANT, MAILBOX)).steps}
    assert steps["Spot quote requests"].enabled is False and steps["Quote workflow"].enabled is False
    assert steps["blocked senders"].enabled is True
    explained = _explain(runtime, conversation_id, sender="ann@client.example", subject="Maldives?", tags=["quote_request"])
    assert _trace(explained)["Quote workflow"] == "disabled"
    assert _invoke(runtime, conversation_id, "workflow.pause", {"change_set_id": change_set_id})["changed"] == []

    resumed = _invoke(runtime, conversation_id, "workflow.resume", {"change_set_id": change_set_id})
    assert resumed["status"] == "live"
    assert resumed["changed"] == ["Spot quote requests", "Quote workflow"]
    explained = _explain(runtime, conversation_id, sender="ann@client.example", subject="Maldives?", tags=["quote_request"])
    assert _trace(explained)["Quote workflow"] == "ran"

    # Pausing a live workflow is not a program edit by someone else: rollback is still exact.
    _invoke(runtime, conversation_id, "workflow.pause", {"change_set_id": change_set_id})
    asyncio.run(runtime.setup_service.rollback_change_set(TENANT, change_set_id, actor="test", actor_user_id=ACTOR))
    assert _program_text(runtime) == prior


def test_a_second_version_of_a_live_workflow_updates_it_in_place(agency) -> None:
    runtime, conversation_id = agency
    prior = _prior(runtime)
    first = _propose(runtime, conversation_id)["change_set_id"]
    _activate(runtime, conversation_id, first)
    live_text = _program_text(runtime)

    revised = copy.deepcopy(QUOTE_WORKFLOW)
    revised["skill"]["instructions"] += "\n6. Offer travel insurance."
    result = _propose(runtime, conversation_id, revised)
    assert result["change_set_id"] == "wf-quote-requests-2"
    assert any("already exists" in warning for warning in result["warnings"])
    assert all(step["change"] == "replaces the existing step" for step in result["compiled_steps"])
    _activate(runtime, conversation_id, result["change_set_id"])
    assert "travel insurance" in asyncio.run(runtime.setup_service.get_skill(TENANT, "travel-quote")).instructions
    # Rolling the second version back returns to the first, which stays live.
    asyncio.run(runtime.setup_service.rollback_change_set(TENANT, result["change_set_id"], actor="test", actor_user_id=ACTOR))
    assert _program_text(runtime) == live_text
    assert "travel insurance" not in asyncio.run(runtime.setup_service.get_skill(TENANT, "travel-quote")).instructions
    statuses = {item["change_set_id"]: item["status"] for item in _invoke(runtime, conversation_id, "workflow.list", {})["workflows"]}
    assert statuses == {"wf-quote-requests": "live", "wf-quote-requests-2": "rolled_back"}


# ---------------------------------------------------------------------------
# changeset.* (program-native)
# ---------------------------------------------------------------------------


def test_changeset_propose_compiles_program_steps_and_normalizes_rule_ids(agency) -> None:
    runtime, _ = agency
    service = runtime.setup_service
    bad = {
        "id": "cs_bad",
        "name": "Bad",
        "program_steps": [{"name": "quotes", "step": {"when": {"tag": "rfq"}, "do": [{"label": ["quote"]}]}}],
    }
    with pytest.raises(ChangeSetRejected) as rejected:
        asyncio.run(service.propose_change_set(TENANT, bad, actor="config-agent", actor_user_id=ACTOR))
    assert any("reads tag 'rfq'" in error for error in rejected.value.errors)
    assert asyncio.run(runtime.persistence.get_config(TENANT, "changeset.cs_bad")) is None

    good = {
        "id": "cs_good",
        "name": "Label quotes",
        "rules": [{"id": "rule_whatever", "tenant_id": TENANT, "name": "Tag booking", "match": {"subject": "book"}, "effects": {"set_label": ["booking"]}}],
        "program_steps": [
            {"name": "classify rfq", "step": {"do": [{"classify": {"name": "rfq", "classes": {"rfq": "A quote request"}}}]}},
            {"name": "quotes", "step": {"when": {"tag": "rfq"}, "do": [{"label": ["quote"]}]}},
        ],
    }
    summary = asyncio.run(service.propose_change_set(TENANT, good, actor="config-agent", actor_user_id=ACTOR))
    assert summary["rule_ids"] == ["tag-booking"]  # the id the engine derives from the name
    assert [step["name"] for step in summary["compiled_steps"]] == ["classify rfq", "quotes"]
    committed = asyncio.run(service.commit_change_set(TENANT, "cs_good", actor="config-agent", actor_user_id=ACTOR))
    assert committed["status"] == "committed"
    names = [step.name for step in asyncio.run(runtime.rules_engine.get_program(TENANT, MAILBOX)).steps]
    assert "classify rfq" in names and "quotes" in names
    # A live bundle cannot be overwritten by proposing the same id again.
    with pytest.raises(Exception, match="is live"):
        asyncio.run(service.propose_change_set(TENANT, good, actor="config-agent", actor_user_id=ACTOR))

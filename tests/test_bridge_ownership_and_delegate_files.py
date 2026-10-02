"""Claude Code bridge tools: who sees and revokes which app, and delegated files ask first.

* ``apps.list`` shows the caller's own Claude Code apps; a workspace manager (org_admin or the
  workspace owner — ``visibility.is_workspace_manager``) sees every app.
* ``apps.revoke`` of someone else's app answers "no app" — after the approval card, in the
  executor — and the app stays active; its owner or a workspace manager can revoke it.
* ``claude_code.delegate`` declares ``files_out:input_file_refs``: files handed to Claude Code
  leave automailic, so a call that passes them follows the file-send rule
  (``tool_framework.file_send_approval``): it asks first unless an explicit operator policy
  allows this tool — a program step naming it in ``auto_approve_tools``, or the tool's operator
  override. A blanket ``approval: auto`` or a catch-all glob doesn't count. A call without files
  is unchanged.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from automailic.auth import AppAuthError
from automailic.domain import ConversationRecord, ConversationState, RuleScope, User
from automailic.events import EventType
from automailic.rules import RuleDefinition, RuleEffects, RuleMatchConditions
from automailic.tool_framework import (
    FILES_OUT_TAG_PREFIX,
    SKILL_GATED_TAG,
    ToolDefinition,
    ToolInvocationStatus,
    ToolSource,
    declared_file_arguments,
    declared_files_given,
    sends_files_out,
)
from automailic.visibility import OWNER_METADATA_KEY

from tests.support_bridge import TENANT, mail_attachment_ref, register_app, seed_bridge_runtime
from tests.support_setup_runtime import grant_tool_approval

PLAIN = "user_b"  # an ordinary member of the workspace
MANAGER = "user_m"  # an org_admin who is not the workspace owner (the operator, user_a, owns it)


def _run(coro):
    return asyncio.run(coro)


def _chat(runtime, conversation_id: str, owner: str | None) -> str:
    """A tenant-level chat (config surface) acting for ``owner`` (None: the operator's own)."""
    _run(
        runtime.persistence.upsert_conversation(
            ConversationRecord(
                id=conversation_id,
                tenant_id=TENANT,
                mailbox_id="__system__",
                state=ConversationState.ACTIVE,
                root_message_id=f"root-{conversation_id}",
                subject="Claude Code",
                metadata={"conversation_type": "general", **({OWNER_METADATA_KEY: owner} if owner else {})},
            )
        )
    )
    _run(runtime.setup_service.activate_skill(TENANT, conversation_id, "builtin.claude_code", actor="test"))
    return conversation_id


@pytest.fixture
def workspace(tmp_path):
    runtime, _driver, thread_id = seed_bridge_runtime(tmp_path)
    _run(runtime.persistence.upsert_user(User(id=PLAIN, tenant_id=TENANT, email="b@example.com", roles=[])))
    _run(runtime.persistence.upsert_user(User(id=MANAGER, tenant_id=TENANT, email="m@example.com", roles=["org_admin"])))
    chats = {
        "operator": _chat(runtime, "conv_operator", None),
        "plain": _chat(runtime, "conv_plain", PLAIN),
        "manager": _chat(runtime, "conv_manager", MANAGER),
    }
    operators_app, operators_token = register_app(runtime, name="Operator's Claude Code")
    plain_app, _ = _run(runtime.bridge.apps.register(TENANT, name="B's Claude Code", created_by=PLAIN))
    return runtime, thread_id, chats, {"operator": (operators_app, operators_token), "plain": plain_app}


def _call(runtime, conversation_id: str, tool: str, args: dict[str, Any], *, run_id: str = "run_1"):
    return _run(runtime.tool_registry.invoke_tool(conversation_id, run_id, tool, args))


def _approve_and_run(runtime, conversation_id: str, tool: str, blocked):
    grant_tool_approval(runtime, conversation_id, blocked.approval_request_id)
    return _run(
        runtime.tool_registry.invoke_tool(
            conversation_id, "run_1", tool, dict(blocked.arguments),
            approval_request_id=blocked.approval_request_id, call_id=blocked.call_id,
        )
    )


def _revoke(runtime, conversation_id: str, app_id: str) -> dict[str, Any]:
    """apps.revoke as the assistant calls it: the approval card first, then the approved call."""
    blocked = _call(runtime, conversation_id, "apps.revoke", {"app_id": app_id})
    assert blocked.status == ToolInvocationStatus.PENDING_APPROVAL  # revoking always asks first
    done = _approve_and_run(runtime, conversation_id, "apps.revoke", blocked)
    assert done.status == ToolInvocationStatus.COMPLETED, done.result
    return done.result.data


def _listed(runtime, conversation_id: str, **args: Any) -> set[str]:
    outcome = _call(runtime, conversation_id, "apps.list", args)
    assert outcome.status == ToolInvocationStatus.COMPLETED, outcome.result  # read-only: never asks
    return {row["id"] for row in outcome.result.data["apps"]}


# --------------------------------------------------------------------------- apps.list


def test_apps_list_shows_your_own_apps_and_a_workspace_manager_sees_every_app(workspace) -> None:
    runtime, _thread, chats, apps = workspace
    everyone = {apps["operator"][0].id, apps["plain"].id}

    assert _listed(runtime, chats["plain"]) == {apps["plain"].id}
    assert _listed(runtime, chats["operator"]) == everyone  # the workspace owner
    assert _listed(runtime, chats["manager"]) == everyone  # an org_admin

    # A member with no app of their own sees none (and is told nothing about the others).
    _run(runtime.persistence.upsert_user(User(id="user_c", tenant_id=TENANT, email="c@example.com", roles=[])))
    assert _listed(runtime, _chat(runtime, "conv_c", "user_c")) == set()

    # Revoked apps only with include_revoked — and still only your own.
    _run(runtime.bridge.apps.revoke(TENANT, apps["plain"].id))
    assert _listed(runtime, chats["plain"]) == set()
    assert _listed(runtime, chats["plain"], include_revoked=True) == {apps["plain"].id}
    assert _listed(runtime, chats["manager"], include_revoked=True) == everyone


# --------------------------------------------------------------------------- apps.revoke


def _card(runtime, conversation_id: str, blocked) -> dict[str, Any]:
    """The approval card (``approval.requested`` preview) a blocked call put in front of the user."""
    events = _run(runtime.conversation_manager.get_events(TENANT, conversation_id))
    for event in events:
        payload = event.payload.model_dump(mode="json")
        if event.type == EventType.APPROVAL_REQUESTED and payload.get("request_id") == blocked.approval_request_id:
            return payload.get("preview") or {}
    raise AssertionError("no approval card for that call")


def _asked(runtime, conversation_id: str) -> int:
    events = _run(runtime.conversation_manager.get_events(TENANT, conversation_id))
    return sum(1 for event in events if event.type == EventType.APPROVAL_REQUESTED)


def test_revoking_someone_elses_app_is_refused_before_asking_and_leaves_it_active(workspace) -> None:
    runtime, _thread, chats, apps = workspace
    operators_app, operators_token = apps["operator"]

    # No card: the call fails before anyone is asked, reading exactly like an app that doesn't exist.
    for app_id in (operators_app.id, "app_nope"):
        refused = _call(runtime, chats["plain"], "apps.revoke", {"app_id": app_id})
        assert refused.status == ToolInvocationStatus.FAILED and f"no app {app_id}" in refused.result.message
    assert _asked(runtime, chats["plain"]) == 0

    # Nothing changed: the registration is active and its token still works.
    assert _run(runtime.bridge.apps.get(TENANT, operators_app.id)).revoked is False
    _record, app = _run(runtime.bridge.apps.authenticate(operators_token))
    assert app is not None and app.id == operators_app.id


def test_revoking_your_own_app_shows_a_disconnect_card(workspace) -> None:
    runtime, _thread, chats, apps = workspace
    blocked = _call(runtime, chats["plain"], "apps.revoke", {"app_id": apps["plain"].id})
    assert blocked.status == ToolInvocationStatus.PENDING_APPROVAL
    card = _card(runtime, chats["plain"], blocked)
    assert card["title"] == "Disconnect B's Claude Code"
    assert "token stops working at once" in card["summary"][0]


def test_the_apps_owner_or_a_workspace_manager_can_revoke_it(workspace) -> None:
    runtime, _thread, chats, apps = workspace
    operators_app, operators_token = apps["operator"]

    # The member revokes their own app.
    own = _revoke(runtime, chats["plain"], apps["plain"].id)
    assert own["revoked"] is True and own["app"]["status"] == "revoked"
    assert _run(runtime.bridge.apps.get(TENANT, apps["plain"].id)).revoked is True

    # A workspace manager revokes an app they didn't register.
    assert _revoke(runtime, chats["manager"], operators_app.id)["revoked"] is True
    assert _run(runtime.bridge.apps.get(TENANT, operators_app.id)).revoked is True
    with pytest.raises(AppAuthError):
        _run(runtime.bridge.apps.authenticate(operators_token))


# --------------------------------------------------------------------------- claude_code.delegate + files


def _delegate_args(ref: str | None = None) -> dict[str, Any]:
    return {
        "title": "Accessibility guide",
        "instructions": "Write a large-print accessibility guide for the grandparents' Porto trip.",
        "input_file_refs": [ref] if ref else [],
        "expected_outputs": ["porto-accessibility.pdf"],
    }


def _step(runtime, step_id: str, effects: RuleEffects) -> None:
    """A program step that applies to the seeded thread ("Need expense review")."""
    _run(
        runtime.rules_engine.create_rule(
            RuleDefinition(
                id=step_id, tenant_id=TENANT, name=step_id, match=RuleMatchConditions(subject="expense"),
                effects=effects, scope=RuleScope.global_(),
            )
        )
    )


def _delegated(runtime, thread_id: str) -> int:
    events = _run(runtime.conversation_manager.get_events(TENANT, thread_id))
    return sum(1 for event in events if event.type == EventType.BRIDGE_TASK_REQUESTED)


@pytest.fixture
def delegation(tmp_path):
    runtime, _driver, thread_id = seed_bridge_runtime(tmp_path)
    register_app(runtime)
    _run(runtime.setup_service.activate_skill(TENANT, thread_id, "builtin.claude_code", actor="test"))
    return runtime, thread_id, mail_attachment_ref(runtime, thread_id)


def test_delegate_declares_its_files_argument() -> None:
    delegate = ToolDefinition(
        id="builtin_claude_code_delegate", tenant_id=TENANT, name="claude_code.delegate", description="",
        source=ToolSource.BUILTIN, side_effects=True, tags=[SKILL_GATED_TAG, f"{FILES_OUT_TAG_PREFIX}input_file_refs"],
    )
    assert declared_file_arguments(delegate) == ("input_file_refs",)
    assert sends_files_out(delegate)  # a built-in, but its files leave automailic
    assert declared_files_given(delegate, {"input_file_refs": ["/mail/x/a.pdf"]})
    assert not declared_files_given(delegate, {"input_file_refs": []})
    assert not declared_files_given(delegate, {})


def test_the_registered_delegate_tool_carries_the_files_out_tag(delegation) -> None:
    runtime, _thread, _ref = delegation
    definition = runtime.tool_registry.get_tool(TENANT, "claude_code.delegate")
    assert declared_file_arguments(definition) == ("input_file_refs",)
    assert definition.default_requires_approval is True  # delegation asks by default, files or not


def test_without_a_policy_delegation_asks_first_with_or_without_files(delegation) -> None:
    runtime, thread_id, ref = delegation
    assert _call(runtime, thread_id, "claude_code.delegate", _delegate_args()).status == ToolInvocationStatus.PENDING_APPROVAL
    assert _call(runtime, thread_id, "claude_code.delegate", _delegate_args(ref)).status == ToolInvocationStatus.PENDING_APPROVAL
    assert _delegated(runtime, thread_id) == 0


@pytest.mark.parametrize(
    "blanket",
    [RuleEffects(require_approval=False), RuleEffects(auto_approve_tools=["*"])],
    ids=["approval-auto", "catch-all-glob"],
)
def test_a_blanket_policy_lets_delegation_run_but_not_hand_over_files(delegation, blanket) -> None:
    runtime, thread_id, ref = delegation
    _step(runtime, "blanket", blanket)

    # Without files: unchanged — the blanket policy lets it run without asking, as before.
    plain = _call(runtime, thread_id, "claude_code.delegate", _delegate_args())
    assert plain.status == ToolInvocationStatus.COMPLETED, plain.result
    assert plain.result.data["status"] == "queued" and _delegated(runtime, thread_id) == 1

    # With files: they would leave automailic, and no policy names this tool — it asks first.
    held = _call(runtime, thread_id, "claude_code.delegate", _delegate_args(ref))
    assert held.status == ToolInvocationStatus.PENDING_APPROVAL
    assert _delegated(runtime, thread_id) == 1  # nothing was handed over
    done = _approve_and_run(runtime, thread_id, "claude_code.delegate", held)
    assert done.status == ToolInvocationStatus.COMPLETED, done.result
    task = _run(runtime.bridge.tasks.get(TENANT, done.result.data["task_id"]))
    assert task.input_file_refs == [ref]


@pytest.mark.parametrize("pattern", ["claude_code.delegate", "claude_code.*"])
def test_a_program_step_that_names_the_tool_lets_its_files_go_without_asking(delegation, pattern) -> None:
    runtime, thread_id, ref = delegation
    _step(runtime, "delegate freely", RuleEffects(auto_approve_tools=[pattern]))
    outcome = _call(runtime, thread_id, "claude_code.delegate", _delegate_args(ref))
    assert outcome.status == ToolInvocationStatus.COMPLETED, outcome.result
    task = _run(runtime.bridge.tasks.get(TENANT, outcome.result.data["task_id"]))
    assert task.input_file_refs == [ref]


def test_the_tools_operator_override_lets_its_files_go_without_asking(delegation) -> None:
    runtime, thread_id, ref = delegation
    definition = runtime.tool_registry.get_tool(TENANT, "claude_code.delegate")

    _run(
        runtime.setup_service.apply_approval_default(
            TENANT, definition.id, requires_approval=False, rationale="the operator trusts their Claude Code", actor="test"
        )
    )
    with_files = _call(runtime, thread_id, "claude_code.delegate", _delegate_args(ref))
    assert with_files.status == ToolInvocationStatus.COMPLETED, with_files.result
    without = _call(runtime, thread_id, "claude_code.delegate", _delegate_args())
    assert without.status == ToolInvocationStatus.COMPLETED, without.result
    assert _delegated(runtime, thread_id) == 2

    # Back to asking: the override goes, and files wait for a person again.
    _run(
        runtime.setup_service.apply_approval_default(
            TENANT, definition.id, requires_approval=True, rationale="ask again", actor="test"
        )
    )
    assert _call(runtime, thread_id, "claude_code.delegate", _delegate_args(ref)).status == ToolInvocationStatus.PENDING_APPROVAL


# --------------------------------------------------------------------------- the delegation card


def test_the_delegation_card_names_the_task_its_files_and_where_they_go(delegation) -> None:
    runtime, thread_id, ref = delegation
    blocked = _call(runtime, thread_id, "claude_code.delegate", _delegate_args(ref))
    assert blocked.status == ToolInvocationStatus.PENDING_APPROVAL
    card = _card(runtime, thread_id, blocked)
    assert card["kind"] == "summary" and card["title"] == "Delegate to Claude Code: Accessibility guide"
    assert "your Claude Code on this computer" in card["summary"][0]
    assert "Sends expenses.csv to Claude Code" in card["summary"]
    assert [chip["filename"] for chip in card["attachments"]] == ["expenses.csv"]
    details = {row["label"]: row["value"] for row in card["details"]}
    assert details["Instructions"].startswith("Write a large-print accessibility guide")
    assert details["Expected files"] == "porto-accessibility.pdf"


def test_the_delegation_card_says_when_it_asks_only_because_files_leave(delegation) -> None:
    runtime, thread_id, ref = delegation
    _step(runtime, "blanket", RuleEffects(require_approval=False))
    held = _call(runtime, thread_id, "claude_code.delegate", _delegate_args(ref))
    assert held.status == ToolInvocationStatus.PENDING_APPROVAL
    assert any("Asking because files are leaving automailic" in line for line in _card(runtime, thread_id, held)["summary"])


def test_delegating_a_missing_file_fails_before_asking(delegation) -> None:
    runtime, thread_id, _ref = delegation
    outcome = _call(runtime, thread_id, "claude_code.delegate", _delegate_args("/workspace/nope.pdf"))
    assert outcome.status == ToolInvocationStatus.FAILED and "not readable" in outcome.result.message
    assert _asked(runtime, thread_id) == 0 and _delegated(runtime, thread_id) == 0

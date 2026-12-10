"""Read-time tooling for authoring program steps that actually work.

Regression for the June transcript where the agent, on the config/chat surface, could not
see the mailbox's real folder names and wrote a route to 'Junk' when the folder was
'Junk Email' — then could not fix it either. Guarantees:

1. ``email.list_folders`` (read-only discovery) is visible on the system-mailbox surface
   even though the rest of the mail tool family is hidden there.
2. Creating a step that routes to a folder no connected mailbox has is REFUSED by the
   program compiler with an error naming the real folders (not applied, not a warning).
3. The program document surface (``put_program_document`` / ``upsert_program_step`` /
   ``explain_program``) compiles before it writes and can say why a step did or did not run.
"""

from __future__ import annotations

import asyncio

import pytest

from automailic.domain import AutomationMode, ConversationRecord, ConversationState, Mailbox
from automailic.tool_framework import ToolValidationError

from tests.support_setup_runtime import seed_setup_runtime


def _give_mailbox_credentials(runtime) -> None:
    """The seeded fake mailbox has no credential bundle; the driver manager needs one to
    hand out a (fake) driver for the live folder check."""
    persistence = runtime.persistence.sync_driver
    mailbox = persistence.get_mailbox("tenant_a", "mailbox_a")
    persistence.set_config("tenant_a", "email.credentials.mailbox_a", {"kind": "fake", "values": {"token": "x"}})
    persistence.upsert_mailbox(
        mailbox.model_copy(update={"settings": {**mailbox.settings, "credential_ref": "email.credentials.mailbox_a"}})
    )


def _system_conversation(runtime) -> str:
    persistence = runtime.persistence.sync_driver
    persistence.upsert_mailbox(
        Mailbox(
            id="__system__",
            tenant_id="tenant_a",
            user_id="user_a",
            provider="system",
            address="system@automailic.local",
            settings={"system_mailbox": True},
        )
    )
    persistence.upsert_conversation(
        ConversationRecord(
            id="conv_system",
            tenant_id="tenant_a",
            mailbox_id="__system__",
            state=ConversationState.ACTIVE,
            automation_mode=AutomationMode.ASSISTED,
            root_message_id="seed",
            subject="Setup",
        )
    )
    return "conv_system"


def test_folder_discovery_is_visible_on_the_config_surface(tmp_path) -> None:
    runtime, _, _ = seed_setup_runtime(tmp_path, admin_mode=False)
    conversation_id = _system_conversation(runtime)
    names = {
        tool.name
        for tool in asyncio.run(runtime.tool_registry.get_tools_for_conversation("tenant_a", conversation_id))
    }
    assert "email.list_folders" in names
    # A route step often needs a folder that doesn't exist yet ("file family mail in a
    # Family folder"); without this the agent told the user to make it by hand in Gmail.
    assert "email.create_folder" in names
    # The mail *action* family, and deleting folders, stay off the config surface.
    assert "email.move" not in names and "email.compose" not in names
    assert "email.delete_folder" not in names


def test_rule_create_refuses_unknown_route_folder(tmp_path) -> None:
    runtime, _, _ = seed_setup_runtime(tmp_path)
    _give_mailbox_credentials(runtime)
    service = runtime.setup_service
    with pytest.raises(ToolValidationError) as excinfo:
        asyncio.run(
            service.create_rule(
                "tenant_a",
                {
                    "id": "junk-it",
                    "name": "Junk it",
                    "match": {"sender_domain": "spam.example"},
                    "effects": {"route": {"action": "move_to_folder", "folder": "Junk"}},
                },
                actor="test",
            )
        )
    message = str(excinfo.value)
    assert "'Junk'" in message and "INBOX" in message and "Archive" in message
    # Nothing was written.
    assert asyncio.run(runtime.rules_engine.list_rules("tenant_a")) == []

    # A real folder (case-insensitive) is accepted silently.
    ok = asyncio.run(
        service.create_rule(
            "tenant_a",
            {
                "id": "junk-it",
                "name": "Junk it",
                "match": {"sender_domain": "spam.example"},
                "effects": {"route": {"action": "move_to_folder", "folder": "archive"}},
            },
            actor="test",
        )
    )
    assert ok["id"] == "junk-it"
    assert "warnings" not in ok


def test_program_put_refuses_a_tag_read_above_its_classifier(tmp_path) -> None:
    """A step may read a tag only BELOW the classify step that declares it. The compiler
    refuses the file with the line number and both step names, so the fix is obvious."""
    runtime, _, _ = seed_setup_runtime(tmp_path)
    service = runtime.setup_service
    junk_step = "## junk mail\n\n```yaml\nwhen:\n  tag: junk\ndo:\n  - move: Archive\n  - stop\n```\n"
    classify_step = (
        "## classify inbound\n\n```yaml\ndo:\n  - classify:\n      name: triage\n"
        "      classes:\n        junk: Unsolicited bulk mail or scams.\n```\n"
    )

    wrong_order = "# Mailbox program\n\n" + junk_step + "\n" + classify_step
    result = asyncio.run(service.put_program_document("tenant_a", wrong_order, actor="test", dry_run=True))
    assert result["applied"] is False
    assert result["errors"], result
    error = result["errors"][0]
    assert error.startswith("line "), error
    assert "'junk mail'" in error and "'classify inbound'" in error and "'junk'" in error
    # Nothing landed: the program is still empty.
    assert asyncio.run(runtime.rules_engine.list_rules("tenant_a")) == []

    # The same two steps in reading order compile.
    right_order = "# Mailbox program\n\n" + classify_step + "\n" + junk_step
    ok = asyncio.run(service.put_program_document("tenant_a", right_order, actor="test"))
    assert ok["applied"] is True and ok["errors"] == []
    assert ok["created"] == ["classify inbound", "junk mail"]


def test_upsert_program_step_replaces_a_step_by_name(tmp_path) -> None:
    runtime, _, _ = seed_setup_runtime(tmp_path)
    service = runtime.setup_service

    first = asyncio.run(
        service.upsert_program_step(
            "tenant_a",
            name="blocked senders",
            step="when:\n  sender: ['*@spammy.example']\ndo:\n  - move: Archive\n  - stop\n",
            actor="test",
        )
    )
    assert first["applied"] is True
    assert first["created"] == ["blocked senders"] and first["updated"] == []

    second = asyncio.run(
        service.upsert_program_step(
            "tenant_a",
            name="blocked senders",
            step={"when": {"sender": ["*@spammy.example", "noreply@newsletter.example"]}, "do": [{"move": "Archive"}, "stop"]},
            actor="test",
        )
    )
    assert second["applied"] is True
    assert second["created"] == [] and second["updated"] == ["blocked senders"] and second["deleted"] == []
    # The result shows the replaced step as the program now holds it, plus what changed.
    assert "sender: ['*@spammy.example', noreply@newsletter.example]" in second["step"]
    assert second["changes"] == {"blocked senders": ["when.sender: +noreply@newsletter.example"]}

    document = asyncio.run(service.get_program_document("tenant_a"))
    assert [step["name"] for step in document["steps"]] == ["blocked senders"]
    assert document["steps"][0]["when"]["sender"] == ["*@spammy.example", "noreply@newsletter.example"]
    assert document["errors"] == []


def test_explain_program_reports_per_step_status_for_a_described_message(tmp_path) -> None:
    runtime, _, _ = seed_setup_runtime(tmp_path)
    service = runtime.setup_service
    document = (
        "# Mailbox program\n\n"
        "## blocked senders\n\n```yaml\nwhen:\n  sender: ['*@spam.example']\ndo:\n  - move: Archive\n  - stop\n```\n\n"
        "## everything else\n\n```yaml\ndo:\n  - label: [seen]\n```\n"
    )
    put = asyncio.run(service.put_program_document("tenant_a", document, actor="test"))
    assert put["applied"] is True, put

    blocked = asyncio.run(service.explain_program("tenant_a", context={"sender": "bot@spam.example"}))
    by_step = {entry["step"]: entry for entry in blocked["trace"]}
    assert by_step["blocked senders"]["status"] == "ran, then stopped this program"
    assert by_step["everything else"]["status"] == "not reached (an earlier step stopped this program)"
    # Everything is by step name, in program words.
    assert blocked["stopped_at"] == ["blocked senders (mailbox program)"]
    assert blocked["outcome"] == [{"move": "Archive"}, "stop"]

    allowed = asyncio.run(service.explain_program("tenant_a", context={"sender": "buyer@acme.example"}))
    by_step = {entry["step"]: entry for entry in allowed["trace"]}
    assert by_step["blocked senders"]["status"] == "skipped"
    assert by_step["blocked senders"]["why"]  # names the condition that failed
    assert by_step["everything else"]["status"] == "ran"
    assert allowed["outcome"] == [{"label": ["seen"]}]


def test_list_folders_from_the_chat_surface_targets_the_real_mailbox(tmp_path) -> None:
    """On the config/chat surface the conversation lives on the internal system mailbox;
    email.list_folders there must resolve to the user's real mailbox instead of failing
    with "unsupported mailbox provider 'system'" (seen live on 2026-09-09)."""
    runtime, _, _ = seed_setup_runtime(tmp_path, admin_mode=False)
    _give_mailbox_credentials(runtime)
    conversation_id = _system_conversation(runtime)
    outcome = asyncio.run(runtime.tool_registry.invoke_tool(conversation_id, "run_1", "email.list_folders", {}))
    assert outcome.result is not None, outcome
    assert "Archive" in outcome.result.data["folders"]


def test_create_folder_from_the_chat_surface_creates_it_in_the_real_mailbox(tmp_path) -> None:
    """Asked to file mail into a folder that doesn't exist yet, the config/chat agent must
    be able to create it in the user's real mailbox, then route to it."""
    runtime, _, _ = seed_setup_runtime(tmp_path, admin_mode=False)
    _give_mailbox_credentials(runtime)
    conversation_id = _system_conversation(runtime)
    outcome = asyncio.run(
        runtime.tool_registry.invoke_tool(conversation_id, "run_1", "email.create_folder", {"name": "Family"})
    )
    assert outcome.result is not None, outcome
    assert outcome.result.data["name"] == "Family"
    listed = asyncio.run(runtime.tool_registry.invoke_tool(conversation_id, "run_2", "email.list_folders", {}))
    assert "Family" in listed.result.data["folders"]


def test_parallel_program_edits_each_apply_to_the_current_program(tmp_path) -> None:
    """An agent called remove_step and upsert_step in the same turn. Both read the same
    program, so the upsert's write put back the step the removal had just deleted."""
    runtime, _, _ = seed_setup_runtime(tmp_path)
    service = runtime.setup_service
    document = (
        "# Mailbox program\n\n"
        "## reddit replies\n\n```yaml\nwhen:\n  sender: noreply@redditmail.com\ndo:\n  - move: Archive\n  - stop\n```\n\n"
        "## everything else\n\n```yaml\ndo:\n  - label: [seen]\n```\n"
    )
    assert asyncio.run(service.put_program_document("tenant_a", document, actor="test"))["applied"] is True

    async def both() -> None:
        removed, added = await asyncio.gather(
            service.remove_program_step("tenant_a", name="reddit replies", actor="test"),
            service.upsert_program_step(
                "tenant_a",
                name="social alerts",
                step={"when": {"sender": ["*@redditmail.com"]}, "do": [{"move": "Archive"}, "stop"]},
                actor="test",
            ),
        )
        assert removed["applied"] is True and added["applied"] is True, (removed, added)

    asyncio.run(both())
    names = [step["name"] for step in asyncio.run(service.get_program_document("tenant_a"))["steps"]]
    assert "reddit replies" not in names and "social alerts" in names, names

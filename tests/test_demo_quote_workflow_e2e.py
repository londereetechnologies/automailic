"""The Castle & Compass quote workflow, end to end, with a scripted model.

Everything is real except the language model: the sandbox mailbox and mail-watch ingestion,
the agency's eight MCP servers over stdio (demo/travel_agency/.mcp.json, imported the way a
Claude config is), the workflow bundle (workflow.propose → the owner's approval card →
live), the mailbox program (classify → move → start the workflow), file capture from tool
results into the conversation's /workspace, the approval gate with its email preview and
version-pinned attachments, and the MIME message that lands in the customer's inbox.

The scripted model plays the quoting agent: it makes the same tool calls the skill asks for,
reading the real tool results (prices, quote number, the rendered PDF's file_ref) to build
the next call — so the test proves the plumbing, not the model's judgement.
"""

from __future__ import annotations

import asyncio
import email
import hashlib
import json
import sys
import time
from email import policy
from pathlib import Path
from typing import Any

import pytest

from tests.support_demo import demo_mcp_config

pytest.importorskip("mcp")
pytest.importorskip("fastmcp")

from pydantic_ai.models.function import FunctionModel  # noqa: E402

from automailic.agent_runtime import AgentRuntime, PydanticAIModelRunner  # noqa: E402
from automailic.bootstrap import bootstrap_all_tenants  # noqa: E402
from automailic.cli import LocalCliConfig, close_runtime, ensure_local_runtime  # noqa: E402
from automailic.domain import AutomationMode, ConversationRecord, ConversationState  # noqa: E402
from automailic.drivers.local import LocalMailStore, deliver_local_message, provision_local_mailbox  # noqa: E402
from automailic.events import ApprovalGrantedPayload, EventSource, EventType, create_event  # noqa: E402
from automailic.ingest import MailWatchSupervisor, WatchStateStore  # noqa: E402
from automailic.tool_framework import ToolInvocationStatus  # noqa: E402

DEMO = Path(__file__).resolve().parents[1] / "demo" / "travel_agency"
sys.path.insert(0, str(DEMO))

from inquiries import build_message  # noqa: E402
from quote_workflow import FOLDERS, SKILL_ID, quote_workflow_payload  # noqa: E402
from scripted_agent import CUSTOMER, QuoteAgentScript, _find  # noqa: E402
from scripted_agent import classify_stand_in as _classify  # noqa: E402

TENANT = "castle"
OWNER = "owner"
AGENCY = "quotes@castleandcompass.example"


async def _wait_for(predicate, *, timeout: float = 90.0, interval: float = 0.1):
    deadline = time.monotonic() + timeout
    while True:
        result = await predicate()
        if result or time.monotonic() >= deadline:
            return result
        await asyncio.sleep(interval)


# --------------------------------------------------------------------------- fixture


@pytest.fixture
def agency(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENCY_STATE_DIR", str(tmp_path / "agency-state"))
    config = LocalCliConfig(
        data_dir=str(tmp_path / "data"),
        sensitive_config_path=str(tmp_path / "sensitive-config.json"),
        tenant_id=TENANT,
        tenant_name="Castle & Compass Travel",
        user_id=OWNER,
        user_email="owner@castleandcompass.example",
    )
    runtime = ensure_local_runtime(config)
    root = config.data_path / "local-mail"
    asyncio.run(provision_local_mailbox(runtime, TENANT, address=AGENCY, root=root, display_name="Castle & Compass Quotes"))
    LocalMailStore(root).create_mailbox(CUSTOMER, "Jane Smith")
    script = QuoteAgentScript()
    runner = PydanticAIModelRunner(FunctionModel(script), runtime.tool_registry)
    runtime.agent_runtime = AgentRuntime(
        runtime.persistence,
        runtime.conversation_manager,
        runtime.prompt_assembler,
        runtime.tool_registry,
        runner,
        rules_engine=runtime.rules_engine,
        setup_service=runtime.setup_service,
    )
    runtime.conversation_manager.set_wake_dispatcher(runtime.agent_runtime.handle_trigger)
    runtime.conversation_manager.set_classifier(_classify)
    try:
        yield runtime, root, script
    finally:
        close_runtime(runtime)


# --------------------------------------------------------------------------- the story


def test_quote_request_to_approved_reply_with_generated_attachments(agency) -> None:
    runtime, root, script = agency

    async def scenario() -> None:
        setup = runtime.setup_service
        await bootstrap_all_tenants(runtime)  # what the server does at startup
        try:
            # 1. CONNECT — the agency's tools, imported from their Claude config.
            report = await setup.import_mcp_config(TENANT, config=demo_mcp_config(), project_dir=str(DEMO), actor="test")
            servers = {s["server_id"]: s for s in report["servers"]}
            assert set(servers) == {"resorts", "tickets", "dining", "flights", "design", "drive", "crm", "memory"}
            assert all(s["status"] == "connected" for s in servers.values()), servers
            assert "design.render_quote" in servers["design"]["approval_gated_tools"]  # writes ask by default
            assert "resorts.check_rates" in servers["resorts"]["auto_run_tools"]  # read-only lookups don't

            # 2. TEACH — the workflow is proposed, then switched on by the owner's approval card.
            driver = await runtime.driver_manager.get_driver(TENANT, "primary")
            for folder in FOLDERS:
                await driver.create_folder("primary", folder)
            proposed = await setup.propose_workflow(TENANT, **quote_workflow_payload(), actor="test", actor_user_id=OWNER)
            assert proposed["proposed"], proposed
            config_chat = ConversationRecord(
                id="conv_setup", tenant_id=TENANT, mailbox_id="__system__", state=ConversationState.ACTIVE,
                automation_mode=AutomationMode.ASSISTED, root_message_id="setup@castleandcompass.example",
                subject="Set up quoting",
            )
            await runtime.persistence.upsert_conversation(config_chat)
            await setup.activate_skill(TENANT, config_chat.id, "builtin.workflow_automation", actor="test")
            blocked = await runtime.tool_registry.invoke_tool(
                config_chat.id, "run-setup", "workflow.activate", {"change_set_id": proposed["change_set_id"]}
            )
            assert blocked.status == ToolInvocationStatus.PENDING_APPROVAL
            card = await _approval_payload(runtime, config_chat.id, blocked.approval_request_id)
            assert card.preview["kind"] == "summary"
            assert card.preview["title"] == "Turn on workflow: Walt Disney World quotes"
            assert any(d["label"] == "Replies" and "approval" in d["value"] for d in card.preview["details"])
            await _grant(runtime, config_chat.id, blocked.approval_request_id, wake=False)
            live = await runtime.tool_registry.invoke_tool(
                config_chat.id, "run-setup", "workflow.activate", {"change_set_id": proposed["change_set_id"]},
                approval_request_id=blocked.approval_request_id, call_id=blocked.call_id,
            )
            assert live.status == ToolInvocationStatus.COMPLETED, live

            # 3. RUN — a customer email arrives in the sandbox mailbox.
            supervisor = MailWatchSupervisor(runtime, WatchStateStore(runtime.persistence), poll_interval=30.0)
            await supervisor.start()
            try:
                await asyncio.sleep(1.5)  # first watch primes; mail from now on is live
                deliver_local_message(root, AGENCY, build_message("smith-first-trip"))
                deliver_local_message(root, AGENCY, build_message("wdtc-portal-notice"))

                async def pending_reply():
                    for conversation in await runtime.persistence.list_conversations(TENANT):
                        for event in await runtime.persistence.list_events(TENANT, conversation.id):
                            if event.type == EventType.APPROVAL_REQUESTED and (event.payload.preview or {}).get("kind") == "email":
                                return conversation, event
                    return None

                found = await _wait_for(pending_reply)
                assert found, f"no reply awaiting approval; the agent called {script.called}"
                conversation, approval = found

                # The program classified, filed and started the workflow; the vendor notice did not.
                assert conversation.subject.startswith("Quote request")
                agency_box = LocalMailStore(root).mailbox(AGENCY)
                assert {r["folder"] for r in agency_box.records() if "Quote request" in (r.get("subject") or "")} == {"Quotes"}

                # The vendor notice is ingested after the quote's inline run, so wait for it.
                async def vendor_filed():
                    folders = {r["folder"] for r in agency_box.records() if "maintenance" in (r.get("subject") or "")}
                    return folders == {"Vendors"}

                assert await _wait_for(vendor_filed, timeout=30.0), "the vendor notice was not filed in Vendors"
                assert SKILL_ID in (await runtime.persistence.get_conversation(TENANT, conversation.id)).active_skills

                # The agent did the whole job with the agency's tools, without asking along the way.
                assert script.called[:3] == ["crm.find_client", "crm.create_lead", "resorts.check_rates"]
                assert "design.render_quote" in script.called and "drive.get_file" in script.called
                assert script.called[-1] == "email.reply"

                # 4. APPROVE — the owner sees the exact email and every attachment, pinned.
                preview = approval.payload.preview
                assert preview["to"] == [CUSTOMER]
                assert preview["subject"].startswith("Re: Quote request")
                names = [a["filename"] for a in preview["attachments"]]
                assert names[0].startswith("Smith Family - Walt Disney World Proposal (CC-2027-")
                assert names[1] == "Polynesian Village Resort - Resort Spotlight.pdf"
                assert all(a["version"] == 1 and a["sha256"] for a in preview["attachments"])
                assert "2 attachments" in approval.payload.description

                vfs_bytes = {}
                for attachment in preview["attachments"]:
                    _, _, data = await runtime.vfs.resolve_bytes(TENANT, conversation.id, attachment["file_ref"])
                    assert hashlib.sha256(data).hexdigest() == attachment["sha256"]
                    vfs_bytes[attachment["filename"]] = data

                await _grant(runtime, conversation.id, approval.payload.request_id, wake=True)

                async def sent():
                    events = await runtime.persistence.list_events(TENANT, conversation.id)
                    return next((e for e in events if e.type == EventType.EMAIL_SENT), None)

                sent_event = await _wait_for(sent, timeout=30.0)
                assert sent_event, "the approved reply was not sent"
                assert [a["filename"] for a in sent_event.payload.attachments] == names

                # 5. DELIVERED — the customer's inbox has a real MIME message with both PDFs.
                inbox = LocalMailStore(root).mailbox(CUSTOMER)
                [record] = inbox.records("Inbox")
                message = email.message_from_bytes(inbox.raw_bytes(record["id"]), policy=policy.default)
                assert message["Subject"].startswith("Re: Quote request")
                assert message["In-Reply-To"]
                delivered = {part.get_filename(): part.get_content() for part in message.iter_attachments()}
                assert delivered == vfs_bytes
                assert all(data.startswith(b"%PDF-") for data in delivered.values())

                print(
                    "\n[quote e2e] agent tool calls:", " → ".join(script.called),
                    "\n[quote e2e] approval:", approval.payload.description,
                    "\n[quote e2e] attachments:", [(a["filename"], a["size_bytes"], a.get("pages")) for a in preview["attachments"]],
                    "\n[quote e2e] option totals:", [o["total"] for o in _find(script.results["design_render_quote"][-1], "options")],
                )
                # The post-send bookkeeping ran without asking (auto-approved inside the workflow).
                assert await _wait_for(lambda: _completed(runtime, conversation.id, "crm.log_activity"), timeout=30.0)
                crm_state = json.loads((Path(_state_dir()) / "crm" / "crm.json").read_text())
                assert any(a.get("kind") == "quote_sent" for a in _all_activities(crm_state))
            finally:
                await supervisor.stop()
        finally:
            await setup.close_mcp_sessions()

    asyncio.run(scenario())


# --------------------------------------------------------------------------- utilities


async def _approval_payload(runtime, conversation_id: str, request_id: str | None):
    for event in await runtime.persistence.list_events(TENANT, conversation_id):
        if event.type == EventType.APPROVAL_REQUESTED and event.payload.request_id == request_id:
            return event.payload
    raise AssertionError(f"no approval.requested for {request_id}")


async def _grant(runtime, conversation_id: str, request_id: str | None, *, wake: bool) -> None:
    await runtime.conversation_manager.append_event(
        TENANT,
        conversation_id,
        create_event(
            conversation_id,
            EventType.APPROVAL_GRANTED,
            EventSource(kind="user", identity=OWNER),
            ApprovalGrantedPayload(request_id=request_id or "missing", granted_by=OWNER),
        ),
        dispatch_wake=wake,
    )


async def _completed(runtime, conversation_id: str, tool_name: str) -> bool:
    for event in await runtime.persistence.list_events(TENANT, conversation_id):
        if event.type == EventType.TOOL_CALL_COMPLETED and getattr(event.payload, "tool_name", None) == tool_name:
            return True
    return False


def _state_dir() -> str:
    import os

    return os.environ["AGENCY_STATE_DIR"]


def _all_activities(crm_state: Any) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    if isinstance(crm_state, dict):
        for key, value in crm_state.items():
            if key in ("activity", "activities") and isinstance(value, list):
                found.extend(v for v in value if isinstance(v, dict))
            else:
                found.extend(_all_activities(value))
    elif isinstance(crm_state, list):
        for value in crm_state:
            found.extend(_all_activities(value))
    return found

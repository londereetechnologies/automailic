"""Rehearse the quote workflow without a model API key.

    .venv/bin/python demo/travel_agency/setup_demo.py --preconfigure      # once
    .venv/bin/python demo/travel_agency/rehearse.py                       # stops at the approval card
    .venv/bin/python demo/travel_agency/rehearse.py --approve             # ...and sends it

Runs the real pipeline against the demo workspace — the Smith family's email lands in
the sandbox mailbox, the mailbox program classifies and files it and starts the workflow,
the agency's MCP tools price the trip and render the proposal, the reply waits for approval
— with a scripted stand-in for the model (scripted_agent.py). Start the demo server
afterwards to see the conversation, the rendered PDF and the approval card in the UI.

Stop the demo server before rehearsing: both would ingest the same mailbox.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
DEMO = Path(__file__).resolve().parent


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--home", default="~/.automailic-demo", help="demo workspace directory")
    parser.add_argument("--approve", action="store_true", help="approve the reply and send it")
    args = parser.parse_args()
    home = Path(args.home).expanduser().resolve()
    if not (home / ".castle-compass-demo").exists():
        raise SystemExit(f"{home} is not a demo workspace; run setup_demo.py --preconfigure first")
    os.environ["AUTOMAILIC_HOME"] = str(home)
    os.environ.setdefault("AGENCY_STATE_DIR", str(home / "agency-state"))
    sys.path[:0] = [str(REPO / "src"), str(DEMO)]

    from pydantic_ai.models.function import FunctionModel

    from automailic.agent_runtime import AgentRuntime, PydanticAIModelRunner
    from automailic.cli import close_runtime, require_saved_runtime
    from scripted_agent import QuoteAgentScript, classify_stand_in

    config, runtime = require_saved_runtime()
    script = QuoteAgentScript()
    runtime.agent_runtime = AgentRuntime(
        runtime.persistence,
        runtime.conversation_manager,
        runtime.prompt_assembler,
        runtime.tool_registry,
        PydanticAIModelRunner(FunctionModel(script), runtime.tool_registry),
        rules_engine=runtime.rules_engine,
        setup_service=runtime.setup_service,
    )
    runtime.conversation_manager.set_wake_dispatcher(runtime.agent_runtime.handle_trigger)
    runtime.conversation_manager.set_classifier(classify_stand_in)
    try:
        asyncio.run(_rehearse(config, runtime, script, home, approve=args.approve))
    finally:
        close_runtime(runtime)


async def _rehearse(config, runtime, script, home: Path, *, approve: bool) -> None:
    from automailic.bootstrap import bootstrap_all_tenants
    from automailic.drivers.local import deliver_local_message
    from automailic.events import ApprovalGrantedPayload, EventSource, EventType, create_event
    from automailic.ingest import MailWatchSupervisor, WatchStateStore
    from inquiries import AGENCY_ADDRESS, build_message

    tenant = config.tenant_id
    await bootstrap_all_tenants(runtime)  # what the server does at startup
    supervisor = MailWatchSupervisor(runtime, WatchStateStore(runtime.persistence), poll_interval=30.0)
    await supervisor.start()
    try:
        await asyncio.sleep(1.5)
        deliver_local_message(home / "data" / "local-mail", AGENCY_ADDRESS, build_message("smith-first-trip"))
        print("delivered the Smith family's quote request; the workflow is running…")
        deadline = time.monotonic() + 120
        found = None
        while found is None and time.monotonic() < deadline:
            for conversation in await runtime.persistence.list_conversations(tenant):
                for event in await runtime.persistence.list_events(tenant, conversation.id):
                    if event.type == EventType.APPROVAL_REQUESTED and (event.payload.preview or {}).get("kind") == "email":
                        found = (conversation, event)
            await asyncio.sleep(0.25)
        if found is None:
            raise SystemExit(f"no reply reached approval; the agent called {script.called}")
        conversation, approval = found
        print(f"agent: {' → '.join(script.called)}")
        print(f"awaiting approval: {approval.payload.description}")
        for attachment in approval.payload.preview["attachments"]:
            print(f"  - {attachment['filename']} ({attachment['size_bytes']:,} bytes, v{attachment['version']})")
        if not approve:
            print("\nOpen the demo UI to review and approve it (or re-run with --approve).")
            return
        await runtime.conversation_manager.append_event(
            tenant,
            conversation.id,
            create_event(
                conversation.id,
                EventType.APPROVAL_GRANTED,
                EventSource(kind="user", identity=config.user_id),
                ApprovalGrantedPayload(request_id=approval.payload.request_id, granted_by=config.user_id),
            ),
            dispatch_wake=True,
        )
        sent = [e for e in await runtime.persistence.list_events(tenant, conversation.id) if e.type == EventType.EMAIL_SENT]
        print("sent — open jane.smith@example.com's sandbox inbox to see it" if sent else "approval recorded")
    finally:
        await supervisor.stop()
        await runtime.setup_service.close_mcp_sessions()


if __name__ == "__main__":
    main()

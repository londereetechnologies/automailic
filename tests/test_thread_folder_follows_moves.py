"""A thread shows the folder the program filed it in, and follows every later move.

The mailbox program files mail as it lands — demo/travel_agency's quote workflow sends quote
requests to Quotes and supplier notices to Vendors (ConversationManager._apply_arrival_routing).
The conversation summary (the mail list, GET /api/conversations…, the folder filter) reads the
thread's folder from the event stream: where the thread's newest received message is now. So
the program's move is recorded as the same ``email.moved`` event the agent's ``email.move`` and
the operator's move (POST /api/mail/…/move) append, and the summary follows all of them.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from fastapi.testclient import TestClient

from automailic.api import ApiSettings, create_app
from automailic.bootstrap import bootstrap_all_tenants
from automailic.cli import LocalCliConfig, close_runtime, ensure_local_runtime
from automailic.conversation_manager import ConversationFilters, ConversationManager
from automailic.domain import Mailbox, RuleScope, Tenant, User
from automailic.drivers.local import LocalMailStore, compose_local_message, deliver_local_message, provision_local_mailbox
from automailic.email import RawMessage
from automailic.events import EmailMovedPayload, EventSource, EventType, create_event
from automailic.persistence import SQLitePersistenceDriver, ensure_async_persistence
from automailic.rules import RulesEngine
from automailic.tool_framework import ToolInvocationStatus

# The routing half of demo/travel_agency/quote_workflow.py, as a mailbox program.
PROGRAM = """# Mailbox program

## Classify inbound
```yaml
when: {folder: Inbox}
do:
  - classify:
      name: inbound-triage
      classes:
        quote_request: A customer asking us to plan or price a new vacation.
        vendor_notice: Mail from a supplier or partner about systems, policies or promotions.
        other: Anything else.
```

## Vendor notices
```yaml
when: {tag: vendor_notice}
do: [move: Vendors, set: {assistant: off}, stop]
```

## Quote requests
```yaml
when: {tag: quote_request}
do: [move: Quotes]
```
"""


async def classify_stand_in(spec: Any, text: str, *, tenant_id: str | None = None) -> list[str]:
    """The demo's stand-in for the classifier model (scripted_agent.classify_stand_in)."""
    del spec, tenant_id
    lowered = text.lower()
    if "travel professional" in lowered:
        return ["vendor_notice"]
    if any(word in lowered for word in ("quote", "vacation", "trip")):
        return ["quote_request"]
    return ["other"]


def _moves(events) -> list[dict[str, Any]]:
    return [event.payload.model_dump(mode="json") for event in events if event.type == EventType.EMAIL_MOVED]


# --------------------------------------------------------------------------- the conversation manager

TENANT = "tenant_a"


def _manager(tmp_path, *, router_fails: bool = False, program: str = PROGRAM):
    driver = SQLitePersistenceDriver(tmp_path / "conversation.db")
    driver.upsert_tenant(Tenant(id=TENANT, name="Tenant A"))
    driver.upsert_user(User(id="user_a", tenant_id=TENANT, email="quotes@agency.example"))
    driver.upsert_mailbox(
        Mailbox(id="mailbox_a", tenant_id=TENANT, user_id="user_a", provider="imap", address="quotes@agency.example")
    )
    persistence = ensure_async_persistence(driver)
    rules = RulesEngine(persistence)
    asyncio.run(rules.put_program_text(TENANT, RuleScope.mailbox("mailbox_a"), program))
    manager = ConversationManager(persistence, rules_engine=rules)
    manager.set_classifier(classify_stand_in)
    moved: list[tuple[str, str]] = []

    async def route(tenant_id: str, mailbox_id: str, provider_message_id: str, folder: str) -> None:
        if router_fails:
            raise RuntimeError("provider unavailable")
        moved.append((provider_message_id, folder))

    manager.set_router(route)
    return driver, manager, moved


def _raw(message_id: str, subject: str, body: str, *, sender: str = "Jane Smith <jane@example.com>", reply_to: str | None = None) -> RawMessage:
    headers = {
        "Message-ID": f"<{message_id}>",
        "From": sender,
        "To": "Quotes <quotes@agency.example>",
        "Subject": subject,
        "Date": "Sat, 26 Sep 2026 12:00:00 +0000",
    }
    if reply_to:
        headers["In-Reply-To"] = f"<{reply_to}>"
        headers["References"] = f"<{reply_to}>"
    return RawMessage(
        provider_message_id=f"provider-{message_id}", message_id=message_id, raw_headers=headers,
        text_body=body, folders=["Inbox"],
    )


QUOTE = ("quote-1@example.com", "Quote request: Walt Disney World, April", "Could you quote a vacation for four of us?")
NOTICE = (
    "notice-1@wdtc.example",
    "Portal maintenance this weekend",
    "Dear travel professional, the booking portal is down on Saturday night.",
)


def _summary_folder(manager: ConversationManager, conversation_id: str) -> str | None:
    return asyncio.run(manager.get_mail_summary_fields(TENANT, conversation_id)).folder


def test_the_summary_shows_the_folder_the_program_moved_the_thread_to(tmp_path) -> None:
    _, manager, moved = _manager(tmp_path)

    quote = asyncio.run(manager.ingest_message("mailbox_a", _raw(*QUOTE)))
    notice = asyncio.run(manager.ingest_message("mailbox_a", _raw(*NOTICE, sender="WDTC <news@wdtc.example>")))
    other = asyncio.run(manager.ingest_message("mailbox_a", _raw("lunch@example.com", "Lunch on Friday?", "Are you free?")))

    assert moved == [("provider-quote-1@example.com", "Quotes"), ("provider-notice-1@wdtc.example", "Vendors")]
    assert _summary_folder(manager, quote.conversation_id) == "Quotes"
    assert _summary_folder(manager, notice.conversation_id) == "Vendors"
    assert _summary_folder(manager, other.conversation_id) == "Inbox"  # nothing moved it
    # The folder filter of the conversation list reads the same thing.
    assert asyncio.run(manager.get_conversation_folder(TENANT, quote.conversation_id)) == "Quotes"
    filed = asyncio.run(manager.list_conversations(TENANT, ConversationFilters(folder="Quotes")))
    assert [row.id for row in filed] == [quote.conversation_id]
    inbox = asyncio.run(manager.list_conversations(TENANT, ConversationFilters(folder="Inbox")))
    assert [row.id for row in inbox] == [other.conversation_id]

    # The thread's record of the move is the email.moved event every move path appends.
    events = asyncio.run(manager.get_events(TENANT, quote.conversation_id))
    [move] = [event for event in events if event.type == EventType.EMAIL_MOVED]
    assert move.source == EventSource(kind="system", identity="rules-engine")
    assert move.payload.model_dump(mode="json") == {
        "message_id": "quote-1@example.com", "from_folder": "Inbox", "to_folder": "Quotes",
    }
    summary = asyncio.run(manager.get_mail_summary_fields(TENANT, quote.conversation_id))
    assert (summary.message_count, summary.unread_count) == (1, 1)  # a move is not mail


def test_a_reply_is_filed_again_and_only_a_move_of_the_newest_message_moves_the_thread(tmp_path) -> None:
    _, manager, moved = _manager(tmp_path)
    quote = asyncio.run(manager.ingest_message("mailbox_a", _raw(*QUOTE)))
    assert _summary_folder(manager, quote.conversation_id) == "Quotes"

    # A reply threads into the same conversation and arrives in the Inbox; the thread's
    # quote_request tag files it in Quotes too, so the thread stays there.
    reply = _raw("quote-2@example.com", "Re: April", "Thanks, talk soon.", reply_to=QUOTE[0])
    again = asyncio.run(manager.ingest_message("mailbox_a", reply))
    assert again.conversation_id == quote.conversation_id and not again.created
    assert moved[-1] == ("provider-quote-2@example.com", "Quotes")
    assert _summary_folder(manager, quote.conversation_id) == "Quotes"
    assert len(_moves(asyncio.run(manager.get_events(TENANT, quote.conversation_id)))) == 2

    def move(message_id: str, to_folder: str) -> None:
        asyncio.run(
            manager.append_event(
                TENANT,
                quote.conversation_id,
                create_event(
                    quote.conversation_id,
                    EventType.EMAIL_MOVED,
                    EventSource(kind="user", identity="user_a"),
                    EmailMovedPayload(message_id=message_id, from_folder="Quotes", to_folder=to_folder),
                ),
                dispatch_wake=False,
            )
        )

    # Moving an older message of the thread leaves the thread where its newest mail is…
    move("quote-1@example.com", "Archive")
    assert _summary_folder(manager, quote.conversation_id) == "Quotes"
    # …moving the newest one moves the thread, however the mover wrote the Message-ID (the mail
    # API records the provider's raw header value).
    move("<Quote-2@Example.com>", "Archive")
    assert _summary_folder(manager, quote.conversation_id) == "Archive"
    assert asyncio.run(manager.get_conversation_folder(TENANT, quote.conversation_id)) == "Archive"


def test_the_summary_never_claims_a_move_that_did_not_happen(tmp_path) -> None:
    driver, manager, moved = _manager(tmp_path, router_fails=True)
    quote = asyncio.run(manager.ingest_message("mailbox_a", _raw(*QUOTE)))
    assert moved == []
    assert _summary_folder(manager, quote.conversation_id) == "Inbox"
    assert _moves(asyncio.run(manager.get_events(TENANT, quote.conversation_id))) == []
    # The next agent run still has the move to do (unchanged: nothing marked it applied).
    assert "applied_routing" not in driver.get_conversation(TENANT, quote.conversation_id).metadata

    # History (backfill) is never routed…
    _, manager, moved = _manager(tmp_path / "second")
    old = asyncio.run(manager.ingest_message("mailbox_a", _raw("old@example.com", *QUOTE[1:]), backfill=True))
    assert moved == [] and _summary_folder(manager, old.conversation_id) == "Inbox"
    # …and a reply that lands straight in Quotes, where the thread's tag would file it, stays put.
    quote = asyncio.run(manager.ingest_message("mailbox_a", _raw(*QUOTE)))
    in_place = _raw("quote-2@example.com", "Re: April", "Thanks.", reply_to=QUOTE[0]).model_copy(update={"folders": ["Quotes"]})
    reply = asyncio.run(manager.ingest_message("mailbox_a", in_place))
    assert "quote-requests" in reply.matched_rules  # the step's `move: Quotes` did fire…
    assert moved == [("provider-quote-1@example.com", "Quotes")]  # …but only the first message moved
    assert _summary_folder(manager, quote.conversation_id) == "Quotes"
    assert [move["message_id"] for move in _moves(asyncio.run(manager.get_events(TENANT, quote.conversation_id)))] == [QUOTE[0]]


def test_a_move_already_recorded_by_an_inline_agent_run_is_not_recorded_twice(tmp_path) -> None:
    # The same program, with the assistant starting on arrival (as the demo's workflow does).
    on_arrival = PROGRAM.replace("do: [move: Quotes]", "do: [move: Quotes, set: {assistant: on-arrival}]")
    driver, manager, _ = _manager(tmp_path, program=on_arrival)
    driver.set_config(TENANT, "automation.default_mode", "automated")

    async def agent_run(tenant_id: str, conversation_id: str, trigger, event) -> None:
        # What the run's routing step does first: email.move, which records its own move.
        await manager.append_event(
            tenant_id,
            conversation_id,
            create_event(
                conversation_id,
                EventType.EMAIL_MOVED,
                EventSource(kind="agent", identity="run_1"),
                EmailMovedPayload(message_id=QUOTE[0], from_folder="Inbox", to_folder="Quotes"),
            ),
            dispatch_wake=False,
        )

    manager.set_wake_dispatcher(agent_run)
    quote = asyncio.run(manager.ingest_message("mailbox_a", _raw(*QUOTE)))
    events = asyncio.run(manager.get_events(TENANT, quote.conversation_id))
    # One record of the move: the run's own; the arrival routing that followed added none.
    assert [event.source.kind for event in events if event.type == EventType.EMAIL_MOVED] == ["agent"]
    assert _moves(events) == [{"message_id": QUOTE[0], "from_folder": "Inbox", "to_folder": "Quotes"}]
    assert _summary_folder(manager, quote.conversation_id) == "Quotes"


# --------------------------------------------------------------------------- the real sandbox mailbox + API

WORKSPACE = "castle"
AGENCY = "quotes@castleandcompass.example"
HEADERS = {"X-Tenant-Id": WORKSPACE}


@pytest.fixture
def sandbox(tmp_path):
    config = LocalCliConfig(
        data_dir=str(tmp_path / "data"),
        sensitive_config_path=str(tmp_path / "sensitive-config.json"),
        tenant_id=WORKSPACE,
        tenant_name="Castle & Compass",
        user_id="operator",
        user_email="ops@castleandcompass.example",
    )
    runtime = ensure_local_runtime(config)
    root = config.data_path / "local-mail"
    asyncio.run(provision_local_mailbox(runtime, WORKSPACE, address=AGENCY, root=root))
    # No model: the program's classifier is the demo's stand-in, and no agent run starts.
    runtime.conversation_manager.set_classifier(classify_stand_in)
    runtime.conversation_manager.set_wake_dispatcher(None)
    try:
        yield runtime, root
    finally:
        close_runtime(runtime)


def test_the_api_shows_where_the_program_filed_each_thread_and_follows_later_moves(sandbox) -> None:
    runtime, root = sandbox

    async def arrive(message) -> tuple[str, str]:
        provider_id = deliver_local_message(root, AGENCY, message)
        driver = await runtime.driver_manager.get_driver(WORKSPACE, "primary")
        result = await runtime.conversation_manager.ingest_message("primary", await driver.get_message("primary", provider_id))
        return provider_id, result.conversation_id

    async def setup() -> dict[str, tuple[str, str]]:
        await bootstrap_all_tenants(runtime)
        driver = await runtime.driver_manager.get_driver(WORKSPACE, "primary")
        for folder in ("Quotes", "Vendors"):
            await driver.create_folder("primary", folder)
        written = await runtime.setup_service.put_program_document(
            WORKSPACE, PROGRAM, actor="operator", scope=RuleScope.mailbox("primary")
        )
        assert written.get("applied") and not written.get("errors"), written
        return {
            "quote": await arrive(compose_local_message(sender="Jane Smith <jane@example.com>", to=AGENCY, subject=QUOTE[1], text=QUOTE[2])),
            "notice": await arrive(compose_local_message(sender="WDTC <news@wdtc.example>", to=AGENCY, subject=NOTICE[1], text=NOTICE[2])),
            "other": await arrive(compose_local_message(sender="Bob <bob@example.com>", to=AGENCY, subject="Lunch on Friday?", text="Are you free?")),
        }

    threads = asyncio.run(setup())
    mailbox = LocalMailStore(root).mailbox(AGENCY)
    assert [row["id"] for row in mailbox.records("Quotes")] == [threads["quote"][0]]
    assert [row["id"] for row in mailbox.records("Vendors")] == [threads["notice"][0]]

    with TestClient(create_app(runtime, ApiSettings(docs_enabled=False))) as client:
        def folder_of(name: str) -> str | None:
            response = client.get(f"/api/conversations/{threads[name][1]}", headers=HEADERS)
            assert response.status_code == 200, response.text
            return response.json()["folder"]

        def listed(folder: str) -> set[str]:
            response = client.get("/api/conversations", params={"kind": "mail", "folder": folder}, headers=HEADERS)
            assert response.status_code == 200, response.text
            return {row["conversation_id"] for row in response.json()["conversations"]}

        assert (folder_of("quote"), folder_of("notice"), folder_of("other")) == ("Quotes", "Vendors", "Inbox")
        assert listed("Quotes") == {threads["quote"][1]} and listed("Vendors") == {threads["notice"][1]}
        assert listed("Inbox") == {threads["other"][1]}

        # Later, the operator files the quote away from the mail view…
        moved = client.post(f"/api/mail/primary/messages/{threads['quote'][0]}/move", json={"folder": "Archive"}, headers=HEADERS)
        assert moved.status_code == 200, moved.text
        assert folder_of("quote") == "Archive" and listed("Quotes") == set()

        # …and the assistant moves the vendor notice back to the Inbox with email.move.
        notice_message_id = next(
            record.message_id
            for record in asyncio.run(runtime.persistence.list_messages_by_conversation(WORKSPACE, threads["notice"][1]))
        )
        outcome = asyncio.run(
            runtime.tool_registry.invoke_tool(
                threads["notice"][1], "run_1", "email.move", {"message_id": notice_message_id, "folder": "Inbox"}
            )
        )
        assert outcome.status == ToolInvocationStatus.COMPLETED, outcome.result
        assert folder_of("notice") == "Inbox" and listed("Inbox") == {threads["notice"][1], threads["other"][1]}

    assert {row["id"] for row in LocalMailStore(root).mailbox(AGENCY).records("Archive")} == {threads["quote"][0]}

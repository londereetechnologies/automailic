"""The local sandbox mailbox through the real runtime: connection setup + the Inbox-gating
healthcheck, the mail-watch supervisor's ingestion, a program ``move:`` at arrival, and the
mail API the web UI uses (Inbox, folders, thread view, attachments, reply, Sent)."""

from __future__ import annotations

import asyncio
import base64
import time

import pytest
from fastapi.testclient import TestClient

from automailic.api import ApiSettings, create_app
from automailic.bootstrap import build_tool_readiness
from automailic.cli import LocalCliConfig, close_runtime, ensure_local_runtime
from automailic.domain import RuleScope
from automailic.drivers.common import get_attachment_bytes
from automailic.drivers.local import (
    LocalMailboxConflictError,
    LocalMailStore,
    compose_local_message,
    deliver_local_message,
    provision_local_mailbox,
)
from automailic.events import EventType
from automailic.ingest import MailWatchSupervisor, WatchStateStore

TENANT = "castle"
AGENCY = "quotes@castleandcompass.example"
CUSTOMER = "jane@example.com"
PDF = b"%PDF-1.7\n" + bytes(range(256)) * 4 + b"%%EOF"
HEADERS = {"X-Tenant-Id": TENANT}


@pytest.fixture
def workspace(tmp_path):
    config = LocalCliConfig(
        data_dir=str(tmp_path / "data"),
        sensitive_config_path=str(tmp_path / "sensitive-config.json"),
        tenant_id=TENANT,
        tenant_name="Castle & Compass",
        user_id="operator",
        user_email="ops@castleandcompass.example",
    )
    runtime = ensure_local_runtime(config)
    root = config.data_path / "local-mail"
    asyncio.run(
        provision_local_mailbox(runtime, TENANT, address=AGENCY, display_name="Castle & Compass Quotes", root=root)
    )
    try:
        yield runtime, root
    finally:
        close_runtime(runtime)


def _quote_request(subject: str = "Quote request: Scottish Highlands", **kwargs):
    kwargs.setdefault("text", "Two adults, 7 nights in mid-May. Budget around 4k.")
    return compose_local_message(sender="Jane Smith <jane@example.com>", to=AGENCY, subject=subject, **kwargs)


async def _wait_for(predicate, *, timeout: float = 8.0, interval: float = 0.05):
    deadline = time.monotonic() + timeout
    while True:
        result = await predicate()
        if result or time.monotonic() >= deadline:
            return result
        await asyncio.sleep(interval)


async def _mail_conversations(runtime) -> list:
    return [c for c in await runtime.persistence.list_conversations(TENANT) if c.mailbox_id == "primary"]


def test_provisioning_connects_the_workspace_and_passes_the_inbox_healthcheck(tmp_path, workspace) -> None:
    runtime, root = workspace

    async def scenario() -> None:
        [mailbox] = [m for m in await runtime.persistence.list_mailboxes(TENANT) if m.provider != "system"]
        assert (mailbox.id, mailbox.provider, mailbox.address) == ("primary", "local", AGENCY)
        assert mailbox.connection_config_ref
        assert (await runtime.setup_service.healthcheck_mailbox(TENANT))["ok"] is True
        assert (root / AGENCY / "index.json").is_file()

        # Idempotent for the same address; a different mailbox is refused, never swapped in.
        again = await provision_local_mailbox(runtime, TENANT, address=AGENCY, root=root)
        assert again["healthcheck"]["ok"] and again["mailbox_id"] == "primary"
        with pytest.raises(LocalMailboxConflictError):
            await provision_local_mailbox(runtime, TENANT, address="sales@castleandcompass.example", root=root)

        # Capabilities drive tool readiness truthfully: mailbox tools on, calendar/contacts off.
        probe = build_tool_readiness(runtime.persistence, runtime.driver_manager)
        unmet = await probe(TENANT, mailbox)
        assert "mailbox" not in unmet and "mailbox:labels" not in unmet and "mailbox:search" not in unmet
        assert {"mailbox:calendar", "mailbox:contacts"} <= unmet

    asyncio.run(scenario())


def test_supervisor_ingests_local_mail_within_seconds(workspace) -> None:
    runtime, root = workspace
    history = deliver_local_message(root, AGENCY, _quote_request("An older enquiry"))

    async def scenario() -> None:
        store = WatchStateStore(runtime.persistence)
        # The production default interval: the driver's own ~1 s cadence must win.
        supervisor = MailWatchSupervisor(runtime, store, poll_interval=30.0)
        await supervisor.start()
        try:
            synced = await _wait_for(
                lambda: _state_extra(store, "initial_sync"), timeout=10.0
            )
            assert synced and synced["listed"] == 1 and synced["ingested"] == 1  # history, backfilled

            started = time.monotonic()
            live = deliver_local_message(root, AGENCY, _quote_request(attachments=[("brief.pdf", PDF)]))

            async def ingested():
                # Done when its received event is in, not just its conversation: the
                # conversation row is written first, before the message and attachments.
                fresh = [c for c in await _mail_conversations(runtime) if c.subject != "An older enquiry"]
                return len(fresh) == 1 and bool(
                    await runtime.conversation_manager.get_events(
                        TENANT, fresh[0].id, type_filter=[EventType.EMAIL_RECEIVED]
                    )
                )

            assert await _wait_for(ingested, timeout=8.0)
            assert time.monotonic() - started < 5.0

            conversations = {c.subject: c for c in await _mail_conversations(runtime)}
            assert set(conversations) == {"An older enquiry", "Quote request: Scottish Highlands"}
            conversation = conversations["Quote request: Scottish Highlands"]
            [record] = await runtime.persistence.list_messages_by_conversation(TENANT, conversation.id)
            assert record.from_address == CUSTOMER
            assert [ref.provider_message_id for ref in record.provider_refs] == [live]
            received = await runtime.conversation_manager.get_events(
                TENANT, conversation.id, type_filter=[EventType.EMAIL_RECEIVED]
            )
            assert len(received) == 1
            assert history != live
        finally:
            await supervisor.stop()

    asyncio.run(scenario())


async def _state_extra(store: WatchStateStore, key: str):
    state = await store.get(TENANT, "primary")
    return None if state is None else state.extra.get(key)


PROGRAM = """# Mailbox program: quotes@castleandcompass.example

## quote requests
```yaml
when: { subject: "quote request" }
do: [move: Quotes]
```
"""


def test_program_move_runs_at_arrival_against_the_local_mailbox(workspace) -> None:
    runtime, root = workspace

    async def scenario() -> None:
        driver = await runtime.driver_manager.get_driver(TENANT, "primary")
        await driver.create_folder("primary", "Quotes")
        written = await runtime.setup_service.put_program_document(
            TENANT, PROGRAM, actor="operator", scope=RuleScope.mailbox("primary")
        )
        # The folder check ran against the live sandbox mailbox: no "unchecked" warning.
        assert written.get("applied") and not written.get("errors") and not written.get("warnings")

        supervisor = MailWatchSupervisor(runtime, WatchStateStore(runtime.persistence), poll_interval=0.05)
        await supervisor.start()
        try:
            await asyncio.sleep(0.2)
            quote = deliver_local_message(root, AGENCY, _quote_request())
            other = deliver_local_message(root, AGENCY, _quote_request("Hello from Bob"))

            async def both_ingested():
                return len(await _mail_conversations(runtime)) == 2

            assert await _wait_for(both_ingested)
        finally:
            await supervisor.stop()

        mailbox = LocalMailStore(root).mailbox(AGENCY)
        assert [row["id"] for row in mailbox.records("Quotes")] == [quote]
        assert [row["id"] for row in mailbox.records("Inbox")] == [other]
        routed = {c.subject: c for c in await _mail_conversations(runtime)}
        assert routed["Quote request: Scottish Highlands"].rules_applied == ["quote-requests"]
        assert routed["Hello from Bob"].rules_applied == []

    asyncio.run(scenario())


def test_mail_api_serves_the_local_mailbox_like_a_provider(workspace) -> None:
    runtime, root = workspace
    app = create_app(runtime, ApiSettings(docs_enabled=False, mail_watch_enabled=True))
    with TestClient(app) as client:
        mailboxes = client.get("/api/mail/mailboxes", headers=HEADERS).json()["mailboxes"]
        assert {"mailbox_id": "primary", "provider": "local", "address": AGENCY} == {
            key: next(m for m in mailboxes if m["mailbox_id"] == "primary")[key]
            for key in ("mailbox_id", "provider", "address")
        }
        assert client.post("/api/mail/primary/healthcheck", headers=HEADERS).json()["ok"] is True
        folders = client.get("/api/mail/primary/folders", headers=HEADERS).json()
        assert [node["name"] for node in folders["tree"]] == ["Inbox", "Sent", "Drafts", "Archive", "Junk", "Deleted"]

        # Jane writes from her own sandbox mailbox, so Automailic' reply has somewhere to land.
        sent = LocalMailStore(root).send(_quote_request(attachments=[("brief.pdf", PDF)]))
        provider_id = sent.delivered[AGENCY]

        # The app's own mail watcher ingests it: the Inbox row gains its conversation.
        deadline = time.monotonic() + 8.0
        row = None
        while time.monotonic() < deadline:
            rows = client.get("/api/mail/primary/messages", params={"folder": "Inbox"}, headers=HEADERS).json()["messages"]
            row = next((r for r in rows if r["provider_message_id"] == provider_id), None)
            if row is not None and row.get("conversation"):
                break
            time.sleep(0.1)
        assert row is not None and row["conversation"], row
        assert row["from_name"] == "Jane Smith" and row["has_attachments"] is True
        conversation_id = row["conversation"]["conversation_id"]

        detail = client.get(f"/api/mail/primary/messages/{provider_id}", headers=HEADERS).json()
        assert detail["message"]["raw_headers"]["Subject"] == "Quote request: Scottish Highlands"
        attachments = client.get(f"/api/mail/primary/messages/{provider_id}/attachments", headers=HEADERS).json()
        [attachment] = attachments["attachments"]
        assert attachment["filename"] == "brief.pdf"
        download = client.get(
            f"/api/mail/primary/messages/{provider_id}/attachments/{attachment['id']}",
            params={"download": "true"},
            headers=HEADERS,
        )
        assert download.status_code == 200 and download.content == PDF

        reply = client.post(
            "/api/mail/primary/reply",
            json={
                "in_reply_to_message_id": provider_id,
                "body": "Your quote is attached.",
                "attachments": [
                    {"filename": "quote.pdf", "mime_type": "application/pdf", "content_base64": base64.b64encode(PDF).decode()}
                ],
            },
            headers=HEADERS,
        )
        assert reply.status_code == 200, reply.text
        assert reply.json()["conversation_id"] == conversation_id

        sent = client.get("/api/mail/primary/messages", params={"folder": "Sent"}, headers=HEADERS).json()["messages"]
        assert [m["subject"] for m in sent] == ["Re: Quote request: Scottish Highlands"]
        moved = client.post(
            f"/api/mail/primary/messages/{provider_id}/move", json={"folder": "Archive"}, headers=HEADERS
        )
        assert moved.status_code == 200
        assert moved.json()["provider_message_id"] == provider_id  # sandbox ids survive a move
        tree = {node["name"]: node for node in client.get("/api/mail/primary/folders", headers=HEADERS).json()["tree"]}
        assert (tree["Inbox"]["total"], tree["Archive"]["total"], tree["Sent"]["total"]) == (0, 1, 1)

    # The customer's sandbox mailbox received the reply, threaded, with the PDF intact.
    customer = LocalMailStore(root).mailbox(CUSTOMER)
    [received] = customer.records("Inbox")
    assert received["subject"] == "Re: Quote request: Scottish Highlands"
    assert received["in_reply_to"] and received["thread_id"]
    assert get_attachment_bytes(customer.raw_bytes(received["id"]), "1") == PDF


def test_mail_list_keyword_search_pages_and_filters_in_the_open_folder(workspace) -> None:
    runtime, root = workspace
    for n in range(5):
        deliver_local_message(root, AGENCY, _quote_request(f"Highlands trip {n}"))
    deliver_local_message(root, AGENCY, _quote_request("Lisbon weekend", text="City break."))
    app = create_app(runtime, ApiSettings(docs_enabled=False, mail_watch_enabled=False))
    with TestClient(app) as client:
        def page(**params):
            response = client.get("/api/mail/primary/messages", params={"folder": "Inbox", **params}, headers=HEADERS)
            assert response.status_code == 200, response.text
            return response.json()

        first = page(q="highlands", page_size=2)
        assert [m["subject"] for m in first["messages"]] == ["Highlands trip 4", "Highlands trip 3"]
        assert first["total"] == 5 and first["next_cursor"]
        subjects = [m["subject"] for m in first["messages"]]
        cursor = first["next_cursor"]
        while cursor:
            more = page(q="highlands", page_size=2, cursor=cursor)
            subjects += [m["subject"] for m in more["messages"]]
            cursor = more["next_cursor"]
        assert subjects == [f"Highlands trip {n}" for n in range(4, -1, -1)]

        # Nothing matches: an empty page, not an error. Elsewhere in the folder: no match.
        assert page(q="zanzibar") == {"mailbox_id": "primary", "messages": [], "next_cursor": None, "total": 0}
        assert page(q="highlands", folder="Archive")["messages"] == []
        # Read/flag filters still hold while searching (everything here is unread).
        assert page(q="highlands", show="read")["messages"] == []
        assert len(page(q="highlands", show="unread")["messages"]) == 5
        # A blank box lists the whole folder.
        assert len(page(q="   ")["messages"]) == 6


def test_reply_all_recipients_and_headers_for_the_composer(workspace) -> None:
    """The composer's Reply all prefill (To = Reply-To/From, Cc = everyone else, never the
    mailbox itself) and the View headers modal's /headers read, against the sandbox."""
    runtime, root = workspace
    message = compose_local_message(
        sender="Jane Smith <jane@example.com>",
        to=[f"Quotes <{AGENCY.upper()}>", '"Doe, Bob" <bob@example.com>'],
        cc=["carol@example.com", "BOB@example.com"],
        subject="Group trip",
        text="Five of us this time.",
    )
    message["Reply-To"] = "Trips Desk <trips@example.com>"
    provider_id = deliver_local_message(root, AGENCY, message)

    app = create_app(runtime, ApiSettings(docs_enabled=False))
    with TestClient(app) as client:
        base = f"/api/mail/primary/messages/{provider_id}"
        reply = client.get(f"{base}/reply-recipients", headers=HEADERS)
        assert reply.status_code == 200, reply.text
        assert reply.json() == {"to": ["trips@example.com"], "cc": []}

        reply_all = client.get(f"{base}/reply-recipients", params={"all": "true"}, headers=HEADERS).json()
        assert reply_all == {"to": ["trips@example.com"], "cc": ["bob@example.com", "carol@example.com"]}

        headers = client.get(f"{base}/headers", headers=HEADERS)
        assert headers.status_code == 200, headers.text
        raw = headers.json()["headers"]
        assert raw["Subject"] == "Group trip" and raw["Reply-To"] == "Trips Desk <trips@example.com>"

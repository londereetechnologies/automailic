"""Contract tests for the local sandbox mailbox driver (src/automailic/drivers/local.py).

A sandbox mailbox is a directory of real RFC 822 files plus a JSON index, so everything here
runs against the filesystem under ``tmp_path`` — no network, no provider fakes.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import threading
import time
from datetime import datetime, timedelta, timezone
from email import policy
from email.parser import BytesParser
from email.utils import parsedate_to_datetime

import pytest

from automailic.domain import Mailbox, Tenant, User
from automailic.drivers import local as local_module
from automailic.drivers.common import get_attachment_bytes
from automailic.drivers.local import (
    LocalMailboxNotFoundError,
    LocalMailDriver,
    LocalMailDriverConfig,
    LocalMailStore,
    compose_local_message,
    deliver_local_message,
    normalize_local_address,
)
from automailic.drivers.manager import AsyncPersistedMailboxDriverManager, PersistedMailboxDriverManager
from automailic.email import (
    CredentialBundle,
    EmailDriverError,
    EmailNotFoundError,
    OutboundAttachment,
    OutboundMessage,
    ensure_async_email_driver,
)
from automailic.ingest.contract import watch_poll_interval_for
from automailic.persistence import SQLitePersistenceDriver

AGENCY = "quotes@castleandcompass.example"
CUSTOMER = "jane@example.com"
# Every byte value, a CRLF and a NUL: base64 transport must hand back exactly these bytes.
PDF = b"%PDF-1.7\n" + bytes(range(256)) * 8 + b"\r\n\x00%%EOF"


def _driver(root, **overrides) -> LocalMailDriver:
    return LocalMailDriver(
        LocalMailDriverConfig(
            mailbox_id="primary",
            email_address=AGENCY,
            display_name="Castle & Compass Quotes",
            root_dir=str(root),
            **overrides,
        )
    )


async def _connected(root, **overrides) -> LocalMailDriver:
    driver = _driver(root, **overrides)
    await driver.connect(CredentialBundle(kind="local"))
    return driver


def _request(subject: str = "Quote request: Highlands", **kwargs):
    kwargs.setdefault("text", "Two adults, 7 nights in mid-May.")
    return compose_local_message(sender="Jane Smith <jane@example.com>", to=AGENCY, subject=subject, **kwargs)


def _parse(raw: bytes):
    return BytesParser(policy=policy.default).parsebytes(raw)


def test_delivered_mail_round_trips_headers_bodies_and_attachment_bytes(tmp_path) -> None:
    LocalMailStore(tmp_path).create_mailbox(AGENCY, "Castle & Compass Quotes")
    budget = b"trip,nights\r\nHighlands,7\r\n"
    message = _request(
        html="<p>Two adults, <b>mid-May</b>.</p>",
        attachments=[("brief.pdf", PDF), ("budget.csv", budget, "text/csv")],
    )
    provider_id = deliver_local_message(tmp_path, AGENCY, message)

    async def scenario() -> None:
        driver = await _connected(tmp_path)
        [item] = await driver.list_messages("primary")
        assert item.provider_message_id == provider_id
        assert (item.from_address, item.from_name) == (CUSTOMER, "Jane Smith")
        assert item.subject == "Quote request: Highlands"
        assert item.has_attachments and item.attachment_count == 2
        assert item.flags["read"] is False
        assert item.snippet == "Two adults, 7 nights in mid-May."
        assert item.thread_id and item.thread_id.startswith("t-")

        raw = await driver.get_message("primary", provider_id)
        assert raw.message_id == message["Message-ID"]
        assert raw.folders == ["Inbox"]
        assert raw.text_body.strip() == "Two adults, 7 nights in mid-May."
        assert "<b>mid-May</b>" in (raw.html_body or "")
        assert raw.provider_metadata["conversation_id"] == item.thread_id
        assert [a.filename for a in raw.attachments] == ["brief.pdf", "budget.csv"]
        assert raw.attachments[0].mime_type == "application/pdf"
        assert await driver.get_attachment("primary", provider_id, raw.attachments[0].id) == PDF
        assert await driver.get_attachment("primary", provider_id, raw.attachments[1].id) == budget
        assert await driver.get_message_body("primary", provider_id, format="text") == raw.text_body
        assert (await driver.get_message_headers("primary", provider_id))["Subject"] == "Quote request: Highlands"
        with pytest.raises(EmailNotFoundError):
            await driver.get_attachment("primary", provider_id, "99")
        with pytest.raises(EmailNotFoundError):
            await driver.get_message("primary", "../index")
        with pytest.raises(EmailNotFoundError):
            await driver.get_message("some-other-mailbox", provider_id)

    asyncio.run(scenario())

    # The store holds the real RFC 822 message, CRLF line endings and all.
    stored = (tmp_path / AGENCY / "messages" / f"{provider_id}.eml").read_bytes()
    assert b"\r\nSubject: Quote request: Highlands\r\n" in stored
    assert get_attachment_bytes(stored, "1") == PDF
    index = json.loads((tmp_path / AGENCY / "index.json").read_text())
    assert index["messages"][provider_id]["folder"] == "Inbox"


def test_send_reply_threads_files_sent_and_delivers_to_a_local_recipient(tmp_path) -> None:
    store = LocalMailStore(tmp_path)
    store.create_mailbox(AGENCY, "Castle & Compass Quotes")
    request = _request()
    sent = store.send(request)  # Jane becomes a sandbox mailbox with the request in her Sent
    assert sent.delivered == {AGENCY: sent.delivered[AGENCY]} and sent.sent_copy

    async def scenario() -> None:
        driver = await _connected(tmp_path)
        [inbound] = await driver.list_messages("primary")
        before = datetime.now(timezone.utc)
        reply_id = await driver.send_reply(
            "primary",
            inbound.provider_message_id,
            OutboundMessage(
                to=["Jane Smith <jane@example.com>"],
                bcc=["audit@castleandcompass.example"],
                subject="Quote request: Highlands",
                text_body="Your quote is attached.",
                attachments=[OutboundAttachment(filename="quote.pdf", mime_type="application/pdf", content=PDF)],
            ),
        )
        assert reply_id.startswith("<") and reply_id.endswith("@castleandcompass.example>")

        [sent_item] = await driver.list_messages("primary", folder="Sent")
        assert sent_item.thread_id == inbound.thread_id
        headers = (await driver.get_message("primary", sent_item.provider_message_id)).raw_headers
        assert headers["Message-ID"] == reply_id
        assert headers["In-Reply-To"] == request["Message-ID"]
        assert headers["References"] == request["Message-ID"]
        assert headers["Subject"] == "Re: Quote request: Highlands"
        assert headers["From"] == "Castle & Compass Quotes <quotes@castleandcompass.example>"
        assert headers["Bcc"] == "audit@castleandcompass.example"  # the sender's copy keeps Bcc
        assert abs(parsedate_to_datetime(headers["Date"]) - before) < timedelta(minutes=1)
        assert await driver.get_attachment("primary", sent_item.provider_message_id, "1") == PDF
        assert (await driver.get_flags("primary", inbound.provider_message_id))["answered"] is True
        # Sent mail is not an Inbox arrival: the watch feed stays quiet.
        assert (await driver.list_messages("primary"))[0].provider_message_id == inbound.provider_message_id

        return reply_id

    reply_id = asyncio.run(scenario())

    jane = store.mailbox(CUSTOMER)
    [received] = jane.records("Inbox")
    delivered = _parse(jane.raw_bytes(received["id"]))
    assert delivered["Message-ID"] == reply_id
    assert delivered["In-Reply-To"] == request["Message-ID"]
    assert "Bcc" not in delivered  # recipients never see the Bcc list
    assert get_attachment_bytes(jane.raw_bytes(received["id"]), "1") == PDF
    # Both mailboxes agree on the thread.
    assert received["thread_id"] == jane.records("Sent")[0]["thread_id"]
    # A recipient outside the sandbox is "sent" with nowhere local to deliver.
    assert sorted(path.name for path in tmp_path.iterdir()) == sorted([AGENCY, CUSTOMER])


def test_folders_flags_labels_move_archive_and_delete(tmp_path) -> None:
    LocalMailStore(tmp_path).create_mailbox(AGENCY)
    ids = [
        deliver_local_message(tmp_path, AGENCY, _request(f"Trip {n}"))
        for n in range(3)
    ]

    async def scenario() -> None:
        driver = await _connected(tmp_path)
        assert await driver.list_folders("primary") == ["Inbox", "Sent", "Drafts", "Archive", "Junk", "Deleted"]
        assert await driver.create_folder("primary", "Clients") == "Clients"
        assert await driver.create_folder("primary", "VIP", parent_id="Clients") == "Clients/VIP"
        with pytest.raises(EmailDriverError):
            await driver.create_folder("primary", "clients")  # names are case-insensitive
        with pytest.raises(EmailDriverError):
            await driver.create_folder("primary", "a/b")
        with pytest.raises(EmailDriverError):
            await driver.delete_folder("primary", "Inbox")
        with pytest.raises(EmailDriverError):
            await driver.rename_folder("primary", "trash", "Bin")  # alias of the system Deleted

        await driver.move_message("primary", ids[0], "Clients/VIP")
        await driver.archive_message("primary", ids[1])
        await driver.delete_message("primary", ids[2])
        assert (await driver.get_message("primary", ids[0])).folders == ["Clients/VIP"]
        assert (await driver.get_message("primary", ids[1])).folders == ["Archive"]
        assert (await driver.get_message("primary", ids[2])).folders == ["Deleted"]
        await driver.move_message("primary", ids[1], "junkemail")  # Graph's well-known name
        assert (await driver.get_message("primary", ids[1])).folders == ["Junk"]
        with pytest.raises(EmailNotFoundError):
            await driver.move_message("primary", ids[1], "Nowhere")

        tree = {node.id: node for node in await driver.list_folder_tree("primary")}
        assert list(tree) == ["Inbox", "Sent", "Drafts", "Archive", "Junk", "Deleted", "Clients"]
        assert (tree["Inbox"].total, tree["Junk"].total, tree["Deleted"].total) == (0, 1, 1)
        [vip] = tree["Clients"].children
        assert (vip.id, vip.name, vip.parent_id, vip.unread, vip.total) == ("Clients/VIP", "VIP", "Clients", 1, 1)

        await driver.set_flags("primary", ids[0], {"read": True, "flagged": True, "bogus": True})
        assert await driver.get_flags("primary", ids[0]) == {
            "read": True,
            "starred": True,
            "answered": False,
            "draft": False,
        }
        [vip] = {n.id: n for n in await driver.list_folder_tree("primary")}["Clients"].children
        assert vip.unread == 0

        await driver.add_labels("primary", ids[0], ["VIP", "quote", "vip"])
        await driver.remove_labels("primary", ids[0], ["vip"])
        assert (await driver.get_message("primary", ids[0])).labels == ["quote"]
        assert await driver.list_labels("primary") == ["VIP", "quote"]

        await driver.rename_folder("primary", "Clients", "Customers")
        assert "Customers/VIP" in await driver.list_folders("primary")
        assert (await driver.get_message("primary", ids[0])).folders == ["Customers/VIP"]
        await driver.delete_folder("primary", "Customers")
        assert "Customers" not in await driver.list_folders("primary")
        assert (await driver.get_message("primary", ids[0])).folders == ["Deleted"]

        # Deleting from Deleted is permanent: record and file are gone.
        await driver.delete_message("primary", ids[2])
        with pytest.raises(EmailNotFoundError):
            await driver.get_message("primary", ids[2])
        assert not (tmp_path / AGENCY / "messages" / f"{ids[2]}.eml").exists()
        await driver.delete_message("primary", ids[1], permanent=True)
        with pytest.raises(EmailNotFoundError):
            await driver.get_flags("primary", ids[1])

    asyncio.run(scenario())


def test_drafts_reply_forward_send_and_delete(tmp_path) -> None:
    store = LocalMailStore(tmp_path)
    store.create_mailbox(AGENCY, "Castle & Compass Quotes")
    request = _request("Quote request", attachments=[("brief.pdf", PDF)])
    store.send(request)

    async def scenario() -> None:
        driver = await _connected(tmp_path)
        [inbound] = await driver.list_messages("primary")

        draft_id = await driver.create_draft(
            "primary", OutboundMessage(to=["partner@example.net"], subject="Draft", text_body="v1")
        )
        draft = await driver.get_message("primary", draft_id)
        assert draft.folders == ["Drafts"] and draft.flags["draft"] is True
        await driver.update_draft(
            "primary", draft_id, OutboundMessage(to=["partner@example.net"], subject="Draft v2", text_body="v2")
        )
        updated = await driver.get_message("primary", draft_id)
        assert updated.message_id == draft.message_id  # a draft keeps its identity across edits
        assert updated.raw_headers["Subject"] == "Draft v2" and updated.text_body.strip() == "v2"
        await driver.delete_draft("primary", draft_id)
        with pytest.raises(EmailNotFoundError):
            await driver.get_message("primary", draft_id)

        reply_draft = await driver.create_reply(
            "primary", inbound.provider_message_id, OutboundMessage(subject="", text_body="Quote to follow.")
        )
        reply = await driver.get_message("primary", reply_draft)
        assert reply.raw_headers["To"] == CUSTOMER  # addressed to the sender, like Graph's createReply
        assert reply.raw_headers["In-Reply-To"] == request["Message-ID"]
        assert reply.raw_headers["Subject"] == "Re: Quote request"
        with pytest.raises(EmailNotFoundError):
            await driver.delete_draft("primary", inbound.provider_message_id)  # not a draft

        forward_draft = await driver.create_forward(
            "primary",
            inbound.provider_message_id,
            OutboundMessage(to=["ops@castleandcompass.example"], subject="", text_body="FYI"),
        )
        forward = await driver.get_message("primary", forward_draft)
        assert forward.raw_headers["Subject"] == "Fwd: Quote request"
        assert forward.text_body.startswith("FYI") and "Forwarded message" in forward.text_body
        assert "Two adults" in forward.text_body
        assert [a.filename for a in forward.attachments] == ["brief.pdf"]
        assert await driver.get_attachment("primary", forward_draft, "1") == PDF

        sent_id = await driver.send_draft("primary", reply_draft)
        assert sent_id == reply.message_id
        sent = await driver.get_message("primary", reply_draft)
        assert sent.folders == ["Sent"] and sent.flags["draft"] is False
        assert (await driver.get_flags("primary", inbound.provider_message_id))["answered"] is True
        with pytest.raises(EmailNotFoundError):
            await driver.send_draft("primary", reply_draft)  # already sent
        return sent_id

    sent_id = asyncio.run(scenario())
    [received] = store.mailbox(CUSTOMER).records("Inbox")
    assert received["message_id"] == sent_id and received["in_reply_to"] == request["Message-ID"]


def test_poll_changes_reports_inbox_arrivals_past_a_durable_cursor(tmp_path, monkeypatch) -> None:
    LocalMailStore(tmp_path).create_mailbox(AGENCY)
    history = deliver_local_message(tmp_path, AGENCY, _request("Before the watch"))

    async def scenario() -> None:
        driver = await _connected(tmp_path)
        # First poll of a watch: forward-only from connect — older mail is history (backfill).
        primed = await driver.poll_changes("primary", None)
        assert primed.events == [] and primed.cursor and primed.fully_drained
        # ...but mail that lands after the driver connected is never lost to a late priming.
        arrived = deliver_local_message(tmp_path, AGENCY, _request("Just arrived"))
        late = await driver.poll_changes("primary", None)
        assert [event.provider_message_id for event in late.events] == [arrived]
        assert late.events[0].message_id and late.events[0].mailbox_id == "primary"
        cursor = late.cursor
        assert (await driver.poll_changes("primary", cursor)).events == []

        # Moving mail out of the Inbox is not an arrival; moving it back in is.
        await driver.move_message("primary", history, "Archive")
        moved_out = await driver.poll_changes("primary", cursor)
        assert moved_out.events == []
        await driver.move_message("primary", history, "Inbox")
        moved_in = await driver.poll_changes("primary", moved_out.cursor)
        assert [event.provider_message_id for event in moved_in.events] == [history]

        # Sent mail and drafts never show up in the watch feed.
        await driver.send_message("primary", OutboundMessage(to=["x@example.org"], subject="Hi", text_body="."))
        await driver.create_draft("primary", OutboundMessage(to=["x@example.org"], subject="Hi", text_body="."))
        quiet = await driver.poll_changes("primary", moved_in.cursor)
        assert quiet.events == []

        # A restarted process resumes from the persisted cursor.
        restarted = await _connected(tmp_path)
        newest = deliver_local_message(tmp_path, AGENCY, _request("After restart"))
        resumed = await restarted.poll_changes("primary", quiet.cursor)
        assert [event.provider_message_id for event in resumed.events] == [newest]

        # Store deleted and recreated: its epoch changed, so a stale cursor reports the whole
        # new Inbox instead of hiding it behind the old sequence numbers.
        shutil.rmtree(tmp_path / AGENCY)
        LocalMailStore(tmp_path).create_mailbox(AGENCY)
        fresh = deliver_local_message(tmp_path, AGENCY, _request("Into a new store"))
        reset = await restarted.poll_changes("primary", resumed.cursor)
        assert [event.provider_message_id for event in reset.events] == [fresh]
        assert reset.cursor.split(":")[0] != resumed.cursor.split(":")[0]

        # Large backlogs are paged: the supervisor polls again at once while not drained.
        monkeypatch.setattr(local_module, "_POLL_BATCH", 2)
        burst = [deliver_local_message(tmp_path, AGENCY, _request(f"Burst {n}")) for n in range(3)]
        page = await restarted.poll_changes("primary", reset.cursor)
        assert [e.provider_message_id for e in page.events] == burst[:2] and page.fully_drained is False
        rest = await restarted.poll_changes("primary", page.cursor)
        assert [e.provider_message_id for e in rest.events] == burst[2:] and rest.fully_drained is True

    asyncio.run(scenario())


def test_foreign_cursor_is_treated_as_a_fresh_watch(tmp_path) -> None:
    LocalMailStore(tmp_path).create_mailbox(AGENCY)
    deliver_local_message(tmp_path, AGENCY, _request("Old"))

    async def scenario() -> None:
        driver = await _connected(tmp_path)
        for foreign in ("12345", "not-a-cursor", ""):
            result = await driver.poll_changes("primary", foreign or None)
            assert result.events == []
            assert result.cursor and ":" in result.cursor

    asyncio.run(scenario())


def test_list_messages_pages_newest_first_and_search_filters(tmp_path) -> None:
    LocalMailStore(tmp_path).create_mailbox(AGENCY)
    for n in range(5):
        message = (
            compose_local_message(
                sender="Bob <bob@example.org>", to=AGENCY, subject=f"Trip {n}", text="Lisbon weekend",
                attachments=[("itinerary.pdf", PDF)],
            )
            if n == 3
            else _request(f"Trip {n}", text=f"Highlands option {n}")
        )
        deliver_local_message(tmp_path, AGENCY, message)

    async def scenario() -> None:
        driver = await _connected(tmp_path)
        first, cursor = await driver.list_messages_page("primary", page_size=2)
        assert [item.subject for item in first] == ["Trip 4", "Trip 3"] and cursor
        # New mail arriving between pages doesn't shift the next page (keyset cursor).
        deliver_local_message(tmp_path, AGENCY, _request("Trip 5"))
        second, cursor = await driver.list_messages_page("primary", page_cursor=cursor, page_size=2)
        assert [item.subject for item in second] == ["Trip 2", "Trip 1"]
        third, cursor = await driver.list_messages_page("primary", page_cursor=cursor, page_size=2)
        assert [item.subject for item in third] == ["Trip 0"] and cursor is None
        oldest = await driver.list_messages("primary", page_size=2, sort="date_asc")
        assert [item.subject for item in oldest] == ["Trip 0", "Trip 1"]
        assert [i.subject for i in await driver.list_messages("primary", folder="INBOX", page_size=1)] == ["Trip 5"]

        async def subjects(query: str, folder: str | None = None) -> list[str]:
            return [item.subject for item in await driver.search_messages("primary", query, folder=folder)]

        assert await subjects("from:bob") == ["Trip 3"]
        assert await subjects("has:attachment") == ["Trip 3"]
        assert await subjects("lisbon") == ["Trip 3"]  # body text
        assert await subjects('subject:"Trip 2"') == ["Trip 2"]
        assert await subjects("highlands option 1") == ["Trip 1"]
        assert await subjects("is:unread from:jane") == ["Trip 5", "Trip 4", "Trip 2", "Trip 1", "Trip 0"]
        assert await subjects("in:Sent") == []
        assert await subjects("trip", folder="Archive") == []

        # Paged search: newest first, a keyset cursor, and the full match count.
        page, cursor, total = await driver.search_messages_page("primary", "highlands", folder="INBOX", page_size=2)
        assert [item.subject for item in page] == ["Trip 4", "Trip 2"] and cursor and total == 4
        deliver_local_message(tmp_path, AGENCY, _request("Trip 6", text="Highlands again"))
        page, cursor, total = await driver.search_messages_page(
            "primary", "highlands", folder="INBOX", page_cursor=cursor, page_size=2
        )
        assert [item.subject for item in page] == ["Trip 1", "Trip 0"] and cursor is None and total == 5
        assert await driver.search_messages_page("primary", "in:Nowhere trip") == ([], None, 0)

    asyncio.run(scenario())


def test_list_thread_candidates_gathers_by_thread_and_message_id(tmp_path) -> None:
    store = LocalMailStore(tmp_path)
    store.create_mailbox(AGENCY)
    request = _request()
    store.send(request)
    unrelated = deliver_local_message(tmp_path, AGENCY, _request("Unrelated"))

    async def scenario() -> None:
        driver = await _connected(tmp_path)
        inbound = next(i for i in await driver.list_messages("primary") if i.provider_message_id != unrelated)
        await driver.send_reply("primary", inbound.provider_message_id, OutboundMessage(subject="", text_body="Quote"))
        by_thread = await driver.list_thread_candidates("primary", provider_conversation_id=inbound.thread_id)
        assert [m.raw_headers["Subject"] for m in by_thread] == ["Quote request: Highlands", "Re: Quote request: Highlands"]
        by_id = await driver.list_thread_candidates("primary", message_ids=(request["Message-ID"].strip("<>"),))
        assert [m.provider_message_id for m in by_id] == [inbound.provider_message_id]

    asyncio.run(scenario())


def test_capabilities_are_truthful_and_ask_for_a_prompt_watch(tmp_path) -> None:
    driver = _driver(tmp_path)
    capabilities = driver.get_capabilities()
    assert capabilities.watch_mode == "poll" and not capabilities.webhook_subscriptions
    assert capabilities.calendar is False and capabilities.contacts is False  # tools hidden via readiness
    assert capabilities.labels and capabilities.drafts and capabilities.thread_grouping
    assert capabilities.search == "basic"
    # The supervisor reads the preferred cadence straight off the (native async) driver.
    assert watch_poll_interval_for(driver) == 1.0
    assert watch_poll_interval_for(ensure_async_email_driver(driver)) == 1.0
    assert watch_poll_interval_for(_driver(tmp_path, poll_interval_seconds=0.25)) == 0.25
    assert watch_poll_interval_for(object()) is None

    async def scenario() -> None:
        with pytest.raises(Exception):
            await driver.list_messages("primary")  # not connected yet
        await driver.connect(CredentialBundle(kind="local"))
        assert driver.is_connected() and (tmp_path / AGENCY / "index.json").is_file()
        descriptor = await driver.get_mailbox("primary")
        assert (descriptor.address, descriptor.display_name) == (AGENCY, "Castle & Compass Quotes")
        assert await driver.search_contacts("primary", "jane") == []
        with pytest.raises(EmailDriverError):
            await driver.get_free_busy("primary", [AGENCY], datetime.now(timezone.utc), datetime.now(timezone.utc))
        await driver.disconnect()
        assert not driver.is_connected()

    asyncio.run(scenario())


def test_watch_loop_calls_back_for_new_mail(tmp_path) -> None:
    LocalMailStore(tmp_path).create_mailbox(AGENCY)

    async def scenario() -> None:
        driver = await _connected(tmp_path, poll_interval_seconds=0.02)
        seen: list[str] = []

        async def on_event(event) -> None:
            seen.append(event.provider_message_id)

        assert await driver.watch("primary", on_event) == "watch:primary"
        arrived = deliver_local_message(tmp_path, AGENCY, _request())
        for _ in range(200):
            if seen:
                break
            await asyncio.sleep(0.01)
        await driver.stop_watch("primary")
        assert seen == [arrived]

    asyncio.run(scenario())


def test_deliver_adds_missing_transport_headers_and_refuses_unknown_mailboxes(tmp_path) -> None:
    store = LocalMailStore(tmp_path)
    store.create_mailbox(AGENCY)
    fixture = (
        b"From: Bob <bob@example.org>\nTo: quotes@castleandcompass.example\n"
        b"Subject: No ids here\n\nPlease quote a weekend in Lisbon.\n"
    )
    provider_id = deliver_local_message(tmp_path, AGENCY, fixture)
    stored = (tmp_path / AGENCY / "messages" / f"{provider_id}.eml").read_bytes()
    assert stored.endswith(fixture)  # prepended like an MTA; the original bytes untouched
    parsed = _parse(stored)
    assert parsed["Message-ID"].endswith("@castleandcompass.example>")
    assert parsedate_to_datetime(parsed["Date"]).tzinfo is not None

    with_ids = b"Message-ID: <fixture-1@example.org>\r\nDate: Mon, 01 Jun 2026 09:00:00 +0000\r\n" + fixture.replace(b"\n", b"\r\n")
    again = deliver_local_message(tmp_path, AGENCY, with_ids)
    assert (tmp_path / AGENCY / "messages" / f"{again}.eml").read_bytes() == with_ids  # byte for byte
    fresh = deliver_local_message(tmp_path, AGENCY, with_ids, fresh=True)
    renewed = _parse((tmp_path / AGENCY / "messages" / f"{fresh}.eml").read_bytes())
    assert renewed["Message-ID"] != "<fixture-1@example.org>"
    assert renewed.get_all("Message-ID") == [renewed["Message-ID"]]  # replaced, not duplicated
    assert renewed["Subject"] == "No ids here"

    with pytest.raises(LocalMailboxNotFoundError) as missing:
        deliver_local_message(tmp_path, "quotes@castleandcompas.example", fixture)
    assert AGENCY in str(missing.value)
    deliver_local_message(tmp_path, "new@example.com", fixture, create=True)
    assert store.addresses() == ["new@example.com", AGENCY]


def test_addresses_are_validated_before_touching_the_filesystem(tmp_path) -> None:
    assert normalize_local_address("Jane Smith <Jane@Example.COM>") == CUSTOMER
    for hostile in ("../evil@example.com", "a/b@example.com", "no-at-sign", "x@-bad-.com", "..@x.y", ""):
        with pytest.raises(ValueError):
            normalize_local_address(hostile)
    LocalMailStore(tmp_path).create_mailbox(AGENCY)

    async def scenario() -> None:
        driver = await _connected(tmp_path)
        # Recipient addresses come from untrusted mail; a hostile one is just "external".
        await driver.send_message(
            "primary",
            OutboundMessage(to=['"../../escape"@example.com', "ok@example.com"], subject="x", text_body="y"),
        )

    asyncio.run(scenario())
    assert [path.name for path in tmp_path.iterdir()] == [AGENCY]
    assert not (tmp_path.parent / "escape@example.com").exists()


def test_concurrent_writers_never_lose_index_entries(tmp_path) -> None:
    LocalMailStore(tmp_path).create_mailbox(AGENCY)
    errors: list[BaseException] = []

    def writer(worker: int) -> None:
        try:
            for n in range(12):
                deliver_local_message(tmp_path, AGENCY, _request(f"{worker}-{n}"))
        except BaseException as exc:  # noqa: BLE001 - surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(worker,)) for worker in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not errors
    records = LocalMailStore(tmp_path).mailbox(AGENCY).records()
    assert len(records) == 48
    assert len({record["seq"] for record in records}) == 48
    assert len(list((tmp_path / AGENCY / "messages").glob("*.eml"))) == 48


def test_driver_manager_builds_local_mailboxes_beside_the_database(tmp_path) -> None:
    persistence = SQLitePersistenceDriver(tmp_path / "data" / "automailic.db")
    persistence.upsert_tenant(Tenant(id="tenant_a", name="Tenant A"))
    persistence.upsert_user(User(id="user_a", tenant_id="tenant_a", email="ops@castleandcompass.example"))
    persistence.upsert_mailbox(
        Mailbox(
            id="primary",
            tenant_id="tenant_a",
            user_id="user_a",
            provider="local",
            address=AGENCY,
            settings={"connection": {"provider": "local", "credentials": {"kind": "local", "values": {}}}},
        )
    )
    manager = AsyncPersistedMailboxDriverManager(PersistedMailboxDriverManager(persistence))

    async def scenario() -> None:
        driver = await manager.get_driver("tenant_a", "primary")
        assert isinstance(driver, LocalMailDriver)  # native async: no thread wrapper
        assert driver.mailbox_path == tmp_path / "data" / "local-mail" / AGENCY
        assert (driver.mailbox_path / "index.json").is_file()
        start = time.monotonic()
        await manager.close()
        assert time.monotonic() - start < 1

    asyncio.run(scenario())

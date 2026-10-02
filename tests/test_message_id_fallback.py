"""A stored provider id is a cached lookup; the Message-ID header is the identity.

Microsoft Graph gives a message a new id when it moves to another folder, including moves
made in Outlook, and an IMAP UID belongs to its folder. So a stored id can go stale. A
message call whose id is gone finds the message again by its Message-ID, saves the new id,
and retries once.
"""

from __future__ import annotations

import asyncio
import base64
from copy import deepcopy

import pytest

from automailic.bootstrap import build_runtime_services
from automailic.conversation_manager import ConversationManager
from automailic.domain import Mailbox, Tenant, User
from automailic.drivers.graph import MicrosoftGraphDriver, MicrosoftGraphDriverConfig
from automailic.drivers.imap_smtp import ImapEndpoint, ImapSmtpDriver, ImapSmtpDriverConfig, SmtpEndpoint
from automailic.drivers.message_refs import MessageIdFallbackDriver, MessageRefRecovery
from automailic.drivers.rest import HttpResponse
from automailic.email import CredentialBundle, DriverCapabilities, EmailNotFoundError, OutboundMessage
from automailic.persistence import SQLitePersistenceDriver, ensure_async_persistence
from tests.test_imap_smtp_driver import FakeImapClient, FakeSmtpClient, sample_message_bytes

MAILBOX = "mbx_graph"
HEADER = "<quote-1@family.test>"


async def _no_sleep(_seconds: float) -> None:
    return None


def _not_found() -> HttpResponse:
    return HttpResponse(404, json_body={"error": {"code": "ErrorItemNotFound", "message": "The specified object was not found in the store."}})


class MovingGraph:
    """A Graph mailbox that, like the real one, gives a moved message a new id."""

    def __init__(self) -> None:
        self.messages: dict[str, dict] = {}
        self.requests: list[tuple[str, str]] = []
        self._counter = 0

    def add(self, header: str, *, folder: str = "inbox", draft: bool = False) -> str:
        graph_id = self._new_id()
        self.messages[graph_id] = {
            "id": graph_id,
            "internetMessageId": header,
            "internetMessageHeaders": [{"name": "Message-ID", "value": header}],
            "subject": "Quote request: Orlando in March",
            "receivedDateTime": "2026-09-27T12:00:00+00:00",
            "lastModifiedDateTime": f"2026-09-27T12:00:{self._counter:02d}+00:00",
            "body": {"contentType": "html", "content": "<p>Could you send a quote?</p>"},
            "uniqueBody": {"contentType": "html", "content": "<p>Could you send a quote?</p>"},
            "bodyPreview": "Could you send a quote?",
            "hasAttachments": True,
            "conversationId": "conv-1",
            "from": {"emailAddress": {"address": "maria@family.test"}},
            "toRecipients": [{"emailAddress": {"address": "ops@example.com"}}],
            "ccRecipients": [],
            "isDraft": draft,
            "parentFolderId": folder,
            "attachments": [self._attachment(graph_id)],
        }
        return graph_id

    def move(self, graph_id: str, folder: str) -> str:
        """What Graph does: a new copy in the destination (new id), the original removed."""
        message = self.messages.pop(graph_id)
        new_id = self._new_id()
        self.messages[new_id] = {
            **message,
            "id": new_id,
            "parentFolderId": folder,
            "lastModifiedDateTime": f"2026-09-27T12:00:{self._counter:02d}+00:00",
            "attachments": [self._attachment(new_id)],
        }
        return new_id

    def _new_id(self) -> str:
        self._counter += 1
        return f"AAMk-{self._counter}"

    @staticmethod
    def _attachment(graph_id: str) -> dict:
        return {
            "id": f"att-{graph_id}",
            "name": "itinerary.pdf",
            "contentType": "application/pdf",
            "size": 3,
            "isInline": False,
            "contentBytes": base64.b64encode(b"pdf").decode("ascii"),
        }

    async def request(self, method, url, *, headers=None, params=None, json_body=None, data=None):
        path = url.split("/v1.0", 1)[-1]
        if method == "GET" and path == "/me":  # the driver's connect health check
            return HttpResponse(200, json_body={"mail": "ops@example.com", "displayName": "Ops"})
        self.requests.append((method, path))
        if method == "GET" and path == "/me/messages":
            wanted = (params or {}).get("$filter", "").split("'")[1]
            fields = ("id", "isDraft", "parentFolderId", "lastModifiedDateTime")
            matches = [{k: m[k] for k in fields} for m in self.messages.values() if m["internetMessageId"] == wanted]
            return HttpResponse(200, json_body={"value": matches})
        if method == "GET" and path == "/me/mailFolders/sentitems":
            return HttpResponse(200, json_body={"id": "sent-folder"})
        if method == "GET" and path.startswith("/me/mailFolders/"):
            folder = path.rsplit("/", 1)[-1]
            return HttpResponse(200, json_body={"id": folder, "displayName": folder.title()})
        parts = path.strip("/").split("/")
        if parts[:2] != ["me", "messages"] or len(parts) < 3:
            raise AssertionError(f"unexpected Graph call {method} {path}")
        graph_id = parts[2]
        if graph_id.startswith("draft-of-") and method == "PATCH":
            return HttpResponse(200, json_body={})
        message = self.messages.get(graph_id)
        if message is None:
            return _not_found()
        rest = parts[3:]
        if not rest and method == "GET":
            return HttpResponse(200, json_body=deepcopy(message))
        if rest == ["attachments"] and method == "GET":
            listed = [{k: v for k, v in a.items() if k != "contentBytes"} for a in message["attachments"]]
            return HttpResponse(200, json_body={"value": listed})
        if len(rest) == 2 and rest[0] == "attachments" and method == "GET":
            attachment = next((a for a in message["attachments"] if a["id"] == rest[1]), None)
            return HttpResponse(200, json_body=deepcopy(attachment)) if attachment else _not_found()
        if rest == ["createReply"] and method == "POST":
            return HttpResponse(201, json_body={"id": f"draft-of-{graph_id}", "body": {"content": "<p>quoted</p>"}})
        raise AssertionError(f"unexpected Graph call {method} {path}")


def _graph_driver(graph: MovingGraph) -> MicrosoftGraphDriver:
    driver = MicrosoftGraphDriver(
        MicrosoftGraphDriverConfig(mailbox_id=MAILBOX, email_address="ops@example.com", max_retries=0),
        http_client=graph,
        sleep_func=_no_sleep,
    )
    asyncio.run(driver.connect(CredentialBundle(kind="oauth2", values={"access_token": "token"})))
    return driver


def _store(tmp_path):
    raw = SQLitePersistenceDriver(tmp_path / "refs.db")
    raw.upsert_tenant(Tenant(id="t1", name="T1"))
    raw.upsert_user(User(id="u1", tenant_id="t1", email="ops@example.com"))
    raw.upsert_mailbox(Mailbox(id=MAILBOX, tenant_id="t1", user_id="u1", provider="graph", address="ops@example.com"))
    persistence = ensure_async_persistence(raw)
    return persistence, ConversationManager(persistence)


def test_a_reply_after_the_message_moved_finds_it_by_its_message_id(tmp_path) -> None:
    persistence, manager = _store(tmp_path)
    graph = MovingGraph()
    first_id = graph.add(HEADER)
    driver = _graph_driver(graph)
    wrapped = MessageIdFallbackDriver(driver, tenant_id="t1", recovery=MessageRefRecovery(persistence))

    async def scenario() -> None:
        stored = await manager.ingest_message(MAILBOX, await driver.get_message(MAILBOX, first_id))
        moved_id = graph.move(first_id, "quotes-folder")  # e.g. the person filed it in Outlook

        draft_id = await wrapped.create_reply(
            MAILBOX, first_id, OutboundMessage(subject="Re: Quote request", to=["maria@family.test"], text_body="Here it is")
        )

        assert draft_id == f"draft-of-{moved_id}"
        record = (await persistence.list_messages_by_conversation("t1", stored.conversation_id))[0]
        assert [ref.provider_message_id for ref in record.provider_refs] == [moved_id]

        # Later in the same operation the caller may still pass the old id: it is translated
        # up front, with no second not-found round trip.
        graph.requests.clear()
        attachments = await wrapped.list_attachments(MAILBOX, first_id)
        assert await wrapped.get_attachment(MAILBOX, first_id, attachments[0].id) == b"pdf"
        assert not [path for _, path in graph.requests if first_id in path]

    asyncio.run(scenario())


def test_the_stored_id_is_used_first_while_it_works(tmp_path) -> None:
    persistence, manager = _store(tmp_path)
    graph = MovingGraph()
    first_id = graph.add(HEADER)
    driver = _graph_driver(graph)
    wrapped = MessageIdFallbackDriver(driver, tenant_id="t1", recovery=MessageRefRecovery(persistence))

    async def scenario() -> None:
        await manager.ingest_message(MAILBOX, await driver.get_message(MAILBOX, first_id))
        graph.requests.clear()
        message = await wrapped.get_message(MAILBOX, first_id)
        assert message.provider_message_id == first_id
        assert ("GET", "/me/messages") not in graph.requests  # no Message-ID search
        assert ("GET", f"/me/messages/{first_id}") in graph.requests

    asyncio.run(scenario())


def test_a_message_that_is_really_gone_still_reports_not_found(tmp_path) -> None:
    persistence, manager = _store(tmp_path)
    graph = MovingGraph()
    first_id = graph.add(HEADER)
    driver = _graph_driver(graph)
    wrapped = MessageIdFallbackDriver(driver, tenant_id="t1", recovery=MessageRefRecovery(persistence))

    async def scenario() -> None:
        stored = await manager.ingest_message(MAILBOX, await driver.get_message(MAILBOX, first_id))
        del graph.messages[first_id]  # permanently deleted
        with pytest.raises(EmailNotFoundError):
            await wrapped.get_message(MAILBOX, first_id)
        record = (await persistence.list_messages_by_conversation("t1", stored.conversation_id))[0]
        assert [ref.provider_message_id for ref in record.provider_refs] == [first_id]

    asyncio.run(scenario())


def test_graph_lookup_prefers_the_received_copy() -> None:
    graph = MovingGraph()
    graph.add(HEADER, folder="sent-folder")  # you sent it to yourself: a Sent Items copy
    received = graph.add(HEADER, folder="quotes-folder")
    graph.add(HEADER, folder="drafts", draft=True)
    driver = _graph_driver(graph)

    assert asyncio.run(driver.find_message_by_message_id(MAILBOX, "quote-1@family.test")) == received
    assert asyncio.run(driver.find_message_by_message_id(MAILBOX, "nobody@family.test")) is None


def test_drivers_without_the_lookup_behave_as_before(tmp_path) -> None:
    persistence, _ = _store(tmp_path)

    class Plain:
        async def get_message(self, mailbox_id, provider_message_id):
            raise EmailNotFoundError("gone")

    wrapped = MessageIdFallbackDriver(Plain(), tenant_id="t1", recovery=MessageRefRecovery(persistence))
    with pytest.raises(EmailNotFoundError, match="gone"):
        asyncio.run(wrapped.get_message(MAILBOX, "AAMk-1"))


class _HeaderSearchImap(FakeImapClient):
    def uid(self, command: str, *args):
        criteria = str(args[-1]) if args else ""
        if command.upper() == "SEARCH" and criteria.startswith("HEADER Message-ID"):
            wanted = criteria.split('"')[1].encode()
            entries = self.mailboxes[self.selected_folder]
            return "OK", [" ".join(e["uid"] for e in entries if wanted in e["raw"]).encode("ascii")]
        return super().uid(command, *args)


def test_imap_finds_a_moved_message_by_its_message_id() -> None:
    fake_imap = _HeaderSearchImap({
        "INBOX": [{"uid": "1", "raw": sample_message_bytes("Quarterly Update", "Numbers attached."), "flags": []}],
        "Archive": [{"uid": "7", "raw": sample_message_bytes("Something Else", "Other."), "flags": []}],
    })
    driver = ImapSmtpDriver(
        ImapSmtpDriverConfig(
            mailbox_id="mailbox_1",
            email_address="ops@example.com",
            imap=ImapEndpoint(host="imap.example.com", port=993),
            smtp=SmtpEndpoint(host="smtp.example.com", port=465),
        ),
        imap_factory=lambda endpoint: fake_imap,
        smtp_factory=lambda endpoint: FakeSmtpClient(),
    )
    driver.connect(CredentialBundle(kind="password", values={"username": "ops@example.com", "password": "secret"}))

    driver.move_message("mailbox_1", "INBOX:1", "Archive")

    assert driver.find_message_by_message_id("mailbox_1", "quarterly-update-1@example.com") == "Archive:2"
    assert driver.find_message_by_message_id("mailbox_1", "missing@example.com") is None


def test_the_runtime_hands_out_drivers_with_the_fallback(tmp_path) -> None:
    runtime = build_runtime_services(SQLitePersistenceDriver(tmp_path / "wiring.db"))

    class Connected:
        def is_connected(self) -> bool:
            return True

        def get_capabilities(self) -> DriverCapabilities:
            return DriverCapabilities(watch_mode="poll")

        def get_message(self, mailbox_id, provider_message_id):  # pragma: no cover - not called
            raise AssertionError

    runtime.driver_manager.sync_manager._drivers[("t1", "m1")] = Connected()
    driver = asyncio.run(runtime.driver_manager.get_driver("t1", "m1"))

    assert isinstance(driver, MessageIdFallbackDriver)
    assert driver.get_capabilities().watch_mode == "poll"  # everything else passes through

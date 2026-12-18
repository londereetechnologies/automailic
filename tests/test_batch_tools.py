"""Batch actions over a selection: bulk IMAP moves that report where each message went
(COPYUID), bulk flag changes, one approval card per batch, an undo log, and one-click
unsubscribe per sender."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from automailic.batch_tools import BatchService
from automailic.drivers.imap_smtp import ImapEndpoint, ImapSmtpDriver, ImapSmtpDriverConfig, SmtpEndpoint
from automailic.email import CredentialBundle
from automailic.mail_catalog import CatalogFilter, MailCatalog, MailCatalogService
from automailic.tool_framework import ToolInvocationStatus, ToolsetChangedError, ToolValidationError

from tests.test_imap_bulk_triage import BulkFakeImap, _raw
from tests.test_imap_smtp_driver import FakeSmtpClient, _wire_mailbox

ALL_MAIL, SPAM = "[Gmail]/All Mail", "[Gmail]/Spam"


class UidPlusImap(BulkFakeImap):
    """A server that gives moved/copied messages new UIDs in the target and says which
    (COPYUID), files the untagged answer the way imaplib does, and flags special-use folders."""

    SPECIAL = {SPAM: r"\Junk", ALL_MAIL: r"\All"}

    def __init__(self, mailboxes, **kwargs) -> None:
        super().__init__(mailboxes, **kwargs)
        self.untagged: dict[str, list[bytes]] = {}
        self.next_uid = {name: 1000 for name in mailboxes}

    def list(self):
        return "OK", [
            f'(\\HasNoChildren{" " + self.SPECIAL[n] if n in self.SPECIAL else ""}) "/" "{n}"'.encode()
            for n in self.mailboxes
        ]

    def response(self, code):
        return code, self.untagged.pop(code, [None])

    def _transfer(self, uid_set: str, target: str, *, remove: bool) -> str:
        sources, targets = [], []
        for uid in self._uids(uid_set):
            entry = self._find_entry(uid)
            self.next_uid.setdefault(target, 1000)
            self.next_uid[target] += 1
            new_uid = str(self.next_uid[target])
            self.mailboxes.setdefault(target, []).append({**entry, "uid": new_uid, "flags": list(entry["flags"])})
            if remove:
                self.mailboxes[self.selected_folder].remove(entry)
            sources.append(uid)
            targets.append(new_uid)
        return f"77 {','.join(sources)} {','.join(targets)}"

    def uid(self, command, *args):
        command = command.upper()
        if command == "MOVE":
            self.commands.append((command, str(args[0])))
            self.untagged["COPYUID"] = [self._transfer(str(args[0]), _wire_mailbox(str(args[1])), remove=True).encode()]
            return "OK", [b"MOVE completed"]
        if command == "COPY":
            self.commands.append((command, str(args[0])))
            answer = self._transfer(str(args[0]), _wire_mailbox(str(args[1])), remove=False)
            return "OK", [f"[COPYUID {answer}] COPY completed".encode()]
        if command == "STORE":
            self.commands.append((command, str(args[0])))
            op = str(args[1]).replace(".SILENT", "")
            for uid in self._uids(str(args[0])):
                entry = self._find_entry(uid)
                for flag in str(args[2]).strip("()").split():
                    if op == "+FLAGS" and flag not in entry["flags"]:
                        entry["flags"].append(flag)
                    if op == "-FLAGS" and flag in entry["flags"]:
                        entry["flags"].remove(flag)
            return "OK", []
        return super().uid(command, *args)


def _mailbox(n: int = 9) -> dict[str, list[dict]]:
    inbox = []
    for i in range(1, n + 1):
        sender = "Deals <deals@shop.example>" if i % 3 else "Ann <ann@friend.example>"
        inbox.append({"uid": str(i), "raw": _raw(i, sender, f"Message {i}", unsub=bool(i % 3)),
                      "flags": [r"\Seen"] if i % 2 else []})
    return {"INBOX": inbox, ALL_MAIL: [], SPAM: [], "Promotions": []}


def _driver(client: UidPlusImap) -> ImapSmtpDriver:
    driver = ImapSmtpDriver(
        ImapSmtpDriverConfig(
            mailbox_id="primary", email_address="me@example.com",
            imap=ImapEndpoint(host="imap.example.com", port=993),
            smtp=SmtpEndpoint(host="smtp.example.com", port=465),
            archive_folder=ALL_MAIL,
        ),
        imap_factory=lambda endpoint: client,
        smtp_factory=lambda endpoint: FakeSmtpClient(),
    )
    driver.connect(CredentialBundle(kind="password", values={"username": "me@example.com", "password": "x"}))
    return driver


class _Async:
    """The async face the runtime puts on a sync driver."""

    def __init__(self, driver) -> None:
        self._driver = driver

    def __getattr__(self, name):
        method = getattr(self._driver, name)

        async def call(*args, **kwargs):
            return method(*args, **kwargs)

        return call


def _service(client: UidPlusImap):
    driver = _Async(_driver(client))
    manager = SimpleNamespace(get_driver=lambda t, m: _resolved(driver))
    catalog = MailCatalogService(MailCatalog(), manager)
    resolver = SimpleNamespace(resolve_mailbox=lambda ctx: _resolved(SimpleNamespace(id="primary")))
    return catalog, BatchService(catalog, manager, resolver)


async def _resolved(value):
    return value


CTX = SimpleNamespace(tenant_id="t", metadata={})


def _select(catalog: MailCatalogService, **filters) -> str:
    async def go():
        await catalog.refresh("t", "primary", ["INBOX"])
        return (await catalog.create_selection("t", "primary", CatalogFilter(**filters), name="test"))["selection_id"]

    return asyncio.run(go())


# --- driver ----------------------------------------------------------------------------


def test_move_reports_each_new_id_from_copyuid() -> None:
    client = UidPlusImap(_mailbox(), gmail=True)
    mapping = _driver(client).move_messages_mapped("primary", ["INBOX:1", "INBOX:2", "INBOX:5"], "Promotions")
    assert mapping == {"INBOX:1": "Promotions:1001", "INBOX:2": "Promotions:1002", "INBOX:5": "Promotions:1003"}
    assert [c for c in client.commands if c[0] == "MOVE"] == [("MOVE", "1:2,5")]


def test_move_without_move_capability_reads_copyuid_from_the_copy() -> None:
    client = UidPlusImap(_mailbox(), move=False)
    mapping = _driver(client).move_messages_mapped("primary", ["INBOX:3"], "Promotions")
    assert mapping == {"INBOX:3": "Promotions:1001"}
    assert all(e["uid"] != "3" for e in client.mailboxes["INBOX"])


def test_one_message_move_archive_and_trash_say_where_it_went() -> None:
    """The web UI's Undo moves a message back by the id these return."""
    client = UidPlusImap(_mailbox(), move=False)
    driver = _driver(client)
    assert driver.move_message("primary", "INBOX:1", "Promotions") == "Promotions:1001"
    assert driver.archive_message("primary", "INBOX:2") == f"{ALL_MAIL}:1001"
    assert driver.move_message("primary", "Promotions:1001", "INBOX") == "INBOX:1001"


def test_moving_out_of_gmail_all_mail_copies_instead_of_deleting() -> None:
    client = UidPlusImap(_mailbox(), gmail=True)
    client.mailboxes[ALL_MAIL] = [{"uid": "50", "raw": _raw(1, "a@b.example", "x"), "flags": []}]
    mapping = _driver(client).move_messages_mapped("primary", [f"{ALL_MAIL}:50"], "INBOX")
    assert mapping == {f"{ALL_MAIL}:50": "INBOX:1001"}
    assert [e["uid"] for e in client.mailboxes[ALL_MAIL]] == ["50"]  # still there: not expunged
    assert not [c for c in client.commands if c[0] in {"MOVE", "EXPUNGE"}]


def test_special_folders_and_bulk_flags() -> None:
    client = UidPlusImap(_mailbox(), gmail=True)
    driver = _driver(client)
    assert driver.special_folders("primary") == {"archive": ALL_MAIL, "trash": "Trash", "spam": SPAM, "all_mail": ALL_MAIL}
    assert driver.set_flags_bulk("primary", ["INBOX:2", "INBOX:4"], {"read": True, "starred": True}) == 2
    flags = driver.get_flags_bulk("primary", ["INBOX:2", "INBOX:3", "INBOX:99"])
    assert flags["INBOX:2"]["read"] and flags["INBOX:2"]["starred"]
    assert not flags["INBOX:3"]["starred"] and "INBOX:99" not in flags


# --- service -----------------------------------------------------------------------


def test_archive_a_selection_then_undo_puts_it_back() -> None:
    client = UidPlusImap(_mailbox(), gmail=True)
    catalog, service = _service(client)
    selection = _select(catalog, domains=["shop.example"])
    preview = asyncio.run(service.preview({"selection_id": selection, "action": "archive"}, CTX))
    assert preview.preview["title"] == "Archive 6 messages"
    assert preview.arguments == {"selection_id": selection, "action": "archive"}

    result = asyncio.run(service.run({"selection_id": selection, "action": "archive"}, CTX))
    assert result["done"] == 6 and result["target"] == ALL_MAIL
    assert sorted(e["uid"] for e in client.mailboxes["INBOX"]) == ["3", "6", "9"]
    assert len(client.mailboxes[ALL_MAIL]) == 6
    assert catalog.catalog.summary("t", "primary")["total"] == 3  # moved rows left the catalog
    assert asyncio.run(service.batches({}, CTX))["batches"][0]["status"] == "done"

    undo_preview = asyncio.run(service.undo_preview({"batch_id": result["batch_id"]}, CTX))
    assert "6" in undo_preview.preview["summary"][1]
    undone = asyncio.run(service.undo({"batch_id": result["batch_id"]}, CTX))
    assert undone == {"batch_id": result["batch_id"], "restored": 6, "not_located": 0}
    assert len(client.mailboxes["INBOX"]) == 9  # back (copied from All Mail, Gmail-safe)
    with pytest.raises(ToolValidationError):
        asyncio.run(service.undo({"batch_id": result["batch_id"]}, CTX))  # undone already


def test_mark_read_touches_and_undoes_only_what_changed() -> None:
    client = UidPlusImap(_mailbox(), gmail=True)
    catalog, service = _service(client)
    selection = _select(catalog)
    result = asyncio.run(service.run({"selection_id": selection, "action": "mark_read"}, CTX))
    assert (result["done"], result["unchanged"]) == (4, 5)  # 4 were unread
    assert all(r"\Seen" in e["flags"] for e in client.mailboxes["INBOX"])
    assert catalog.catalog.summary("t", "primary")["unread"] == 0
    asyncio.run(service.undo({"batch_id": result["batch_id"]}, CTX))
    assert sorted(e["uid"] for e in client.mailboxes["INBOX"] if r"\Seen" not in e["flags"]) == ["2", "4", "6", "8"]


def test_move_to_an_unknown_folder_or_another_mailboxs_selection_is_refused() -> None:
    client = UidPlusImap(_mailbox(), gmail=True)
    catalog, service = _service(client)
    selection = _select(catalog)
    with pytest.raises(ToolValidationError, match="no folder"):
        asyncio.run(service.preview({"selection_id": selection, "action": "move", "folder": "Nope"}, CTX))
    pinned = asyncio.run(service.preview({"selection_id": selection, "action": "move", "folder": "promotions"}, CTX))
    assert pinned.arguments["folder"] == "Promotions"  # pinned to the real name
    with pytest.raises(ToolValidationError, match="no selection"):
        asyncio.run(service.preview({"selection_id": "sel_other", "action": "spam"}, CTX))


def test_unsubscribe_posts_once_per_sender_with_a_one_click_link(monkeypatch) -> None:
    calls: list[dict] = []

    async def fake_call_url(args, context):
        calls.append(args)
        return {"ok": True, "status_code": 200}

    monkeypatch.setattr("automailic.url_tools.call_url", fake_call_url)
    client = UidPlusImap(_mailbox(), gmail=True)
    catalog, service = _service(client)
    selection = _select(catalog)
    preview = asyncio.run(service.preview({"selection_id": selection, "action": "unsubscribe"}, CTX))
    assert preview.preview["title"] == "Unsubscribe from 1 senders" and "news.example" in str(preview.preview["details"])
    result = asyncio.run(service.run({"selection_id": selection, "action": "unsubscribe"}, CTX))
    assert calls == [{"url": "https://news.example/u?x=1", "method": "post_one_click"}]
    assert (result["unsubscribed"], result["no_one_click"]) == (1, 1)
    assert result["senders_without_one_click"] == ["ann@friend.example"]
    assert len(client.mailboxes["INBOX"]) == 9  # mail stays put
    with pytest.raises(ToolValidationError, match="can't be undone"):
        asyncio.run(service.undo({"batch_id": result["batch_id"]}, CTX))


# --- tool wiring ---------------------------------------------------------------------


def test_mail_batch_waits_for_one_approval_card_with_the_preview(tmp_path) -> None:
    from tests.support_setup_runtime import seed_setup_runtime
    from tests.test_rule_authoring_read_tools import _give_mailbox_credentials, _system_conversation

    runtime, _, _ = seed_setup_runtime(tmp_path, admin_mode=False)
    _give_mailbox_credentials(runtime)
    conversation_id = _system_conversation(runtime)
    definition = runtime.tool_registry.get_tool("tenant_a", "skills.activate")
    executor = runtime.tool_registry._make_pydantic_ai_executor("tenant_a", conversation_id, "r0", definition)
    with pytest.raises(ToolsetChangedError) as changed:
        asyncio.run(executor(skill_id="builtin.inbox_triage"))
    assert {"mail.batch", "mail.undo_batch", "mail.batches"} <= set(changed.value.data["tools_now_available"])

    asyncio.run(runtime.mail_catalog_service.refresh("tenant_a", "mailbox_a"))
    selected = asyncio.run(runtime.tool_registry.invoke_tool(conversation_id, "r1", "mail.select", {"name": "all"}))
    selection_id = selected.result.data["selection_id"]
    outcome = asyncio.run(runtime.tool_registry.invoke_tool(
        conversation_id, "r2", "mail.batch", {"selection_id": selection_id, "action": "mark_read"}
    ))
    assert outcome.status == ToolInvocationStatus.PENDING_APPROVAL
    events = asyncio.run(runtime.persistence.list_events("tenant_a", conversation_id))
    blocked = [e for e in events if e.type.value == "tool.call_blocked"][-1].payload.model_dump()
    assert blocked["preview"]["kind"] == "summary" and blocked["arguments"]["selection_id"] == selection_id
    requested = [e for e in events if e.type.value == "approval.requested"][-1].payload.model_dump()
    assert requested["description"].startswith("Mark ") and requested["description"].endswith("messages read")


# --- a dropped or timed-out bulk connection ---------------------------------------------


class _TimesOutOnce(UidPlusImap):
    """A server whose first UID STORE times out mid-read, as Gmail did on a 2,000-message STORE."""

    def __init__(self, mailboxes, **kwargs) -> None:
        super().__init__(mailboxes, **kwargs)
        self.failures = 1

    def uid(self, command, *args):
        if command.upper() == "STORE" and self.failures:
            self.failures -= 1
            raise TimeoutError("The read operation timed out")
        return super().uid(command, *args)


def _service_with_bulk(client: UidPlusImap):
    """Like _service, with a bulk connection the batch can ask for again after a failure."""
    catalog, service = _service(client)
    asked: list[int] = []

    async def get_bulk_driver(tenant_id, mailbox_id):
        asked.append(1)
        return _Async(_driver(client))

    service._drivers.get_bulk_driver = get_bulk_driver
    return catalog, service, asked


def test_mark_read_retries_a_chunk_once_on_a_fresh_connection_after_a_timeout() -> None:
    client = _TimesOutOnce(_mailbox(), gmail=True)
    catalog, service, asked = _service_with_bulk(client)
    selection = _select(catalog)
    asked.clear()  # the catalog scan used one
    result = asyncio.run(service.run({"selection_id": selection, "action": "mark_read"}, CTX))
    assert (result["done"], result["unchanged"]) == (4, 5)
    assert len(asked) == 2  # the batch's connection, then a fresh one for the retry
    assert all(r"\Seen" in e["flags"] for e in client.mailboxes["INBOX"])
    asyncio.run(service.undo({"batch_id": result["batch_id"]}, CTX))  # flags read before the timeout
    assert sorted(e["uid"] for e in client.mailboxes["INBOX"] if r"\Seen" not in e["flags"]) == ["2", "4", "6", "8"]


def test_mark_read_gives_up_after_the_retry_and_never_retries_a_refusal() -> None:
    client = _TimesOutOnce(_mailbox(), gmail=True)
    client.failures = 2
    catalog, service, asked = _service_with_bulk(client)
    selection = _select(catalog)
    asked.clear()
    with pytest.raises(TimeoutError):
        asyncio.run(service.run({"selection_id": selection, "action": "mark_read"}, CTX))
    assert len(asked) == 2

    refusing = UidPlusImap(_mailbox(), gmail=True)
    refusing.uid = lambda command, *args: ("NO", [b"refused"]) if command.upper() == "STORE" else UidPlusImap.uid(refusing, command, *args)
    catalog, service, asked = _service_with_bulk(refusing)
    selection = _select(catalog)
    asked.clear()
    with pytest.raises(Exception):
        asyncio.run(service.run({"selection_id": selection, "action": "mark_read"}, CTX))
    assert len(asked) == 1

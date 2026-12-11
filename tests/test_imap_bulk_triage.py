"""Bulk IMAP primitives for whole-mailbox triage: a headers-only scan of a folder and a
set-based move, both a handful of round trips however many messages there are."""

from __future__ import annotations

from automailic.drivers.imap_smtp import (
    ImapEndpoint,
    ImapSmtpDriver,
    ImapSmtpDriverConfig,
    SmtpEndpoint,
    _parse_bulk_header_fetch,
    _uid_set,
)
from automailic.email import CredentialBundle

from tests.test_imap_smtp_driver import FakeImapClient, FakeSmtpClient, _wire_mailbox


def _raw(uid: int, sender: str, subject: str, *, unsub: bool = False) -> bytes:
    lines = [f"From: {sender}", f"Subject: {subject}", f"Date: Tue, 0{1 + uid % 8} Dec 2026 10:00:00 +0000"]
    if unsub:
        lines += ["List-Unsubscribe: <https://news.example/u?x=1>, <mailto:u@news.example>",
                  "List-Unsubscribe-Post: List-Unsubscribe=One-Click"]
    return ("\r\n".join(lines) + "\r\n\r\nbody\r\n").encode()


class BulkFakeImap(FakeImapClient):
    """Adds the multi-UID FETCH (UID FLAGS BODY.PEEK[HEADER.FIELDS ...]) and UID MOVE that
    Gmail answers, with the item order Gmail uses."""

    def __init__(self, mailboxes, *, move: bool = True, gmail: bool = False) -> None:
        super().__init__(mailboxes)
        self.capabilities = ("IMAP4REV1", "UIDPLUS", *(("MOVE",) if move else ()), *(("X-GM-EXT-1",) if gmail else ()))
        self.commands: list[tuple[str, str]] = []
        self.searches: list[tuple[tuple[str, ...], bytes | None]] = []
        self.literal: bytes | None = None

    def _uids(self, uid_set: str) -> list[str]:
        out: list[str] = []
        for part in uid_set.split(","):
            lo, _, hi = part.partition(":")
            out += [str(n) for n in range(int(lo), int(hi or lo) + 1)]
        existing = {e["uid"] for e in self.mailboxes[self.selected_folder]}
        return [u for u in out if u in existing]

    def uid(self, command, *args):
        command = command.upper()
        self.commands.append((command, str(args[0]) if args else ""))
        if command == "SEARCH" and args and args[0] is not None:
            literal, self.literal = self.literal, None
            self.searches.append((tuple(str(a) for a in args), literal))
            needle = (literal.decode() if literal else str(args[-1]).strip('"')).lower()
            if args[0] in {"ALL", "UNSEEN", "FLAGGED"}:
                return super().uid(command, None, args[0])
            hits = [e["uid"] for e in self.mailboxes[self.selected_folder] if needle in e["raw"].decode(errors="ignore").lower()]
            return "OK", [" ".join(hits).encode()]
        if command == "MOVE":
            target = _wire_mailbox(str(args[1]))
            for uid in self._uids(str(args[0])):
                entry = self._find_entry(uid)
                self.mailboxes[self.selected_folder].remove(entry)
                self.mailboxes.setdefault(target, []).append(dict(entry))
            return "OK", [b"MOVE completed"]
        if command in {"COPY", "STORE"} and ("," in str(args[0]) or ":" in str(args[0])):
            results = [super(BulkFakeImap, self).uid(command, u, *args[1:]) for u in self._uids(str(args[0]))]
            return "OK", [b"done"] if all(r[0] == "OK" for r in results) else results[0]
        if command == "EXPUNGE":
            keep = set(self._uids(str(args[0])))
            self.mailboxes[self.selected_folder] = [
                e for e in self.mailboxes[self.selected_folder] if not (e["uid"] in keep and r"\Deleted" in e["flags"])
            ]
            return "OK", [b"EXPUNGE completed"]
        return super().uid(command, *args)


def _driver(client: BulkFakeImap) -> ImapSmtpDriver:
    driver = ImapSmtpDriver(
        ImapSmtpDriverConfig(
            mailbox_id="primary",
            email_address="me@example.com",
            imap=ImapEndpoint(host="imap.example.com", port=993),
            smtp=SmtpEndpoint(host="smtp.example.com", port=465),
        ),
        imap_factory=lambda endpoint: client,
        smtp_factory=lambda endpoint: FakeSmtpClient(),
    )
    driver.connect(CredentialBundle(kind="password", values={"username": "me@example.com", "password": "x"}))
    return driver


def _inbox(n: int) -> dict[str, list[dict[str, object]]]:
    entries = []
    for i in range(1, n + 1):
        sender = "Deals <deals@shop.example>" if i % 3 else "Ann <ann@friend.example>"
        entries.append({"uid": str(i), "raw": _raw(i, sender, f"Message {i}", unsub=bool(i % 3)),
                        "flags": [r"\Seen"] if i % 2 else []})
    return {"INBOX": entries, "Promotions": []}


def test_uid_set_compresses_runs() -> None:
    assert _uid_set(["3", "1", "2", "7", "9", "10"]) == "1:3,7,9:10"


def test_parse_bulk_fetch_reads_items_before_or_after_the_literal() -> None:
    data = [
        (b"1 (UID 5 FLAGS (\\Seen) BODY[HEADER.FIELDS (FROM)] {9}", b"From: a\r\n"),
        b")",
        (b"2 (BODY[HEADER.FIELDS (FROM)] {9}", b"From: b\r\n"),
        b" UID 6 FLAGS ())",
    ]
    assert _parse_bulk_header_fetch(data) == [("5", b"From: a\r\n", ["\\Seen"]), ("6", b"From: b\r\n", [])]


def test_scan_reads_every_message_in_a_few_fetches_without_marking_read() -> None:
    client = BulkFakeImap(_inbox(1203))
    rows = _driver(client).scan_folder_headers("primary", "INBOX")
    assert len(rows) == 1203
    assert rows[0]["provider_message_id"] == "INBOX:1203"  # newest first
    fetches = [c for c in client.commands if c[0] == "FETCH"]
    assert len(fetches) == 3  # 500 + 500 + 203
    deals = next(r for r in rows if r["from_address"] == "deals@shop.example")
    assert deals["from_name"] == "Deals"
    assert deals["list_unsubscribe"].startswith("<https://news.example/u") and deals["list_unsubscribe_post"]
    assert sum(1 for r in rows if not r["read"]) == 601
    # BODY.PEEK: nothing became \Seen.
    assert sum(1 for e in client.mailboxes["INBOX"] if r"\Seen" in e["flags"]) == 602


def test_move_messages_uses_one_uid_move_per_chunk() -> None:
    client = BulkFakeImap(_inbox(30))
    driver = _driver(client)
    ids = [f"INBOX:{i}" for i in range(1, 31) if i % 3]
    assert driver.move_messages("primary", ids, "Promotions") == 20
    assert [c for c in client.commands if c[0] == "MOVE"] == [("MOVE", _uid_set([i.split(":")[1] for i in ids]))]
    assert len(client.mailboxes["Promotions"]) == 20 and len(client.mailboxes["INBOX"]) == 10


def test_move_messages_without_move_expunges_only_the_moved_uids() -> None:
    inbox = _inbox(6)
    inbox["INBOX"][5]["flags"] = [r"\Deleted"]  # someone else's pending delete must survive
    client = BulkFakeImap(inbox, move=False)
    driver = _driver(client)
    assert driver.move_messages("primary", ["INBOX:1", "INBOX:2"], "Promotions") == 2
    assert [e["uid"] for e in client.mailboxes["INBOX"]] == ["3", "4", "5", "6"]
    assert len(client.mailboxes["Promotions"]) == 2


def test_search_on_gmail_uses_gmail_syntax_as_one_quoted_string() -> None:
    client = BulkFakeImap(_inbox(9), gmail=True)
    driver = _driver(client)
    driver.search_messages("primary", 'from:deals is:unread "x" \r\nA1 DELETE INBOX')
    (args, literal), = client.searches
    assert args == ("X-GM-RAW", '"from:deals is:unread \\"x\\" A1 DELETE INBOX"') and literal is None


def test_search_sends_non_ascii_text_as_a_utf8_literal() -> None:
    client = BulkFakeImap(_inbox(3))
    _driver(client).search_messages("primary", "café")
    (args, literal), = client.searches
    assert args == ("CHARSET", "UTF-8", "TEXT") and literal == "café".encode()


def test_search_prefixes_on_plain_imap() -> None:
    client = BulkFakeImap(_inbox(3))
    driver = _driver(client)
    driver.search_messages("primary", "from:ann@friend.example")
    driver.search_messages("primary", "subject:Message 2")
    assert [a for a, _ in client.searches] == [("FROM", '"ann@friend.example"'), ("SUBJECT", '"Message 2"')]


def test_search_returns_the_newest_hundred_in_a_few_bulk_fetches() -> None:
    client = BulkFakeImap(_inbox(450))
    results = _driver(client).search_messages("primary", "deals@shop.example")
    assert len(results) == 100
    assert results[0].provider_message_id == "INBOX:449"  # 450 is from ann: newest Deals hit first
    assert all(r.from_address == "deals@shop.example" for r in results)
    assert all(r.snippet for r in results)  # small messages are read for a snippet
    fetches = [c for c in client.commands if c[0] == "FETCH"]
    assert len(fetches) == 1 + 4  # headers for all 100, bodies 25 at a time


def test_search_pages_newest_first_by_uid_with_the_match_count() -> None:
    client = BulkFakeImap(_inbox(30))
    driver = _driver(client)
    seen: list[str] = []
    cursor = None
    for _ in range(5):
        rows, cursor, total = driver.search_messages_page("primary", "deals@shop.example", "INBOX", cursor, 8)
        assert total == 20
        seen += [r.provider_message_id for r in rows]
        if cursor is None:
            break
    expected = [f"INBOX:{i}" for i in range(30, 0, -1) if i % 3]
    assert seen == expected  # every hit once, in order, over three pages
    # A list page reads headers only; previews stream in afterwards.
    client.commands.clear()
    driver.search_messages_page("primary", "deals@shop.example", "INBOX", None, 8)
    assert len([c for c in client.commands if c[0] == "FETCH"]) == 1


def test_listing_the_inbox_is_bulk_not_one_round_trip_per_message() -> None:
    client = BulkFakeImap(_inbox(120))
    rows = _driver(client).list_messages("primary", "INBOX", page_size=50)
    assert [r.provider_message_id for r in rows[:2]] == ["INBOX:120", "INBOX:119"]
    # received dates (once, then cached) + headers + two body chunks
    assert len([c for c in client.commands if c[0] == "FETCH"]) == 1 + 1 + 2
    assert all(r"\Seen" not in e["flags"] for e in client.mailboxes["INBOX"] if int(e["uid"]) % 2 == 0)


def test_flag_stores_go_in_steps_of_500_and_logout_means_disconnected() -> None:
    from automailic.drivers import imap_smtp

    entries = [{"uid": str(i), "raw": _raw(i, "a@x.example", f"m{i}"), "flags": []} for i in range(1, 1201)]
    client = BulkFakeImap({"INBOX": entries})
    driver = _driver(client)
    ids = [f"INBOX:{i}" for i in range(1, 1201)]
    assert driver.set_flags_bulk("primary", ids, {"read": True}) == 1200
    stores = [arg for command, arg in client.commands if command == "STORE"]
    assert len(stores) == 3 and imap_smtp._STORE_UID_CHUNK == 500
    assert all(r"\Seen" in e["flags"] for e in client.mailboxes["INBOX"])

    assert driver.is_connected()
    client.state = "LOGOUT"  # what imaplib sets after BYE or an aborted stream
    assert not driver.is_connected()

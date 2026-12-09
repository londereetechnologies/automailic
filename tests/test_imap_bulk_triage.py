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

    def __init__(self, mailboxes, *, move: bool = True) -> None:
        super().__init__(mailboxes)
        self.capabilities = ("IMAP4REV1", "UIDPLUS", *(("MOVE",) if move else ()))
        self.commands: list[tuple[str, str]] = []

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
        if command == "FETCH" and "HEADER.FIELDS" in str(args[1]) and ("," in str(args[0]) or ":" in str(args[0])):
            data: list[object] = []
            for seq, uid in enumerate(self._uids(str(args[0])), 1):
                entry = self._find_entry(uid)
                head = entry["raw"].split(b"\r\n\r\n")[0] + b"\r\n\r\n"
                flags = " ".join(entry["flags"])
                data.append((f"{seq} (UID {uid} FLAGS ({flags}) BODY[HEADER.FIELDS (FROM)] {{{len(head)}}}".encode(), head))
                data.append(b")")
            return "OK", data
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

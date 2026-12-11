from __future__ import annotations

import threading
import time
from collections import defaultdict
from copy import deepcopy
from datetime import datetime, timezone
from email.message import EmailMessage

import pytest

from automailic.drivers.common import build_mime_message, extract_attachments, serialize_message
from automailic.drivers.imap_smtp import (
    IdleNotSupportedError,
    ImapEndpoint,
    ImapSmtpDriver,
    ImapSmtpDriverConfig,
    SmtpEndpoint,
)
from automailic.email import CredentialBundle, OutboundAttachment, OutboundMessage


class ImapParseError(Exception):
    """What a real server answers (BAD) to a mailbox argument it cannot parse."""


def _wire_mailbox(arg: str) -> str:
    """Parse a mailbox argument the way a server does: a quoted string or a bare atom.

    Like Gmail, an unquoted name containing a space or quote is a parse error; that is
    the bug the driver's quoting fixes, so the fake must not paper over it.
    """
    if len(arg) >= 2 and arg.startswith('"') and arg.endswith('"'):
        out, chars = [], iter(arg[1:-1])
        for char in chars:
            out.append(next(chars) if char == "\\" else char)
        return "".join(out)
    if any(char in arg for char in ' "(){'):
        raise ImapParseError(arg)
    return arg


class FakeImapClient:
    def __init__(self, mailboxes: dict[str, list[dict[str, object]]]) -> None:
        self.mailboxes: dict[str, list[dict[str, object]]] = deepcopy(mailboxes)
        self.selected_folder = "INBOX"
        self.logged_in = False

    def login(self, username: str, password: str) -> tuple[str, list[bytes]]:
        self.logged_in = True
        return "OK", [b"LOGIN completed"]

    def authenticate(self, mechanism: str, auth_callable) -> tuple[str, list[bytes]]:
        self.logged_in = True
        return "OK", [b"AUTH completed"]

    def logout(self) -> tuple[str, list[bytes]]:
        self.logged_in = False
        return "BYE", [b"LOGOUT completed"]

    def noop(self) -> tuple[str, list[bytes]]:
        return "OK", [b"NOOP completed"]

    def list(self) -> tuple[str, list[bytes]]:
        return (
            "OK",
            [
                ('(\\HasNoChildren) "/" "' + name.replace("\\", "\\\\").replace('"', '\\"') + '"').encode("utf-8")
                for name in self.mailboxes
            ],
        )

    def select(self, folder: str, readonly: bool = False) -> tuple[str, list[bytes]]:
        try:
            folder = _wire_mailbox(folder)
        except ImapParseError:
            return "BAD", [b"Could not parse command"]
        if folder not in self.mailboxes:
            return "NO", [b"[NONEXISTENT] no such mailbox"]
        self.selected_folder = folder
        return "OK", [str(len(self.mailboxes[folder])).encode("ascii")]

    def create(self, name: str) -> tuple[str, list[bytes]]:
        try:
            name = _wire_mailbox(name)
        except ImapParseError:
            return "BAD", [b"Could not parse command"]
        self.mailboxes.setdefault(name, [])
        return "OK", [b"CREATE completed"]

    def delete(self, name: str) -> tuple[str, list[bytes]]:
        try:
            name = _wire_mailbox(name)
        except ImapParseError:
            return "BAD", [b"Could not parse command"]
        self.mailboxes.pop(name, None)
        return "OK", [b"DELETE completed"]

    def rename(self, old_name: str, new_name: str) -> tuple[str, list[bytes]]:
        try:
            old_name, new_name = _wire_mailbox(old_name), _wire_mailbox(new_name)
        except ImapParseError:
            return "BAD", [b"Could not parse command"]
        self.mailboxes[new_name] = self.mailboxes.pop(old_name, [])
        return "OK", [b"RENAME completed"]

    def append(self, folder: str, flags: str, date_time: datetime, message_bytes: bytes) -> tuple[str, list[bytes]]:
        try:
            folder = _wire_mailbox(folder)
        except ImapParseError:
            return "BAD", [b"Could not parse command"]
        entries = self.mailboxes.setdefault(folder, [])
        new_uid = str(len(entries) + 1)
        entries.append({"uid": new_uid, "raw": message_bytes, "flags": [r"\Draft"]})
        return "OK", [f"[APPENDUID 1 {new_uid}] APPEND completed".encode("utf-8")]

    def expunge(self) -> tuple[str, list[bytes]]:
        folder_entries = self.mailboxes[self.selected_folder]
        self.mailboxes[self.selected_folder] = [
            entry for entry in folder_entries if r"\Deleted" not in entry["flags"]
        ]
        return "OK", [b"EXPUNGE completed"]

    def move(self, uid: str, target_folder: str) -> tuple[str, list[bytes]]:
        response = self.uid("COPY", uid, target_folder)
        entry = self._find_entry(uid)
        if entry is not None:
            self.mailboxes[self.selected_folder].remove(entry)
        return response

    def uid(self, command: str, *args) -> tuple[str, list[object]]:
        folder_entries = self.mailboxes[self.selected_folder]
        command = command.upper()
        if command == "SEARCH":
            return "OK", [" ".join(entry["uid"] for entry in folder_entries).encode("ascii")]
        if command == "FETCH":
            # A real server accepts a UID set ("1:3,7") and always echoes "UID n" in a UID
            # FETCH response (RFC 3501 6.4.8); one response per message, closed by b")".
            query = str(args[1])
            uids = self._expand_uid_set(str(args[0]))
            if len(uids) == 1 and self._find_entry(uids[0]) is None:
                return "NO", [b"[NONEXISTENT] no such message"]
            data: list[object] = []
            for seq, uid in enumerate(uids, 1):
                entry = self._find_entry(uid)
                if entry is None:
                    continue
                if query == "(FLAGS)":
                    data.append(f'{seq} (UID {uid} FLAGS ({" ".join(entry["flags"])}))'.encode("utf-8"))
                    continue
                upper = query.upper()
                if "PEEK" not in upper and ("RFC822" in upper or "BODY[" in upper):
                    # Real servers set \Seen on a non-PEEK body fetch.
                    if r"\Seen" not in entry["flags"]:
                        entry["flags"].append(r"\Seen")
                flags = " ".join(entry["flags"])
                size = f" RFC822.SIZE {len(entry['raw'])}" if "RFC822.SIZE" in upper else ""
                if "HEADER.FIELDS" in upper:
                    header_end = entry["raw"].find(b"\r\n\r\n")
                    header_end = entry["raw"].find(b"\n\n") if header_end < 0 else header_end
                    payload = entry["raw"][: header_end if header_end >= 0 else len(entry["raw"])]
                    item = "BODY[HEADER]"
                else:
                    payload = entry["raw"]
                    item = "BODY[]" if "BODY" in upper else "RFC822"
                data.append((f"{seq} (UID {uid} FLAGS ({flags}){size} {item} {{{len(payload)}}}".encode("utf-8"), payload))
                data.append(b")")
            return "OK", data
        if command == "STORE":
            uid = str(args[0])
            op = str(args[1])
            flags_arg = str(args[2]).strip("()")
            entry = self._find_entry(uid)
            if entry is None:
                return "NO", [b"[NONEXISTENT] no such message"]
            for flag in flags_arg.split():
                # "+FLAGS.SILENT" is "+FLAGS" without the untagged FETCH reply.
                if op.startswith("+FLAGS") and flag not in entry["flags"]:
                    entry["flags"].append(flag)
                if op.startswith("-FLAGS") and flag in entry["flags"]:
                    entry["flags"].remove(flag)
            return "OK", [f'{uid} (FLAGS ({" ".join(entry["flags"])}))'.encode("utf-8")]
        if command == "COPY":
            uid = str(args[0])
            try:
                target_folder = _wire_mailbox(str(args[1]))
            except ImapParseError:
                return "BAD", [b"Could not parse command"]
            entry = self._find_entry(uid)
            if entry is None:
                return "NO", [b"[NONEXISTENT] no such message"]
            destination_entries = self.mailboxes.setdefault(target_folder, [])
            destination_entries.append(
                {
                    "uid": str(len(destination_entries) + 1),
                    "raw": entry["raw"],
                    "flags": list(entry["flags"]),
                }
            )
            return "OK", [b"COPY completed"]
        raise AssertionError(f"unsupported IMAP UID command: {command}")

    def _expand_uid_set(self, uid_set: str) -> list[str]:
        existing = [entry["uid"] for entry in self.mailboxes[self.selected_folder]]
        out: list[str] = []
        for part in uid_set.split(","):
            lo, _, hi = part.partition(":")
            if hi == "*":
                hi = max(existing, key=int) if existing else lo
            out += [str(n) for n in range(int(lo), int(hi or lo) + 1)]
        return out

    def _find_entry(self, uid: str) -> dict[str, object] | None:
        for entry in self.mailboxes[self.selected_folder]:
            if entry["uid"] == uid:
                return entry
        return None


class FakeSmtpClient:
    def __init__(self) -> None:
        self.logged_in = False
        self.sent_messages: list[bytes] = []

    def login(self, username: str, password: str) -> tuple[int, bytes]:
        self.logged_in = True
        return 235, b"authenticated"

    def send_message(self, message: EmailMessage) -> dict[str, object]:
        self.sent_messages.append(serialize_message(message))
        return {}

    def sendmail(self, from_address: str, recipients: list[str], raw_bytes: bytes) -> dict[str, object]:
        self.sent_messages.append(raw_bytes)
        return {}

    def quit(self) -> tuple[int, bytes]:
        return 221, b"bye"


class FakeImapClientWithIdle(FakeImapClient):
    """FakeImapClient extended with minimal IDLE surface.

    IDLE model
    ----------
    The server's IDLE capability is declared via the ``capabilities`` set
    attribute (checked by ``supports_idle()``).  Three methods model the
    imapclient-style IDLE API:

    * ``idle()``       — enters IDLE mode (sets ``_idle_active = True``).
    * ``idle_check(timeout=...)`` — returns a list of queued untagged
      responses.  The test can inject an EXISTS event by calling
      ``inject_exists(count)`` which appends ``(count, b'EXISTS')`` to the
      internal queue.  idle_check drains one item per call (simulating the
      server dribbling responses).
    * ``idle_done()``  — exits IDLE mode (sets ``_idle_active = False``).

    The ``timeout`` parameter accepted by ``idle_check`` is honoured minimally:
    if the queue is empty the method sleeps up to *timeout* seconds before
    returning an empty list — this allows idle_wait's poll loop to work
    correctly in tests without burning CPU.
    """

    def __init__(self, mailboxes: dict[str, list[dict[str, object]]], *, support_idle: bool = True) -> None:
        super().__init__(mailboxes)
        self._support_idle = support_idle
        # ``capabilities`` is a set; supports_idle() checks membership of "IDLE".
        self.capabilities: set[str] = {"IMAP4rev1", "IDLE"} if support_idle else {"IMAP4rev1"}
        self._idle_active = False
        self._idle_queue: list[tuple] = []
        self._idle_lock = threading.Lock()

    def inject_exists(self, count: int = 1) -> None:
        """Inject an EXISTS untagged response into the IDLE response queue."""
        with self._idle_lock:
            self._idle_queue.append((count, b"EXISTS"))

    def idle(self) -> None:
        if not self._support_idle:
            raise RuntimeError("server does not support IDLE")
        self._idle_active = True

    def idle_check(self, timeout: float = 0.0) -> list:
        """Return queued responses; if queue is empty, sleep up to *timeout* seconds."""
        deadline = time.monotonic() + timeout
        while True:
            with self._idle_lock:
                if self._idle_queue:
                    return [self._idle_queue.pop(0)]
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return []
            time.sleep(min(0.01, remaining))

    def idle_done(self) -> None:
        self._idle_active = False


def make_idle_driver(
    mailboxes: dict[str, list[dict[str, object]]] | None = None,
    *,
    support_idle: bool = True,
) -> tuple[ImapSmtpDriver, FakeImapClientWithIdle, FakeSmtpClient]:
    """Like make_driver() but uses FakeImapClientWithIdle."""
    fake_imap = FakeImapClientWithIdle(
        mailboxes
        or {
            "INBOX": [],
            "Drafts": [],
            "Archive": [],
            "Trash": [],
            "Sent": [],
        },
        support_idle=support_idle,
    )
    fake_smtp = FakeSmtpClient()
    driver = ImapSmtpDriver(
        ImapSmtpDriverConfig(
            mailbox_id="mailbox_idle",
            email_address="ops@example.com",
            display_name="Ops",
            imap=ImapEndpoint(host="imap.example.com", port=993),
            smtp=SmtpEndpoint(host="smtp.example.com", port=465),
            poll_interval_seconds=0.01,
        ),
        imap_factory=lambda endpoint: fake_imap,
        smtp_factory=lambda endpoint: fake_smtp,
    )
    driver.connect(CredentialBundle(kind="password", values={"username": "ops@example.com", "password": "secret"}))
    return driver, fake_imap, fake_smtp


def sample_message_bytes(subject: str, body: str, *, with_attachment: bool = False) -> bytes:
    message = EmailMessage()
    message["From"] = "alice@example.com"
    message["To"] = "ops@example.com"
    message["Subject"] = subject
    message["Date"] = datetime(2026, 5, 31, 12, 0, tzinfo=timezone.utc).strftime("%a, %d %b %Y %H:%M:%S %z")
    message["Message-ID"] = f"<{subject.lower().replace(' ', '-')}-1@example.com>"
    message.set_content(body)
    message.add_alternative(f"<p>{body}</p>", subtype="html")
    if with_attachment:
        message.add_attachment(b"forecast-bytes", maintype="application", subtype="pdf", filename="forecast.pdf")
    return serialize_message(message)


def make_driver(mailboxes: dict[str, list[dict[str, object]]] | None = None) -> tuple[ImapSmtpDriver, FakeImapClient, FakeSmtpClient]:
    fake_imap = FakeImapClient(
        mailboxes
        or {
            "INBOX": [
                {
                    "uid": "1",
                    "raw": sample_message_bytes("Quarterly Update", "Please send the forecast.", with_attachment=True),
                    "flags": [r"\Seen"],
                }
            ],
            "Drafts": [],
            "Archive": [],
            "Trash": [],
            "Sent": [],
        }
    )
    fake_smtp = FakeSmtpClient()
    driver = ImapSmtpDriver(
        ImapSmtpDriverConfig(
            mailbox_id="mailbox_1",
            email_address="ops@example.com",
            display_name="Ops",
            imap=ImapEndpoint(host="imap.example.com", port=993),
            smtp=SmtpEndpoint(host="smtp.example.com", port=465),
            poll_interval_seconds=0.01,
        ),
        imap_factory=lambda endpoint: fake_imap,
        smtp_factory=lambda endpoint: fake_smtp,
    )
    driver.connect(CredentialBundle(kind="password", values={"username": "ops@example.com", "password": "secret"}))
    return driver, fake_imap, fake_smtp


def test_imap_smtp_driver_creates_renames_and_deletes_folder() -> None:
    driver, fake_imap, _ = make_driver()

    folder_id = driver.create_folder("mailbox_1", "Projects")
    assert folder_id == "Projects"
    assert "Projects" in fake_imap.mailboxes

    driver.rename_folder("mailbox_1", "Projects", "Active")
    assert "Active" in fake_imap.mailboxes and "Projects" not in fake_imap.mailboxes

    driver.delete_folder("mailbox_1", "Active")
    assert "Active" not in fake_imap.mailboxes

    # Nested folder uses the IMAP hierarchy delimiter.
    nested = driver.create_folder("mailbox_1", "2026", parent_id="Archive")
    assert nested == "Archive/2026"
    assert "Archive/2026" in fake_imap.mailboxes


def _gmail_driver() -> tuple[ImapSmtpDriver, FakeImapClient, FakeSmtpClient]:
    """A driver wired to Gmail's folder names (spaces and brackets), as the Gmail skill sets it up."""
    fake_imap = FakeImapClient(
        {
            "INBOX": [
                {
                    "uid": "1",
                    "raw": sample_message_bytes("Recruiter intro", "Are you open to a new role?"),
                    "flags": [],
                }
            ],
            "[Gmail]/Drafts": [],
            "[Gmail]/All Mail": [],
            "[Gmail]/Trash": [],
            "[Gmail]/Sent Mail": [],
        }
    )
    fake_smtp = FakeSmtpClient()
    driver = ImapSmtpDriver(
        ImapSmtpDriverConfig(
            mailbox_id="mailbox_1",
            email_address="me@gmail.com",
            imap=ImapEndpoint(host="imap.gmail.com", port=993),
            smtp=SmtpEndpoint(host="smtp.gmail.com", port=465),
            drafts_folder="[Gmail]/Drafts",
            sent_folder="[Gmail]/Sent Mail",
            archive_folder="[Gmail]/All Mail",
            trash_folder="[Gmail]/Trash",
        ),
        imap_factory=lambda endpoint: fake_imap,
        smtp_factory=lambda endpoint: fake_smtp,
    )
    driver.connect(CredentialBundle(kind="password", values={"password": "app-password"}))
    return driver, fake_imap, fake_smtp


def test_folder_names_with_spaces_are_quoted_on_the_wire() -> None:
    """Regression: imaplib sends arguments verbatim, so "Job Offers" reached Gmail unquoted
    and failed with "BAD Could not parse command"."""
    driver, fake_imap, _ = _gmail_driver()

    assert driver.create_folder("mailbox_1", "Job Offers") == "Job Offers"
    assert "Job Offers" in fake_imap.mailboxes

    message_id = driver.list_messages("mailbox_1")[0].provider_message_id
    driver.move_message("mailbox_1", message_id, "Job Offers")
    moved = driver.list_messages("mailbox_1", folder="Job Offers")
    assert [item.subject for item in moved] == ["Recruiter intro"]
    assert moved[0].provider_message_id.startswith("Job Offers:")

    driver.rename_folder("mailbox_1", "Job Offers", "Recruiting Leads")
    assert "Recruiting Leads" in fake_imap.mailboxes and "Job Offers" not in fake_imap.mailboxes
    driver.delete_folder("mailbox_1", "Recruiting Leads")
    assert "Recruiting Leads" not in fake_imap.mailboxes


def test_gmail_system_folders_work_for_archive_drafts_and_trash() -> None:
    driver, fake_imap, _ = _gmail_driver()

    message_id = driver.list_messages("mailbox_1")[0].provider_message_id
    driver.archive_message("mailbox_1", message_id)
    assert fake_imap.mailboxes["INBOX"] == []
    archived = driver.list_messages("mailbox_1", folder="[Gmail]/All Mail")
    assert len(archived) == 1

    draft_id = driver.create_draft(
        "mailbox_1", OutboundMessage(to=["recruiter@example.com"], subject="Re: intro", text_body="Thanks!")
    )
    assert draft_id.startswith("[Gmail]/Drafts:")
    assert len(fake_imap.mailboxes["[Gmail]/Drafts"]) == 1

    driver.delete_message("mailbox_1", archived[0].provider_message_id)
    assert len(fake_imap.mailboxes["[Gmail]/Trash"]) == 1


def test_non_ascii_folder_names_use_modified_utf7_and_list_back_decoded() -> None:
    driver, fake_imap, _ = _gmail_driver()

    driver.create_folder("mailbox_1", "Reçus & Factures")
    # Stored on the server in modified UTF-7 (RFC 3501 §5.1.3), shown to people decoded.
    assert "Re&AOc-us &- Factures" in fake_imap.mailboxes
    assert "Reçus & Factures" in driver.list_folders("mailbox_1")
    assert driver.list_messages("mailbox_1", folder="Reçus & Factures") == []


def test_mailbox_name_encoding_matches_rfc3501_example() -> None:
    from automailic.drivers.imap_smtp import _decode_mailbox_name, _encode_mailbox_name, _mailbox_arg

    assert _encode_mailbox_name("~peter/mail/台北/日本語") == "~peter/mail/&U,BTFw-/&ZeVnLIqe-"
    for name in ("INBOX", "[Gmail]/All Mail", "Orders & Tracking", "日本語", "Box 📦"):
        assert _decode_mailbox_name(_encode_mailbox_name(name)) == name
    assert _mailbox_arg('a"b\\c') == '"a\\"b\\\\c"'


def test_list_folders_parses_quoted_escaped_and_bare_names() -> None:
    from automailic.drivers.imap_smtp import _parse_list_mailbox_name

    assert _parse_list_mailbox_name(b'(\\HasNoChildren) "/" "[Gmail]/All Mail"') == "[Gmail]/All Mail"
    assert _parse_list_mailbox_name(b'(\\HasNoChildren) "/" Work') == "Work"
    assert _parse_list_mailbox_name(b'(\\HasNoChildren) "/" "say \\"hi\\""') == 'say "hi"'
    assert _parse_list_mailbox_name((b'(\\HasNoChildren) "/" {9}', b"Re&AOc-us")) == "Reçus"


def test_imap_smtp_driver_lists_messages_parses_content_and_sends() -> None:
    driver, _, fake_smtp = make_driver()

    items = driver.list_messages("mailbox_1")
    message = driver.get_message("mailbox_1", items[0].provider_message_id)
    attachment_bytes = driver.get_attachment("mailbox_1", items[0].provider_message_id, "1")
    sent_message_id = driver.send_message(
        "mailbox_1",
        OutboundMessage(
            to=["customer@example.com"],
            subject="Forecast",
            text_body="Attached is the forecast.",
            attachments=[
                OutboundAttachment(
                    filename="forecast.txt",
                    mime_type="text/plain",
                    content=b"numbers",
                )
            ],
        ),
    )

    assert len(items) == 1
    assert items[0].subject == "Quarterly Update"
    assert items[0].has_attachments is True
    assert message.text_body == "Please send the forecast.\n"
    assert message.html_body is not None
    assert message.attachments[0].filename == "forecast.pdf"
    assert attachment_bytes == b"forecast-bytes"
    assert sent_message_id.startswith("<")
    assert len(fake_smtp.sent_messages) == 1


def test_imap_smtp_driver_manages_flags_moves_and_drafts() -> None:
    driver, fake_imap, fake_smtp = make_driver()

    provider_message_id = driver.list_messages("mailbox_1")[0].provider_message_id
    driver.set_flags("mailbox_1", provider_message_id, {"starred": True, "read": False})
    flags = driver.get_flags("mailbox_1", provider_message_id)
    draft_id = driver.create_draft(
        "mailbox_1",
        OutboundMessage(to=["customer@example.com"], subject="Draft", text_body="first version"),
    )
    driver.update_draft(
        "mailbox_1",
        draft_id,
        OutboundMessage(to=["customer@example.com"], subject="Draft", text_body="second version"),
    )
    refreshed_draft_id = driver.list_messages("mailbox_1", folder="Drafts")[0].provider_message_id
    sent_draft_message_id = driver.send_draft("mailbox_1", refreshed_draft_id)
    driver.archive_message("mailbox_1", provider_message_id)
    archived = driver.list_messages("mailbox_1", folder="Archive")
    driver.delete_message("mailbox_1", archived[0].provider_message_id)

    assert flags["starred"] is True
    assert flags["read"] is False
    assert sent_draft_message_id.startswith("<")
    assert len(fake_smtp.sent_messages) == 1
    assert driver.list_messages("mailbox_1", folder="Drafts") == []
    assert driver.list_messages("mailbox_1", folder="Trash") != []
    assert fake_imap.mailboxes["INBOX"] == []


def test_imap_smtp_driver_poll_and_capabilities() -> None:
    driver, fake_imap, _ = make_driver({"INBOX": [], "Drafts": [], "Archive": [], "Trash": [], "Sent": []})
    first_poll = driver.poll("mailbox_1")
    fake_imap.mailboxes["INBOX"].append(
        {
            "uid": "1",
            "raw": sample_message_bytes("New Thread", "A new message arrived."),
            "flags": [],
        }
    )
    second_poll = driver.poll("mailbox_1")
    folders = driver.list_folders("mailbox_1")
    capabilities = driver.get_capabilities()

    assert first_poll == []
    assert len(second_poll) == 1
    assert second_poll[0].event_type == "message-received"
    assert second_poll[0].provider_message_id == "INBOX:1"
    assert folders == ["INBOX", "Drafts", "Archive", "Trash", "Sent"]
    assert capabilities.search == "basic"
    assert capabilities.drafts is True
    assert capabilities.push_notifications is False


def test_extract_attachments_content_id_populated_and_stripped() -> None:
    """extract_attachments strips <> from Content-ID; absent header yields None."""
    from email.message import EmailMessage
    from email.parser import BytesParser
    from email import policy as email_policy

    msg = EmailMessage()
    msg["From"] = "alice@example.com"
    msg["To"] = "bob@example.com"
    msg["Subject"] = "cid test"
    msg.set_content("plain body")

    # Inline image with a bracketed Content-ID.
    inline_bytes = b"\x89PNG"
    msg.add_related(inline_bytes, maintype="image", subtype="png", cid="<logo-abc@host>")

    # Plain attachment with no Content-ID.
    msg.add_attachment(b"pdf-data", maintype="application", subtype="pdf", filename="report.pdf")

    raw = msg.as_bytes(policy=email_policy.SMTP)
    parsed = BytesParser(policy=email_policy.default).parsebytes(raw)
    descriptors = extract_attachments(parsed)

    # The inline PNG part should have content_id with brackets stripped.
    inline = next((d for d in descriptors if d.mime_type == "image/png"), None)
    assert inline is not None, "expected an inline image descriptor"
    assert inline.content_id == "logo-abc@host"

    # The plain PDF attachment has no Content-ID header — should be None.
    pdf = next((d for d in descriptors if d.mime_type == "application/pdf"), None)
    assert pdf is not None, "expected a pdf attachment descriptor"
    assert pdf.content_id is None


# ---------------------------------------------------------------------------
# T01.4 — IMAP IDLE tests
# ---------------------------------------------------------------------------


def test_idle_get_capabilities_reports_idle_watch_mode() -> None:
    """get_capabilities() returns watch_mode='idle' when IDLE is supported."""
    driver, _, _ = make_idle_driver(support_idle=True)
    caps = driver.get_capabilities()
    assert caps.watch_mode == "idle"


def test_no_idle_get_capabilities_reports_poll_watch_mode() -> None:
    """get_capabilities() falls back to watch_mode='poll' when IDLE is absent."""
    driver, _, _ = make_idle_driver(support_idle=False)
    caps = driver.get_capabilities()
    assert caps.watch_mode == "poll"


def test_idle_supports_idle_true_when_capability_present() -> None:
    """supports_idle() returns True when the client exposes IDLE in capabilities."""
    driver, _, _ = make_idle_driver(support_idle=True)
    assert driver.supports_idle() is True


def test_idle_supports_idle_false_when_capability_absent() -> None:
    """supports_idle() returns False when IDLE is not in the capabilities set."""
    driver, _, _ = make_idle_driver(support_idle=False)
    assert driver.supports_idle() is False


def test_idle_wait_wakes_on_exists_response() -> None:
    """idle_wait() returns True when the fake server injects an EXISTS event."""
    driver, fake_imap, _ = make_idle_driver(support_idle=True)

    # Inject the EXISTS event shortly after idle_wait starts, via a daemon thread.
    def _inject() -> None:
        time.sleep(0.05)
        fake_imap.inject_exists(count=1)

    t = threading.Thread(target=_inject, daemon=True)
    t.start()

    result = driver.idle_wait("mailbox_idle", timeout=2.0)
    t.join(timeout=1.0)

    assert result is True, "idle_wait should return True when EXISTS arrives"


def test_idle_wait_returns_false_on_timeout() -> None:
    """idle_wait() returns False when no EXISTS arrives within the timeout."""
    driver, _, _ = make_idle_driver(support_idle=True)
    # Use a very short timeout — no inject call, so queue stays empty.
    result = driver.idle_wait("mailbox_idle", timeout=0.1)
    assert result is False, "idle_wait should return False on timeout"


def test_idle_wait_raises_when_idle_not_supported() -> None:
    """idle_wait() raises IdleNotSupportedError when the server lacks IDLE."""
    driver, _, _ = make_idle_driver(support_idle=False)
    with pytest.raises(IdleNotSupportedError):
        driver.idle_wait("mailbox_idle", timeout=1.0)


def test_idle_done_called_after_wake() -> None:
    """idle_done() is always called — idle_active should be False after idle_wait."""
    driver, fake_imap, _ = make_idle_driver(support_idle=True)

    # Inject immediately so idle_wait wakes on the first check.
    fake_imap.inject_exists()
    driver.idle_wait("mailbox_idle", timeout=2.0)

    assert fake_imap._idle_active is False, "idle_done() must be called after waking"


def test_idle_done_called_on_timeout() -> None:
    """idle_done() is also called when idle_wait times out (cleanup guarantee)."""
    driver, fake_imap, _ = make_idle_driver(support_idle=True)
    driver.idle_wait("mailbox_idle", timeout=0.05)
    assert fake_imap._idle_active is False, "idle_done() must be called on timeout"


def test_poll_changes_cursor_correct_after_idle_wake() -> None:
    """poll_changes() returns the correct UID cursor after an IDLE wake cycle.

    The IDLE layer is only a wake signal; poll_changes() must still materialise
    the actual events and advance the cursor correctly.
    """
    driver, fake_imap, _ = make_idle_driver(support_idle=True)

    # Priming round on an empty inbox: no events, baseline cursor at UID 0.
    result0 = driver.poll_changes("mailbox_idle")
    assert result0.events == []
    assert result0.cursor == "0"

    # Simulate an IDLE wake: inject EXISTS, then have idle_wait return True.
    fake_imap.inject_exists()
    woken = driver.idle_wait("mailbox_idle", timeout=2.0)
    assert woken is True

    # Now deliver the new message to the fake mailbox and poll_changes.
    fake_imap.mailboxes["INBOX"].append(
        {
            "uid": "1",
            "raw": sample_message_bytes("IDLE arrival", "Message after IDLE wake."),
            "flags": [],
        }
    )
    result1 = driver.poll_changes("mailbox_idle")
    assert len(result1.events) == 1
    assert result1.events[0].event_type == "message-received"
    assert result1.cursor == "1"

    # A second poll_changes with the returned cursor should yield no new events.
    result2 = driver.poll_changes("mailbox_idle", since_state=result1.cursor)
    assert result2.events == []
    assert result2.cursor == "1"


def test_idle_poll_unchanged_after_no_new_mail() -> None:
    """poll_changes() with an existing cursor returns same cursor when nothing new."""
    driver, fake_imap, _ = make_idle_driver(support_idle=True)
    fake_imap.mailboxes["INBOX"].append(
        {
            "uid": "5",
            "raw": sample_message_bytes("Pre-existing", "Already there."),
            "flags": [r"\Seen"],
        }
    )
    result = driver.poll_changes("mailbox_idle", since_state="5")
    assert result.events == []
    assert result.cursor == "5"

def test_collect_recipient_addresses_without_cc_or_bcc() -> None:
    # Python 3.13's strict getaddresses() rejects a batch containing empty values, which
    # used to drop every recipient of a message that has no Cc/Bcc (send_draft sent to nobody).
    from automailic.drivers.common import collect_recipient_addresses

    message = EmailMessage()
    message["To"] = "Jane Smith <jane.smith@example.com>, ops@example.com"
    assert collect_recipient_addresses(message) == ["jane.smith@example.com", "ops@example.com"]

    message["Cc"] = "agent@example.com"
    message["Bcc"] = "audit@example.com"
    assert collect_recipient_addresses(message) == [
        "jane.smith@example.com",
        "ops@example.com",
        "agent@example.com",
        "audit@example.com",
    ]

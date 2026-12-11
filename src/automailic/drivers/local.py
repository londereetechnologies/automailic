"""Local sandbox mailbox: a directory-backed, natively async email driver.

Lets Automailic be demoed, trialed and tested end to end without a real Microsoft or
Google account. A sandbox mailbox is a directory of real RFC 822 ``.eml`` files plus a
small JSON index; the driver speaks the same async driver contract as Graph/Gmail, so the
real ingest pipeline (mail-watch supervisor -> ingestion -> programs -> agent wake) and the
normal web UI (Inbox tab, folders, thread view, Sent) run unchanged against it.

On-disk layout — one sandbox *root* holds any number of mailboxes, one directory each::

    <root>/                                  default: <data_dir>/local-mail
      quotes@castleandcompass.example/       the mailbox Automailic is connected to
        index.json                           identity, folders, labels, change counter,
                                             per-message metadata (folder, flags, thread)
        messages/<provider id>.eml           RFC 822 bytes exactly as delivered or sent
        .lock                                cross-process lock (CLI delivers while the
                                             server polls)
      jane@example.com/                      e.g. a "customer" mailbox: anything a sandbox
        ...                                  mailbox sends to it lands in its Inbox

Folders: Inbox, Sent, Drafts, Archive, Junk, Deleted, plus user-created ones (nested with
``parent/child`` ids). Sending files the message in Sent (with Message-ID, In-Reply-To,
References and Date headers and full MIME attachments) and delivers a copy — Bcc stripped —
into the Inbox of every recipient that is itself a mailbox under the same root. Recipients
outside the sandbox are accepted and simply not delivered anywhere.

Change tracking: every arrival into a folder (delivery, send, move) takes the next value of a
per-mailbox sequence counter. ``poll_changes`` reports Inbox arrivals past the cursor
``"<epoch>:<seq>"``; the epoch is minted with the store, so a cursor taken against a store
that was since deleted and recreated can never hide the new store's mail. The driver asks the
supervisor for a ~1 s poll cadence (``watch_poll_interval_seconds``) — a directory is free to
poll — so injected mail is picked up within a couple of seconds.

Injecting mail (the running server picks it up by polling — no restart)::

    deliver_local_message(root, "quotes@castleandcompass.example", raw_bytes_or_email_message)
    LocalMailStore(root).send(compose_local_message(sender=..., to=[...], subject=..., text=...))

or from the CLI: ``automailic mail deliver`` / ``automailic mail compose-test``.
"""

from __future__ import annotations

import asyncio
import base64
import copy
import hashlib
import html as html_lib
import inspect
import json
import mimetypes
import os
import re
import secrets
import time
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import format_datetime, formataddr, getaddresses, make_msgid, parsedate_to_datetime
from pathlib import Path
from typing import Any, TypeVar

from pydantic import Field, field_validator

from automailic.snippets import preview_text
from automailic._legacy import LEGACY_NAME
from automailic.drivers.common import (
    build_mime_message,
    extract_attachments,
    extract_bodies,
    get_attachment_bytes,
    parse_from_header,
    parse_rfc822_message,
)
from automailic.email import (
    AsyncEmailDriver,
    AttachmentDescriptor,
    CredentialBundle,
    DriverCapabilities,
    EmailConnectionError,
    EmailDriverError,
    EmailModel,
    EmailNotFoundError,
    EmailWatchEvent,
    FolderExistsError,
    FolderNode,
    MailboxDescriptor,
    MailPollResult,
    MessageListItem,
    OutboundAttachment,
    OutboundMessage,
    ProtectedFolderError,
    ProviderError,
    RawMessage,
)

try:  # POSIX advisory locks; Windows falls back to msvcrt byte-range locks.
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - exercised only on Windows
    _fcntl = None  # type: ignore[assignment]
    import msvcrt as _msvcrt  # type: ignore[import-not-found]

T = TypeVar("T")

LOCAL_PROVIDER = "local"
LOCAL_CREDENTIAL_KIND = "local"
LOCAL_MAIL_DIRNAME = "local-mail"

INBOX = "Inbox"
SENT = "Sent"
DRAFTS = "Drafts"
ARCHIVE = "Archive"
JUNK = "Junk"
DELETED = "Deleted"
SYSTEM_FOLDERS: tuple[str, ...] = (INBOX, SENT, DRAFTS, ARCHIVE, JUNK, DELETED)

# Well-known names other providers use, so a caller holding a Graph/Gmail/IMAP folder name
# ("sentitems", "INBOX", "[Gmail]/Sent Mail", "trash") lands in the right sandbox folder.
_FOLDER_ALIASES: dict[str, str] = {
    "inbox": INBOX,
    "sent": SENT,
    "sent items": SENT,
    "sentitems": SENT,
    "sent mail": SENT,
    "[gmail]/sent mail": SENT,
    "drafts": DRAFTS,
    "draft": DRAFTS,
    "archive": ARCHIVE,
    "junk": JUNK,
    "junk email": JUNK,
    "junkemail": JUNK,
    "spam": JUNK,
    "deleted": DELETED,
    "deleted items": DELETED,
    "deleteditems": DELETED,
    "trash": DELETED,
    "bin": DELETED,
}

_FLAG_KEYS: tuple[str, ...] = ("read", "starred", "answered", "draft")
_FLAG_ALIASES = {"seen": "read", "flagged": "starred"}

_INDEX_FORMAT = "automailic-local-mailbox"
_ACCEPTED_INDEX_FORMATS = frozenset({_INDEX_FORMAT, f"{LEGACY_NAME}-local-mailbox"})
_INDEX_VERSION = 1
_INDEX_FILENAME = "index.json"
_MESSAGES_DIRNAME = "messages"
_LOCK_FILENAME = ".lock"
_LOCK_TIMEOUT_SECONDS = 10.0
_LOCK_RETRY_SECONDS = 0.005
_POLL_BATCH = 200
_SEARCH_LIMIT = 200
_SNIPPET_LENGTH = 160

# Stored .eml files use CRLF line endings (RFC 5322 wire format).
_WIRE_POLICY = policy.SMTP

# Deliberately narrower than RFC 5322: an address doubles as a directory name, so only
# characters that are safe on every filesystem are accepted.
_ADDRESS_RE = re.compile(r"^[a-z0-9_%+'-]+(?:\.[a-z0-9_%+'-]+)*@[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*$")
_PROVIDER_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_MESSAGE_ID_TOKEN_RE = re.compile(r"<[^<>\s]+>")


# --------------------------------------------------------------------------- #
# Errors + small helpers
# --------------------------------------------------------------------------- #


class LocalMailboxNotFoundError(EmailNotFoundError):
    """No sandbox mailbox with that address exists under the root."""

    def __init__(self, address: str, root: Path, known: Sequence[str] = ()) -> None:
        self.address = address
        self.root = root
        self.known = list(known)
        hint = f" (existing: {', '.join(self.known)})" if self.known else " (none exist yet)"
        super().__init__(f"no local sandbox mailbox {address!r} under {root}{hint}")


class LocalMailboxConflictError(ValueError):
    """Provisioning would re-point the workspace's existing (non-sandbox) mailbox."""


def normalize_local_address(value: str) -> str:
    """Return the bare, lower-cased address in *value* (``"Jane <J@x.com>"`` -> ``"j@x.com"``).

    Raises ``ValueError`` for anything that is not a plain ``local@domain`` address — the
    address becomes a directory name, so this is also the path-traversal guard for recipient
    addresses that come from untrusted mail headers.
    """
    raw = (value or "").strip()
    parsed = getaddresses([raw])
    address = (parsed[0][1] if parsed and parsed[0][1] else raw).strip().lower()
    if not _ADDRESS_RE.match(address):
        raise ValueError(f"not a usable sandbox mailbox address: {value!r}")
    return address


def local_mail_root(data_dir: str | Path) -> Path:
    """The default sandbox root for a workspace data directory (``<data_dir>/local-mail``)."""
    return Path(data_dir).expanduser() / LOCAL_MAIL_DIRNAME


def local_mail_root_for_persistence(persistence: Any) -> Path:
    """The default sandbox root beside a file-backed persistence store.

    The CLI keeps ``automailic.db`` directly in the workspace data directory, so this is the
    same ``<data_dir>/local-mail`` the ``automailic mail`` commands default to.
    """
    db_path = getattr(persistence, "_db_path", None)
    if isinstance(db_path, str) and db_path and db_path != ":memory:":
        return Path(db_path).expanduser().parent / LOCAL_MAIL_DIRNAME
    raise EmailConnectionError(
        "the local sandbox mailbox needs driver_config.root_dir when the store is not file-backed"
    )


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime) -> str:
    # Fixed width (always microseconds) so ISO strings sort chronologically.
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _parse_iso(value: str | None) -> datetime:
    if not value:
        return _now()
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return _now()
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _header_date(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = parsedate_to_datetime(str(value))
    except (TypeError, ValueError, IndexError):
        return None
    if parsed is None:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _norm_mid(value: str | None) -> str:
    return (value or "").strip().strip("<>").strip().lower()


def _message_id_tokens(value: str | None) -> list[str]:
    """Message ids in a header value, angle-bracketed (``In-Reply-To``/``References``)."""
    text = str(value or "").strip()
    if not text:
        return []
    tokens = _MESSAGE_ID_TOKEN_RE.findall(text)
    if tokens:
        return tokens
    return [f"<{token.strip('<>')}>" for token in text.split() if token.strip("<>")]


def _valid_message_id(value: str | None) -> bool:
    token = _norm_mid(value)
    return bool(token) and "@" in token and " " not in token


def _address_domain(address: str) -> str:
    return address.rsplit("@", 1)[-1] if "@" in address else "local-mail.invalid"


def _parse_message(raw: bytes) -> EmailMessage:
    return BytesParser(policy=policy.default).parsebytes(raw)  # type: ignore[return-value]


def _to_wire_bytes(message: EmailMessage) -> bytes:
    return message.as_bytes(policy=_WIRE_POLICY)


def _html_to_plain(value: str) -> str:
    text = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", value)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    return html_lib.unescape(text)


def _snippet(message: EmailMessage) -> str | None:
    text_body, html_body = extract_bodies(message)
    return preview_text(text_body, html_body, _SNIPPET_LENGTH) or None


def _plain_body(message: EmailMessage) -> str:
    text_body, html_body = extract_bodies(message)
    if text_body and text_body.strip():
        return text_body
    return _html_to_plain(html_body or "")


def _normalized_flags(flags: dict[str, Any] | None = None) -> dict[str, bool]:
    result = {key: False for key in _FLAG_KEYS}
    for key, value in (flags or {}).items():
        canonical = _FLAG_ALIASES.get(str(key).lower(), str(key).lower())
        if canonical in result:
            result[canonical] = bool(value)
    return result


def _summarize(message: EmailMessage, raw: bytes) -> dict[str, Any]:
    """The index fields derived from a message's headers and structure."""
    message_id = str(message.get("Message-ID") or "").strip() or None
    in_reply_to = _message_id_tokens(message.get("In-Reply-To"))
    date = _header_date(message.get("Date"))
    attachments = extract_attachments(message)
    return {
        "message_id": message_id,
        "in_reply_to": in_reply_to[0] if in_reply_to else None,
        "references": _message_id_tokens(message.get("References")),
        "subject": str(message.get("Subject") or ""),
        "from": str(message.get("From") or ""),
        "to": str(message.get("To") or ""),
        "cc": str(message.get("Cc") or ""),
        "date": _iso(date) if date is not None else None,
        "size": len(raw),
        # Graph parity: cid-referenced inline parts don't count as attachments in listings.
        "attachment_count": sum(1 for item in attachments if item.disposition != "inline"),
        "snippet": _snippet(message),
    }


def _resolve_thread_id(records: Iterable[dict[str, Any]], summary: dict[str, Any]) -> str:
    """Group a message with its nearest known ancestor; otherwise key on the thread root.

    The fallback hashes the oldest reference (else the parent, else the message itself), so
    two sandbox mailboxes holding different parts of one conversation agree on its id.
    """
    by_mid = {_norm_mid(record.get("message_id")): record for record in records if record.get("message_id")}
    references: list[str] = list(summary.get("references") or [])
    ancestors = ([summary["in_reply_to"]] if summary.get("in_reply_to") else []) + list(reversed(references))
    for ancestor in ancestors:
        found = by_mid.get(_norm_mid(ancestor))
        if found is not None and found.get("thread_id"):
            return str(found["thread_id"])
    root = references[0] if references else (summary.get("in_reply_to") or summary.get("message_id"))
    seed = _norm_mid(root) or secrets.token_hex(8)
    return "t-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:20]


def _atomic_write(path: Path, data: bytes) -> None:
    """Write via a sibling temp file + rename, so readers never see a partial file."""
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        with open(temporary, "wb") as handle:
            handle.write(data)
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink(missing_ok=True)


def _split_header_block(raw: bytes) -> tuple[bytes, bytes, bytes]:
    """``(header block, blank-line separator, body)``; the separator is empty when absent."""
    found = [(raw.find(separator), separator) for separator in (b"\r\n\r\n", b"\n\n")]
    found = [(position, separator) for position, separator in found if position != -1]
    if not found:
        return raw, b"", b""
    position, separator = min(found)
    return raw[:position], separator, raw[position + len(separator):]


def _rewrite_headers(raw: bytes, *, drop: set[str], prepend: Sequence[tuple[str, str]]) -> bytes:
    """Drop the named header fields (with continuation lines) and prepend new ones.

    Works on the bytes so everything else — other headers, MIME parts, attachment bytes —
    stays exactly as it was (the way an MTA prepends trace headers).
    """
    headers, separator, body = _split_header_block(raw)
    newline = b"\r\n" if b"\r\n" in headers or separator == b"\r\n\r\n" else b"\n"
    kept: list[bytes] = []
    dropping = False
    lowered_drop = {name.lower() for name in drop}
    for line in headers.splitlines(keepends=True):
        if line[:1] in (b" ", b"\t"):
            if not dropping:
                kept.append(line)
            continue
        name = line.split(b":", 1)[0].strip().decode("ascii", errors="replace").lower()
        dropping = name in lowered_drop
        if not dropping:
            kept.append(line)
    new_lines = [f"{name}: {value}".encode("utf-8") + newline for name, value in prepend]
    rebuilt = b"".join(new_lines) + b"".join(kept)
    if not separator:
        if not rebuilt.endswith(newline):
            rebuilt += newline
        return rebuilt + newline + body if body else rebuilt
    return rebuilt.rstrip(b"\r\n") + separator + body


def _ensure_transport_headers(raw: bytes, *, domain: str, fresh: bool = False) -> bytes:
    """Give a delivered message the Message-ID and Date an MTA would, when it lacks them.

    Ingestion keys threading and de-duplication on a valid Message-ID, so a fixture without
    one (or with a malformed one) gets a generated id. ``fresh=True`` always mints a new
    Message-ID and Date — re-delivering the same fixture then counts as new mail instead of
    being de-duplicated as a copy of one already ingested.
    """
    headers = BytesParser(policy=policy.default).parsebytes(raw, headersonly=True)
    drop: set[str] = set()
    prepend: list[tuple[str, str]] = []
    if fresh or not _valid_message_id(headers.get("Message-ID")):
        drop.add("message-id")
        prepend.append(("Message-ID", make_msgid(domain=domain)))
    if fresh or _header_date(headers.get("Date")) is None:
        drop.add("date")
        prepend.append(("Date", format_datetime(_now())))
    if not prepend:
        return raw
    return _rewrite_headers(raw, drop=drop, prepend=prepend)


def _as_raw_bytes(message: bytes | bytearray | str | EmailMessage) -> bytes:
    if isinstance(message, EmailMessage):
        return _to_wire_bytes(message)
    if isinstance(message, str):
        return message.encode("utf-8")
    return bytes(message)


def _outgoing_copies(message: EmailMessage) -> tuple[bytes, bytes, list[str]]:
    """``(sender's Sent copy, recipients' copy with Bcc stripped, unique recipient addresses)``."""
    recipients: list[str] = []
    seen: set[str] = set()
    for name in ("To", "Cc", "Bcc"):
        value = str(message.get(name) or "").strip()
        if not value:
            # One header at a time: Python 3.13's strict getaddresses() rejects the whole
            # input (returns [("", "")]) when handed an empty value alongside real ones.
            continue
        for _, address in getaddresses([value]):
            lowered = address.strip().lower()
            if lowered and lowered not in seen:
                seen.add(lowered)
                recipients.append(lowered)
    sent_bytes = _to_wire_bytes(message)
    if "Bcc" in message:
        delivered = copy.deepcopy(message)
        del delivered["Bcc"]
        delivered_bytes = _to_wire_bytes(delivered)
    else:
        delivered_bytes = sent_bytes
    return sent_bytes, delivered_bytes, recipients


def _attachment_from_spec(spec: Any) -> OutboundAttachment:
    if isinstance(spec, OutboundAttachment):
        return spec
    if isinstance(spec, (str, Path)):
        path = Path(spec).expanduser()
        mime_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        return OutboundAttachment(filename=path.name, mime_type=mime_type, content=path.read_bytes())
    if isinstance(spec, tuple) and len(spec) in (2, 3):
        filename = str(spec[0])
        mime_type = str(spec[2]) if len(spec) == 3 else (
            mimetypes.guess_type(filename)[0] or "application/octet-stream"
        )
        return OutboundAttachment(filename=filename, mime_type=mime_type, content=bytes(spec[1]))
    raise TypeError(f"unsupported attachment spec: {spec!r}")


def compose_local_message(
    *,
    sender: str,
    to: str | Sequence[str],
    subject: str,
    text: str | None = None,
    html: str | None = None,
    cc: str | Sequence[str] = (),
    bcc: str | Sequence[str] = (),
    attachments: Sequence[Any] = (),
    in_reply_to: str | None = None,
    references: Sequence[str] = (),
    message_id: str | None = None,
) -> EmailMessage:
    """Build a realistic test message (RFC 822, full MIME) for :func:`deliver_local_message`
    or :meth:`LocalMailStore.send`.

    *attachments* items may be a file path, ``(filename, bytes)``, ``(filename, bytes,
    mime_type)`` or an :class:`OutboundAttachment`. A Message-ID in the sender's domain is
    generated unless given.
    """

    def _as_list(value: str | Sequence[str]) -> list[str]:
        return [value] if isinstance(value, str) else [item for item in value if item]

    reference_ids = [token for value in references for token in _message_id_tokens(value)]
    parent_tokens = _message_id_tokens(in_reply_to)
    parent = parent_tokens[0] if parent_tokens else None
    if parent and not reference_ids:
        reference_ids = [parent]
    outbound = OutboundMessage(
        to=_as_list(to),
        cc=_as_list(cc),
        bcc=_as_list(bcc),
        subject=subject,
        text_body=text,
        html_body=html,
        in_reply_to=parent,
        references=reference_ids,
        attachments=[_attachment_from_spec(item) for item in attachments],
    )
    sender_address = parse_from_header(sender)[0] or sender
    return build_mime_message(
        sender,
        outbound,
        message_id=message_id or make_msgid(domain=_address_domain(sender_address)),
    )


# --------------------------------------------------------------------------- #
# Cross-process lock
# --------------------------------------------------------------------------- #


class _MailboxLock:
    """Exclusive lock on ``<mailbox>/.lock``: the CLI may deliver while the server polls.

    Held only for a synchronous read-modify-write of the index (never across an ``await``),
    so it also serializes coroutines of one event loop without an asyncio lock.
    """

    def __init__(self, path: Path) -> None:
        self._path = path
        self._fd: int | None = None

    def _try(self) -> bool:
        if self._fd is None:
            self._fd = os.open(self._path, os.O_RDWR | os.O_CREAT, 0o600)
        if _fcntl is not None:
            try:
                _fcntl.flock(self._fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            return True
        try:  # pragma: no cover - Windows
            os.lseek(self._fd, 0, os.SEEK_SET)
            _msvcrt.locking(self._fd, _msvcrt.LK_NBLCK, 1)
        except OSError:  # pragma: no cover - Windows
            return False
        return True  # pragma: no cover - Windows

    def _timed_out(self) -> EmailConnectionError:
        self.release()
        return EmailConnectionError(f"local mailbox store is locked: {self._path}")

    def acquire(self) -> None:
        deadline = time.monotonic() + _LOCK_TIMEOUT_SECONDS
        while not self._try():
            if time.monotonic() >= deadline:
                raise self._timed_out()
            time.sleep(_LOCK_RETRY_SECONDS)

    async def acquire_async(self) -> None:
        deadline = time.monotonic() + _LOCK_TIMEOUT_SECONDS
        while not self._try():
            if time.monotonic() >= deadline:
                raise self._timed_out()
            await asyncio.sleep(_LOCK_RETRY_SECONDS)

    def release(self) -> None:
        if self._fd is None:
            return
        try:
            if _fcntl is not None:
                _fcntl.flock(self._fd, _fcntl.LOCK_UN)
            else:  # pragma: no cover - Windows
                os.lseek(self._fd, 0, os.SEEK_SET)
                _msvcrt.locking(self._fd, _msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        finally:
            os.close(self._fd)
            self._fd = None


# --------------------------------------------------------------------------- #
# Store: one mailbox directory, and the multi-mailbox root
# --------------------------------------------------------------------------- #


class LocalMailbox:
    """A handle on one sandbox mailbox directory.

    Reads take a consistent snapshot of ``index.json`` without locking (every write is an
    atomic rename). Writes run a synchronous *operation* on a freshly loaded index under the
    cross-process lock — ``mutate`` blocks (CLI / scripts), ``amutate`` waits without blocking
    the event loop (the driver).
    """

    def __init__(self, root: Path, address: str) -> None:
        self.root = root
        self.address = normalize_local_address(address)
        self.path = root / self.address
        self.index_path = self.path / _INDEX_FILENAME
        self.messages_dir = self.path / _MESSAGES_DIRNAME
        self._lock_path = self.path / _LOCK_FILENAME
        self._cache: tuple[tuple[int, int, int], dict[str, Any]] | None = None

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"LocalMailbox({str(self.path)!r})"

    # -- lifecycle ----------------------------------------------------------

    def exists(self) -> bool:
        return self.index_path.is_file()

    def create(self, display_name: str | None = None) -> bool:
        """Create the mailbox (idempotent). Returns True when it did not exist before."""
        self.path.mkdir(parents=True, exist_ok=True)
        lock = _MailboxLock(self._lock_path)
        lock.acquire()
        try:
            return self._create_locked(display_name)
        finally:
            lock.release()

    async def acreate(self, display_name: str | None = None) -> bool:
        self.path.mkdir(parents=True, exist_ok=True)
        lock = _MailboxLock(self._lock_path)
        await lock.acquire_async()
        try:
            return self._create_locked(display_name)
        finally:
            lock.release()

    def _create_locked(self, display_name: str | None) -> bool:
        self.messages_dir.mkdir(parents=True, exist_ok=True)
        if self.index_path.is_file():
            if display_name:
                index = self._load_index()
                if index.get("display_name") != display_name:
                    index["display_name"] = display_name
                    self._write_index(index)
            return False
        self._write_index(
            {
                "format": _INDEX_FORMAT,
                "version": _INDEX_VERSION,
                "address": self.address,
                "display_name": display_name,
                "epoch": secrets.token_hex(6),
                "created_at": _iso(_now()),
                "last_seq": 0,
                "folders": list(SYSTEM_FOLDERS),
                "labels": [],
                "messages": {},
            }
        )
        return True

    # -- reads --------------------------------------------------------------

    def read_index(self) -> dict[str, Any]:
        """A read-only snapshot of the index (cached until the file changes). Don't mutate it."""
        try:
            stat = os.stat(self.index_path)
        except FileNotFoundError:
            raise LocalMailboxNotFoundError(self.address, self.root) from None
        key = (stat.st_ino, stat.st_mtime_ns, stat.st_size)
        cached = self._cache
        if cached is not None and cached[0] == key:
            return cached[1]
        index = self._load_index()
        self._cache = (key, index)
        return index

    def record(self, provider_message_id: str) -> dict[str, Any]:
        return self._record(self.read_index(), provider_message_id)

    def records(self, folder: str | None = None) -> list[dict[str, Any]]:
        """Message records (newest first), optionally only those in *folder*."""
        index = self.read_index()
        wanted = self.resolve_folder(index, folder) if folder else None
        rows = [row for row in index["messages"].values() if wanted is None or row["folder"] == wanted]
        return sorted(rows, key=_sort_key, reverse=True)

    def raw_bytes(self, provider_message_id: str) -> bytes:
        self._check_provider_id(provider_message_id)
        try:
            return self.message_path(provider_message_id).read_bytes()
        except FileNotFoundError:
            raise EmailNotFoundError(f"message {provider_message_id!r} not found") from None

    def message_path(self, provider_message_id: str) -> Path:
        self._check_provider_id(provider_message_id)
        return self.messages_dir / f"{provider_message_id}.eml"

    @staticmethod
    def resolve_folder(index: dict[str, Any], folder: str) -> str:
        wanted = (folder or "").strip()
        if not wanted:
            raise EmailNotFoundError("folder is required")
        lowered = wanted.lower()
        for name in index["folders"]:
            if name.lower() == lowered:
                return name
        alias = _FOLDER_ALIASES.get(lowered)
        if alias is not None:
            return alias
        raise EmailNotFoundError(f"unknown folder {folder!r}")

    # -- writes -------------------------------------------------------------

    def mutate(self, operation: Callable[[dict[str, Any]], T]) -> T:
        """Run *operation* on a fresh index under the lock and persist the result (blocking)."""
        self._require_directory()
        lock = _MailboxLock(self._lock_path)
        lock.acquire()
        try:
            return self._apply(operation)
        finally:
            lock.release()

    async def amutate(self, operation: Callable[[dict[str, Any]], T]) -> T:
        """``mutate`` for the event loop: waits for the lock without blocking the loop."""
        self._require_directory()
        lock = _MailboxLock(self._lock_path)
        await lock.acquire_async()
        try:
            return self._apply(operation)
        finally:
            lock.release()

    def deliver(self, message: bytes | str | EmailMessage, *, fresh: bool = False) -> dict[str, Any]:
        """Drop a message into this mailbox's Inbox (unread), MTA-style. Returns its record."""
        raw = _ensure_transport_headers(_as_raw_bytes(message), domain=_address_domain(self.address), fresh=fresh)
        return self.mutate(lambda index: self.insert(index, raw, INBOX))

    # Operations: synchronous, run on the index handed over by mutate/amutate. ----------

    def insert(
        self,
        index: dict[str, Any],
        raw: bytes,
        folder: str,
        *,
        flags: dict[str, Any] | None = None,
        labels: Sequence[str] = (),
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        summary = _summarize(_parse_message(raw), raw)
        seq = self._next_seq(index)
        provider_message_id = f"m{seq:06d}-{secrets.token_hex(4)}"
        _atomic_write(self.message_path(provider_message_id), raw)
        record: dict[str, Any] = {
            "id": provider_message_id,
            "folder": folder,
            "seq": seq,
            "received_at": _iso(_now()),
            "thread_id": _resolve_thread_id(index["messages"].values(), summary),
            "flags": _normalized_flags(flags),
            "labels": _unique_labels(labels),
            **summary,
        }
        if extra:
            record.update(extra)
        index["messages"][provider_message_id] = record
        self._catalog_labels(index, record["labels"])
        return dict(record)

    def replace_raw(self, index: dict[str, Any], provider_message_id: str, raw: bytes) -> dict[str, Any]:
        record = self._record(index, provider_message_id)
        _atomic_write(self.message_path(provider_message_id), raw)
        record.update(_summarize(_parse_message(raw), raw))
        return dict(record)

    def move(self, index: dict[str, Any], provider_message_id: str, folder: str) -> dict[str, Any]:
        record = self._record(index, provider_message_id)
        target = self.resolve_folder(index, folder)
        if record["folder"] != target:
            record["folder"] = target
            record["seq"] = self._next_seq(index)
        return dict(record)

    def remove(self, index: dict[str, Any], provider_message_id: str) -> None:
        self._record(index, provider_message_id)
        index["messages"].pop(provider_message_id, None)
        self.message_path(provider_message_id).unlink(missing_ok=True)

    def set_flags(self, index: dict[str, Any], provider_message_id: str, flags: dict[str, Any]) -> dict[str, bool]:
        record = self._record(index, provider_message_id)
        current = dict(record.get("flags") or {})
        for key, value in flags.items():
            canonical = _FLAG_ALIASES.get(str(key).lower(), str(key).lower())
            if canonical in _FLAG_KEYS:
                current[canonical] = bool(value)
        record["flags"] = _normalized_flags(current)
        return dict(record["flags"])

    def update_labels(
        self, index: dict[str, Any], provider_message_id: str, *, add: Sequence[str] = (), remove: Sequence[str] = ()
    ) -> list[str]:
        record = self._record(index, provider_message_id)
        removing = {label.strip().lower() for label in remove if label and label.strip()}
        labels = [label for label in record.get("labels") or [] if label.lower() not in removing]
        record["labels"] = _unique_labels([*labels, *add])
        self._catalog_labels(index, record["labels"])
        return list(record["labels"])

    # -- internals ------------------------------------------------------------

    def _require_directory(self) -> None:
        if not self.path.is_dir():
            raise LocalMailboxNotFoundError(self.address, self.root)

    def _apply(self, operation: Callable[[dict[str, Any]], T]) -> T:
        index = self._load_index()
        result = operation(index)
        self._write_index(index)
        return result

    def _load_index(self) -> dict[str, Any]:
        try:
            payload = self.index_path.read_bytes()
        except FileNotFoundError:
            raise LocalMailboxNotFoundError(self.address, self.root) from None
        try:
            index = json.loads(payload)
        except json.JSONDecodeError as exc:
            raise ProviderError(f"local mailbox index is corrupt: {self.index_path}: {exc}") from exc
        if not isinstance(index, dict) or index.get("format") not in _ACCEPTED_INDEX_FORMATS:
            raise ProviderError(f"not a local mailbox index: {self.index_path}")
        return index

    def _write_index(self, index: dict[str, Any]) -> None:
        payload = json.dumps(index, indent=2, ensure_ascii=False).encode("utf-8") + b"\n"
        _atomic_write(self.index_path, payload)
        self._cache = None

    @staticmethod
    def _next_seq(index: dict[str, Any]) -> int:
        index["last_seq"] = int(index.get("last_seq") or 0) + 1
        return index["last_seq"]

    @staticmethod
    def _catalog_labels(index: dict[str, Any], labels: Iterable[str]) -> None:
        catalog: list[str] = index.setdefault("labels", [])
        known = {label.lower() for label in catalog}
        for label in labels:
            if label.lower() not in known:
                catalog.append(label)
                known.add(label.lower())

    @staticmethod
    def _check_provider_id(provider_message_id: str) -> None:
        if not _PROVIDER_ID_RE.match(provider_message_id or ""):
            raise EmailNotFoundError(f"message {provider_message_id!r} not found")

    def _record(self, index: dict[str, Any], provider_message_id: str) -> dict[str, Any]:
        self._check_provider_id(provider_message_id)
        record = index["messages"].get(provider_message_id)
        if record is None:
            raise EmailNotFoundError(f"message {provider_message_id!r} not found")
        return record


def _unique_labels(labels: Iterable[str]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for label in labels:
        cleaned = str(label or "").strip()
        if cleaned and cleaned.lower() not in seen:
            seen.add(cleaned.lower())
            result.append(cleaned)
    return result


def _sort_key(record: dict[str, Any]) -> tuple[str, int]:
    return (str(record.get("received_at") or ""), int(record.get("seq") or 0))


@dataclass(frozen=True)
class LocalSendResult:
    """What :meth:`LocalMailStore.send` did with one message."""

    message_id: str
    sent_copy: str | None = None  # provider id in the sender's Sent folder (None: no copy filed)
    delivered: dict[str, str] = field(default_factory=dict)  # recipient -> provider id in its Inbox
    external: list[str] = field(default_factory=list)  # recipients with no sandbox mailbox


class LocalMailStore:
    """The sandbox root: any number of mailboxes, one directory per address."""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root).expanduser()

    def mailbox(self, address: str) -> LocalMailbox:
        """A handle on *address*'s mailbox (which may not exist yet — see ``exists``)."""
        return LocalMailbox(self.root, address)

    def addresses(self) -> list[str]:
        if not self.root.is_dir():
            return []
        return sorted(
            entry.name for entry in self.root.iterdir() if (entry / _INDEX_FILENAME).is_file()
        )

    def require(self, address: str) -> LocalMailbox:
        mailbox = self.mailbox(address)
        if not mailbox.exists():
            raise LocalMailboxNotFoundError(mailbox.address, self.root, self.addresses())
        return mailbox

    def create_mailbox(self, address: str, display_name: str | None = None) -> LocalMailbox:
        mailbox = self.mailbox(address)
        mailbox.create(display_name)
        return mailbox

    def deliver(
        self,
        to_address: str,
        message: bytes | str | EmailMessage,
        *,
        create: bool = False,
        fresh: bool = False,
    ) -> dict[str, Any]:
        """Drop *message* into *to_address*'s Inbox; returns the new message record."""
        mailbox = self.mailbox(to_address) if create else self.require(to_address)
        if create:
            mailbox.create()
        return mailbox.deliver(message, fresh=fresh)

    def send(
        self,
        message: EmailMessage | bytes | str,
        *,
        sender_copy: bool = True,
        create_sender: bool = True,
    ) -> LocalSendResult:
        """Send *message* the way a sandbox mailbox would: file it in the sender's Sent
        folder and deliver a copy (Bcc stripped) to every recipient that is a sandbox mailbox.

        The sender's mailbox is created on demand (``create_sender``) so replies to it have
        somewhere to land — e.g. a "customer" writing to the agency mailbox.
        """
        email_message = message if isinstance(message, EmailMessage) else _parse_message(_as_raw_bytes(message))
        sender = normalize_local_address(parse_from_header(str(email_message.get("From") or ""))[0])
        if not _valid_message_id(email_message.get("Message-ID")):
            del email_message["Message-ID"]
            email_message["Message-ID"] = make_msgid(domain=_address_domain(sender))
        if _header_date(email_message.get("Date")) is None:
            del email_message["Date"]
            email_message["Date"] = format_datetime(_now())
        sent_bytes, delivered_bytes, recipients = _outgoing_copies(email_message)
        sent_copy: str | None = None
        if sender_copy:
            outbox = self.mailbox(sender)
            if create_sender:
                outbox.create()
            if outbox.exists():
                record = outbox.mutate(lambda index: outbox.insert(index, sent_bytes, SENT, flags={"read": True}))
                sent_copy = record["id"]
        delivered: dict[str, str] = {}
        external: list[str] = []
        for recipient in recipients:
            target = _local_target(self, recipient)
            if target is None:
                external.append(recipient)
                continue
            record = target.mutate(lambda index, _t=target: _t.insert(index, delivered_bytes, INBOX))
            delivered[recipient] = record["id"]
        return LocalSendResult(
            message_id=str(email_message["Message-ID"]),
            sent_copy=sent_copy,
            delivered=delivered,
            external=external,
        )


def _local_target(store: LocalMailStore, address: str) -> LocalMailbox | None:
    try:
        mailbox = store.mailbox(address)
    except ValueError:
        return None  # not an address a sandbox mailbox could have: an external recipient
    return mailbox if mailbox.exists() else None


def deliver_local_message(
    root: str | Path,
    to_address: str,
    message: bytes | str | EmailMessage,
    *,
    create: bool = False,
    fresh: bool = False,
) -> str:
    """Drop *message* (raw RFC 822 bytes or an ``EmailMessage``) into a sandbox mailbox's
    Inbox and return its provider message id.

    Safe to call while the server runs: a polling ``LocalMailDriver`` picks it up within
    about a second. The mailbox must exist unless ``create=True`` (a typo'd address fails
    loudly instead of delivering into a mailbox nobody watches). A missing/malformed
    Message-ID or Date is added the way an MTA would; ``fresh=True`` always mints new ones.
    """
    return LocalMailStore(root).deliver(to_address, message, create=create, fresh=fresh)["id"]


# --------------------------------------------------------------------------- #
# The driver
# --------------------------------------------------------------------------- #


class LocalMailDriverConfig(EmailModel):
    mailbox_id: str
    email_address: str
    display_name: str | None = None
    # The sandbox root holding one directory per mailbox address. Recipients that are also
    # mailboxes under this root receive a copy of what this mailbox sends.
    root_dir: str
    # The cadence the mail-watch supervisor is asked to poll at (a directory is free to poll).
    poll_interval_seconds: float = Field(default=1.0, gt=0)
    # Create the mailbox directory on connect when missing (a fresh, empty account).
    create_if_missing: bool = True
    provider_metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("email_address")
    @classmethod
    def _normalize_address(cls, value: str) -> str:
        return normalize_local_address(value)


class LocalMailDriver(AsyncEmailDriver):
    """Async driver over a :class:`LocalMailbox` (see the module docstring)."""

    def __init__(self, config: LocalMailDriverConfig) -> None:
        self._config = config
        self._store = LocalMailStore(config.root_dir)
        self._mailbox = self._store.mailbox(config.email_address)
        self._credentials: CredentialBundle | None = None
        self._connected = False
        # (epoch, seq) at connect: a watch's first poll reports only mail that arrived after
        # the driver connected — older mail is history, covered by the supervisor's one-time
        # backfill (the same forward-only priming as Graph/Gmail), with no startup gap.
        self._baseline: tuple[str, int] | None = None
        self._watch_tasks: dict[str, asyncio.Task[None]] = {}
        self._watch_stop_events: dict[str, asyncio.Event] = {}

    @property
    def watch_poll_interval_seconds(self) -> float:
        """Preferred mail-watch cadence; see ``automailic.ingest.contract.watch_poll_interval_for``."""
        return self._config.poll_interval_seconds

    @property
    def mailbox_path(self) -> Path:
        return self._mailbox.path

    # -- connection -----------------------------------------------------------

    async def connect(self, credentials: CredentialBundle) -> None:
        # Nothing to authenticate against: a sandbox mailbox accepts any credential bundle
        # (provisioning stores a ``kind="local"`` one so the setup healthcheck has a credential).
        self._credentials = credentials
        await self._ensure_store()
        index = self._mailbox.read_index()
        self._baseline = (str(index["epoch"]), int(index["last_seq"]))
        self._connected = True

    async def disconnect(self) -> None:
        for mailbox_id in list(self._watch_tasks):
            await self.stop_watch(mailbox_id)
        self._connected = False

    def is_connected(self) -> bool:
        return self._connected

    async def reconnect(self) -> None:
        if self._credentials is None:
            raise EmailConnectionError("cannot reconnect before connect")
        await self.connect(self._credentials)

    async def health_check(self) -> bool:
        await self._index()
        return True

    async def list_mailboxes(self) -> list[MailboxDescriptor]:
        if not self.is_connected():
            raise EmailConnectionError("driver is not connected")
        return [await self._descriptor()]

    async def get_mailbox(self, mailbox_id: str) -> MailboxDescriptor:
        self._ensure_mailbox(mailbox_id)
        return await self._descriptor()

    def get_capabilities(self) -> DriverCapabilities:
        return DriverCapabilities(
            push_notifications=False,
            search="basic",
            labels=True,
            drafts=True,
            batch_operations=False,
            exclusive_content=False,
            # poll_changes reports exactly the arrivals past a durable cursor.
            delta_sync=True,
            thread_grouping=True,
            contacts=False,
            calendar=False,
            watch_mode="poll",
            webhook_subscriptions=False,
        )

    # -- reading --------------------------------------------------------------

    async def list_messages(
        self,
        mailbox_id: str,
        folder: str | None = None,
        page_cursor: str | None = None,
        page_size: int = 50,
        sort: str = "date_desc",
    ) -> list[MessageListItem]:
        items, _ = await self.list_messages_page(
            mailbox_id, folder=folder, page_cursor=page_cursor, page_size=page_size, sort=sort
        )
        return items

    async def list_messages_page(
        self,
        mailbox_id: str,
        folder: str | None = None,
        page_cursor: str | None = None,
        page_size: int = 50,
        sort: str = "date_desc",
    ) -> tuple[list[MessageListItem], str | None]:
        """``list_messages`` plus a keyset continuation cursor (stable as new mail arrives)."""
        self._ensure_mailbox(mailbox_id)
        index = await self._index()
        target = self._mailbox.resolve_folder(index, folder or INBOX)
        descending = sort != "date_asc"
        rows = sorted(
            (row for row in index["messages"].values() if row["folder"] == target),
            key=_sort_key,
            reverse=descending,
        )
        after = _decode_page_cursor(page_cursor)
        if after is not None:
            rows = [row for row in rows if (_sort_key(row) < after if descending else _sort_key(row) > after)]
        size = max(1, int(page_size))
        page = rows[:size]
        next_cursor = _encode_page_cursor(page[-1]) if len(rows) > size else None
        return [self._list_item(row) for row in page], next_cursor

    async def get_message(self, mailbox_id: str, provider_message_id: str) -> RawMessage:
        self._ensure_mailbox(mailbox_id)
        index = await self._index()
        return self._raw_message(self._mailbox._record(index, provider_message_id))

    async def get_message_body(
        self, mailbox_id: str, provider_message_id: str, format: str = "html"
    ) -> str | None:
        message = await self.get_message(mailbox_id, provider_message_id)
        if format == "text":
            return message.text_body
        return message.html_body or message.text_body

    async def get_message_headers(self, mailbox_id: str, provider_message_id: str) -> dict[str, str]:
        return (await self.get_message(mailbox_id, provider_message_id)).raw_headers

    async def search_messages(
        self,
        mailbox_id: str,
        query: str,
        folder: str | None = None,
        page_cursor: str | None = None,
    ) -> list[MessageListItem]:
        """Basic search: every term must match. Supports ``from:``, ``to:``, ``subject:``,
        ``in:<folder>``, ``label:``, ``has:attachment``, ``is:unread|read|starred|answered``
        and bare words (subject, addresses and body). Junk/Deleted are searched only when
        asked for by folder or ``in:``."""
        items, _, _ = await self.search_messages_page(
            mailbox_id, query, folder=folder, page_cursor=page_cursor, page_size=_SEARCH_LIMIT
        )
        return items

    async def search_messages_page(
        self,
        mailbox_id: str,
        query: str,
        folder: str | None = None,
        page_cursor: str | None = None,
        page_size: int = 50,
    ) -> tuple[list[MessageListItem], str | None, int]:
        """One page of ``search_messages`` matches, newest first: ``(rows, next_cursor,
        total)``, with the same keyset cursor as ``list_messages_page``."""
        self._ensure_mailbox(mailbox_id)
        index = await self._index()
        terms = _search_terms(query)
        folders: set[str] | None = None
        if folder:
            folders = {self._mailbox.resolve_folder(index, folder)}
        remaining: list[tuple[str, str]] = []
        for key, value in terms:
            if key == "in":
                try:
                    folders = {self._mailbox.resolve_folder(index, value)}
                except EmailNotFoundError:
                    return [], None, 0
            else:
                remaining.append((key, value))
        if folders is None:
            folders = {name for name in index["folders"] if name not in (JUNK, DELETED)}
        rows = sorted(
            (row for row in index["messages"].values() if row["folder"] in folders),
            key=_sort_key,
            reverse=True,
        )
        matches = [row for row in rows if self._matches(row, remaining)]
        after = _decode_page_cursor(page_cursor)
        later = [row for row in matches if after is None or _sort_key(row) < after]
        size = max(1, int(page_size))
        page = later[:size]
        next_cursor = _encode_page_cursor(page[-1]) if len(later) > size else None
        return [self._list_item(row) for row in page], next_cursor, len(matches)

    async def list_thread_candidates(
        self,
        mailbox_id: str,
        *,
        provider_conversation_id: str | None = None,
        message_ids: tuple[str, ...] = (),
    ) -> list[RawMessage]:
        self._ensure_mailbox(mailbox_id)
        index = await self._index()
        wanted_ids = {_norm_mid(value) for value in message_ids if value}
        candidates: list[RawMessage] = []
        for row in sorted(index["messages"].values(), key=_sort_key):
            if row["folder"] in (DRAFTS, DELETED):
                continue
            if (provider_conversation_id and row.get("thread_id") == provider_conversation_id) or (
                _norm_mid(row.get("message_id")) in wanted_ids
            ):
                candidates.append(self._raw_message(row))
        return candidates

    async def list_attachments(self, mailbox_id: str, provider_message_id: str) -> list[AttachmentDescriptor]:
        return (await self.get_message(mailbox_id, provider_message_id)).attachments

    async def get_attachment(self, mailbox_id: str, provider_message_id: str, attachment_id: str) -> bytes:
        self._ensure_mailbox(mailbox_id)
        index = await self._index()
        self._mailbox._record(index, provider_message_id)
        try:
            return get_attachment_bytes(self._mailbox.raw_bytes(provider_message_id), attachment_id)
        except KeyError:
            raise EmailNotFoundError(f"attachment {attachment_id!r} not found") from None

    # -- sending --------------------------------------------------------------

    async def send_message(self, mailbox_id: str, message: OutboundMessage) -> str:
        self._ensure_mailbox(mailbox_id)
        await self._ensure_store()
        return await self._dispatch(self._build(message))

    async def send_reply(self, mailbox_id: str, in_reply_to: str, message: OutboundMessage) -> str:
        self._ensure_mailbox(mailbox_id)
        index = await self._index()
        parent = self._mailbox._record(index, in_reply_to)
        subject, parent_id, references = self._reply_threading(parent, message.subject, "Re: ")
        email_message = self._build(
            message.model_copy(update={"in_reply_to": parent_id or message.in_reply_to}),
            subject=subject,
            in_reply_to=parent_id or message.in_reply_to,
            references=references,
        )
        return await self._dispatch(email_message, reply_to=in_reply_to)

    async def create_draft(self, mailbox_id: str, message: OutboundMessage) -> str:
        self._ensure_mailbox(mailbox_id)
        await self._ensure_store()
        return await self._file_draft(self._build(message))

    async def create_reply(self, mailbox_id: str, in_reply_to: str, message: OutboundMessage) -> str:
        """Reply draft threaded off the original; addressed to its sender unless told otherwise."""
        self._ensure_mailbox(mailbox_id)
        index = await self._index()
        parent = self._mailbox._record(index, in_reply_to)
        subject, parent_id, references = self._reply_threading(parent, message.subject, "Re: ")
        recipients = list(message.to) or self._reply_recipients(parent)
        email_message = self._build(
            message.model_copy(update={"to": recipients}),
            subject=subject,
            in_reply_to=parent_id or message.in_reply_to,
            references=references,
        )
        return await self._file_draft(email_message, extra={"reply_to": in_reply_to})

    async def create_forward(self, mailbox_id: str, original_message_id: str, message: OutboundMessage) -> str:
        """Forward draft: our note above the quoted original, carrying its attachments
        (what Graph's native ``createForward`` produces)."""
        self._ensure_mailbox(mailbox_id)
        index = await self._index()
        parent = self._mailbox._record(index, original_message_id)
        raw = self._mailbox.raw_bytes(original_message_id)
        original = _parse_message(raw)
        subject = message.subject or str(parent.get("subject") or "")
        if not subject.lower().startswith("fwd:"):
            subject = f"Fwd: {subject}"
        quoted_text, quoted_html = _forward_sections(original)
        own_html = message.html_body or (
            html_lib.escape(message.text_body or "").replace("\n", "<br>") if message.text_body else ""
        )
        forwarded = [
            OutboundAttachment(
                filename=item.filename,
                mime_type=item.mime_type,
                content=get_attachment_bytes(raw, item.id),
            )
            for item in extract_attachments(original)
            if item.disposition != "inline"
        ]
        references = [parent["message_id"]] if parent.get("message_id") else []
        email_message = self._build(
            message.model_copy(
                update={
                    "subject": subject,
                    "text_body": "\n\n".join(part for part in (message.text_body or "", quoted_text) if part),
                    "html_body": f"{own_html}{quoted_html}",
                    "references": references,
                    "attachments": [*message.attachments, *forwarded],
                }
            ),
            subject=subject,
            references=references,
        )
        return await self._file_draft(email_message, extra={"forward_of": original_message_id})

    async def update_draft(self, mailbox_id: str, draft_id: str, message: OutboundMessage) -> None:
        self._ensure_mailbox(mailbox_id)
        index = await self._index()
        record = self._draft_record(index, draft_id)
        previous = _parse_message(self._mailbox.raw_bytes(draft_id))
        email_message = self._build(
            message,
            message_id=str(previous.get("Message-ID") or "") or None,
            in_reply_to=message.in_reply_to or record.get("in_reply_to"),
            references=list(message.references) or list(record.get("references") or []),
        )
        raw = _to_wire_bytes(email_message)
        await self._mailbox.amutate(lambda idx: self._mailbox.replace_raw(idx, draft_id, raw))

    async def delete_draft(self, mailbox_id: str, draft_id: str) -> None:
        self._ensure_mailbox(mailbox_id)
        index = await self._index()
        self._draft_record(index, draft_id)
        await self._mailbox.amutate(lambda idx: self._mailbox.remove(idx, draft_id))

    async def send_draft(self, mailbox_id: str, draft_id: str) -> str:
        self._ensure_mailbox(mailbox_id)
        index = await self._index()
        record = self._draft_record(index, draft_id)
        email_message = _parse_message(self._mailbox.raw_bytes(draft_id))
        # The Date is the moment it goes out, not when the draft was started.
        del email_message["Date"]
        email_message["Date"] = format_datetime(_now())
        if not _valid_message_id(email_message.get("Message-ID")):
            del email_message["Message-ID"]
            email_message["Message-ID"] = self._new_message_id()
        return await self._dispatch(email_message, draft_id=draft_id, reply_to=record.get("reply_to"))

    # -- organizing -----------------------------------------------------------

    async def list_folders(self, mailbox_id: str) -> list[str]:
        self._ensure_mailbox(mailbox_id)
        return list((await self._index())["folders"])

    async def list_folder_tree(self, mailbox_id: str) -> list[FolderNode]:
        """Folder tree with real unread/total counts (ids are the folder paths)."""
        self._ensure_mailbox(mailbox_id)
        index = await self._index()
        counts: dict[str, list[int]] = {name: [0, 0] for name in index["folders"]}
        for row in index["messages"].values():
            bucket = counts.get(row["folder"])
            if bucket is None:
                continue
            bucket[1] += 1
            if not (row.get("flags") or {}).get("read"):
                bucket[0] += 1
        nodes: dict[str, dict[str, Any]] = {}
        roots: list[dict[str, Any]] = []
        for name in index["folders"]:
            parent_id = name.rsplit("/", 1)[0] if "/" in name else None
            node = {
                "id": name,
                "name": name.rsplit("/", 1)[-1],
                "parent_id": parent_id if parent_id in nodes else None,
                "unread": counts[name][0],
                "total": counts[name][1],
                "children": [],
            }
            nodes[name] = node
            (nodes[parent_id]["children"] if parent_id in nodes else roots).append(node)
        return [FolderNode.model_validate(node) for node in roots]

    async def list_labels(self, mailbox_id: str) -> list[str]:
        self._ensure_mailbox(mailbox_id)
        index = await self._index()
        in_use = [label for row in index["messages"].values() for label in row.get("labels") or []]
        return _unique_labels([*index.get("labels", []), *in_use])

    async def create_folder(self, mailbox_id: str, name: str, parent_id: str | None = None) -> str:
        self._ensure_mailbox(mailbox_id)
        leaf = _validate_folder_leaf(name)

        def operation(index: dict[str, Any]) -> str:
            parent = self._mailbox.resolve_folder(index, parent_id) if parent_id else None
            full = f"{parent}/{leaf}" if parent else leaf
            if parent is None and full.lower() in _FOLDER_ALIASES:
                raise ProtectedFolderError(f"{full!r} is the name of a system folder")
            if any(existing.lower() == full.lower() for existing in index["folders"]):
                raise FolderExistsError(f"folder {full!r} already exists")
            index["folders"].append(full)
            return full

        await self._ensure_store()
        return await self._mailbox.amutate(operation)

    async def delete_folder(self, mailbox_id: str, folder_id: str) -> None:
        """Delete a user folder (and its subfolders); their messages move to Deleted."""
        self._ensure_mailbox(mailbox_id)

        def operation(index: dict[str, Any]) -> None:
            target = self._mailbox.resolve_folder(index, folder_id)
            if target in SYSTEM_FOLDERS:
                raise ProtectedFolderError(f"{target!r} is a system folder and cannot be deleted")
            doomed = {name for name in index["folders"] if name == target or name.startswith(f"{target}/")}
            index["folders"] = [name for name in index["folders"] if name not in doomed]
            for row in index["messages"].values():
                if row["folder"] in doomed:
                    row["folder"] = DELETED
                    row["seq"] = self._mailbox._next_seq(index)

        await self._ensure_store()
        await self._mailbox.amutate(operation)

    async def rename_folder(self, mailbox_id: str, folder_id: str, new_name: str) -> str:
        """Rename a user folder in place (``new_name`` is the new leaf name); returns its new
        path, which is also its id."""
        self._ensure_mailbox(mailbox_id)
        leaf = _validate_folder_leaf(new_name)

        def operation(index: dict[str, Any]) -> str:
            target = self._mailbox.resolve_folder(index, folder_id)
            if target in SYSTEM_FOLDERS:
                raise ProtectedFolderError(f"{target!r} is a system folder and cannot be renamed")
            parent = target.rsplit("/", 1)[0] if "/" in target else None
            renamed = f"{parent}/{leaf}" if parent else leaf
            if renamed == target:
                return target
            if parent is None and renamed.lower() in _FOLDER_ALIASES:
                raise ProtectedFolderError(f"{renamed!r} is the name of a system folder")
            # A case-only change ("receipts" -> "Receipts") is the same folder, not a clash.
            if any(name.lower() == renamed.lower() and name != target for name in index["folders"]):
                raise FolderExistsError(f"folder {renamed!r} already exists")

            def rename(name: str) -> str:
                if name == target:
                    return renamed
                if name.startswith(f"{target}/"):
                    return renamed + name[len(target):]
                return name

            index["folders"] = [rename(name) for name in index["folders"]]
            for row in index["messages"].values():
                row["folder"] = rename(row["folder"])
            return renamed

        await self._ensure_store()
        return await self._mailbox.amutate(operation)

    async def search_contacts(self, mailbox_id: str, query: str, *, limit: int = 10) -> list[dict[str, str]]:
        # No provider address book (capabilities.contacts is False): the contacts service
        # falls back to the header-derived book built from ingested mail.
        return []

    async def get_free_busy(
        self, mailbox_id: str, schedules: list[str], start: datetime, end: datetime
    ) -> list[dict[str, Any]]:
        raise EmailDriverError("the local sandbox mailbox has no calendar")

    async def respond_to_invite(
        self, mailbox_id: str, event_id: str, response: str, *, comment: str | None = None
    ) -> None:
        raise EmailDriverError("the local sandbox mailbox has no calendar")

    async def set_flags(self, mailbox_id: str, provider_message_id: str, flags: dict[str, bool]) -> None:
        self._ensure_mailbox(mailbox_id)
        await self._index()
        await self._mailbox.amutate(lambda index: self._mailbox.set_flags(index, provider_message_id, flags))

    async def get_flags(self, mailbox_id: str, provider_message_id: str) -> dict[str, bool]:
        self._ensure_mailbox(mailbox_id)
        index = await self._index()
        return _normalized_flags(self._mailbox._record(index, provider_message_id).get("flags"))

    async def move_message(self, mailbox_id: str, provider_message_id: str, target_folder: str) -> str | None:
        """Move one message; its id doesn't change here, so that is the id returned."""
        self._ensure_mailbox(mailbox_id)
        await self._index()
        await self._mailbox.amutate(lambda index: self._mailbox.move(index, provider_message_id, target_folder))
        return provider_message_id

    async def archive_message(self, mailbox_id: str, provider_message_id: str) -> str | None:
        return await self.move_message(mailbox_id, provider_message_id, ARCHIVE)

    async def delete_message(self, mailbox_id: str, provider_message_id: str, permanent: bool = False) -> str | None:
        """Move to Deleted; deleting from Deleted (or ``permanent=True``) removes it for good.
        Returns the message's id in Deleted, or None when it is gone."""
        self._ensure_mailbox(mailbox_id)
        await self._index()

        def operation(index: dict[str, Any]) -> str | None:
            record = self._mailbox._record(index, provider_message_id)
            if permanent or record["folder"] == DELETED:
                self._mailbox.remove(index, provider_message_id)
                return None
            self._mailbox.move(index, provider_message_id, DELETED)
            return provider_message_id

        return await self._mailbox.amutate(operation)

    async def add_labels(self, mailbox_id: str, provider_message_id: str, labels: list[str]) -> None:
        self._ensure_mailbox(mailbox_id)
        await self._index()
        await self._mailbox.amutate(
            lambda index: self._mailbox.update_labels(index, provider_message_id, add=labels)
        )

    async def remove_labels(self, mailbox_id: str, provider_message_id: str, labels: list[str]) -> None:
        self._ensure_mailbox(mailbox_id)
        await self._index()
        await self._mailbox.amutate(
            lambda index: self._mailbox.update_labels(index, provider_message_id, remove=labels)
        )

    # -- watching -------------------------------------------------------------

    async def poll_changes(self, mailbox_id: str, since_state: str | None = None) -> MailPollResult:
        """Inbox arrivals past ``since_state`` (``"<epoch>:<seq>"``), oldest first.

        No cursor (a watch's first poll) reports only what arrived after this driver
        connected; a cursor from a different epoch (the store was recreated) reports the
        whole Inbox. Large backlogs are paged (``fully_drained=False``).
        """
        self._ensure_mailbox(mailbox_id)
        index = await self._index()
        epoch = str(index["epoch"])
        head = int(index["last_seq"])
        floor = self._poll_floor(since_state, epoch, head)
        arrivals = sorted(
            (row for row in index["messages"].values() if row["folder"] == INBOX and int(row["seq"]) > floor),
            key=lambda row: int(row["seq"]),
        )
        batch = arrivals[:_POLL_BATCH]
        drained = len(arrivals) <= len(batch)
        cursor = f"{epoch}:{head if drained else int(batch[-1]['seq'])}"
        events = [
            EmailWatchEvent(
                event_type="message-received",
                mailbox_id=mailbox_id,
                provider_message_id=row["id"],
                message_id=row.get("message_id"),
                occurred_at=_parse_iso(row.get("received_at")),
                payload={"folder": INBOX, "cursor": cursor},
            )
            for row in batch
        ]
        return MailPollResult(events=events, cursor=cursor, fully_drained=drained)

    async def poll(self, mailbox_id: str, since_state: str | None = None) -> list[EmailWatchEvent]:
        return (await self.poll_changes(mailbox_id, since_state)).events

    async def watch(
        self,
        mailbox_id: str,
        callback: Callable[[EmailWatchEvent], None] | Callable[[EmailWatchEvent], Awaitable[None]],
    ) -> str:
        """Standalone watch loop (the supervisor uses ``poll_changes`` directly)."""
        self._ensure_mailbox(mailbox_id)
        await self.stop_watch(mailbox_id)
        stop_event = asyncio.Event()
        self._watch_stop_events[mailbox_id] = stop_event

        async def runner() -> None:
            cursor: str | None = None
            while not await _interval_elapsed(stop_event, self._config.poll_interval_seconds):
                result = await self.poll_changes(mailbox_id, cursor)
                cursor = result.cursor or cursor
                for event in result.events:
                    outcome = callback(event)
                    if inspect.isawaitable(outcome):
                        await outcome

        self._watch_tasks[mailbox_id] = asyncio.create_task(runner(), name=f"local-mail-watch:{mailbox_id}")
        return f"watch:{mailbox_id}"

    async def stop_watch(self, mailbox_id: str) -> None:
        stop_event = self._watch_stop_events.pop(mailbox_id, None)
        if stop_event is not None:
            stop_event.set()
        task = self._watch_tasks.pop(mailbox_id, None)
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass

    # -- internals ------------------------------------------------------------

    def _ensure_mailbox(self, mailbox_id: str) -> None:
        if not self.is_connected():
            raise EmailConnectionError("driver is not connected")
        if mailbox_id != self._config.mailbox_id:
            raise EmailNotFoundError(f"unknown mailbox {mailbox_id!r}")

    async def _ensure_store(self) -> None:
        if self._mailbox.exists():
            return
        if not self._config.create_if_missing:
            raise EmailConnectionError(f"local sandbox mailbox missing: {self._mailbox.path}")
        await self._mailbox.acreate(self._config.display_name)

    async def _index(self) -> dict[str, Any]:
        # Self-heal: if the sandbox directory was wiped while connected, start a fresh store
        # (a new epoch, so the watch cursor resets) instead of failing every call.
        await self._ensure_store()
        return self._mailbox.read_index()

    async def _descriptor(self) -> MailboxDescriptor:
        index = await self._index()
        return MailboxDescriptor(
            id=self._config.mailbox_id,
            address=self._mailbox.address,
            display_name=self._config.display_name or index.get("display_name"),
            capabilities=self.get_capabilities(),
        )

    def _poll_floor(self, since_state: str | None, epoch: str, head: int) -> int:
        cursor = _decode_watch_cursor(since_state)
        if cursor is None:
            baseline_epoch, baseline_seq = self._baseline or (epoch, head)
            return baseline_seq if baseline_epoch == epoch else 0
        cursor_epoch, cursor_seq = cursor
        return cursor_seq if cursor_epoch == epoch else 0

    def _from_header(self) -> str:
        display_name = self._config.display_name
        if not display_name:
            try:
                display_name = self._mailbox.read_index().get("display_name")
            except EmailDriverError:
                display_name = None
        return formataddr((display_name, self._mailbox.address)) if display_name else self._mailbox.address

    def _new_message_id(self) -> str:
        return make_msgid(domain=_address_domain(self._mailbox.address))

    def _build(
        self,
        message: OutboundMessage,
        *,
        message_id: str | None = None,
        subject: str | None = None,
        in_reply_to: str | None = None,
        references: list[str] | None = None,
    ) -> EmailMessage:
        return build_mime_message(
            self._from_header(),
            message,
            message_id=message_id or self._new_message_id(),
            subject=subject,
            references=references,
            in_reply_to=in_reply_to,
        )

    def _reply_threading(
        self, parent: dict[str, Any], subject: str, prefix: str
    ) -> tuple[str, str | None, list[str]]:
        parent_id = parent.get("message_id")
        references = list(parent.get("references") or [])
        if parent_id and _norm_mid(parent_id) not in {_norm_mid(ref) for ref in references}:
            references.append(parent_id)
        resolved = subject or str(parent.get("subject") or "")
        if not resolved.lower().startswith(prefix.strip().lower()):
            resolved = f"{prefix}{resolved}"
        return resolved, parent_id, references

    def _reply_recipients(self, parent: dict[str, Any]) -> list[str]:
        headers = _parse_message(self._mailbox.raw_bytes(parent["id"]))
        source = str(headers.get("Reply-To") or "") or str(parent.get("from") or "")
        return [
            address
            for _, address in getaddresses([source])
            if address and address.lower() != self._mailbox.address
        ]

    async def _file_draft(self, email_message: EmailMessage, *, extra: dict[str, Any] | None = None) -> str:
        raw = _to_wire_bytes(email_message)
        record = await self._mailbox.amutate(
            lambda index: self._mailbox.insert(
                index, raw, DRAFTS, flags={"read": True, "draft": True}, extra=extra
            )
        )
        return str(record["id"])

    def _draft_record(self, index: dict[str, Any], draft_id: str) -> dict[str, Any]:
        record = self._mailbox._record(index, draft_id)
        if record["folder"] != DRAFTS:
            raise EmailNotFoundError(f"draft {draft_id!r} not found")
        return record

    async def _dispatch(
        self,
        email_message: EmailMessage,
        *,
        draft_id: str | None = None,
        reply_to: str | None = None,
    ) -> str:
        """File *email_message* in Sent (moving the draft when sending one), mark the message
        it answers, then deliver a copy to every recipient that is a sandbox mailbox."""
        sent_bytes, delivered_bytes, recipients = _outgoing_copies(email_message)
        mailbox = self._mailbox

        def file_sent(index: dict[str, Any]) -> None:
            if draft_id is not None:
                mailbox.replace_raw(index, draft_id, sent_bytes)
                mailbox.move(index, draft_id, SENT)
                record = mailbox._record(index, draft_id)
                record["flags"] = _normalized_flags({"read": True})
                record["received_at"] = _iso(_now())
                record.pop("reply_to", None)
                record.pop("forward_of", None)
            else:
                mailbox.insert(index, sent_bytes, SENT, flags={"read": True})
            if reply_to and reply_to in index["messages"]:
                index["messages"][reply_to].setdefault("flags", {})["answered"] = True

        await mailbox.amutate(file_sent)
        for recipient in recipients:
            target = _local_target(self._store, recipient)
            if target is None:
                continue  # outside the sandbox: "sent", with nowhere local to deliver
            await target.amutate(lambda index, _t=target: _t.insert(index, delivered_bytes, INBOX))
        return str(email_message["Message-ID"])

    def _list_item(self, row: dict[str, Any]) -> MessageListItem:
        from_address, from_name = parse_from_header(row.get("from"))
        count = int(row.get("attachment_count") or 0)
        return MessageListItem(
            provider_message_id=row["id"],
            from_address=from_address,
            from_name=from_name,
            subject=str(row.get("subject") or ""),
            date=_parse_iso(row.get("received_at")),
            snippet=row.get("snippet"),
            thread_id=row.get("thread_id"),
            flags=_normalized_flags(row.get("flags")),
            labels=list(row.get("labels") or []),
            has_attachments=count > 0,
            attachment_count=count,
        )

    def _raw_message(self, row: dict[str, Any]) -> RawMessage:
        return parse_rfc822_message(
            row["id"],
            self._mailbox.raw_bytes(row["id"]),
            flags=_normalized_flags(row.get("flags")),
            folders=[row["folder"]],
            labels=list(row.get("labels") or []),
            provider_metadata={
                **self._config.provider_metadata,
                # Graph's key, read by thread completion (list_thread_candidates).
                "conversation_id": row.get("thread_id"),
                "thread_id": row.get("thread_id"),
                "folder": row["folder"],
                # Folder ids are names here; stated explicitly for email.folder_name_of.
                "folder_name": row["folder"],
                "date": row.get("received_at"),
            },
        )

    def _matches(self, row: dict[str, Any], terms: list[tuple[str, str]]) -> bool:
        body: str | None = None
        for key, value in terms:
            needle = value.lower()
            if key == "from":
                ok = needle in str(row.get("from") or "").lower()
            elif key == "to":
                ok = needle in f"{row.get('to') or ''} {row.get('cc') or ''}".lower()
            elif key == "subject":
                ok = needle in str(row.get("subject") or "").lower()
            elif key == "label":
                ok = any(label.lower() == needle for label in row.get("labels") or [])
            elif key == "has":
                ok = needle.startswith("attachment") and int(row.get("attachment_count") or 0) > 0
            elif key == "is":
                flags = _normalized_flags(row.get("flags"))
                ok = {
                    "unread": not flags["read"],
                    "read": flags["read"],
                    "starred": flags["starred"],
                    "flagged": flags["starred"],
                    "answered": flags["answered"],
                    "draft": flags["draft"],
                }.get(needle, False)
            else:
                haystack = " ".join(
                    str(row.get(name) or "") for name in ("subject", "from", "to", "cc", "snippet")
                ).lower()
                if needle in haystack:
                    ok = True
                else:
                    if body is None:
                        try:
                            body = _plain_body(_parse_message(self._mailbox.raw_bytes(row["id"]))).lower()
                        except EmailDriverError:
                            body = ""
                    ok = needle in body
            if not ok:
                return False
        return True


def _validate_folder_leaf(name: str) -> str:
    leaf = (name or "").strip()
    if not leaf or "/" in leaf or "\\" in leaf or len(leaf) > 128 or any(ord(char) < 32 for char in leaf):
        raise EmailDriverError(f"invalid folder name {name!r}")
    return leaf


def _search_terms(query: str) -> list[tuple[str, str]]:
    tokens = re.findall(r'(\w+):"([^"]*)"|(\w+):(\S+)|"([^"]*)"|(\S+)', query or "")
    terms: list[tuple[str, str]] = []
    for quoted_key, quoted_value, key, value, phrase, word in tokens:
        if quoted_key:
            candidate = (quoted_key.lower(), quoted_value)
        elif key:
            candidate = (key.lower(), value)
        else:
            candidate = ("", phrase or word)
        if candidate[0] not in {"", "from", "to", "subject", "in", "label", "has", "is"}:
            candidate = ("", f"{candidate[0]}:{candidate[1]}")
        if candidate[1].strip():
            terms.append((candidate[0], candidate[1].strip()))
    return terms


def _encode_page_cursor(row: dict[str, Any]) -> str:
    received_at, seq = _sort_key(row)
    return base64.urlsafe_b64encode(f"{received_at}|{seq}".encode("utf-8")).decode("ascii")


def _decode_page_cursor(value: str | None) -> tuple[str, int] | None:
    if not value:
        return None
    try:
        received_at, _, seq = base64.urlsafe_b64decode(value.encode("ascii")).decode("utf-8").rpartition("|")
        return received_at, int(seq)
    except (ValueError, UnicodeDecodeError):
        return None


def _decode_watch_cursor(value: str | None) -> tuple[str, int] | None:
    if not value or ":" not in value:
        return None
    epoch, _, seq = value.partition(":")
    try:
        return epoch, int(seq)
    except ValueError:
        return None


def _forward_sections(original: EmailMessage) -> tuple[str, str]:
    """The quoted-original block of a forward, as ``(text, html)``."""
    fields = [
        (name, str(original.get(name) or ""))
        for name in ("From", "Date", "Subject", "To", "Cc")
        if original.get(name)
    ]
    text_body, html_body = extract_bodies(original)
    header_text = "\n".join(f"{name}: {value}" for name, value in fields)
    text = f"---------- Forwarded message ---------\n{header_text}\n\n{text_body or _html_to_plain(html_body or '')}"
    header_html = "<br>".join(html_lib.escape(f"{name}: {value}") for name, value in fields)
    quoted = html_body if html_body else f"<pre>{html_lib.escape(text_body or '')}</pre>"
    html_block = (
        "<br><div>---------- Forwarded message ---------<br>"
        f"{header_html}<br><br><blockquote>{quoted}</blockquote></div>"
    )
    return text, html_block


async def _interval_elapsed(stop_event: asyncio.Event, interval: float) -> bool:
    """Wait up to *interval* seconds for *stop_event*; True when it was set."""
    try:
        await asyncio.wait_for(stop_event.wait(), timeout=interval)
        return True
    except asyncio.TimeoutError:
        return False


# --------------------------------------------------------------------------- #
# Provisioning (connection setup) — the programmatic path behind `automailic mailbox add-local`
# --------------------------------------------------------------------------- #


async def provision_local_mailbox(
    runtime: Any,
    tenant_id: str,
    *,
    address: str,
    root: str | Path,
    display_name: str | None = None,
) -> dict[str, Any]:
    """Create (or refresh) a sandbox mailbox and connect the workspace to it.

    This is connection setup, not agent provisioning: it goes through
    ``SetupService.configure_mailbox`` exactly like an IMAP/Graph connection, so the
    workspace's single real mailbox (id ``primary``) is created with ``provider="local"``,
    a ``kind="local"`` credential is stored (the healthcheck that gates the Inbox tab
    requires one), and the live healthcheck is run. Idempotent for the same address.

    Refuses (``LocalMailboxConflictError``) when the workspace is already connected to a
    different mailbox — use a separate workspace (``AUTOMAILIC_HOME``) for the sandbox.
    """
    from automailic.setup.models import PRIMARY_MAILBOX_ID, MailboxConfigurationRequest

    normalized = normalize_local_address(address)
    root_path = Path(root).expanduser().resolve()
    existing = [
        mailbox
        for mailbox in await runtime.persistence.list_mailboxes(tenant_id)
        if mailbox.provider != "system" and not mailbox.settings.get("system_mailbox")
    ]
    current = existing[0] if existing else None
    if current is not None and not (
        current.provider == LOCAL_PROVIDER and current.address.strip().lower() == normalized
    ):
        raise LocalMailboxConflictError(
            f"this workspace is already connected to {current.address} ({current.provider}); "
            "a workspace holds one mailbox — set AUTOMAILIC_HOME to use a separate workspace "
            "for the sandbox"
        )
    mailbox = LocalMailStore(root_path).mailbox(normalized)
    await mailbox.acreate(display_name)
    driver_config: dict[str, Any] = {"email_address": normalized, "root_dir": str(root_path)}
    if display_name:
        driver_config["display_name"] = display_name
    configured = await runtime.setup_service.configure_mailbox(
        tenant_id,
        MailboxConfigurationRequest(
            mailbox_id=current.id if current is not None else PRIMARY_MAILBOX_ID,
            provider=LOCAL_PROVIDER,
            driver_config=driver_config,
            credential_kind=LOCAL_CREDENTIAL_KIND,
        ),
        conversation_id=None,
        actor="local-mail.provision",
        source_kind="system",
    )
    health = await runtime.setup_service.healthcheck_mailbox(tenant_id, configured["mailbox_id"])
    return {
        "mailbox_id": configured["mailbox_id"],
        "address": normalized,
        "display_name": display_name,
        "provider": LOCAL_PROVIDER,
        "root": str(root_path),
        "path": str(mailbox.path),
        "healthcheck": health,
    }


__all__ = [
    "ARCHIVE",
    "DELETED",
    "DRAFTS",
    "INBOX",
    "JUNK",
    "LOCAL_CREDENTIAL_KIND",
    "LOCAL_MAIL_DIRNAME",
    "LOCAL_PROVIDER",
    "SENT",
    "SYSTEM_FOLDERS",
    "LocalMailDriver",
    "LocalMailDriverConfig",
    "LocalMailStore",
    "LocalMailbox",
    "LocalMailboxConflictError",
    "LocalMailboxNotFoundError",
    "LocalSendResult",
    "compose_local_message",
    "deliver_local_message",
    "local_mail_root",
    "local_mail_root_for_persistence",
    "normalize_local_address",
    "provision_local_mailbox",
]

"""Concrete email driver for IMAP retrieval and SMTP sending."""

from __future__ import annotations

import base64
import imaplib
import logging
import re
import smtplib
import ssl
import threading
from collections import OrderedDict
import time
from datetime import datetime, timedelta
from email.parser import BytesHeaderParser, BytesParser
from email.utils import make_msgid
from typing import Any, Callable

from pydantic import Field

from automailic.drivers.common import (
    build_message_list_item,
    build_mime_message,
    collect_recipient_addresses,
    TRIAGE_HEADER_FIELDS,
    get_attachment_bytes,
    header_row,
    parse_rfc822_message,
    serialize_message,
)
from automailic.email import (
    AuthenticationError,
    CredentialBundle,
    DriverCapabilities,
    EmailConnectionError,
    EmailDriver,
    EmailDriverError,
    EmailNotFoundError,
    EmailWatchEvent,
    FolderExistsError,
    MailboxDescriptor,
    MailPollResult,
    OutboundMessage,
    ProtectedFolderError,
    ProviderError,
    QuotaExceededError,
    RateLimitError,
    utc_now,
)
from automailic.email import EmailModel

logger = logging.getLogger(__name__)

# RFC 6154 special-use attributes (lower-cased): folders the server itself relies on.
_SPECIAL_USE_FLAGS = frozenset({"\\all", "\\archive", "\\drafts", "\\flagged", "\\junk", "\\sent", "\\trash", "\\important"})

FETCH_FLAGS_RE = re.compile(r"FLAGS\s+\((?P<flags>[^)]*)\)")
APPEND_UID_RE = re.compile(r"APPENDUID\s+\d+\s+(?P<uid>\d+)")
FETCH_UID_RE = re.compile(r"\bUID\s+(?P<uid>\d+)")
# UIDs per FETCH/MOVE command in bulk operations: keeps each command line well under
# server limits while turning thousands of messages into a handful of round trips.
_BULK_UID_CHUNK = 500
# UIDs per flags-only FETCH (one short line per message).
_FLAGS_UID_CHUNK = 5000
# UIDs per UID STORE: Gmail can take over the 30s socket timeout to store a flag on a few
# thousand messages at once, so stores go in smaller steps than flag reads.
_STORE_UID_CHUNK = 500
# Search returns at most this many matches (the newest): a common word can match thousands.
_SEARCH_MAX_RESULTS = 100
# List rows read whole messages (for a snippet) only up to this size, this many per FETCH.
_LIST_BODY_MAX_BYTES = 256 * 1024
_LIST_BODY_CHUNK = 25
# A list preview reads this much of a message: enough for the opening text of nearly any
# mail, where a whole marketing message averages ~150 KB.
_PREVIEW_BYTES = 32 * 1024
# Folders bigger than this read dates for a recent window first (see _recent_window_page).
_DATE_WINDOW_MIN = 5000
_IMAP_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
FETCH_SIZE_RE = re.compile(r"RFC822\.SIZE\s+(?P<size>\d+)")

# Poll interval for IDLE check loop (seconds).  A short interval keeps
# idle_wait responsive while still yielding the GIL often enough for tests.
_IDLE_POLL_INTERVAL = 0.05


class IdleNotSupportedError(EmailDriverError):
    """Raised when the server does not advertise the IDLE capability."""


class ImapEndpoint(EmailModel):
    host: str
    port: int
    use_tls: bool = True
    starttls: bool = False
    timeout_seconds: float = 30.0


class SmtpEndpoint(EmailModel):
    host: str
    port: int
    use_tls: bool = True
    starttls: bool = False
    timeout_seconds: float = 30.0


class ImapSmtpDriverConfig(EmailModel):
    mailbox_id: str
    email_address: str
    display_name: str | None = None
    imap: ImapEndpoint
    smtp: SmtpEndpoint
    inbox_folder: str = "INBOX"
    drafts_folder: str = "Drafts"
    sent_folder: str = "Sent"
    archive_folder: str = "Archive"
    trash_folder: str = "Trash"
    poll_interval_seconds: float = 30.0
    provider_metadata: dict[str, Any] = Field(default_factory=dict)


class ImapSmtpDriver(EmailDriver):
    def __init__(
        self,
        config: ImapSmtpDriverConfig,
        *,
        imap_factory: Callable[[ImapEndpoint], Any] | None = None,
        smtp_factory: Callable[[SmtpEndpoint], Any] | None = None,
    ) -> None:
        self._config = config
        self._imap_factory = imap_factory or _default_imap_factory
        self._smtp_factory = smtp_factory or _default_smtp_factory
        self._imap_client: Any | None = None
        self._smtp_client: Any | None = None
        self._connected = False
        self._credentials: CredentialBundle | None = None
        self._watch_threads: dict[str, threading.Thread] = {}
        self._watch_stop_events: dict[str, threading.Event] = {}
        self._poll_state: dict[str, str] = {}
        # One IMAP connection carries a selected-folder state, so two calls interleaving on
        # it (SELECT Archive / FETCH 12 from another thread) act on the wrong message. The
        # async adapter (ThreadedAsyncEmailDriver) and the watch thread take this lock.
        self.serial_lock = threading.RLock()

    def connect(self, credentials: CredentialBundle) -> None:
        self._credentials = credentials
        try:
            self._imap_client = self._imap_factory(self._config.imap)
            self._smtp_client = self._smtp_factory(self._config.smtp)
            self._authenticate_imap(credentials)
            self._authenticate_smtp(credentials)
            self._connected = True
        except EmailDriverError:
            self._connected = False
            raise
        except Exception as exc:
            self._connected = False
            raise self._map_exception(exc) from exc

    def _forget_cached(self, keys: list[tuple[str, str]]) -> None:
        cache = self.__dict__.get("_raw_cache")
        if cache is not None:
            for key in keys:
                cache.drop(key)

    def disconnect(self) -> None:
        self.stop_watch(self._config.mailbox_id)
        cache = self.__dict__.get("_raw_cache")
        if cache is not None:
            cache.clear()  # a new session may see the folders renumbered
        if self._imap_client is not None:
            try:
                self._imap_client.logout()
            except Exception:
                pass
        if self._smtp_client is not None:
            try:
                quit_method = getattr(self._smtp_client, "quit", None)
                if callable(quit_method):
                    quit_method()
            except Exception:
                pass
        self._imap_client = None
        self._smtp_client = None
        self._connected = False

    def is_connected(self) -> bool:
        if not (self._connected and self._imap_client is not None and self._smtp_client is not None):
            return False
        # imaplib moves to LOGOUT when the server says BYE or the stream aborts; every later
        # command then fails ("illegal in state LOGOUT"), so the connection is gone.
        return getattr(self._imap_client, "state", None) != "LOGOUT"

    def reconnect(self) -> None:
        if self._credentials is None:
            raise EmailConnectionError("cannot reconnect before connect")
        self.disconnect()
        self.connect(self._credentials)

    def list_mailboxes(self) -> list[MailboxDescriptor]:
        self._ensure_connected()
        return [self._build_mailbox_descriptor()]

    def get_mailbox(self, mailbox_id: str) -> MailboxDescriptor:
        self._ensure_mailbox(mailbox_id)
        return self._build_mailbox_descriptor()

    def list_messages(
        self,
        mailbox_id: str,
        folder: str | None = None,
        page_cursor: str | None = None,
        page_size: int = 50,
        sort: str = "date_desc",
    ) -> list[Any]:
        self._ensure_mailbox(mailbox_id)
        folder_name = folder or self._config.inbox_folder
        self._select_folder(folder_name)
        items, _cursor, _total = self._list_page(folder_name, page_cursor, page_size, sort, None)
        return items

    def list_messages_page(
        self,
        mailbox_id: str,
        folder: str | None = None,
        page_cursor: str | None = None,
        page_size: int = 50,
        sort: str = "date_desc",
        show: str | None = None,
        with_bodies: bool = True,
    ) -> tuple[list[Any], str | None, int]:
        """One page of a folder in received-date order (or unread/flagged first), the cursor
        for the next page, and how many messages match. ``show``: None for all, or
        'unread' / 'flagged' / 'unflagged' / 'read'."""
        self._ensure_mailbox(mailbox_id)
        args = (folder or self._config.inbox_folder, page_cursor, page_size, sort, show)
        try:
            return self._list_page(*args, with_bodies=with_bodies)
        except imaplib.IMAP4.abort:
            # The connection's stream broke (dropped, or out of step): reconnect once.
            logger.warning("IMAP stream broke while listing %s; reconnecting", args[0], exc_info=True)
            self.reconnect()
            return self._list_page(*args, with_bodies=with_bodies)

    def preview_messages(self, mailbox_id: str, provider_message_ids: list[str]) -> list[dict[str, Any]]:
        """List previews for these messages: the snippet from the first part of each
        message (``_PREVIEW_BYTES``, not the whole thing) and the attachment count from its
        structure. ``message_key`` is the Message-ID (else the provider id)."""
        self._ensure_mailbox(mailbox_id)
        by_folder: dict[str, list[str]] = {}
        for provider_message_id in provider_message_ids:
            folder_name, uid = self._parse_provider_message_id(provider_message_id)
            by_folder.setdefault(folder_name, []).append(uid)
        out: list[dict[str, Any]] = []
        for folder_name, uids in by_folder.items():
            self._select_folder(folder_name)
            typ, data = self._imap_client.uid("FETCH", _uid_set(uids), "(UID BODYSTRUCTURE)")
            attachments = _bodystructure_attachment_counts(data) if typ == "OK" else {}
            typ, data = self._imap_client.uid("FETCH", _uid_set(uids), f"(UID BODY.PEEK[]<0.{_PREVIEW_BYTES}>)")
            self._ensure_imap_ok(typ, data)
            for uid, raw, _flags, _size in _parse_bulk_fetch(data):
                provider_message_id = self._provider_message_id(folder_name, uid)
                item = build_message_list_item(provider_message_id, raw)
                count = attachments.get(uid, item.attachment_count)
                out.append(
                    {
                        "provider_message_id": provider_message_id,
                        "message_key": item.message_id or provider_message_id,
                        "snippet": item.snippet,
                        "attachment_count": count,
                    }
                )
        return out

    def _list_page(
        self,
        folder_name: str,
        page_cursor: str | None,
        page_size: int,
        sort: str,
        show: str | None,
        *,
        with_bodies: bool = True,
    ) -> tuple[list[Any], str | None, int]:
        # UIDs are not dates: a message moved into a folder gets the next UID there, so UID
        # order put whatever was moved last on top. Order by INTERNALDATE (when it arrived),
        # read once per UID and cached; UIDs never change meaning within a UIDVALIDITY.
        self._select_folder(folder_name)
        validity = self._uid_validity()
        words = [_LIST_SHOW_CRITERIA[token] for token in (show or "").split(",") if token in _LIST_SHOW_CRITERIA]
        criteria = " ".join(dict.fromkeys(words)) or "ALL"
        uids = self._search_uids(criteria)
        if sort == "date_desc" and len(uids) > _DATE_WINDOW_MIN:
            cached = self.__dict__.get("_date_cache", {}).get((folder_name, validity), {})
            if any(uid not in cached for uid in uids):
                return self._recent_window_page(folder_name, validity, criteria, uids, page_cursor, page_size, with_bodies)
        dates = self._internal_dates(folder_name, validity, uids)
        first: set[str] = set()
        if sort == "unread_first":
            first = set(self._search_uids("UNSEEN")) if criteria == "ALL" else set(self._search_uids(f"UNSEEN {criteria}"))
        elif sort == "flagged_first":
            first = set(self._search_uids("FLAGGED")) if criteria == "ALL" else set(self._search_uids(f"FLAGGED {criteria}"))
        newest_first = sort != "date_asc"

        def key(uid: str) -> tuple[int, float, int]:
            stamp = dates.get(uid, 0.0)
            return (0 if uid in first else 1, -stamp if newest_first else stamp, -int(uid) if newest_first else int(uid))

        ordered = sorted(uids, key=key)
        start = 0
        if page_cursor:
            after = _decode_list_cursor(page_cursor)
            if after is not None:
                start = next((index for index, uid in enumerate(ordered) if key(uid) > after), len(ordered))
        page = ordered[start : start + page_size]
        more = start + page_size < len(ordered)
        cursor = _encode_list_cursor(key(page[-1])) if page and more else None
        return self._list_items(folder_name, page, with_bodies=with_bodies), cursor, len(uids)

    def _recent_window_page(
        self,
        folder_name: str,
        validity: str,
        criteria: str,
        uids: list[str],
        page_cursor: str | None,
        page_size: int,
        with_bodies: bool,
    ) -> tuple[list[Any], str | None, int]:
        """Newest-first page of a big folder whose dates aren't all cached yet: read dates
        only for mail received in a recent window (30 days, widened until the page fills)
        rather than for every message — the first open of a 60k Inbox in a second, not 45."""
        after = _decode_list_cursor(page_cursor) if page_cursor else None
        now = time.time()
        days = 30
        while True:
            since = time.gmtime(now - days * 86400)
            since_text = f"{since.tm_mday:02d}-{_IMAP_MONTHS[since.tm_mon - 1]}-{since.tm_year}"
            window = self._search_uids(f"SINCE {since_text}" + ("" if criteria == "ALL" else f" {criteria}"))
            dates = self._internal_dates(folder_name, validity, window)

            def key(uid: str) -> tuple[int, float, int]:
                return (1, -dates.get(uid, 0.0), -int(uid))

            remaining = [uid for uid in sorted(window, key=key) if after is None or key(uid) > after]
            whole = len(window) >= len(uids)
            # SINCE is by calendar date in the server's zone: a day's margin keeps only the
            # messages surely newer than anything outside the window.
            sure = remaining if whole else [uid for uid in remaining if dates.get(uid, 0.0) >= now - (days - 1) * 86400]
            if whole or len(sure) > page_size or days >= 36500:
                break
            days *= 4
        page = sure[:page_size]
        more = len(sure) > page_size or not whole
        cursor = _encode_list_cursor(key(page[-1])) if page and more else None
        return self._list_items(folder_name, page, with_bodies=with_bodies), cursor, len(uids)

    def _uid_validity(self) -> str:
        try:
            typ, data = self._imap_client.response("UIDVALIDITY")
            value = (data or [None])[0]
        except Exception:  # noqa: BLE001 - a client without the untagged response: no cache key
            return ""
        if isinstance(value, bytes):
            return value.decode("ascii", errors="ignore")
        return str(value or "")

    def _internal_dates(self, folder_name: str, validity: str, uids: list[str]) -> dict[str, float]:
        """INTERNALDATE (epoch seconds) for ``uids``, fetching only the ones not cached."""
        caches: dict[tuple[str, str], dict[str, float]] = self.__dict__.setdefault("_date_cache", {})
        cache = caches.setdefault((folder_name, validity), {})
        missing = [uid for uid in uids if uid not in cache]
        if missing:
            sets = ["1:*"] if len(missing) > 2000 else [
                _uid_set(missing[start : start + _BULK_UID_CHUNK]) for start in range(0, len(missing), _BULK_UID_CHUNK)
            ]
            for uid_set in sets:
                typ, data = self._imap_client.uid("FETCH", uid_set, "(UID INTERNALDATE)")
                self._ensure_imap_ok(typ, data)
                for item in data or []:
                    line = item[0] if isinstance(item, tuple) else item
                    text = line.decode("utf-8", errors="ignore") if isinstance(line, bytes) else str(line or "")
                    uid_match = FETCH_UID_RE.search(text)
                    date_match = _INTERNALDATE_RE.search(text)
                    if uid_match and date_match:
                        stamp = _parse_internaldate(date_match.group(1))
                        if stamp is not None:
                            cache[uid_match.group("uid")] = stamp
        return cache

    def folder_counts(self, mailbox_id: str) -> dict[str, dict[str, int]]:
        """``{folder: {"unread": n, "total": n}}`` from IMAP STATUS, one cheap call per
        folder. Folders that can't be opened (a \\Noselect parent such as [Gmail]) are left out."""
        counts: dict[str, dict[str, int]] = {}
        for name in self.list_folders(mailbox_id):
            try:
                typ, data = self._imap_client.status(_mailbox_arg(name), "(MESSAGES UNSEEN)")
            except Exception:  # noqa: BLE001
                continue
            if typ != "OK":
                continue
            text = " ".join(
                part.decode("utf-8", errors="ignore") if isinstance(part, bytes) else str(part) for part in data or []
            )
            total = re.search(r"MESSAGES (\d+)", text)
            unread = re.search(r"UNSEEN (\d+)", text)
            if total or unread:
                counts[name] = {"unread": int(unread.group(1)) if unread else 0, "total": int(total.group(1)) if total else 0}
        return counts

    def get_message(self, mailbox_id: str, provider_message_id: str):
        self._ensure_mailbox(mailbox_id)
        folder_name, uid = self._parse_provider_message_id(provider_message_id)
        raw_bytes, flags = self._fetch_message(folder_name, uid)
        return parse_rfc822_message(
            provider_message_id,
            raw_bytes,
            flags=self._normalize_flags(flags),
            folders=[folder_name],
            provider_metadata={
                **self._config.provider_metadata,
                "uid": uid,
                "folder": folder_name,
            },
        )

    def get_message_body(
        self, mailbox_id: str, provider_message_id: str, format: str = "html"
    ) -> str | None:
        message = self.get_message(mailbox_id, provider_message_id)
        if format == "text":
            return message.text_body
        return message.html_body or message.text_body

    def get_message_headers(
        self, mailbox_id: str, provider_message_id: str
    ) -> dict[str, str]:
        return self.get_message(mailbox_id, provider_message_id).raw_headers

    def search_messages(
        self,
        mailbox_id: str,
        query: str,
        folder: str | None = None,
        page_cursor: str | None = None,
    ) -> list[Any]:
        """The newest ``_SEARCH_MAX_RESULTS`` matches, newest first. On Gmail (X-GM-EXT-1)
        the query is Gmail search syntax (``from:x is:unread older_than:1y``) answered by
        Gmail's own index; elsewhere ``from:`` / ``subject:`` prefixes or a full-text
        search. Results are fetched in bulk, never one message per round trip."""
        items, _, _ = self.search_messages_page(
            mailbox_id, query, folder=folder, page_cursor=page_cursor, page_size=_SEARCH_MAX_RESULTS,
            with_bodies=True,
        )
        return items

    def search_messages_page(
        self,
        mailbox_id: str,
        query: str,
        folder: str | None = None,
        page_cursor: str | None = None,
        page_size: int = 50,
        *,
        with_bodies: bool = False,
    ) -> tuple[list[Any], str | None, int]:
        """One page of matches in ``folder``, newest first: ``(rows, next_cursor, total)``.
        The cursor is the lowest UID already shown, so pages stay put as new mail arrives;
        ``total`` counts every match in the folder."""
        self._ensure_mailbox(mailbox_id)
        folder_name = folder or self._config.inbox_folder
        self._select_folder(folder_name)
        uids = sorted({int(uid) for uid in self._search_query_uids(query)}, reverse=True)
        before = int(page_cursor) if page_cursor and str(page_cursor).isdigit() else None
        remaining = [uid for uid in uids if before is None or uid < before]
        size = max(1, int(page_size))
        page = remaining[:size]
        next_cursor = str(page[-1]) if len(remaining) > size else None
        return self._list_items(folder_name, [str(uid) for uid in page], with_bodies=with_bodies), next_cursor, len(uids)

    def _search_query_uids(self, query: str | None) -> list[str]:
        criteria, literal = self._search_criteria(query)
        if literal is not None:
            # imaplib sends ``self.literal`` as a {n} literal after the arguments: the only
            # way to search for non-ASCII text.
            self._imap_client.literal = literal
        typ, data = self._imap_client.uid("SEARCH", *criteria)
        self._ensure_imap_ok(typ, data)
        payload = data[0] if data else b""
        if isinstance(payload, bytes):
            payload = payload.decode("ascii", errors="ignore")
        return [token for token in str(payload or "").split() if token.isdigit()]

    def _search_criteria(self, query: str | None) -> tuple[list[str], bytes | None]:
        """``(criteria, literal)`` for UID SEARCH. The query text is always one quoted IMAP
        string (or a literal), never spliced in raw: a quote can't end it and a line break
        can't start a second command."""
        text = " ".join(str(query or "").split())  # also drops CR/LF
        if not text:
            return ["ALL"], None
        lowered = text.lower()
        if lowered == "unseen":
            return ["UNSEEN"], None
        if lowered == "flagged":
            return ["FLAGGED"], None
        if self._is_gmail():
            key, value = "X-GM-RAW", text
        elif lowered.startswith("from:"):
            key, value = "FROM", text.split(":", 1)[1].strip()
        elif lowered.startswith("subject:"):
            key, value = "SUBJECT", text.split(":", 1)[1].strip()
        else:
            key, value = "TEXT", text
        if not value:
            return ["ALL"], None
        if value.isascii():
            return [key, _imap_quote(value)], None
        return ["CHARSET", "UTF-8", key], value.encode("utf-8")

    def _is_gmail(self) -> bool:
        capabilities = {str(c).upper() for c in getattr(self._imap_client, "capabilities", ()) or ()}
        return "X-GM-EXT-1" in capabilities

    def _list_items(self, folder_name: str, uids: list[str], *, with_bodies: bool = True) -> list[Any]:
        """List rows for ``uids`` (kept in that order) in two bulk fetches: headers, flags
        and size for all of them, then whole messages for the ones small enough to read
        for a snippet and attachment count. A large message still lists, from its headers."""
        if not uids:
            return []
        started = time.perf_counter()
        fields = " ".join(("FROM", "SUBJECT", "DATE", "MESSAGE-ID"))
        heads: dict[str, tuple[bytes, list[str], int]] = {}
        for start in range(0, len(uids), _BULK_UID_CHUNK):
            chunk = uids[start : start + _BULK_UID_CHUNK]
            typ, data = self._imap_client.uid(
                "FETCH", _uid_set(chunk), f"(UID FLAGS RFC822.SIZE BODY.PEEK[HEADER.FIELDS ({fields})])"
            )
            self._ensure_imap_ok(typ, data)
            for uid, header, flags, size in _parse_bulk_fetch(data):
                heads[uid] = (header, flags, size)
        # Metadata-only listing (the inbox list): previews come later, see preview_messages.
        small = [] if not with_bodies else [uid for uid in uids if uid in heads and 0 <= heads[uid][2] <= _LIST_BODY_MAX_BYTES]
        bodies: dict[str, bytes] = {}
        for start in range(0, len(small), _LIST_BODY_CHUNK):
            chunk = small[start : start + _LIST_BODY_CHUNK]
            typ, data = self._imap_client.uid("FETCH", _uid_set(chunk), "(UID BODY.PEEK[])")
            self._ensure_imap_ok(typ, data)
            for uid, raw, _flags, _size in _parse_bulk_fetch(data):
                bodies[uid] = raw
        fetched = time.perf_counter()
        items = []
        for uid in uids:
            if uid not in heads:
                continue  # expunged since the search
            header, flags, _size = heads[uid]
            items.append(
                build_message_list_item(
                    self._provider_message_id(folder_name, uid),
                    bodies.get(uid, header),
                    flags=self._normalize_flags(flags),
                )
            )
        # Read by the list endpoint's Server-Timing header (IMAP transfer vs parsing).
        self.last_list_timing = {
            "imap_fetch": fetched - started,
            "parse": time.perf_counter() - fetched,
            "body_bytes": float(sum(len(raw) for raw in bodies.values())),
        }
        return items

    def list_attachments(
        self, mailbox_id: str, provider_message_id: str
    ) -> list[Any]:
        return self.get_message(mailbox_id, provider_message_id).attachments

    def get_attachment(
        self, mailbox_id: str, provider_message_id: str, attachment_id: str
    ) -> bytes:
        self._ensure_mailbox(mailbox_id)
        folder_name, uid = self._parse_provider_message_id(provider_message_id)
        raw_bytes, _ = self._fetch_message(folder_name, uid)
        try:
            return get_attachment_bytes(raw_bytes, attachment_id)
        except KeyError as exc:
            raise EmailNotFoundError(f"attachment {attachment_id!r} not found") from exc

    def send_message(self, mailbox_id: str, message: OutboundMessage) -> str:
        self._ensure_mailbox(mailbox_id)
        email_message = build_mime_message(self._config.email_address, message)
        self._send_email_message(email_message)
        return str(email_message["Message-ID"])

    def send_reply(
        self, mailbox_id: str, in_reply_to: str, message: OutboundMessage
    ) -> str:
        self._ensure_mailbox(mailbox_id)
        parent_headers = self.get_message_headers(mailbox_id, in_reply_to)
        parent_message_id = parent_headers.get("Message-ID")
        references = [
            *filter(None, parent_headers.get("References", "").split()),
            *( [parent_message_id] if parent_message_id else []),
        ]
        subject = message.subject
        if subject and not subject.lower().startswith("re:"):
            subject = f"Re: {subject}"
        email_message = build_mime_message(
            self._config.email_address,
            message.model_copy(update={"in_reply_to": parent_message_id or message.in_reply_to}),
            subject=subject,
            in_reply_to=parent_message_id or message.in_reply_to,
            references=references,
        )
        self._send_email_message(email_message)
        return str(email_message["Message-ID"])

    def create_draft(self, mailbox_id: str, message: OutboundMessage) -> str:
        self._ensure_mailbox(mailbox_id)
        self._select_folder(self._config.drafts_folder)
        email_message = build_mime_message(self._config.email_address, message)
        raw_bytes = serialize_message(email_message)
        typ, data = self._imap_client.append(
            _mailbox_arg(self._config.drafts_folder),
            r"(\Draft)",
            datetime.now(),
            raw_bytes,
        )
        self._ensure_imap_ok(typ, data)
        uid = self._extract_append_uid(data)
        if uid is None:
            uid = self._search_uids("ALL")[-1]
        return self._provider_message_id(self._config.drafts_folder, uid)

    def update_draft(
        self, mailbox_id: str, draft_id: str, message: OutboundMessage
    ) -> None:
        self._ensure_mailbox(mailbox_id)
        self.delete_draft(mailbox_id, draft_id)
        self.create_draft(mailbox_id, message)

    def delete_draft(self, mailbox_id: str, draft_id: str) -> None:
        self._ensure_mailbox(mailbox_id)
        folder_name, uid = self._parse_provider_message_id(draft_id)
        self._select_folder(folder_name)
        typ, data = self._imap_client.uid("STORE", uid, "+FLAGS", r"(\Deleted)")
        self._ensure_imap_ok(typ, data)
        typ, data = self._imap_client.expunge()
        self._ensure_imap_ok(typ, data)

    def send_draft(self, mailbox_id: str, draft_id: str) -> str:
        self._ensure_mailbox(mailbox_id)
        folder_name, uid = self._parse_provider_message_id(draft_id)
        raw_bytes, _ = self._fetch_message(folder_name, uid)
        email_message = BytesParser().parsebytes(raw_bytes)
        recipients = collect_recipient_addresses(email_message)
        # The stored draft keeps its Bcc header (so the Sent copy shows who was Bcc'd);
        # the copy handed to SMTP must not, or every To/Cc recipient sees the Bcc list.
        if "Bcc" in email_message:
            del email_message["Bcc"]
            raw_bytes = serialize_message(email_message)
        self._smtp_client.sendmail(self._config.email_address, recipients, raw_bytes)
        self.delete_draft(mailbox_id, draft_id)
        return str(email_message.get("Message-ID") or make_msgid())

    def list_folders(self, mailbox_id: str) -> list[str]:
        self._ensure_mailbox(mailbox_id)
        typ, data = self._imap_client.list()
        self._ensure_imap_ok(typ, data)
        return [_parse_list_mailbox_name(item) for item in data or []]

    def find_message_by_message_id(self, mailbox_id: str, message_id: str) -> str | None:
        """Where the message with this Message-ID header is now (``folder:uid``), or None.

        The fallback for a stored id that comes back not-found: a UID belongs to its folder,
        so a moved message has to be found again by its header, which never changes.
        """
        self._ensure_mailbox(mailbox_id)
        value = " ".join((message_id or "").split()).strip("<>")
        if not value:
            return None
        inbox = self._config.inbox_folder
        folders = [inbox, *[name for name in self.list_folders(mailbox_id) if name != inbox]]
        for folder in folders:
            try:
                self._select_folder(folder)
                uids = self._search_uids(f"HEADER Message-ID {_imap_quote(f'<{value}>')}")
            except EmailDriverError:  # e.g. a \Noselect folder: skip it
                continue
            if uids:
                return self._provider_message_id(folder, uids[-1])
        return None

    def list_labels(self, mailbox_id: str) -> list[str]:
        self._ensure_mailbox(mailbox_id)
        return []

    def create_folder(self, mailbox_id: str, name: str, parent_id: str | None = None) -> str:
        # IMAP folders are addressed by name, so the name doubles as the id. A
        # parent_id (an existing mailbox name) nests via the hierarchy delimiter.
        self._ensure_mailbox(mailbox_id)
        full_name = f"{parent_id}/{name}" if parent_id else name
        typ, data = self._imap_client.create(_mailbox_arg(full_name))
        self._ensure_imap_ok(typ, data)
        return full_name

    def delete_folder(self, mailbox_id: str, folder_id: str) -> None:
        """Delete a folder and its subfolders. IMAP servers remove the messages inside for
        good (they don't go to Trash), so callers should say so before asking."""
        self._ensure_mailbox(mailbox_id)
        names = self._listed_folders()
        self._refuse_system_folder(folder_id, names, "deleted")
        # Most servers refuse to delete a folder that still has subfolders (RFC 3501 leaves
        # inferiors alone), so remove the deepest ones first.
        children = sorted((name for name, _ in names if name.startswith(f"{folder_id}/")), key=lambda n: -n.count("/"))
        for name in [*children, folder_id]:
            typ, data = self._imap_client.delete(_mailbox_arg(name))
            self._ensure_imap_ok(typ, data)

    def rename_folder(self, mailbox_id: str, folder_id: str, new_name: str) -> str:
        """Rename in place: *new_name* is the new leaf, the folder keeps its parent (the
        server moves subfolders along). Returns the new path, which is the folder's id."""
        self._ensure_mailbox(mailbox_id)
        names = self._listed_folders()
        self._refuse_system_folder(folder_id, names, "renamed")
        parent = folder_id.rsplit("/", 1)[0] if "/" in folder_id else None
        renamed = f"{parent}/{new_name}" if parent else new_name
        if renamed == folder_id:
            return folder_id
        if any(name.lower() == renamed.lower() and name != folder_id for name, _ in names):
            raise FolderExistsError(f"folder {renamed!r} already exists")
        typ, data = self._imap_client.rename(_mailbox_arg(folder_id), _mailbox_arg(renamed))
        self._ensure_imap_ok(typ, data)
        return renamed

    def _listed_folders(self) -> list[tuple[str, set[str]]]:
        """Every folder with its LIST flags, lower-cased (``\\sent``, ``\\noselect``...)."""
        typ, data = self._imap_client.list()
        self._ensure_imap_ok(typ, data)
        out: list[tuple[str, set[str]]] = []
        for item in data or []:
            head = item[0] if isinstance(item, tuple) else item
            text = head.decode("utf-8", errors="ignore") if isinstance(head, bytes) else str(head or "")
            flags_match = re.match(r"\s*\((?P<flags>[^)]*)\)", text)
            flags = {flag.lower() for flag in (flags_match.group("flags").split() if flags_match else [])}
            out.append((_parse_list_mailbox_name(item), flags))
        return out

    def _refuse_system_folder(self, folder_id: str, names: list[tuple[str, set[str]]], verb: str) -> None:
        """Raise when *folder_id* is one the app or the server relies on: INBOX, the
        configured drafts/sent/archive/trash folders, or one with a special-use flag
        (RFC 6154: \\Sent, \\Trash, \\Junk, \\All...)."""
        config = self._config
        reserved = {
            "inbox",
            *(name.lower() for name in (config.inbox_folder, config.drafts_folder, config.sent_folder,
                                        config.archive_folder, config.trash_folder) if name),
        }
        special = {name.lower() for name, flags in names if flags & _SPECIAL_USE_FLAGS}
        if folder_id.lower() in reserved | special:
            raise ProtectedFolderError(f"{folder_id!r} is a system folder and cannot be {verb}")
        if not any(name == folder_id for name, _ in names):
            raise EmailNotFoundError(f"unknown folder {folder_id!r}")

    def set_flags(
        self, mailbox_id: str, provider_message_id: str, flags: dict[str, bool]
    ) -> None:
        self._ensure_mailbox(mailbox_id)
        folder_name, uid = self._parse_provider_message_id(provider_message_id)
        self._select_folder(folder_name)
        for flag_name, enabled in flags.items():
            server_flag = _normalize_to_server_flag(flag_name)
            if server_flag is None:
                continue
            command = "+FLAGS" if enabled else "-FLAGS"
            typ, data = self._imap_client.uid("STORE", uid, command, f"({server_flag})")
            self._ensure_imap_ok(typ, data)
        self._forget_cached([(folder_name, uid)])

    def get_flags(self, mailbox_id: str, provider_message_id: str) -> dict[str, bool]:
        self._ensure_mailbox(mailbox_id)
        folder_name, uid = self._parse_provider_message_id(provider_message_id)
        self._select_folder(folder_name)
        typ, data = self._imap_client.uid("FETCH", uid, "(FLAGS)")
        self._ensure_imap_ok(typ, data)
        return self._normalize_flags(self._extract_flags(data))

    def move_message(
        self, mailbox_id: str, provider_message_id: str, target_folder: str
    ) -> str | None:
        """Move one message. Returns its id in ``target_folder`` when the server says it
        (COPYUID), else None — so a move can be undone by moving that id back."""
        self._ensure_mailbox(mailbox_id)
        folder_name, uid = self._parse_provider_message_id(provider_message_id)
        self._select_folder(folder_name)
        self._drain_response("COPYUID")
        move_method = getattr(self._imap_client, "move", None)
        if callable(move_method):
            typ, data = move_method(uid, _mailbox_arg(target_folder))
            self._ensure_imap_ok(typ, data)
            answers = [*_bytes_items(data), *self._drain_response("COPYUID")]
        else:
            typ, data = self._imap_client.uid("COPY", uid, _mailbox_arg(target_folder))
            self._ensure_imap_ok(typ, data)
            answers = [*_bytes_items(data), *self._drain_response("COPYUID")]
            typ, data = self._imap_client.uid("STORE", uid, "+FLAGS", r"(\Deleted)")
            self._ensure_imap_ok(typ, data)
            typ, data = self._imap_client.expunge()
            self._ensure_imap_ok(typ, data)
        new_uid = _copyuid_mapping(answers).get(int(uid))
        return self._provider_message_id(target_folder, str(new_uid)) if new_uid is not None else None

    def copy_message(self, mailbox_id: str, provider_message_id: str, target_folder: str) -> str | None:
        """Put a copy of the message in ``target_folder`` and leave the original where it is.
        On Gmail that adds the folder's label to the same message. Returns the copy's id when
        the server says it (COPYUID), else None."""
        self._ensure_mailbox(mailbox_id)
        folder_name, uid = self._parse_provider_message_id(provider_message_id)
        if folder_name == target_folder:
            return provider_message_id
        self._select_folder(folder_name)
        self._drain_response("COPYUID")
        typ, data = self._imap_client.uid("COPY", uid, _mailbox_arg(target_folder))
        self._ensure_imap_ok(typ, data)
        new_uid = _copyuid_mapping([*_bytes_items(data), *self._drain_response("COPYUID")]).get(int(uid))
        return self._provider_message_id(target_folder, str(new_uid)) if new_uid is not None else None

    def has_message(self, mailbox_id: str, provider_message_id: str) -> bool:
        """Whether the message is still at this id (in this folder)."""
        try:
            return provider_message_id in self.get_flags_bulk(mailbox_id, [provider_message_id])
        except EmailNotFoundError:
            return False

    def remove_from_folder(self, mailbox_id: str, provider_message_id: str) -> str:
        """Take the message out of the folder it is in and keep it everywhere else.

        Gmail: the message moves to All Mail, which removes only this folder's label (Inbox
        or any other); its other labels stay. Moving it to Trash would remove all of them.
        Elsewhere every folder holds its own copy: when another folder holds a copy of it
        (same Message-ID), this one goes to Trash; when none does, it is archived instead,
        so ``remove`` never makes a message disappear. Returns ``archived`` or ``deleted``.
        """
        self._ensure_mailbox(mailbox_id)
        if self._is_gmail():
            target = self.special_folders(mailbox_id).get("all_mail") or self._config.archive_folder
            self.move_message(mailbox_id, provider_message_id, target)
            return "archived"
        if self._copied_elsewhere(mailbox_id, provider_message_id):
            self.delete_message(mailbox_id, provider_message_id)
            return "deleted"
        self.archive_message(mailbox_id, provider_message_id)
        return "archived"

    def _copied_elsewhere(self, mailbox_id: str, provider_message_id: str) -> bool:
        folder_name, uid = self._parse_provider_message_id(provider_message_id)
        self._select_folder(folder_name)
        typ, data = self._imap_client.uid("FETCH", uid, "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])")
        self._ensure_imap_ok(typ, data)
        raw = b"".join(part[1] for part in data or [] if isinstance(part, tuple) and len(part) > 1)
        value = (BytesHeaderParser().parsebytes(raw).get("Message-ID") or "").strip()
        if not value:
            return False
        value = " ".join(value.split()).strip("<>")
        skip = {folder_name, self._config.trash_folder, *(v for v in self.special_folders(mailbox_id).values() if v)}
        for name in self.list_folders(mailbox_id):
            if not name or name in skip:
                continue
            try:
                self._select_folder(name)
                if self._search_uids(f"HEADER Message-ID {_imap_quote(f'<{value}>')}"):
                    return True
            except EmailDriverError:  # e.g. a \Noselect folder holds no copy
                continue
        return False

    def folder_uid_state(self, mailbox_id: str, folder: str | None = None) -> dict[str, Any]:
        """The folder's UIDVALIDITY and every message's ``[uid, read, flagged, received]``
        (received: INTERNALDATE, epoch seconds): the cheap pass of an incremental catalog
        refresh (no headers), so a refresh fetches headers just for new UIDs and knows which
        messages left and which changed. Also the folder's STATUS, to resume from later."""
        self._ensure_mailbox(mailbox_id)
        folder_name = folder or self._config.inbox_folder
        self._select_folder(folder_name)
        uidvalidity = None
        response = getattr(self._imap_client, "response", None)
        if callable(response):
            try:
                _typ, values = response("UIDVALIDITY")
                if values and values[0] is not None:
                    raw = values[0]
                    uidvalidity = raw.decode("ascii", errors="ignore") if isinstance(raw, bytes) else str(raw)
            except Exception:  # noqa: BLE001 - unknown validity just means a full rescan
                uidvalidity = None
        uids = sorted(self._search_uids("ALL"), key=int)
        state: list[list[Any]] = []
        for start in range(0, len(uids), _FLAGS_UID_CHUNK):
            chunk = uids[start : start + _FLAGS_UID_CHUNK]
            typ, data = self._imap_client.uid("FETCH", _uid_set(chunk), "(UID FLAGS INTERNALDATE)")
            self._ensure_imap_ok(typ, data)
            state.extend(_flag_state_rows(data))
        try:
            status = self.folder_status(folder_name)
        except Exception:  # noqa: BLE001 - without it the next sync just does this pass again
            status = {}
        return {"folder": folder_name, "uidvalidity": uidvalidity, "messages": state, "status": status}

    def folder_status(self, folder: str) -> dict[str, int | str]:
        """MESSAGES, UIDNEXT, UIDVALIDITY and (with CONDSTORE) HIGHESTMODSEQ, without
        selecting the folder: one round trip that says whether anything changed."""
        items = "(MESSAGES UIDNEXT UIDVALIDITY HIGHESTMODSEQ)" if self._condstore() else "(MESSAGES UIDNEXT UIDVALIDITY)"
        typ, data = self._imap_client.status(_mailbox_arg(folder), items)
        self._ensure_imap_ok(typ, data)
        text = " ".join(part.decode("utf-8", errors="ignore") if isinstance(part, bytes) else str(part) for part in data or [])
        out: dict[str, int | str] = {}
        for name in ("MESSAGES", "UIDNEXT", "HIGHESTMODSEQ"):
            match = re.search(rf"{name} (\d+)", text)
            if match:
                out[name.lower()] = int(match.group(1))
        validity = re.search(r"UIDVALIDITY (\d+)", text)
        if validity:
            out["uidvalidity"] = validity.group(1)
        return out

    def folder_changes(self, mailbox_id: str, folder: str, since: dict[str, Any]) -> dict[str, Any] | None:
        """What changed in ``folder`` since a sync that saw STATUS ``since``: its new
        STATUS, ``changed`` ``[uid, read, flagged, received]`` rows (new mail included) and,
        only when messages may have left, every UID still there (``uids``). Nothing to
        fetch when STATUS is unchanged; None when a full pass is needed instead (no
        CONDSTORE, or the folder was renumbered)."""
        self._ensure_mailbox(mailbox_id)
        status = self.folder_status(folder)
        if not since or "highestmodseq" not in status or "highestmodseq" not in since:
            return None
        if str(status.get("uidvalidity")) != str(since.get("uidvalidity")):
            return None
        if all(status.get(key) == since.get(key) for key in ("messages", "uidnext", "highestmodseq")):
            return {"status": status, "changed": [], "uids": None}
        self._select_folder(folder)
        typ, data = self._imap_client.uid(
            "FETCH", "1:*", f"(UID FLAGS INTERNALDATE) (CHANGEDSINCE {int(since['highestmodseq'])})"
        )
        self._ensure_imap_ok(typ, data)
        changed = _flag_state_rows(data)
        new = sum(1 for row in changed if row[0] >= int(since.get("uidnext") or 0))
        # Messages only leave by expunge, which CHANGEDSINCE doesn't report: when the count
        # doesn't add up, list the UIDs that remain (UIDs only, cheap).
        uids = None
        if int(status.get("messages") or 0) != int(since.get("messages") or 0) + new:
            uids = [int(uid) for uid in self._search_uids("ALL")]
        return {"status": status, "changed": changed, "uids": uids}

    def _condstore(self) -> bool:
        """Whether the server does CONDSTORE. Servers (Gmail) list it only once logged in,
        and imaplib keeps the list from before login, so ask again once per connection."""
        known = self.__dict__.get("_condstore_for")
        if known is not None and known[0] is self._imap_client:
            return known[1]
        names = {str(cap).upper() for cap in getattr(self._imap_client, "capabilities", ()) or ()}
        capability = getattr(self._imap_client, "capability", None)
        if not names & {"CONDSTORE", "QRESYNC"} and callable(capability):
            try:
                typ, data = capability()
                if typ == "OK":
                    for part in data or []:
                        text = part.decode("ascii", errors="ignore") if isinstance(part, bytes) else str(part or "")
                        names.update(text.upper().split())
            except Exception:  # noqa: BLE001 - no CONDSTORE then; syncs use the flag pass
                pass
        found = bool(names & {"CONDSTORE", "QRESYNC"})
        self.__dict__["_condstore_for"] = (self._imap_client, found)
        return found

    def scan_folder_headers(
        self, mailbox_id: str, folder: str | None = None, uids: list[Any] | None = None
    ) -> list[dict[str, Any]]:
        """Every message in ``folder`` (or just ``uids``) as a triage row (sender, subject,
        date, read state, unsubscribe headers), newest first. Headers only, fetched in bulk
        with BODY.PEEK so nothing is marked read: a few round trips for thousands of
        messages, where listing downloads each whole message."""
        self._ensure_mailbox(mailbox_id)
        folder_name = folder or self._config.inbox_folder
        self._select_folder(folder_name)
        if uids is not None:
            uids = sorted({str(uid) for uid in uids}, key=int, reverse=True)
        else:
            uids = sorted(self._search_uids("ALL"), key=int, reverse=True)
        fields = " ".join(TRIAGE_HEADER_FIELDS)
        rows: list[dict[str, Any]] = []
        for start in range(0, len(uids), _BULK_UID_CHUNK):
            chunk = uids[start : start + _BULK_UID_CHUNK]
            typ, data = self._imap_client.uid(
                "FETCH", _uid_set(chunk), f"(UID FLAGS BODY.PEEK[HEADER.FIELDS ({fields})])"
            )
            self._ensure_imap_ok(typ, data)
            by_uid = {uid: (header, flags) for uid, header, flags in _parse_bulk_header_fetch(data)}
            for uid in chunk:
                if uid not in by_uid:
                    continue  # expunged between SEARCH and FETCH
                header, flags = by_uid[uid]
                lowered = {flag.lower() for flag in flags}
                rows.append(
                    header_row(
                        self._provider_message_id(folder_name, uid),
                        header,
                        read="\\seen" in lowered,
                        flagged="\\flagged" in lowered,
                    )
                )
        return rows

    def move_messages(
        self, mailbox_id: str, provider_message_ids: list[str], target_folder: str
    ) -> int:
        """Move many messages in as few commands as the server allows (see
        :meth:`move_messages_mapped`). Returns how many were moved."""
        return len(self.move_messages_mapped(mailbox_id, provider_message_ids, target_folder))

    def move_messages_mapped(
        self, mailbox_id: str, provider_message_ids: list[str], target_folder: str
    ) -> dict[str, str | None]:
        """Move many messages: UID MOVE on a UID set when the server has MOVE (Gmail does),
        else COPY + \\Deleted + expunge per chunk. Returns ``{old id: new id}`` for every
        moved message; the new id comes from the server's COPYUID answer (UIDPLUS) and is
        None when the server gives none. A move is undone by moving the new ids back."""
        self._ensure_mailbox(mailbox_id)
        by_folder: dict[str, list[str]] = {}
        for provider_message_id in provider_message_ids:
            folder_name, uid = self._parse_provider_message_id(provider_message_id)
            by_folder.setdefault(folder_name, []).append(uid)
        capabilities = {str(c).upper() for c in getattr(self._imap_client, "capabilities", ()) or ()}
        # On Gmail a folder is a label, and every message is in All Mail: taking one OUT of
        # All Mail (expunge, which MOVE does) deletes it. "Moving" from there means adding
        # the target label, i.e. a COPY that leaves All Mail alone.
        all_mail = self.special_folders(mailbox_id).get("all_mail") if self._is_gmail() else None
        moved: dict[str, str | None] = {}
        for folder_name, uids in by_folder.items():
            if folder_name == target_folder:
                continue
            self._select_folder(folder_name)
            for start in range(0, len(uids), _BULK_UID_CHUNK):
                chunk = uids[start : start + _BULK_UID_CHUNK]
                uid_set = _uid_set(chunk)
                self._drain_response("COPYUID")
                if all_mail is not None and folder_name == all_mail:
                    typ, data = self._imap_client.uid("COPY", uid_set, _mailbox_arg(target_folder))
                    self._ensure_imap_ok(typ, data)
                    answers = [*_bytes_items(data), *self._drain_response("COPYUID")]
                elif "MOVE" in capabilities:
                    typ, data = self._imap_client.uid("MOVE", uid_set, _mailbox_arg(target_folder))
                    self._ensure_imap_ok(typ, data)
                    answers = [*self._drain_response("COPYUID"), *_bytes_items(data)]
                else:
                    typ, data = self._imap_client.uid("COPY", uid_set, _mailbox_arg(target_folder))
                    self._ensure_imap_ok(typ, data)
                    answers = [*_bytes_items(data), *self._drain_response("COPYUID")]
                    typ, data = self._imap_client.uid("STORE", uid_set, "+FLAGS", r"(\Deleted)")
                    self._ensure_imap_ok(typ, data)
                    if "UIDPLUS" in capabilities:
                        # Expunge only these messages, not anything else flagged \Deleted.
                        typ, data = self._imap_client.uid("EXPUNGE", uid_set)
                    else:
                        typ, data = self._imap_client.expunge()
                    self._ensure_imap_ok(typ, data)
                mapping = _copyuid_mapping(answers)
                for uid in chunk:
                    new_uid = mapping.get(int(uid))
                    moved[self._provider_message_id(folder_name, uid)] = (
                        self._provider_message_id(target_folder, str(new_uid)) if new_uid is not None else None
                    )
        return moved

    def copy_messages_mapped(
        self, mailbox_id: str, provider_message_ids: list[str], target_folder: str
    ) -> dict[str, str | None]:
        """Copy many messages to ``target_folder`` with one UID COPY per folder chunk; the
        originals stay put. On Gmail a copy adds the folder's label to the same message.
        Returns ``{original id: copy's id}`` (None when the server gives no COPYUID)."""
        self._ensure_mailbox(mailbox_id)
        by_folder: dict[str, list[str]] = {}
        for provider_message_id in provider_message_ids:
            folder_name, uid = self._parse_provider_message_id(provider_message_id)
            by_folder.setdefault(folder_name, []).append(uid)
        copied: dict[str, str | None] = {}
        for folder_name, uids in by_folder.items():
            if folder_name == target_folder:
                continue
            self._select_folder(folder_name)
            for start in range(0, len(uids), _BULK_UID_CHUNK):
                chunk = uids[start : start + _BULK_UID_CHUNK]
                self._drain_response("COPYUID")
                typ, data = self._imap_client.uid("COPY", _uid_set(chunk), _mailbox_arg(target_folder))
                self._ensure_imap_ok(typ, data)
                mapping = _copyuid_mapping([*_bytes_items(data), *self._drain_response("COPYUID")])
                for uid in chunk:
                    new_uid = mapping.get(int(uid))
                    copied[self._provider_message_id(folder_name, uid)] = (
                        self._provider_message_id(target_folder, str(new_uid)) if new_uid is not None else None
                    )
        return copied

    def is_gmail(self, mailbox_id: str) -> bool:
        """Whether this is Gmail, where folders are labels on one message (copy adds a label)."""
        self._ensure_mailbox(mailbox_id)
        return self._is_gmail()

    def set_flags_bulk(self, mailbox_id: str, provider_message_ids: list[str], flags: dict[str, bool]) -> int:
        """Set or clear ``flags`` (read, starred, ...) on many messages with one UID STORE
        per folder chunk. Returns how many messages it was applied to."""
        self._ensure_mailbox(mailbox_id)
        by_folder: dict[str, list[str]] = {}
        for provider_message_id in provider_message_ids:
            folder_name, uid = self._parse_provider_message_id(provider_message_id)
            by_folder.setdefault(folder_name, []).append(uid)
        changes = [
            ("+FLAGS.SILENT" if enabled else "-FLAGS.SILENT", server_flag)
            for name, enabled in flags.items()
            if (server_flag := _normalize_to_server_flag(name)) is not None
        ]
        done = 0
        for folder_name, uids in by_folder.items():
            self._select_folder(folder_name)
            for start in range(0, len(uids), _STORE_UID_CHUNK):
                chunk = uids[start : start + _STORE_UID_CHUNK]
                for command, server_flag in changes:
                    typ, data = self._imap_client.uid("STORE", _uid_set(chunk), command, f"({server_flag})")
                    self._ensure_imap_ok(typ, data)
                done += len(chunk)
            self._forget_cached([(folder_name, uid) for uid in uids])
        return done

    def mark_folder_read(self, mailbox_id: str, folder: str) -> list[str]:
        """Mark every unread message in ``folder`` read; returns their provider ids (so the
        change can be shown, or undone with ``set_flags_bulk(..., {"read": False})``)."""
        self._ensure_mailbox(mailbox_id)
        self._select_folder(folder)
        ids = [self._provider_message_id(folder, uid) for uid in self._search_uids("UNSEEN")]
        if ids:
            self.set_flags_bulk(mailbox_id, ids, {"read": True})
        return ids

    def get_flags_bulk(self, mailbox_id: str, provider_message_ids: list[str]) -> dict[str, dict[str, bool]]:
        """``{id: {read, starred, draft, answered}}`` for many messages, one UID FETCH FLAGS
        per folder chunk. Messages no longer there are left out."""
        self._ensure_mailbox(mailbox_id)
        by_folder: dict[str, list[str]] = {}
        for provider_message_id in provider_message_ids:
            folder_name, uid = self._parse_provider_message_id(provider_message_id)
            by_folder.setdefault(folder_name, []).append(uid)
        result: dict[str, dict[str, bool]] = {}
        for folder_name, uids in by_folder.items():
            self._select_folder(folder_name)
            for start in range(0, len(uids), _FLAGS_UID_CHUNK):
                typ, data = self._imap_client.uid("FETCH", _uid_set(uids[start : start + _FLAGS_UID_CHUNK]), "(UID FLAGS)")
                self._ensure_imap_ok(typ, data)
                for item in data or []:
                    line = item[0] if isinstance(item, tuple) else item
                    text = line.decode("utf-8", errors="ignore") if isinstance(line, bytes) else str(line or "")
                    uid_match = FETCH_UID_RE.search(text)
                    if uid_match is None:
                        continue
                    flags_match = FETCH_FLAGS_RE.search(text)
                    flags = flags_match.group("flags").split() if flags_match else []
                    result[self._provider_message_id(folder_name, uid_match.group("uid"))] = self._normalize_flags(flags)
        return result

    def special_folders(self, mailbox_id: str) -> dict[str, str | None]:
        """Where archive, trash, spam and "all mail" live: the configured archive/trash
        names, and the server's special-use flags (RFC 6154: \\Junk, \\All) for the rest,
        falling back to common names."""
        self._ensure_mailbox(mailbox_id)
        typ, data = self._imap_client.list()
        self._ensure_imap_ok(typ, data)
        by_use: dict[str, str] = {}
        names: list[str] = []
        for item in data or []:
            name = _parse_list_mailbox_name(item)
            names.append(name)
            head = item[0] if isinstance(item, tuple) else item
            text = head.decode("utf-8", errors="ignore") if isinstance(head, bytes) else str(head or "")
            flags_match = re.match(r"\s*\((?P<flags>[^)]*)\)", text)
            for flag in (flags_match.group("flags").split() if flags_match else []):
                by_use.setdefault(flag.lower(), name)
        lowered = {name.lower(): name for name in names}
        spam = by_use.get("\\junk") or next(
            (lowered[c] for c in ("[gmail]/spam", "[google mail]/spam", "junk", "junk email", "junk e-mail", "spam", "inbox.junk", "inbox.spam") if c in lowered),
            None,
        )
        return {
            "archive": self._config.archive_folder,
            "trash": self._config.trash_folder,
            "spam": spam,
            "all_mail": by_use.get("\\all"),
        }

    def _drain_response(self, code: str) -> list[bytes]:
        """Take (and clear) the untagged ``[code ...]`` answers imaplib has collected."""
        response = getattr(self._imap_client, "response", None)
        if not callable(response):
            return []
        try:
            _typ, values = response(code)
        except Exception:  # noqa: BLE001 - a client without response codes just gives no mapping
            return []
        # imaplib files "* OK [COPYUID 7 1:2 9:10]" under COPYUID with the keyword stripped
        # ("7 1:2 9:10"); put it back so one parser reads both these and tagged answers.
        prefix = code.encode("ascii") + b" "
        return [item if item.upper().startswith(prefix) else prefix + item for item in _bytes_items(values)]

    def archive_message(self, mailbox_id: str, provider_message_id: str) -> str | None:
        return self.move_message(mailbox_id, provider_message_id, self._config.archive_folder)

    def delete_message(
        self, mailbox_id: str, provider_message_id: str, permanent: bool = False
    ) -> str | None:
        self._ensure_mailbox(mailbox_id)
        if permanent:
            folder_name, uid = self._parse_provider_message_id(provider_message_id)
            self._select_folder(folder_name)
            typ, data = self._imap_client.uid("STORE", uid, "+FLAGS", r"(\Deleted)")
            self._ensure_imap_ok(typ, data)
            typ, data = self._imap_client.expunge()
            self._ensure_imap_ok(typ, data)
            return None
        return self.move_message(mailbox_id, provider_message_id, self._config.trash_folder)

    def add_labels(
        self, mailbox_id: str, provider_message_id: str, labels: list[str]
    ) -> None:
        self._ensure_mailbox(mailbox_id)
        raise ProviderError("labels are not supported by the IMAP/SMTP driver")

    def remove_labels(
        self, mailbox_id: str, provider_message_id: str, labels: list[str]
    ) -> None:
        self._ensure_mailbox(mailbox_id)
        raise ProviderError("labels are not supported by the IMAP/SMTP driver")

    def watch(
        self,
        mailbox_id: str,
        callback: Callable[[EmailWatchEvent], None],
    ) -> str:
        self._ensure_mailbox(mailbox_id)
        self.stop_watch(mailbox_id)
        stop_event = threading.Event()
        watcher_id = f"watch:{mailbox_id}"
        self._watch_stop_events[mailbox_id] = stop_event

        def runner() -> None:
            state = self._poll_state.get(mailbox_id)
            while not stop_event.wait(self._config.poll_interval_seconds):
                with self.serial_lock:
                    events = self.poll(mailbox_id, state)
                if events:
                    state = events[-1].payload.get("state")
                    for event in events:
                        callback(event)

        thread = threading.Thread(target=runner, name=watcher_id, daemon=True)
        self._watch_threads[mailbox_id] = thread
        thread.start()
        return watcher_id

    def poll(self, mailbox_id: str, since_state: str | None = None) -> list[EmailWatchEvent]:
        events, _cursor = self._poll_inbox(mailbox_id, since_state)
        return events

    def poll_changes(
        self, mailbox_id: str, since_state: str | None = None
    ) -> MailPollResult:
        """Cursor-explicit poll for the MailWatchSupervisor (WS-MW Component 1).

        The cursor is ``"<UIDVALIDITY>:<uid>"`` (a bare ``"<uid>"`` from older versions is
        still accepted). With no cursor at all the first call is a *priming* round: it
        records the current high-water UID and returns no events, matching the other
        providers' forward-only feeds (history is the supervisor's backfill, not live
        mail). If the server's UIDVALIDITY changed (folder rebuilt, UIDs renumbered), the
        last few days are re-scanned; ingest de-duplicates by Message-ID.
        """
        events, cursor = self._poll_inbox(mailbox_id, since_state)
        return MailPollResult(events=events, cursor=cursor)

    def _poll_inbox(
        self, mailbox_id: str, since_state: str | None
    ) -> tuple[list[EmailWatchEvent], str | None]:
        self._ensure_mailbox(mailbox_id)
        folder_name = self._config.inbox_folder
        self._select_folder(folder_name)
        validity = self._uidvalidity()
        resume = since_state or self._poll_state.get(mailbox_id)
        cursor_validity, last_seen = _parse_imap_cursor(resume)
        uids = sorted(self._search_uids("ALL"), key=int)
        high_water = int(uids[-1]) if uids else 0

        if resume is None:
            # Priming round: establish the baseline, emit nothing.
            cursor = _format_imap_cursor(validity, high_water)
            self._poll_state[mailbox_id] = cursor
            return [], cursor

        if validity is not None and cursor_validity is not None and validity != cursor_validity:
            # UIDs were renumbered: the old high-water mark means nothing any more.
            since = (utc_now() - timedelta(days=_UIDVALIDITY_RESCAN_DAYS)).strftime("%d-%b-%Y")
            new_uids = sorted(self._search_uids(f"SINCE {since}"), key=int)
            newest = high_water
        else:
            new_uids = [uid for uid in uids if int(uid) > last_seen]
            newest = max([last_seen, *(int(uid) for uid in new_uids)])

        events: list[EmailWatchEvent] = []
        for uid in new_uids:
            provider_message_id = self._provider_message_id(folder_name, uid)
            events.append(
                EmailWatchEvent(
                    event_type="message-received",
                    mailbox_id=mailbox_id,
                    provider_message_id=provider_message_id,
                    message_id=self._peek_message_id(uid),
                    occurred_at=utc_now(),
                    payload={"folder": folder_name, "state": _format_imap_cursor(validity, int(uid))},
                )
            )
        cursor = _format_imap_cursor(validity, newest)
        self._poll_state[mailbox_id] = cursor
        return events, cursor

    def _uidvalidity(self) -> int | None:
        """UIDVALIDITY of the folder just SELECTed (imaplib keeps it as an untagged response)."""
        response = getattr(self._imap_client, "response", None)
        if not callable(response):
            return None
        try:
            _typ, data = response("UIDVALIDITY")
        except Exception:  # noqa: BLE001 - not every server/library exposes it
            return None
        for item in data or []:
            text = item.decode("ascii", "ignore") if isinstance(item, bytes) else str(item or "")
            if text.strip().isdigit():
                return int(text.strip())
        return None

    def _peek_message_id(self, uid: str) -> str | None:
        """The Message-ID header only (``BODY.PEEK`` — never sets \\Seen). Best effort: a
        malformed header must not fail the poll; the full fetch at ingest reports it."""
        try:
            typ, data = self._imap_client.uid("FETCH", uid, "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])")
            if str(typ).upper() != "OK":
                return None
            for item in data or []:
                if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], bytes):
                    headers = BytesHeaderParser().parsebytes(item[1])
                    value = headers.get("Message-ID")
                    return str(value).strip() if value else None
        except Exception:  # noqa: BLE001
            return None
        return None

    # ------------------------------------------------------------------
    # IDLE support (RFC 2177)
    # ------------------------------------------------------------------

    def supports_idle(self) -> bool:
        """Return True if the connected IMAP server advertises IDLE capability.

        Checks the live client for a ``capabilities`` set/frozenset attribute
        first (common on imaplib.IMAP4 after login), then falls back to calling
        a ``capability()`` method.  If neither is available or we are not
        connected, returns False so callers fall back to poll mode gracefully.
        """
        if self._imap_client is None:
            return False
        # Prefer a cached capability set populated at login time.
        caps_attr = getattr(self._imap_client, "capabilities", None)
        if caps_attr is not None:
            if isinstance(caps_attr, (set, frozenset)):
                return "IDLE" in caps_attr
            # Some fakes / libraries store it as a sequence of strings.
            if isinstance(caps_attr, (list, tuple)):
                return "IDLE" in caps_attr
        # Fall back to calling a capability() method (imaplib returns
        # ('OK', [b'CAPABILITY ... IDLE ...']) style tuples).
        cap_method = getattr(self._imap_client, "capability", None)
        if callable(cap_method):
            try:
                typ, data = cap_method()
                if str(typ).upper() == "OK":
                    payload = _flatten_imap_data(data)
                    return "IDLE" in payload.upper().split()
            except Exception:
                pass
        return False

    def idle_wait(self, mailbox_id: str, timeout: float = 30.0) -> bool:
        """Block until the server signals new mail via IDLE, or *timeout* elapses.

        Returns True when an EXISTS or RECENT untagged response arrives (new
        mail present), False when the timeout fires first.

        The method:
        1. Raises :class:`IdleNotSupportedError` if the server does not
           advertise the IDLE capability — callers should treat this as a
           signal to fall back to poll mode.
        2. Calls ``idle()`` on the IMAP client to enter IDLE state.
        3. Polls ``idle_check()`` in a tight loop until an EXISTS/RECENT
           response is seen or *timeout* seconds have elapsed.
        4. Always calls ``idle_done()`` to cleanly terminate IDLE before
           returning, even on error.

        Implementation note: this driver models IDLE through three methods on
        the IMAP client object (``idle()``, ``idle_check()``, ``idle_done()``),
        which is the imaplib-extension convention used by libraries such as
        imapclient.  If the real imaplib.IMAP4 object is used (which does not
        have these methods), ``supports_idle()`` will also return False because
        the standard imaplib capability string won't list IDLE unless the
        subclass adds it — so we will never reach this path with a plain
        imaplib client.
        """
        if not self.supports_idle():
            raise IdleNotSupportedError("server does not support IDLE")

        idle_method = getattr(self._imap_client, "idle", None)
        idle_check_method = getattr(self._imap_client, "idle_check", None)
        idle_done_method = getattr(self._imap_client, "idle_done", None)
        if not (callable(idle_method) and callable(idle_check_method) and callable(idle_done_method)):
            raise IdleNotSupportedError(
                "IMAP client does not expose idle()/idle_check()/idle_done() methods"
            )

        try:
            idle_method()
            deadline = time.monotonic() + timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                # idle_check() returns a list of untagged server responses
                # (or None / empty list when nothing has arrived yet).
                responses = idle_check_method(timeout=min(_IDLE_POLL_INTERVAL, remaining))
                if responses:
                    for response in responses:
                        # Each response is typically a tuple like (count, b'EXISTS')
                        # or a bytes string.  We check for EXISTS/RECENT in the
                        # stringified form to stay compatible with varied client APIs.
                        resp_str = " ".join(
                            part.decode("utf-8", errors="ignore") if isinstance(part, bytes) else str(part)
                            for part in (response if isinstance(response, (tuple, list)) else [response])
                        ).upper()
                        if "EXISTS" in resp_str or "RECENT" in resp_str:
                            return True
        finally:
            try:
                idle_done_method()
            except Exception:
                pass

    def stop_watch(self, mailbox_id: str) -> None:
        stop_event = self._watch_stop_events.pop(mailbox_id, None)
        if stop_event is not None:
            stop_event.set()
        thread = self._watch_threads.pop(mailbox_id, None)
        if thread is not None:
            thread.join(timeout=0.2)

    def get_capabilities(self) -> DriverCapabilities:
        # IDLE capability is per-connection: check the live client when
        # connected, fall back to "poll" when not yet connected or when the
        # server does not advertise IDLE.
        watch_mode = "idle" if self.supports_idle() else "poll"
        return DriverCapabilities(
            push_notifications=False,
            search="basic",
            labels=False,
            drafts=True,
            batch_operations=False,
            exclusive_content=False,
            delta_sync=False,
            thread_grouping=False,
            watch_mode=watch_mode,
        )

    def health_check(self) -> bool:
        self._ensure_connected()
        try:
            noop = getattr(self._imap_client, "noop", None)
            if callable(noop):
                typ, data = noop()
                self._ensure_imap_ok(typ, data)
            return True
        except Exception as exc:
            raise self._map_exception(exc) from exc

    def _build_mailbox_descriptor(self) -> MailboxDescriptor:
        return MailboxDescriptor(
            id=self._config.mailbox_id,
            address=self._config.email_address,
            display_name=self._config.display_name,
            capabilities=self.get_capabilities(),
        )

    def _ensure_connected(self) -> None:
        if not self.is_connected():
            raise EmailConnectionError("driver is not connected")

    def _ensure_mailbox(self, mailbox_id: str) -> None:
        self._ensure_connected()
        if mailbox_id != self._config.mailbox_id:
            raise EmailNotFoundError(f"unknown mailbox {mailbox_id!r}")

    def _authenticate_imap(self, credentials: CredentialBundle) -> None:
        username = str(credentials.values.get("username") or self._config.email_address)
        if credentials.kind in {"oauth2", "xoauth2"}:
            access_token = str(credentials.values.get("access_token") or "")
            auth_value = _xoauth2_string(username, access_token)
            self._imap_client.authenticate("XOAUTH2", lambda _: auth_value)
            return
        password = credentials.values.get("password")
        if password is None:
            raise AuthenticationError("missing password credential")
        self._imap_client.login(username, password)

    def _authenticate_smtp(self, credentials: CredentialBundle) -> None:
        username = str(credentials.values.get("username") or self._config.email_address)
        if credentials.kind in {"oauth2", "xoauth2"}:
            access_token = str(credentials.values.get("access_token") or "")
            auth_value = _xoauth2_string(username, access_token).decode("ascii")
            smtp_auth = getattr(self._smtp_client, "auth", None)
            if callable(smtp_auth):
                smtp_auth("XOAUTH2", lambda _: auth_value)
                return
            docmd = getattr(self._smtp_client, "docmd", None)
            if callable(docmd):
                docmd("AUTH", "XOAUTH2 " + base64.b64encode(auth_value.encode("ascii")).decode("ascii"))
                return
        password = credentials.values.get("password")
        if password is None:
            raise AuthenticationError("missing password credential")
        self._smtp_client.login(username, password)

    def _select_folder(self, folder_name: str) -> None:
        typ, data = self._imap_client.select(_mailbox_arg(folder_name))
        self._ensure_imap_ok(typ, data)

    def _search_uids(self, criteria: str) -> list[str]:
        typ, data = self._imap_client.uid("SEARCH", None, criteria)
        self._ensure_imap_ok(typ, data)
        payload = data[0] if data else b""
        if isinstance(payload, bytes):
            return [token.decode("ascii") for token in payload.split() if token]
        if isinstance(payload, str):
            return [token for token in payload.split() if token]
        return []

    def _fetch_message(self, folder_name: str, uid: str) -> tuple[bytes, list[str]]:
        # Opening a message reads it several times (details, body, attachment list, each
        # attachment): keep recently read messages. A UID's content never changes.
        cache: _RawMessageCache = self.__dict__.setdefault("_raw_cache", _RawMessageCache())
        hit = cache.get((folder_name, uid))
        if hit is not None:
            return hit
        raw_bytes, flags = self._fetch_message_uncached(folder_name, uid)
        cache.put((folder_name, uid), raw_bytes, flags)
        return raw_bytes, flags

    def _fetch_message_uncached(self, folder_name: str, uid: str) -> tuple[bytes, list[str]]:
        self._select_folder(folder_name)
        # BODY.PEEK[] — unlike RFC822 / BODY[] it does not set \\Seen, so reading mail for
        # the agent never marks it read in the user's own mail client.
        typ, data = self._imap_client.uid("FETCH", uid, "(BODY.PEEK[] FLAGS)")
        self._ensure_imap_ok(typ, data)
        raw_bytes = b""
        for item in data or []:
            if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], bytes):
                raw_bytes = item[1]
                break
        if not raw_bytes:
            raise EmailNotFoundError(f"message {uid!r} not found")
        return raw_bytes, self._extract_flags(data)

    def _extract_flags(self, data: Any) -> list[str]:
        for item in data or []:
            if isinstance(item, tuple):
                candidate = item[0]
            else:
                candidate = item
            if isinstance(candidate, bytes):
                match = FETCH_FLAGS_RE.search(candidate.decode("utf-8", errors="ignore"))
                if match:
                    return [flag for flag in match.group("flags").split() if flag]
            elif isinstance(candidate, str):
                match = FETCH_FLAGS_RE.search(candidate)
                if match:
                    return [flag for flag in match.group("flags").split() if flag]
        return []

    def _normalize_flags(self, flags: list[str]) -> dict[str, bool]:
        lowered = {flag.lower() for flag in flags}
        return {
            "read": "\\seen" in lowered,
            "starred": "\\flagged" in lowered,
            "draft": "\\draft" in lowered,
            "answered": "\\answered" in lowered,
        }

    def _provider_message_id(self, folder_name: str, uid: str) -> str:
        return f"{folder_name}:{uid}"

    def _parse_provider_message_id(self, provider_message_id: str) -> tuple[str, str]:
        if ":" in provider_message_id:
            # The UID is numeric and comes last; a folder name may itself contain ':'.
            folder_name, uid = provider_message_id.rsplit(":", 1)
            return folder_name, uid
        return self._config.inbox_folder, provider_message_id

    def _imap_search_for_query(self, query: str | None) -> str:
        if not query:
            return "ALL"
        lowered = query.lower().strip()
        if lowered == "unseen":
            return "UNSEEN"
        if lowered == "flagged":
            return "FLAGGED"
        if lowered.startswith("from:"):
            return f'FROM "{query.split(":", 1)[1]}"'
        if lowered.startswith("subject:"):
            return f'SUBJECT "{query.split(":", 1)[1]}"'
        return f'TEXT "{query}"'

    def _send_email_message(self, email_message: Any) -> None:
        recipients = collect_recipient_addresses(email_message)
        try:
            send_method = getattr(self._smtp_client, "send_message", None)
            if callable(send_method):
                send_method(email_message)
                return
            self._smtp_client.sendmail(
                self._config.email_address,
                recipients,
                serialize_message(email_message),
            )
        except Exception as exc:
            raise self._map_exception(exc) from exc

    def _ensure_imap_ok(self, typ: str, data: Any) -> None:
        if str(typ).upper() == "OK":
            return
        payload = _flatten_imap_data(data)
        if "AUTHENTICATIONFAILED" in payload.upper():
            raise AuthenticationError(payload or "authentication failed")
        if "NONEXISTENT" in payload.upper():
            raise EmailNotFoundError(payload or "resource not found")
        if "THROTTLED" in payload.upper():
            raise RateLimitError(payload or "provider throttled request")
        raise ProviderError(payload or "imap operation failed")

    def _extract_append_uid(self, data: Any) -> str | None:
        payload = _flatten_imap_data(data)
        match = APPEND_UID_RE.search(payload)
        if match:
            return match.group("uid")
        return None

    def _map_exception(self, exc: Exception) -> EmailDriverError:
        if isinstance(exc, EmailDriverError):
            return exc
        if isinstance(exc, (ConnectionError, TimeoutError, OSError)):
            return EmailConnectionError(str(exc))
        if isinstance(exc, imaplib.IMAP4.abort):
            return EmailConnectionError(str(exc))
        if isinstance(exc, imaplib.IMAP4.error):
            message = str(exc)
            if "AUTHENTICATIONFAILED" in message.upper():
                return AuthenticationError(message)
            if "NONEXISTENT" in message.upper():
                return EmailNotFoundError(message)
            if "THROTTLED" in message.upper():
                return RateLimitError(message)
            return ProviderError(message)
        if isinstance(exc, smtplib.SMTPAuthenticationError):
            return AuthenticationError(str(exc))
        if isinstance(exc, smtplib.SMTPResponseException):
            if exc.smtp_code == 421:
                return RateLimitError(str(exc))
            if exc.smtp_code == 550:
                return ProviderError(str(exc))
            if exc.smtp_code == 552:
                return QuotaExceededError(str(exc))
            return ProviderError(str(exc))
        return ProviderError(str(exc))


_UIDVALIDITY_RESCAN_DAYS = 3


def _parse_imap_cursor(cursor: str | None) -> tuple[int | None, int]:
    """``"<validity>:<uid>"`` or legacy ``"<uid>"`` → ``(validity, uid)``."""
    if not cursor:
        return None, 0
    validity_text, _, uid_text = str(cursor).rpartition(":")
    try:
        uid = int(uid_text)
    except ValueError:
        return None, 0
    return (int(validity_text) if validity_text.isdigit() else None), uid


def _format_imap_cursor(validity: int | None, uid: int) -> str:
    return f"{validity}:{uid}" if validity is not None else str(uid)


def _tls_context() -> ssl.SSLContext:
    """A verifying TLS context (system CA store, hostname checked).

    imaplib/smtplib fall back to ``ssl._create_stdlib_context()`` when no context is
    passed, which does NOT verify the server certificate — anyone on the network path
    could then impersonate the mail server and capture the login. Always pass this.
    """
    return ssl.create_default_context()


def _default_imap_factory(endpoint: ImapEndpoint) -> Any:
    if endpoint.use_tls:
        return imaplib.IMAP4_SSL(
            endpoint.host, endpoint.port, ssl_context=_tls_context(), timeout=endpoint.timeout_seconds
        )
    client = imaplib.IMAP4(endpoint.host, endpoint.port, timeout=endpoint.timeout_seconds)
    if endpoint.starttls and hasattr(client, "starttls"):
        client.starttls(ssl_context=_tls_context())
    return client


def _default_smtp_factory(endpoint: SmtpEndpoint) -> Any:
    if endpoint.use_tls:
        client = smtplib.SMTP_SSL(
            endpoint.host, endpoint.port, timeout=endpoint.timeout_seconds, context=_tls_context()
        )
    else:
        client = smtplib.SMTP(endpoint.host, endpoint.port, timeout=endpoint.timeout_seconds)
        if endpoint.starttls:
            client.starttls(context=_tls_context())
    return client


def _xoauth2_string(username: str, access_token: str) -> bytes:
    return f"user={username}\x01auth=Bearer {access_token}\x01\x01".encode("ascii")


def _flatten_imap_data(data: Any) -> str:
    parts: list[str] = []
    for item in data or []:
        if isinstance(item, tuple):
            for sub_item in item:
                if isinstance(sub_item, bytes):
                    parts.append(sub_item.decode("utf-8", errors="ignore"))
                elif isinstance(sub_item, str):
                    parts.append(sub_item)
        elif isinstance(item, bytes):
            parts.append(item.decode("utf-8", errors="ignore"))
        elif isinstance(item, str):
            parts.append(item)
    return " ".join(parts)


# The mailbox name ends a LIST response line: a quoted string (with \\ and \" escapes) or
# a bare atom. Literal ({n}) names arrive as a separate tuple element from imaplib.
_LIST_QUOTED_NAME_RE = re.compile(r'"((?:[^"\\]|\\.)*)"\s*$')


def _parse_list_mailbox_name(item: bytes | str | tuple[Any, ...]) -> str:
    if isinstance(item, tuple):
        literal = item[-1]
        text = literal.decode("utf-8", errors="ignore") if isinstance(literal, bytes) else str(literal)
        return _decode_mailbox_name(text)
    text = item.decode("utf-8", errors="ignore") if isinstance(item, bytes) else str(item)
    match = _LIST_QUOTED_NAME_RE.search(text)
    if match:
        raw = re.sub(r"\\(.)", r"\1", match.group(1))
    else:
        raw = text.rsplit(" ", 1)[-1]
    return _decode_mailbox_name(raw)


def _encode_mailbox_name(name: str) -> str:
    """Encode a folder name as IMAP modified UTF-7 (RFC 3501 §5.1.3).

    Printable ASCII passes through ("&" becomes "&-"); any other run of characters becomes
    "&" + base64 of its UTF-16BE bytes with "," for "/" and no padding + "-".
    """
    out: list[str] = []
    pending: list[str] = []

    def flush() -> None:
        if pending:
            encoded = base64.b64encode("".join(pending).encode("utf-16-be")).decode("ascii")
            out.append("&" + encoded.rstrip("=").replace("/", ",") + "-")
            pending.clear()

    for char in name:
        if 0x20 <= ord(char) <= 0x7E:
            flush()
            out.append("&-" if char == "&" else char)
        else:
            pending.append(char)
    flush()
    return "".join(out)


def _decode_mailbox_name(name: str) -> str:
    """Decode IMAP modified UTF-7 back to text; a malformed name is returned unchanged."""

    def replace(match: re.Match[str]) -> str:
        chunk = match.group(1)
        if not chunk:
            return "&"
        padded = chunk.replace(",", "/") + "=" * (-len(chunk) % 4)
        return base64.b64decode(padded).decode("utf-16-be")

    try:
        return re.sub(r"&([A-Za-z0-9+,]*)-", replace, name)
    except (ValueError, UnicodeDecodeError):
        return name


def _mailbox_arg(name: str) -> str:
    """A folder name as an IMAP command argument: modified UTF-7, always quoted.

    imaplib sends arguments verbatim, so an unquoted name with a space ("Job Offers",
    Gmail's "[Gmail]/All Mail") is rejected by the server as a parse error.
    """
    encoded = _encode_mailbox_name(name)
    return '"' + encoded.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _normalize_to_server_flag(flag_name: str) -> str | None:
    mapping = {
        "read": r"\Seen",
        "starred": r"\Flagged",
        "draft": r"\Draft",
        "answered": r"\Answered",
    }
    return mapping.get(flag_name)


_COPYUID_RE = re.compile(r"COPYUID\s+\d+\s+(?P<src>[\d:,]+)\s+(?P<dst>[\d:,]+)", re.IGNORECASE)


def _bytes_items(values: Any) -> list[bytes]:
    items = []
    for value in values or []:
        if isinstance(value, tuple):
            value = value[0]
        if isinstance(value, bytes):
            items.append(value)
        elif isinstance(value, str):
            items.append(value.encode("utf-8", errors="ignore"))
    return items


def _expand_uid_set(text: str) -> list[int]:
    numbers: list[int] = []
    for part in text.split(","):
        if ":" in part:
            low, high = (int(x) for x in part.split(":", 1))
            step = 1 if high >= low else -1
            numbers.extend(range(low, high + step, step))
        elif part:
            numbers.append(int(part))
    return numbers


def _copyuid_mapping(answers: list[bytes]) -> dict[int, int]:
    """``{source uid: destination uid}`` from COPYUID answers (RFC 4315): the two sets
    list corresponding UIDs in the same order."""
    mapping: dict[int, int] = {}
    for answer in answers:
        for match in _COPYUID_RE.finditer(answer.decode("ascii", errors="ignore")):
            sources, targets = _expand_uid_set(match.group("src")), _expand_uid_set(match.group("dst"))
            if len(sources) == len(targets):
                mapping.update(zip(sources, targets))
    return mapping


_LIST_SHOW_CRITERIA = {"unread": "UNSEEN", "read": "SEEN", "flagged": "FLAGGED", "unflagged": "UNFLAGGED"}
_INTERNALDATE_RE = re.compile(r'INTERNALDATE "([^"]+)"')


_FETCH_START_RE = re.compile(rb"^\d+ \(")
_ATTACHMENT_DISPOSITION_RE = re.compile(r'\(\s*"(?:attachment|inline)"', re.IGNORECASE)
_NAME_PARAM_RE = re.compile(r'"(?:file)?name"\s', re.IGNORECASE)


def _bodystructure_attachment_counts(data: Any) -> dict[str, int]:
    """Attachment parts per UID from a ``UID FETCH (UID BODYSTRUCTURE)`` response: parts
    marked attachment or inline, else parts with a file name (what the full-message parse
    counts). A literal inside the structure (a long or non-ASCII file name) arrives as a
    tuple item, so each message's text is stitched back together before counting."""
    segments: list[str] = []
    for item in data or []:
        head = item[0] if isinstance(item, tuple) else item
        if not isinstance(head, bytes):
            continue
        text = b" ".join(part for part in (item if isinstance(item, tuple) else (item,)) if isinstance(part, bytes))
        if _FETCH_START_RE.match(head) or not segments:
            segments.append(text.decode("utf-8", errors="ignore"))
        else:
            segments[-1] += " " + text.decode("utf-8", errors="ignore")
    counts: dict[str, int] = {}
    for segment in segments:
        uid_match = FETCH_UID_RE.search(segment)
        if uid_match is None:
            continue
        dispositions = len(_ATTACHMENT_DISPOSITION_RE.findall(segment))
        named = len(_NAME_PARAM_RE.findall(segment)) // 2 if dispositions else len(_NAME_PARAM_RE.findall(segment))
        counts[uid_match.group("uid")] = max(dispositions, named)
    return counts


def _parse_internaldate(value: str) -> float | None:
    try:
        return datetime.strptime(value.strip(), "%d-%b-%Y %H:%M:%S %z").timestamp()
    except ValueError:
        return None


class _RawMessageCache:
    """Recently read raw messages, least recently used out, bounded by total size."""

    def __init__(self, max_bytes: int = 64 * 1024 * 1024, max_entries: int = 500) -> None:
        self._items: "OrderedDict[tuple[str, str], tuple[bytes, list[str]]]" = OrderedDict()
        self._bytes = 0
        self._max_bytes = max_bytes
        self._max_entries = max_entries
        self._lock = threading.Lock()

    def get(self, key: tuple[str, str]) -> tuple[bytes, list[str]] | None:
        with self._lock:
            found = self._items.get(key)
            if found is not None:
                self._items.move_to_end(key)
            return found

    def put(self, key: tuple[str, str], raw: bytes, flags: list[str]) -> None:
        if len(raw) > self._max_bytes // 4:
            return  # one huge message would push out everything else
        with self._lock:
            old = self._items.pop(key, None)
            if old is not None:
                self._bytes -= len(old[0])
            self._items[key] = (raw, list(flags))
            self._bytes += len(raw)
            while self._items and (self._bytes > self._max_bytes or len(self._items) > self._max_entries):
                _, (dropped, _) = self._items.popitem(last=False)
                self._bytes -= len(dropped)

    def drop(self, key: tuple[str, str]) -> None:
        with self._lock:
            found = self._items.pop(key, None)
            if found is not None:
                self._bytes -= len(found[0])

    def clear(self) -> None:
        with self._lock:
            self._items.clear()
            self._bytes = 0


def _flag_state_rows(data: Any) -> list[list[Any]]:
    """``[uid, read, flagged, received]`` from a UID FETCH of (UID FLAGS INTERNALDATE)."""
    rows: list[list[Any]] = []
    for item in data or []:
        line = item[0] if isinstance(item, tuple) else item
        text = line.decode("utf-8", errors="ignore") if isinstance(line, bytes) else str(line or "")
        uid_match = FETCH_UID_RE.search(text)
        if uid_match is None:
            continue
        flags_match = FETCH_FLAGS_RE.search(text)
        flags = {flag.lower() for flag in (flags_match.group("flags").split() if flags_match else [])}
        date_match = _INTERNALDATE_RE.search(text)
        received = _parse_internaldate(date_match.group(1)) if date_match else None
        rows.append([int(uid_match.group("uid")), "\\seen" in flags, "\\flagged" in flags, received])
    return rows


def _encode_list_cursor(key: tuple[int, float, int]) -> str:
    return f"k:{key[0]}:{key[1]!r}:{key[2]}"


def _decode_list_cursor(cursor: str) -> tuple[int, float, int] | None:
    parts = cursor.split(":")
    if len(parts) != 4 or parts[0] != "k":
        return None
    try:
        return (int(parts[1]), float(parts[2]), int(parts[3]))
    except ValueError:
        return None


def _uid_set(uids: list[str]) -> str:
    """A compact IMAP UID set: ``["1", "2", "3", "7"]`` -> ``"1:3,7"``."""
    numbers = sorted({int(uid) for uid in uids})
    parts: list[str] = []
    index = 0
    while index < len(numbers):
        end = index
        while end + 1 < len(numbers) and numbers[end + 1] == numbers[end] + 1:
            end += 1
        parts.append(str(numbers[index]) if end == index else f"{numbers[index]}:{numbers[end]}")
        index = end + 1
    return ",".join(parts)


def _parse_bulk_header_fetch(data: Any) -> list[tuple[str, bytes, list[str]]]:
    """``(uid, header_bytes, flags)`` per message from a multi-message UID FETCH."""
    return [(uid, payload, flags) for uid, payload, flags, _size in _parse_bulk_fetch(data)]


def _parse_bulk_fetch(data: Any) -> list[tuple[str, bytes, list[str], int]]:
    """``(uid, literal_bytes, flags, rfc822_size or -1)`` per message from a multi-message
    UID FETCH.

    imaplib returns each message as ``(b'<seq> (UID n FLAGS (...) BODY[...] {len}', b'<headers>')``
    followed by ``b')'`` — or by ``b' UID n FLAGS (...))'`` when the server sends those
    items after the literal, so both parts are searched for UID and FLAGS."""
    rows: list[tuple[str, bytes, list[str], int]] = []
    items = list(data or [])
    for index, item in enumerate(items):
        if not (isinstance(item, tuple) and len(item) >= 2):
            continue
        prefix = item[0].decode("utf-8", errors="ignore") if isinstance(item[0], bytes) else str(item[0])
        trailer = items[index + 1] if index + 1 < len(items) else b""
        trailer_text = trailer.decode("utf-8", errors="ignore") if isinstance(trailer, bytes) else ""
        meta = f"{prefix} {trailer_text}"
        uid_match = FETCH_UID_RE.search(meta)
        if uid_match is None:
            continue
        flags_match = FETCH_FLAGS_RE.search(meta)
        flags = [flag for flag in flags_match.group("flags").split() if flag] if flags_match else []
        size_match = FETCH_SIZE_RE.search(meta)
        payload = item[1] if isinstance(item[1], bytes) else str(item[1]).encode("utf-8")
        rows.append((uid_match.group("uid"), payload, flags, int(size_match.group("size")) if size_match else -1))
    return rows


def _imap_quote(value: str) -> str:
    """An IMAP quoted string (RFC 3501): backslash and double quote escaped. ASCII only,
    no CR/LF; callers send anything else as a literal."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


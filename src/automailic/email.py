"""Email driver contracts and transport models."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Awaitable, Callable, Iterable
from datetime import datetime, timezone
from typing import Any, Literal, Protocol, cast, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, field_validator

from automailic.snippets import clean_snippet


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class EmailModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CredentialBundle(EmailModel):
    kind: str
    values: dict[str, Any] = Field(default_factory=dict)


@runtime_checkable
class CredentialProvider(Protocol):
    def get_credentials(self, mailbox_id: str) -> CredentialBundle: ...


@runtime_checkable
class AsyncCredentialProvider(Protocol):
    async def get_credentials(self, mailbox_id: str) -> CredentialBundle: ...


class DriverCapabilities(EmailModel):
    push_notifications: bool = False
    search: Literal["none", "basic", "full"] = "none"
    labels: bool = False
    drafts: bool = False
    batch_operations: bool = False
    exclusive_content: bool = False
    delta_sync: bool = False
    thread_grouping: bool = False
    # T05.B1: provider exposes a contacts/people API the agent can query.
    contacts: bool = False
    # T05.B2: provider exposes calendar (free/busy + invite RSVP) the agent can use.
    calendar: bool = False
    # How the MailWatchSupervisor should ingest new mail for this provider:
    #   "none"        — not watchable (supervisor skips it).
    #   "poll"        — periodic poll keyed on an opaque cursor (e.g. IMAP UID).
    #   "delta_poll"  — poll a provider delta/history feed (e.g. Graph deltaLink).
    #   "webhook"     — provider pushes change notifications; supervisor still
    #                   delta-polls on receipt to materialize the change.
    #   "idle"        — long-lived server-push (e.g. IMAP IDLE).
    watch_mode: Literal["none", "poll", "delta_poll", "webhook", "idle"] = "none"
    # True when ``watch_mode == "webhook"`` requires a renewable provider-side
    # subscription (Graph subscriptions expire; the supervisor renews them).
    webhook_subscriptions: bool = False


class AttachmentDescriptor(EmailModel):
    id: str
    filename: str
    mime_type: str
    size_bytes: int
    disposition: str = "attachment"
    # RFC 2392 Content-ID (angle brackets stripped) when the part declares one.
    # Used to resolve ``<img src="cid:...">`` inline images to their bytes.
    content_id: str | None = None


class MailboxDescriptor(EmailModel):
    id: str
    address: str
    display_name: str | None = None
    quota_bytes: int | None = None
    capabilities: DriverCapabilities = Field(default_factory=DriverCapabilities)


class MessageListItem(EmailModel):
    provider_message_id: str
    from_address: str
    # The sender's display name (e.g. "Jane Doe"), parsed from the From header when
    # the provider exposes one. `None` when the header carried only a bare address.
    from_name: str | None = None
    subject: str
    date: datetime
    snippet: str | None = None
    # The Message-ID header (without <>), when the listing read it: the key list previews
    # are stored under, since it survives moves where a provider id does not.
    message_id: str | None = None
    # Provider-native thread grouping key (e.g. Graph ``conversationId``). ``None``
    # when the driver can't report one — callers then treat the message as its own
    # thread (group by ``provider_message_id``).
    thread_id: str | None = None
    flags: dict[str, bool] = Field(default_factory=dict)
    labels: list[str] = Field(default_factory=list)
    has_attachments: bool = False
    attachment_count: int = 0

    @field_validator("snippet")
    @classmethod
    def _snippet_is_plain_text(cls, value: str | None) -> str | None:
        # Shown verbatim in lists; also repairs snippets stored with markup.
        return clean_snippet(value)


class RawMessage(EmailModel):
    provider_message_id: str
    message_id: str | None = None
    raw_headers: dict[str, str] = Field(default_factory=dict)
    text_body: str | None = None
    html_body: str | None = None
    attachments: list[AttachmentDescriptor] = Field(default_factory=list)
    flags: dict[str, bool] = Field(default_factory=dict)
    folders: list[str] = Field(default_factory=list)
    labels: list[str] = Field(default_factory=list)
    provider_metadata: dict[str, Any] = Field(default_factory=dict)


def folder_name_of(raw: RawMessage) -> str | None:
    """The message's folder by NAME: the driver-resolved display name when the provider
    reports folders by id (Graph's parentFolderId), else the first folder."""
    name = raw.provider_metadata.get("folder_name")
    if isinstance(name, str) and name:
        return name
    return raw.folders[0] if raw.folders else None


def match_folder(requested: str, folders: Iterable[str]) -> list[str]:
    """The listed folder(s) ``requested`` names. An exact name or path wins (any case);
    otherwise a bare name matches each nested folder of that name ("IP" -> "Inbox/IP").
    One result resolves it, several are ambiguous, none means no such folder."""
    wanted = requested.strip().strip("/").lower()
    listed = [folder for folder in folders if isinstance(folder, str)]
    for folder in listed:
        if folder.lower() == wanted:
            return [folder]
    return [folder for folder in listed if "/" in folder and folder.rsplit("/", 1)[1].lower() == wanted]


class OutboundAttachment(EmailModel):
    filename: str
    mime_type: str
    content: bytes


class OutboundMessage(EmailModel):
    to: list[str] = Field(default_factory=list)
    cc: list[str] = Field(default_factory=list)
    bcc: list[str] = Field(default_factory=list)
    subject: str
    text_body: str | None = None
    html_body: str | None = None
    in_reply_to: str | None = None
    references: list[str] = Field(default_factory=list)
    attachments: list[OutboundAttachment] = Field(default_factory=list)


class FolderNode(EmailModel):
    """Hierarchical folder/label node (WS1, US-UMT-F01).

    Drivers MAY implement ``list_folder_tree`` to return these with real
    ``unread``/``total`` counts; ``None`` means the provider can't report a count.
    """

    id: str
    name: str
    parent_id: str | None = None
    unread: int | None = None
    total: int | None = None
    children: list[FolderNode] = Field(default_factory=list)


class EmailWatchEvent(EmailModel):
    event_type: str
    mailbox_id: str
    provider_message_id: str | None = None
    message_id: str | None = None
    occurred_at: datetime = Field(default_factory=utc_now)
    payload: dict[str, Any] = Field(default_factory=dict)


class MailPollResult(EmailModel):
    """Outcome of a single supervisor-driven poll (WS-MW Component 1).

    ``poll`` historically smuggled the next cursor inside ``event.payload`` and
    kept it in driver-local memory. ``poll_changes`` returns it explicitly so the
    MailWatchSupervisor — not the driver — owns the durable cursor.
    """

    events: list[EmailWatchEvent] = Field(default_factory=list)
    # Opaque per-provider resume token (Graph deltaLink, IMAP UID, Gmail historyId)
    # to pass back as ``since_state`` next poll. ``None`` ⇒ leave the cursor unchanged.
    cursor: str | None = None
    # False ⇒ the provider has more pages buffered; poll again immediately rather
    # than waiting out the interval.
    fully_drained: bool = True


class SubscriptionHandle(EmailModel):
    """A provider-side push subscription the supervisor must renew/tear down."""

    id: str
    expires_at: datetime | None = None
    # Echoed back in notifications so the webhook route can authenticate them.
    client_state: str | None = None
    provider_metadata: dict[str, Any] = Field(default_factory=dict)


class WebhookParseResult(EmailModel):
    """Normalized result of handing a raw webhook request to a driver.

    Exactly one shape applies: a ``validation_token`` (the provider's
    subscription handshake, echoed verbatim as ``text/plain``) OR a set of
    changed ids / a ``cursor`` the supervisor feeds back into ``poll_changes``.
    """

    validation_token: str | None = None
    subscription_id: str | None = None
    changed_message_ids: list[str] = Field(default_factory=list)
    cursor: str | None = None
    # False ⇒ signature/clientState check failed; the route should 401/403.
    verified: bool = True


# Payload keys under which pre-WS-MW drivers stash their next resume cursor on the
# last event of a legacy ``poll`` (Graph: ``delta_link``; Gmail: ``history_id``).
_LEGACY_CURSOR_KEYS = ("delta_link", "cursor", "history_id", "historyId")


def recover_watch_cursor(
    events: list[EmailWatchEvent], fallback: str | None
) -> str | None:
    """Best-effort next cursor from legacy ``poll`` events.

    Lets the default ``poll_changes`` advance durably even for drivers that
    haven't been migrated to report an authoritative cursor; falls back to the
    prior cursor when no event carries one.
    """
    for event in reversed(events):
        payload = event.payload or {}
        for key in _LEGACY_CURSOR_KEYS:
            value = payload.get(key)
            if isinstance(value, str) and value:
                return value
    return fallback


class EmailDriverError(Exception):
    pass


class AuthenticationError(EmailDriverError):
    pass


class AuthorizationError(EmailDriverError):
    pass


class EmailNotFoundError(EmailDriverError):
    pass


class RateLimitError(EmailDriverError):
    def __init__(self, message: str, retry_after: int | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class EmailConnectionError(EmailDriverError):
    pass


class ProviderError(EmailDriverError):
    pass


class QuotaExceededError(EmailDriverError):
    pass


class CursorExpiredError(EmailDriverError):
    """The stored change-feed cursor is too old for the provider to resume from.

    Providers keep their change history for a limited time (Gmail's ``historyId``
    about a week, a Graph delta token some days): a server that was off longer gets
    this instead of the changes. The driver has dropped its own copy of the cursor by
    the time it raises, so a poll with no cursor starts a fresh feed; the mail watch
    then catches up from the inbox listing (``MailWatchSupervisor``).
    """


class ProtectedFolderError(EmailDriverError):
    """A folder the provider (or the app) relies on — Inbox, Sent, Trash… — that the user
    may not rename or delete, or a new folder name that would collide with one."""


class FolderExistsError(EmailDriverError):
    """A folder by that name already exists where the new or renamed one would go."""


# Top-level folder names every provider reserves, lower-cased. Drivers also know their own
# system folders precisely (special-use flags, Gmail system labels, Graph well-known ids);
# this is the shared floor the API checks before calling any driver.
SYSTEM_FOLDER_NAMES: frozenset[str] = frozenset(
    {
        "inbox", "sent", "sent items", "sent mail", "sent messages", "drafts", "trash",
        "deleted", "deleted items", "deleted messages", "junk", "junk email", "junk e-mail",
        "spam", "archive", "outbox", "all mail", "starred", "important",
        # Gmail's system label ids, which its folder tree lists by name.
        "draft", "unread", "chat",
    }
)


def is_system_folder_path(path: str) -> bool:
    """Whether a folder path ("Inbox", "Projects/2026") names a provider system folder.

    Only the top level counts ("Projects/Archive" is the user's own), plus Gmail's
    ``[Gmail]``/``[Google Mail]`` IMAP namespace and ``CATEGORY_*`` labels, which hold
    nothing but system folders.
    """
    text = (path or "").strip().strip("/")
    lowered = text.lower()
    if lowered.startswith(("[gmail]", "[google mail]", "category_")):
        return True
    return "/" not in text and lowered in SYSTEM_FOLDER_NAMES


@runtime_checkable
class EmailDriver(Protocol):
    def connect(self, credentials: CredentialBundle) -> None: ...

    def disconnect(self) -> None: ...

    def is_connected(self) -> bool: ...

    def reconnect(self) -> None: ...

    def list_mailboxes(self) -> list[MailboxDescriptor]: ...

    def get_mailbox(self, mailbox_id: str) -> MailboxDescriptor: ...

    def list_messages(
        self,
        mailbox_id: str,
        folder: str | None = None,
        page_cursor: str | None = None,
        page_size: int = 50,
        sort: str = "date_desc",
    ) -> list[MessageListItem]: ...

    def get_message(self, mailbox_id: str, provider_message_id: str) -> RawMessage: ...

    def get_message_body(
        self, mailbox_id: str, provider_message_id: str, format: str = "html"
    ) -> str | None: ...

    def get_message_headers(
        self, mailbox_id: str, provider_message_id: str
    ) -> dict[str, str]: ...

    def search_messages(
        self,
        mailbox_id: str,
        query: str,
        folder: str | None = None,
        page_cursor: str | None = None,
    ) -> list[MessageListItem]: ...

    def list_thread_candidates(
        self,
        mailbox_id: str,
        *,
        provider_conversation_id: str | None = None,
        message_ids: tuple[str, ...] = (),
    ) -> list[RawMessage]:
        """Recover a full thread from the mailserver for thread-completion on open.

        Returns the union of messages sharing ``provider_conversation_id`` and messages
        whose ``Message-ID`` matches any of ``message_ids`` (a thread's references).
        Provider ids here are used only to *gather* the thread — never as a durable key.
        Drivers without ``thread_grouping`` inherit this no-op default (the caller then
        proceeds with just the opened message).
        """
        return []

    def list_attachments(
        self, mailbox_id: str, provider_message_id: str
    ) -> list[AttachmentDescriptor]: ...

    def get_attachment(
        self, mailbox_id: str, provider_message_id: str, attachment_id: str
    ) -> bytes: ...

    def send_message(self, mailbox_id: str, message: OutboundMessage) -> str: ...

    def send_reply(
        self, mailbox_id: str, in_reply_to: str, message: OutboundMessage
    ) -> str: ...

    def create_draft(self, mailbox_id: str, message: OutboundMessage) -> str: ...

    def create_reply(self, mailbox_id: str, in_reply_to: str, message: OutboundMessage) -> str:
        """Create a reply draft. Default fallback: a plain draft whose *message* carries
        In-Reply-To/References (the caller sets them from the original). Drivers with native
        reply support (e.g. Graph ``createReply``, which also quotes the original) override
        this. ``in_reply_to`` is the provider id of the message being replied to."""
        return self.create_draft(mailbox_id, message)

    def create_forward(self, mailbox_id: str, original_message_id: str, message: OutboundMessage) -> str:
        """Create a forward draft. Default fallback: a plain draft (caller sets recipients +
        the prepended body). Drivers with native forward support override this to quote the
        original. ``original_message_id`` is the provider id being forwarded."""
        return self.create_draft(mailbox_id, message)

    def update_draft(
        self, mailbox_id: str, draft_id: str, message: OutboundMessage
    ) -> None: ...

    def delete_draft(self, mailbox_id: str, draft_id: str) -> None: ...

    def send_draft(self, mailbox_id: str, draft_id: str) -> str: ...

    def list_folders(self, mailbox_id: str) -> list[str]: ...

    def list_labels(self, mailbox_id: str) -> list[str]: ...

    # --- T05.C1: folder management. Default bodies raise so providers that don't
    # support it degrade gracefully; the three concrete drivers override them. ---
    def create_folder(self, mailbox_id: str, name: str, parent_id: str | None = None) -> str:
        """Create a folder/label; return its provider id."""
        raise EmailDriverError("driver does not support folder management")

    def delete_folder(self, mailbox_id: str, folder_id: str) -> None:
        raise EmailDriverError("driver does not support folder management")

    def rename_folder(self, mailbox_id: str, folder_id: str, new_name: str) -> str:
        """Rename a folder/label in place: *new_name* is the new leaf name, the folder keeps
        its parent. Returns the folder's id afterwards (a path-addressed provider's id
        changes with the name)."""
        raise EmailDriverError("driver does not support folder management")

    def search_contacts(self, mailbox_id: str, query: str, *, limit: int = 10) -> list[dict[str, str]]:
        """Return ``[{"name", "email"}]`` from the provider's contacts/people API.

        Default: no provider contacts (the contacts service falls back to the
        local header-derived address book). Drivers with ``capabilities.contacts``
        override this (T05.B1).
        """
        return []

    # --- T05.B2: calendar. Default bodies raise; providers with
    # capabilities.calendar override them (integrate, don't reimplement). ---
    def get_free_busy(
        self, mailbox_id: str, schedules: list[str], start: datetime, end: datetime
    ) -> list[dict[str, Any]]:
        """Return per-schedule availability between *start* and *end*."""
        raise EmailDriverError("driver does not support calendar")

    def respond_to_invite(
        self, mailbox_id: str, event_id: str, response: str, *, comment: str | None = None
    ) -> None:
        """RSVP to a calendar event. *response* is accept/tentative/decline."""
        raise EmailDriverError("driver does not support calendar")

    def set_flags(
        self, mailbox_id: str, provider_message_id: str, flags: dict[str, bool]
    ) -> None: ...

    def get_flags(self, mailbox_id: str, provider_message_id: str) -> dict[str, bool]: ...

    def move_message(
        self, mailbox_id: str, provider_message_id: str, target_folder: str
    ) -> str | None: ...

    def archive_message(self, mailbox_id: str, provider_message_id: str) -> str | None: ...

    def delete_message(
        self, mailbox_id: str, provider_message_id: str, permanent: bool = False
    ) -> str | None: ...

    def add_labels(
        self, mailbox_id: str, provider_message_id: str, labels: list[str]
    ) -> None: ...

    def remove_labels(
        self, mailbox_id: str, provider_message_id: str, labels: list[str]
    ) -> None: ...

    def watch(
        self,
        mailbox_id: str,
        callback: Callable[[EmailWatchEvent], None],
    ) -> str: ...

    def poll(self, mailbox_id: str, since_state: str | None = None) -> list[EmailWatchEvent]: ...

    def stop_watch(self, mailbox_id: str) -> None: ...

    def get_capabilities(self) -> DriverCapabilities: ...

    # --- WS-MW Component 1: supervisor-owned ingest seam ---
    # Concrete drivers subclass this Protocol, so these default bodies are
    # inherited: every driver gets a working ``poll_changes`` (wrapping the
    # legacy ``poll``) for free, and the webhook methods raise until a provider
    # whose ``watch_mode == "webhook"`` overrides them.

    def poll_changes(self, mailbox_id: str, since_state: str | None = None) -> MailPollResult:
        """Cursor-explicit poll for the MailWatchSupervisor.

        Unlike ``poll`` (which keeps the resume cursor in driver-local memory),
        this returns the next cursor in ``MailPollResult.cursor`` so the
        supervisor can persist it and survive a restart. The default wraps
        ``poll`` and recovers the cursor the legacy drivers stash in event
        payloads; delta/history drivers override for an authoritative cursor.
        """
        events = self.poll(mailbox_id, since_state)
        return MailPollResult(events=events, cursor=recover_watch_cursor(events, since_state))

    def create_subscription(
        self, mailbox_id: str, notification_url: str, *, client_state: str
    ) -> SubscriptionHandle:
        """Create a provider push subscription (``webhook_subscriptions`` only)."""
        raise NotImplementedError("driver does not support push subscriptions")

    def renew_subscription(self, mailbox_id: str, handle: SubscriptionHandle) -> SubscriptionHandle:
        raise NotImplementedError("driver does not support push subscriptions")

    def delete_subscription(self, mailbox_id: str, handle: SubscriptionHandle) -> None:
        raise NotImplementedError("driver does not support push subscriptions")

    def parse_webhook(self, headers: dict[str, str], body: bytes) -> WebhookParseResult:
        """Authenticate + normalize a raw webhook request (``watch_mode == "webhook"``)."""
        raise NotImplementedError("driver does not support webhooks")


@runtime_checkable
class AsyncEmailDriver(Protocol):
    async def connect(self, credentials: CredentialBundle) -> None: ...

    async def disconnect(self) -> None: ...

    def is_connected(self) -> bool: ...

    async def reconnect(self) -> None: ...

    async def list_mailboxes(self) -> list[MailboxDescriptor]: ...

    async def get_mailbox(self, mailbox_id: str) -> MailboxDescriptor: ...

    async def list_messages(
        self,
        mailbox_id: str,
        folder: str | None = None,
        page_cursor: str | None = None,
        page_size: int = 50,
        sort: str = "date_desc",
    ) -> list[MessageListItem]: ...

    async def get_message(self, mailbox_id: str, provider_message_id: str) -> RawMessage: ...

    async def get_message_body(
        self, mailbox_id: str, provider_message_id: str, format: str = "html"
    ) -> str | None: ...

    async def get_message_headers(
        self, mailbox_id: str, provider_message_id: str
    ) -> dict[str, str]: ...

    async def search_messages(
        self,
        mailbox_id: str,
        query: str,
        folder: str | None = None,
        page_cursor: str | None = None,
    ) -> list[MessageListItem]: ...

    async def list_thread_candidates(
        self,
        mailbox_id: str,
        *,
        provider_conversation_id: str | None = None,
        message_ids: tuple[str, ...] = (),
    ) -> list[RawMessage]:
        """Async counterpart of EmailDriver.list_thread_candidates (see there)."""
        return []

    async def list_attachments(
        self, mailbox_id: str, provider_message_id: str
    ) -> list[AttachmentDescriptor]: ...

    async def get_attachment(
        self, mailbox_id: str, provider_message_id: str, attachment_id: str
    ) -> bytes: ...

    async def send_message(self, mailbox_id: str, message: OutboundMessage) -> str: ...

    async def send_reply(
        self, mailbox_id: str, in_reply_to: str, message: OutboundMessage
    ) -> str: ...

    async def create_draft(self, mailbox_id: str, message: OutboundMessage) -> str: ...

    async def create_reply(
        self, mailbox_id: str, in_reply_to: str, message: OutboundMessage
    ) -> str: ...

    async def create_forward(
        self, mailbox_id: str, original_message_id: str, message: OutboundMessage
    ) -> str: ...

    async def update_draft(
        self, mailbox_id: str, draft_id: str, message: OutboundMessage
    ) -> None: ...

    async def delete_draft(self, mailbox_id: str, draft_id: str) -> None: ...

    async def send_draft(self, mailbox_id: str, draft_id: str) -> str: ...

    async def list_folders(self, mailbox_id: str) -> list[str]: ...

    async def list_labels(self, mailbox_id: str) -> list[str]: ...

    async def create_folder(
        self, mailbox_id: str, name: str, parent_id: str | None = None
    ) -> str: ...

    async def delete_folder(self, mailbox_id: str, folder_id: str) -> None: ...

    async def rename_folder(self, mailbox_id: str, folder_id: str, new_name: str) -> str: ...

    async def search_contacts(
        self, mailbox_id: str, query: str, *, limit: int = 10
    ) -> list[dict[str, str]]: ...

    async def get_free_busy(
        self, mailbox_id: str, schedules: list[str], start: datetime, end: datetime
    ) -> list[dict[str, Any]]: ...

    async def respond_to_invite(
        self, mailbox_id: str, event_id: str, response: str, *, comment: str | None = None
    ) -> None: ...

    async def set_flags(
        self, mailbox_id: str, provider_message_id: str, flags: dict[str, bool]
    ) -> None: ...

    async def get_flags(self, mailbox_id: str, provider_message_id: str) -> dict[str, bool]: ...

    async def move_message(
        self, mailbox_id: str, provider_message_id: str, target_folder: str
    ) -> str | None: ...

    async def archive_message(self, mailbox_id: str, provider_message_id: str) -> str | None: ...

    async def delete_message(
        self, mailbox_id: str, provider_message_id: str, permanent: bool = False
    ) -> str | None: ...

    async def add_labels(
        self, mailbox_id: str, provider_message_id: str, labels: list[str]
    ) -> None: ...

    async def remove_labels(
        self, mailbox_id: str, provider_message_id: str, labels: list[str]
    ) -> None: ...

    async def watch(
        self,
        mailbox_id: str,
        callback: Callable[[EmailWatchEvent], None] | Callable[[EmailWatchEvent], Awaitable[None]],
    ) -> str: ...

    async def poll(self, mailbox_id: str, since_state: str | None = None) -> list[EmailWatchEvent]: ...

    async def stop_watch(self, mailbox_id: str) -> None: ...

    def get_capabilities(self) -> DriverCapabilities: ...

    # --- WS-MW Component 1: supervisor-owned ingest seam ---

    async def poll_changes(
        self, mailbox_id: str, since_state: str | None = None
    ) -> MailPollResult:
        """Async counterpart of EmailDriver.poll_changes (see there)."""
        events = await self.poll(mailbox_id, since_state)
        return MailPollResult(events=events, cursor=recover_watch_cursor(events, since_state))

    async def create_subscription(
        self, mailbox_id: str, notification_url: str, *, client_state: str
    ) -> SubscriptionHandle:
        raise NotImplementedError("driver does not support push subscriptions")

    async def renew_subscription(
        self, mailbox_id: str, handle: SubscriptionHandle
    ) -> SubscriptionHandle:
        raise NotImplementedError("driver does not support push subscriptions")

    async def delete_subscription(self, mailbox_id: str, handle: SubscriptionHandle) -> None:
        raise NotImplementedError("driver does not support push subscriptions")

    async def parse_webhook(
        self, headers: dict[str, str], body: bytes
    ) -> WebhookParseResult:
        raise NotImplementedError("driver does not support webhooks")


class ThreadedAsyncCredentialProvider:
    def __init__(self, provider: CredentialProvider) -> None:
        self._provider = provider

    @property
    def sync_provider(self) -> CredentialProvider:
        return self._provider

    async def get_credentials(self, mailbox_id: str) -> CredentialBundle:
        return await asyncio.to_thread(self._provider.get_credentials, mailbox_id)


class ThreadedAsyncEmailDriver:
    def __init__(self, driver: EmailDriver) -> None:
        self._driver = driver

    @property
    def sync_driver(self) -> EmailDriver:
        return self._driver

    def is_connected(self) -> bool:
        return self._driver.is_connected()

    def get_capabilities(self) -> DriverCapabilities:
        return self._driver.get_capabilities()

    def __getattr__(self, name: str) -> Any:
        attribute = getattr(self._driver, name)
        if not callable(attribute):
            return attribute

        # A driver whose calls share connection state (IMAP's selected folder) exposes a
        # ``serial_lock``; hold it across the call so worker threads never interleave.
        lock = getattr(self._driver, "serial_lock", None)
        if lock is None:

            async def invoke(*args: Any, **kwargs: Any) -> Any:
                return await asyncio.to_thread(attribute, *args, **kwargs)

            return invoke

        def locked(*args: Any, **kwargs: Any) -> Any:
            with lock:
                return attribute(*args, **kwargs)

        async def invoke_locked(*args: Any, **kwargs: Any) -> Any:
            return await asyncio.to_thread(locked, *args, **kwargs)

        return invoke_locked


def ensure_async_email_driver(driver: EmailDriver | AsyncEmailDriver) -> AsyncEmailDriver:
    candidate = getattr(driver, "get_message", None)
    if candidate is not None and inspect.iscoroutinefunction(candidate):
        return cast(AsyncEmailDriver, driver)
    return ThreadedAsyncEmailDriver(cast(EmailDriver, driver))


def ensure_async_credential_provider(
    provider: CredentialProvider | AsyncCredentialProvider,
) -> AsyncCredentialProvider:
    candidate = getattr(provider, "get_credentials", None)
    if candidate is not None and inspect.iscoroutinefunction(candidate):
        return cast(AsyncCredentialProvider, provider)
    return ThreadedAsyncCredentialProvider(cast(CredentialProvider, provider))

"""Gmail API email driver implementation."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Awaitable
from email.utils import make_msgid
from typing import Any, Callable

from pydantic import Field

from automailic.drivers.common import build_mime_message, parse_from_header, serialize_message
from automailic.drivers.gmail_auth import CredentialWriteback, GmailTokenSource
from automailic.drivers.rest import AsyncHttpClient, HttpResponse, HttpxAsyncClient, parse_retry_after
from automailic.email import (
    AttachmentDescriptor,
    AuthenticationError,
    AuthorizationError,
    CredentialBundle,
    CredentialProvider,
    CursorExpiredError,
    DriverCapabilities,
    EmailConnectionError,
    EmailDriver,
    EmailModel,
    EmailNotFoundError,
    EmailWatchEvent,
    FolderExistsError,
    MailboxDescriptor,
    MailPollResult,
    MessageListItem,
    OutboundMessage,
    ProtectedFolderError,
    ProviderError,
    QuotaExceededError,
    RateLimitError,
    RawMessage,
    SubscriptionHandle,
    WebhookParseResult,
    utc_now,
)



#: history.list pages walked per poll before handing back a partial cursor.
_HISTORY_MAX_PAGES = 20


def _max_history_id(a: str | None, b: str | None) -> str | None:
    """The larger of two Gmail historyIds (numeric strings); ignores empties."""
    values = [v for v in (a, b) if v]
    if not values:
        return None
    try:
        return max(values, key=int)
    except ValueError:
        return values[-1]

class GmailApiDriverConfig(EmailModel):
    mailbox_id: str
    email_address: str | None = None
    user_id: str = "me"
    # OAuth client id the delegated refresh token was issued for — a non-secret
    # connection setting (the client secret and tokens live in the credential
    # bundle, never here). Merged into the token source so a stored refresh token
    # can be exchanged without re-collecting the client id.
    client_id: str | None = None
    base_url: str = "https://gmail.googleapis.com/gmail/v1/users/me"
    inbox_label: str = "INBOX"
    max_retries: int = 1
    retry_delay_seconds: float = 1.0
    timeout_seconds: float = 30.0
    watch_poll_interval_seconds: float = 30.0
    provider_metadata: dict[str, Any] = Field(default_factory=dict)


class GmailApiDriver(EmailDriver):
    def __init__(
        self,
        config: GmailApiDriverConfig,
        *,
        http_client: AsyncHttpClient | None = None,
        credential_provider: CredentialProvider | None = None,
        credential_writeback: CredentialWriteback | None = None,
        sleep_func: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        self._config = config
        self._http_client = http_client or HttpxAsyncClient(config.timeout_seconds)
        self._credential_provider = credential_provider
        self._credential_writeback = credential_writeback
        self._sleep = sleep_func or asyncio.sleep
        self._credentials: CredentialBundle | None = None
        self._token_source: GmailTokenSource | None = None
        self._connected = False
        self._draft_message_ids: dict[str, str] = {}
        self._history_state: dict[str, str] = {}
        self._watch_enabled: set[str] = set()
        self._watch_tasks: dict[str, asyncio.Task[None]] = {}
        self._watch_stop_events: dict[str, asyncio.Event] = {}
        # Label name -> label id. The folder tree, rules and agent tools name Gmail
        # labels by *name* ("Receipts", "Projects/2026"), but every labelIds /
        # addLabelIds / removeLabelIds parameter takes the label *id* ("Label_123").
        # System labels happen to share name and id ("INBOX"), user labels do not.
        # Filled lazily from GET /labels and refreshed when a value is not found.
        self._label_ids_by_name: dict[str, str] | None = None

    async def connect(self, credentials: CredentialBundle) -> None:
        self._credentials = credentials
        self._token_source = self._build_token_source(credentials)
        await self.health_check()
        self._connected = True

    def _build_token_source(self, credentials: CredentialBundle) -> GmailTokenSource:
        # The OAuth client id is a non-secret connection setting; the secret and any
        # tokens come from the credential bundle. Merge them so the delegated refresh
        # flow sees a complete client. For a service-account (domain-wide delegation)
        # bundle, default the impersonation subject to this mailbox's address when the
        # bundle does not pin one explicitly.
        values = dict(credentials.values)
        is_service_account = bool(values.get("service_account")) or bool(
            values.get("client_email") and values.get("private_key")
        )
        # The OAuth client id is a non-secret connection setting; surface it to the
        # delegated refresh flow whether the bundle nests a "delegated" group or is
        # flat (the shape the secure-input setup flow produces).
        if self._config.client_id and not is_service_account:
            group = values.get("delegated")
            if isinstance(group, dict):
                values["delegated"] = {"client_id": self._config.client_id, **group}
            else:
                values.setdefault("client_id", self._config.client_id)
        # Default the service-account impersonation subject to this mailbox's
        # address (flat or nested) when the bundle does not pin one explicitly.
        if self._config.email_address:
            group = values.get("service_account")
            if isinstance(group, dict) and not group.get("subject"):
                values["service_account"] = {**group, "subject": self._config.email_address}
            elif values.get("client_email") and values.get("private_key") and not values.get("subject"):
                values.setdefault("subject", self._config.email_address)
        return GmailTokenSource(
            values,
            http_client=self._http_client,
            writeback=self._credential_writeback,
        )

    async def disconnect(self) -> None:
        self._connected = False

    def is_connected(self) -> bool:
        return self._connected and self._credentials is not None

    async def reconnect(self) -> None:
        if self._credentials is None:
            raise EmailConnectionError("cannot reconnect before connect")
        await self.connect(self._credentials)

    async def list_mailboxes(self) -> list[MailboxDescriptor]:
        profile = await self._request_json("GET", "/profile")
        return [self._mailbox_from_profile(profile)]

    async def get_mailbox(self, mailbox_id: str) -> MailboxDescriptor:
        if mailbox_id != self._config.mailbox_id:
            raise EmailNotFoundError(f"unknown mailbox {mailbox_id!r}")
        profile = await self._request_json("GET", "/profile")
        return self._mailbox_from_profile(profile)

    async def list_messages(
        self,
        mailbox_id: str,
        folder: str | None = None,
        page_cursor: str | None = None,
        page_size: int = 50,
        sort: str = "date_desc",
    ) -> list[MessageListItem]:
        self._ensure_mailbox(mailbox_id)
        payload = await self._request_json(
            "GET",
            "/messages",
            params={
                "labelIds": await self._resolve_label_id(folder or self._config.inbox_label),
                "maxResults": page_size,
                "pageToken": page_cursor,
            },
        )
        items: list[MessageListItem] = []
        for item in payload.get("messages", []):
            message = await self._request_json(
                "GET",
                f"/messages/{item['id']}",
                params={"format": "metadata", "metadataHeaders": "*"},
            )
            items.append(self._message_list_item_from_gmail(message))
        return items

    async def get_message(self, mailbox_id: str, provider_message_id: str) -> RawMessage:
        self._ensure_mailbox(mailbox_id)
        payload = await self._request_json("GET", f"/messages/{provider_message_id}", params={"format": "full"})
        return self._raw_message_from_gmail(payload)

    async def get_message_body(
        self, mailbox_id: str, provider_message_id: str, format: str = "html"
    ) -> str | None:
        message = await self.get_message(mailbox_id, provider_message_id)
        if format == "text":
            return message.text_body
        return message.html_body or message.text_body

    async def get_message_headers(
        self, mailbox_id: str, provider_message_id: str
    ) -> dict[str, str]:
        return (await self.get_message(mailbox_id, provider_message_id)).raw_headers

    async def search_messages(
        self,
        mailbox_id: str,
        query: str,
        folder: str | None = None,
        page_cursor: str | None = None,
    ) -> list[MessageListItem]:
        items, _, _ = await self.search_messages_page(mailbox_id, query, folder=folder, page_cursor=page_cursor)
        return items

    async def search_messages_page(
        self,
        mailbox_id: str,
        query: str,
        folder: str | None = None,
        page_cursor: str | None = None,
        page_size: int = 100,
    ) -> tuple[list[MessageListItem], str | None, int | None]:
        """One page of Gmail search (Gmail's own query syntax) in ``folder``'s label:
        ``(rows, next_page_token, None)`` — Gmail only estimates the match count."""
        self._ensure_mailbox(mailbox_id)
        payload = await self._request_json(
            "GET",
            "/messages",
            params={
                "q": query,
                "labelIds": await self._resolve_label_id(folder) if folder else None,
                "maxResults": max(1, min(int(page_size), 500)),
                "pageToken": page_cursor,
            },
        )
        items: list[MessageListItem] = []
        for item in payload.get("messages", []):
            message = await self._request_json(
                "GET",
                f"/messages/{item['id']}",
                params={"format": "metadata", "metadataHeaders": "*"},
            )
            items.append(self._message_list_item_from_gmail(message))
        return items, payload.get("nextPageToken") or None, None

    async def list_attachments(
        self, mailbox_id: str, provider_message_id: str
    ) -> list[AttachmentDescriptor]:
        return (await self.get_message(mailbox_id, provider_message_id)).attachments

    async def get_attachment(
        self, mailbox_id: str, provider_message_id: str, attachment_id: str
    ) -> bytes:
        self._ensure_mailbox(mailbox_id)
        payload = await self._request_json(
            "GET",
            f"/messages/{provider_message_id}/attachments/{attachment_id}",
        )
        data = payload.get("data")
        if not data:
            raise EmailNotFoundError(f"attachment {attachment_id!r} not found")
        return _urlsafe_b64decode(data)

    async def send_message(self, mailbox_id: str, message: OutboundMessage) -> str:
        self._ensure_mailbox(mailbox_id)
        message_id = make_msgid()
        raw = self._build_gmail_raw(message, message_id=message_id)
        await self._request_json("POST", "/messages/send", json_body={"raw": raw})
        return message_id

    async def send_reply(
        self, mailbox_id: str, in_reply_to: str, message: OutboundMessage
    ) -> str:
        parent = await self.get_message(mailbox_id, in_reply_to)
        subject = message.subject if message.subject.lower().startswith("re:") else f"Re: {message.subject}"
        reply = message.model_copy(
            update={
                "subject": subject,
                "in_reply_to": parent.message_id or message.in_reply_to,
                "references": [*filter(None, parent.raw_headers.get("References", "").split()), *( [parent.message_id] if parent.message_id else [])],
            }
        )
        return await self.send_message(mailbox_id, reply)

    async def create_draft(self, mailbox_id: str, message: OutboundMessage) -> str:
        self._ensure_mailbox(mailbox_id)
        message_id = make_msgid()
        raw = self._build_gmail_raw(message, message_id=message_id)
        payload = await self._request_json("POST", "/drafts", json_body={"message": {"raw": raw}})
        draft_id = payload["id"]
        self._draft_message_ids[draft_id] = message_id
        return draft_id

    async def update_draft(
        self, mailbox_id: str, draft_id: str, message: OutboundMessage
    ) -> None:
        self._ensure_mailbox(mailbox_id)
        message_id = self._draft_message_ids.get(draft_id, make_msgid())
        self._draft_message_ids[draft_id] = message_id
        raw = self._build_gmail_raw(message, message_id=message_id)
        await self._request_json("PUT", f"/drafts/{draft_id}", json_body={"id": draft_id, "message": {"raw": raw}})

    async def delete_draft(self, mailbox_id: str, draft_id: str) -> None:
        self._ensure_mailbox(mailbox_id)
        await self._request_json("DELETE", f"/drafts/{draft_id}")
        self._draft_message_ids.pop(draft_id, None)

    async def send_draft(self, mailbox_id: str, draft_id: str) -> str:
        self._ensure_mailbox(mailbox_id)
        message_id = self._draft_message_ids.get(draft_id, make_msgid())
        await self._request_json("POST", f"/drafts/{draft_id}/send")
        return message_id

    async def list_folders(self, mailbox_id: str) -> list[str]:
        return await self.list_labels(mailbox_id)

    async def list_labels(self, mailbox_id: str) -> list[str]:
        self._ensure_mailbox(mailbox_id)
        labels = await self._refresh_labels()
        return list(labels)

    async def create_folder(self, mailbox_id: str, name: str, parent_id: str | None = None) -> str:
        # Gmail has labels, not folders. Nesting is by "Parent/Child" naming, so a
        # parent (a label id, or a name as the folder tree gives it) is resolved to its
        # name and prefixed.
        self._ensure_mailbox(mailbox_id)
        full_name = name
        if parent_id:
            parent = self._find_label(await self._all_labels(), parent_id)
            full_name = f"{parent['name']}/{name}"
        payload = await self._request_json("POST", "/labels", json_body={"name": full_name})
        self._label_ids_by_name = None
        return payload["id"]

    async def delete_folder(self, mailbox_id: str, folder_id: str) -> None:
        """Delete a user label and its nested labels. Gmail only takes the label off its
        messages: they stay in All Mail and under any other labels they carry."""
        self._ensure_mailbox(mailbox_id)
        labels = await self._all_labels()
        label = self._find_label(labels, folder_id, user_only="deleted")
        prefix = f"{label['name']}/"
        nested = [item for item in labels if str(item.get("name") or "").startswith(prefix)]
        for item in [*nested, label]:
            await self._request_json("DELETE", f"/labels/{item['id']}")
        self._label_ids_by_name = None

    async def rename_folder(self, mailbox_id: str, folder_id: str, new_name: str) -> str:
        """Rename a user label in place (*new_name* is the new leaf; the label keeps its
        parent) and carry its nested labels along, as Gmail's own UI does. Returns the new
        full name: the folder tree names Gmail labels by name."""
        self._ensure_mailbox(mailbox_id)
        labels = await self._all_labels()
        label = self._find_label(labels, folder_id, user_only="renamed")
        old_name = str(label["name"])
        parent = old_name.rsplit("/", 1)[0] if "/" in old_name else None
        renamed = f"{parent}/{new_name}" if parent else new_name
        if renamed == old_name:
            return old_name
        if any(
            str(item.get("name") or "").casefold() == renamed.casefold() and item["id"] != label["id"]
            for item in labels
        ):
            raise FolderExistsError(f"label {renamed!r} already exists")
        nested = [item for item in labels if str(item.get("name") or "").startswith(f"{old_name}/")]
        await self._request_json("PATCH", f"/labels/{label['id']}", json_body={"name": renamed})
        for item in nested:
            moved = renamed + str(item["name"])[len(old_name):]
            await self._request_json("PATCH", f"/labels/{item['id']}", json_body={"name": moved})
        self._label_ids_by_name = None
        return renamed

    async def _all_labels(self) -> list[dict[str, Any]]:
        payload = await self._request_json("GET", "/labels")
        return [item for item in payload.get("labels", []) if item.get("id")]

    @staticmethod
    def _find_label(labels: list[dict[str, Any]], value: str, *, user_only: str | None = None) -> dict[str, Any]:
        """The label *value* names, by id or by name (Gmail names are unique ignoring case).
        With *user_only* (the verb, "renamed"/"deleted"), refuse Gmail's system labels."""
        folded = value.casefold()
        label = next((item for item in labels if item["id"] == value), None) or next(
            (item for item in labels if str(item.get("name") or "").casefold() == folded), None
        )
        if label is None:
            raise EmailNotFoundError(f"unknown label {value!r}")
        if user_only and label.get("type") == "system":
            raise ProtectedFolderError(f"{label.get('name') or value!r} is a Gmail system label and cannot be {user_only}")
        return label

    async def set_flags(
        self, mailbox_id: str, provider_message_id: str, flags: dict[str, bool]
    ) -> None:
        add_labels: list[str] = []
        remove_labels: list[str] = []
        if "read" in flags:
            if flags["read"]:
                remove_labels.append("UNREAD")
            else:
                add_labels.append("UNREAD")
        if "starred" in flags:
            if flags["starred"]:
                add_labels.append("STARRED")
            else:
                remove_labels.append("STARRED")
        await self._modify_labels(provider_message_id, add_labels=add_labels, remove_labels=remove_labels)

    async def get_flags(self, mailbox_id: str, provider_message_id: str) -> dict[str, bool]:
        self._ensure_mailbox(mailbox_id)
        payload = await self._request_json("GET", f"/messages/{provider_message_id}", params={"format": "metadata"})
        label_ids = set(payload.get("labelIds") or [])
        return {
            "read": "UNREAD" not in label_ids,
            "starred": "STARRED" in label_ids,
        }

    async def move_message(
        self, mailbox_id: str, provider_message_id: str, target_folder: str
    ) -> str | None:
        self._ensure_mailbox(mailbox_id)
        target_id = await self._resolve_label_id(target_folder)
        payload = await self._request_json("GET", f"/messages/{provider_message_id}", params={"format": "metadata"})
        existing = set(payload.get("labelIds") or [])
        remove_labels = [label for label in existing if label in {"INBOX", "TRASH", "SPAM", "SENT", "DRAFT"} and label != target_id]
        await self._modify_labels(provider_message_id, add_labels=[target_id], remove_labels=remove_labels)
        return provider_message_id  # a Gmail message keeps its id when its labels change

    async def archive_message(self, mailbox_id: str, provider_message_id: str) -> str | None:
        self._ensure_mailbox(mailbox_id)
        await self._modify_labels(provider_message_id, add_labels=[], remove_labels=["INBOX"])
        return provider_message_id

    async def delete_message(
        self, mailbox_id: str, provider_message_id: str, permanent: bool = False
    ) -> str | None:
        self._ensure_mailbox(mailbox_id)
        if permanent:
            await self._request_json("DELETE", f"/messages/{provider_message_id}")
            return None
        await self._request_json("POST", f"/messages/{provider_message_id}/trash")
        return provider_message_id

    async def add_labels(
        self, mailbox_id: str, provider_message_id: str, labels: list[str]
    ) -> None:
        await self._modify_labels(provider_message_id, add_labels=await self._resolve_label_ids(labels), remove_labels=[])

    async def remove_labels(
        self, mailbox_id: str, provider_message_id: str, labels: list[str]
    ) -> None:
        await self._modify_labels(provider_message_id, add_labels=[], remove_labels=await self._resolve_label_ids(labels))

    async def watch(
        self,
        mailbox_id: str,
        callback: Callable[[EmailWatchEvent], None] | Callable[[EmailWatchEvent], Awaitable[None]],
    ) -> str:
        self._ensure_mailbox(mailbox_id)
        await self.stop_watch(mailbox_id)
        payload = await self._request_json(
            "POST",
            "/watch",
            json_body={"labelIds": [self._config.inbox_label], "topicName": "projects/example/topics/automailic"},
        )
        self._history_state[mailbox_id] = str(payload.get("historyId") or "")
        self._watch_enabled.add(mailbox_id)
        stop_event = asyncio.Event()
        self._watch_stop_events[mailbox_id] = stop_event

        async def runner() -> None:
            state = self._history_state.get(mailbox_id)
            while not await _interval_elapsed(stop_event, self._config.watch_poll_interval_seconds):
                events = await self.poll(mailbox_id, state)
                state = self._history_state.get(mailbox_id, state)
                for event in events:
                    result = callback(event)
                    if asyncio.iscoroutine(result):
                        await result

        self._watch_tasks[mailbox_id] = asyncio.ensure_future(runner())
        return f"watch:{mailbox_id}"

    async def poll(self, mailbox_id: str, since_state: str | None = None) -> list[EmailWatchEvent]:
        self._ensure_mailbox(mailbox_id)
        history_id = since_state or self._history_state.get(mailbox_id)
        if history_id is None:
            profile = await self._request_json("GET", "/profile")
            self._history_state[mailbox_id] = str(profile.get("historyId") or "")
            return []
        payload = await self._request_json(
            "GET",
            "/history",
            params={"startHistoryId": history_id, "historyTypes": "messageAdded"},
        )
        next_history_id = str(payload.get("historyId") or history_id)
        self._history_state[mailbox_id] = next_history_id
        events: list[EmailWatchEvent] = []
        for item in payload.get("history", []):
            for added in item.get("messagesAdded", []):
                message = added.get("message") or {}
                full_message = await self.get_message(mailbox_id, message["id"])
                events.append(
                    EmailWatchEvent(
                        event_type="message-received",
                        mailbox_id=mailbox_id,
                        provider_message_id=message["id"],
                        message_id=full_message.message_id,
                        occurred_at=utc_now(),
                        payload={"history_id": next_history_id},
                    )
                )
        return events

    async def poll_changes(self, mailbox_id: str, since_state: str | None = None) -> MailPollResult:
        """Authoritative historyId poll for the MailWatchSupervisor (T01.5).

        Calls ``users.history.list`` starting from ``since_state`` (or the
        cached ``_history_state`` entry) and returns one ``email.received``
        event per newly-added inbox message.  The cursor in the returned
        ``MailPollResult`` is always the response's authoritative ``historyId``
        and never regresses.  When the response includes a ``nextPageToken``
        there are more pages buffered and ``fully_drained`` is set to ``False``
        so the supervisor calls again immediately.

        On the first poll for a mailbox (no stored ``historyId``), the method
        establishes the baseline from the profile without flooding: it stores
        the current ``historyId`` and returns no events, matching the legacy
        ``poll()`` semantics.
        """
        self._ensure_mailbox(mailbox_id)
        history_id = since_state or self._history_state.get(mailbox_id)
        if history_id is None:
            # No baseline yet — establish it from the profile without surfacing
            # historical messages (match legacy poll() baseline semantics).
            profile = await self._request_json("GET", "/profile")
            baseline = str(profile.get("historyId") or "")
            if baseline:
                self._history_state[mailbox_id] = baseline
            return MailPollResult(events=[], cursor=baseline or None, fully_drained=True)

        # Page through every buffered page. The response ``historyId`` is the mailbox's
        # *current* head, so jumping the cursor there after page 1 silently skipped every
        # later page; only a fully drained walk may advance to it. If the page cap is hit,
        # the cursor advances to the last history record actually processed instead and
        # ``fully_drained=False`` makes the supervisor call straight back.
        events: list[EmailWatchEvent] = []
        page_token: str | None = None
        head_cursor = history_id
        last_record_id: str | None = None
        for _page in range(_HISTORY_MAX_PAGES):
            params: dict[str, Any] = {
                "startHistoryId": history_id,
                "historyTypes": "messageAdded",
                "labelId": self._config.inbox_label,
            }
            if page_token:
                params["pageToken"] = page_token
            try:
                payload = await self._request_json("GET", "/history", params=params)
            except EmailNotFoundError as exc:
                # Gmail answers 404 when startHistoryId is older than the history it keeps
                # (about a week): retrying it can never work. Forget it, so the next poll
                # with no cursor starts a fresh baseline.
                self._history_state.pop(mailbox_id, None)
                raise CursorExpiredError(f"Gmail history {history_id} has expired") from exc
            head_cursor = _max_history_id(head_cursor, str(payload.get("historyId") or ""))
            for item in payload.get("history") or []:
                if item.get("id"):
                    last_record_id = _max_history_id(last_record_id, str(item["id"]))
                for added in item.get("messagesAdded") or []:
                    message = added.get("message") or {}
                    msg_id = message.get("id")
                    if not msg_id:
                        continue
                    events.append(
                        EmailWatchEvent(
                            event_type="email.received",
                            mailbox_id=mailbox_id,
                            provider_message_id=msg_id,
                            occurred_at=utc_now(),
                        )
                    )
            page_token = payload.get("nextPageToken")
            if not page_token:
                break
        fully_drained = not page_token
        cursor = head_cursor if fully_drained else (last_record_id or history_id)
        # Never regress (the legacy poll() path reads this too).
        cursor = _max_history_id(history_id, cursor) or history_id
        self._history_state[mailbox_id] = cursor
        return MailPollResult(events=events, cursor=cursor, fully_drained=fully_drained)

    async def stop_watch(self, mailbox_id: str) -> None:
        stop_event = self._watch_stop_events.pop(mailbox_id, None)
        if stop_event is not None:
            stop_event.set()
        task = self._watch_tasks.pop(mailbox_id, None)
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        if mailbox_id in self._watch_enabled:
            await self._request_json("POST", "/stop")
            self._watch_enabled.discard(mailbox_id)

    def get_capabilities(self) -> DriverCapabilities:
        # T01.5: Gmail exposes ``watch_mode="poll"`` backed by ``users.history.list``
        # (historyId cursor).  ``poll_changes`` is overridden to drive this directly.
        #
        # A future WS-E follow-on may layer Gmail Pub/Sub (``users.watch``) on top:
        #   - issue ``users.watch`` / ``users.stop`` for a push subscription;
        #   - flip ``watch_mode`` to ``"webhook"`` and set ``webhook_subscriptions=True``;
        #   - implement the subscription lifecycle (create/renew/delete) and
        #     ``parse_webhook`` for the Pub/Sub push envelope.
        # The subscription stubs below remain ``NotImplementedError`` until then.
        return DriverCapabilities(
            push_notifications=True,
            search="full",
            labels=True,
            drafts=True,
            batch_operations=True,
            exclusive_content=False,
            delta_sync=True,
            thread_grouping=True,
            watch_mode="poll",
        )

    # --- WS-E follow-on: Pub/Sub webhook + subscription seam (STUB) ---
    # These methods remain unimplemented until a future WS-E task lands Gmail
    # Pub/Sub push.  They exist only to give a Gmail-specific error message;
    # the inherited Protocol defaults already raise ``NotImplementedError``.

    async def create_subscription(
        self, mailbox_id: str, notification_url: str, *, client_state: str
    ) -> SubscriptionHandle:
        raise NotImplementedError("Gmail Pub/Sub watch is not implemented (WS-E stub)")

    async def renew_subscription(
        self, mailbox_id: str, handle: SubscriptionHandle
    ) -> SubscriptionHandle:
        raise NotImplementedError("Gmail Pub/Sub watch is not implemented (WS-E stub)")

    async def delete_subscription(self, mailbox_id: str, handle: SubscriptionHandle) -> None:
        raise NotImplementedError("Gmail Pub/Sub watch is not implemented (WS-E stub)")

    async def parse_webhook(self, headers: dict[str, str], body: bytes) -> WebhookParseResult:
        raise NotImplementedError("Gmail Pub/Sub watch is not implemented (WS-E stub)")

    async def health_check(self) -> bool:
        await self._request_json("GET", "/profile")
        return True

    def _ensure_mailbox(self, mailbox_id: str) -> None:
        if not self.is_connected():
            raise EmailConnectionError("driver is not connected")
        if mailbox_id != self._config.mailbox_id:
            raise EmailNotFoundError(f"unknown mailbox {mailbox_id!r}")

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any | None = None,
    ) -> dict[str, Any]:
        if self._credentials is None:
            raise EmailConnectionError("driver is not connected")
        attempts = 0
        while True:
            response = await self._http_client.request(
                method,
                self._build_url(path),
                headers=await self._auth_headers(),
                params=params,
                json_body=json_body,
            )
            if response.status_code == 401 and self._credential_provider is not None and attempts < self._config.max_retries:
                self._credentials = self._credential_provider.get_credentials(self._config.mailbox_id)
                self._token_source = self._build_token_source(self._credentials)
                attempts += 1
                continue
            if response.status_code == 429 and attempts < self._config.max_retries:
                delay = parse_retry_after(response.headers.get("Retry-After"))
                await self._sleep(self._config.retry_delay_seconds if delay is None else delay)
                attempts += 1
                continue
            if 200 <= response.status_code < 300:
                return response.json_body or {}
            raise self._map_error(response)

    async def _auth_headers(self) -> dict[str, str]:
        if self._token_source is None:
            raise AuthenticationError("missing access token")
        token = await self._token_source.get_token()
        return {
            "Authorization": f"Bearer {token.access_token}",
            "Accept": "application/json",
        }

    def _build_url(self, path: str) -> str:
        if path.startswith("http://") or path.startswith("https://"):
            return path
        return f"{self._config.base_url.rstrip('/')}/{path.lstrip('/')}"

    def _map_error(self, response: HttpResponse) -> Exception:
        payload = response.json_body or {}
        error = payload.get("error") or {}
        message = str(error.get("message") or response.text or "request failed")
        reason = ""
        error_details = error.get("errors") or []
        if error_details:
            reason = str(error_details[0].get("reason") or "")
        if response.status_code == 401:
            return AuthenticationError(message)
        if response.status_code == 403:
            if reason in {"quotaExceeded", "userRateLimitExceeded"}:
                return QuotaExceededError(message)
            return AuthorizationError(message)
        if response.status_code == 404:
            return EmailNotFoundError(message)
        if response.status_code == 429:
            parsed = parse_retry_after(response.headers.get("Retry-After"))
            retry_after = int(parsed) if parsed else None
            return RateLimitError(message, retry_after=retry_after)
        if response.status_code in {500, 503}:
            return EmailConnectionError(message)
        return ProviderError(message)

    def _mailbox_from_profile(self, payload: dict[str, Any]) -> MailboxDescriptor:
        return MailboxDescriptor(
            id=self._config.mailbox_id,
            address=payload.get("emailAddress") or self._config.email_address or "",
            display_name=payload.get("emailAddress") or self._config.email_address,
            capabilities=self.get_capabilities(),
        )

    def _message_list_item_from_gmail(self, payload: dict[str, Any]) -> MessageListItem:
        headers = _gmail_headers(payload)
        attachments = _gmail_attachment_descriptors(payload.get("payload") or {})
        from_address, from_name = parse_from_header(headers.get("From"))
        return MessageListItem(
            provider_message_id=payload["id"],
            from_address=from_address,
            from_name=from_name,
            subject=headers.get("Subject", ""),
            date=_parse_gmail_datetime(payload),
            snippet=payload.get("snippet"),
            flags={
                "read": "UNREAD" not in set(payload.get("labelIds") or []),
                "starred": "STARRED" in set(payload.get("labelIds") or []),
            },
            labels=list(payload.get("labelIds") or []),
            has_attachments=bool(attachments),
            attachment_count=len(attachments),
        )

    def _raw_message_from_gmail(self, payload: dict[str, Any]) -> RawMessage:
        headers = _gmail_headers(payload)
        text_body, html_body = _gmail_bodies(payload.get("payload") or {})
        attachments = _gmail_attachment_descriptors(payload.get("payload") or {})
        return RawMessage(
            provider_message_id=payload["id"],
            message_id=headers.get("Message-ID"),
            raw_headers=headers,
            text_body=text_body,
            html_body=html_body,
            attachments=attachments,
            flags={
                "read": "UNREAD" not in set(payload.get("labelIds") or []),
                "starred": "STARRED" in set(payload.get("labelIds") or []),
            },
            folders=list(payload.get("labelIds") or []),
            labels=list(payload.get("labelIds") or []),
            provider_metadata={
                **self._config.provider_metadata,
                "thread_id": payload.get("threadId"),
                "history_id": payload.get("historyId"),
            },
        )

    def _build_gmail_raw(self, message: OutboundMessage, *, message_id: str) -> str:
        email_message = build_mime_message(self._config.email_address or "", message, message_id=message_id)
        return _urlsafe_b64encode(serialize_message(email_message))

    async def _refresh_labels(self) -> dict[str, str]:
        payload = await self._request_json("GET", "/labels")
        self._label_ids_by_name = {
            str(item["name"]): str(item["id"]) for item in payload.get("labels", []) if item.get("name") and item.get("id")
        }
        return self._label_ids_by_name

    @staticmethod
    def _lookup_label_id(labels: dict[str, str], value: str) -> str | None:
        if value in labels:
            return labels[value]
        if value in labels.values():
            return value
        # Gmail label names are unique case-insensitively ("receipts" == "Receipts").
        folded = value.casefold()
        for name, label_id in labels.items():
            if name.casefold() == folded:
                return label_id
        return None

    async def _resolve_label_ids(self, values: list[str]) -> list[str]:
        """Map label names (or ids) to the ids the Gmail API expects.

        Accepts either form: a label id is kept, a name is looked up. The cached
        label list is refreshed once on a miss (a label created elsewhere since);
        a value that still matches nothing is passed through unchanged, so the
        Gmail API reports it as it always has.
        """
        if not values:
            return []
        labels = self._label_ids_by_name
        if labels is None:
            labels = await self._refresh_labels()
        resolved = [self._lookup_label_id(labels, value) for value in values]
        if any(item is None for item in resolved):
            labels = await self._refresh_labels()
            resolved = [self._lookup_label_id(labels, value) for value in values]
        return [item if item is not None else value for item, value in zip(resolved, values, strict=True)]

    async def _resolve_label_id(self, value: str) -> str:
        return (await self._resolve_label_ids([value]))[0]

    async def _modify_labels(
        self,
        provider_message_id: str,
        *,
        add_labels: list[str],
        remove_labels: list[str],
    ) -> None:
        await self._request_json(
            "POST",
            f"/messages/{provider_message_id}/modify",
            json_body={"addLabelIds": add_labels, "removeLabelIds": remove_labels},
        )


async def _interval_elapsed(stop_event: asyncio.Event, interval: float) -> bool:
    """Wait up to *interval* seconds for *stop_event*.

    Returns True if the event was set (the caller's watch loop should exit) or
    False if the interval elapsed first (do one poll). Async counterpart of
    ``threading.Event.wait(timeout)``.
    """
    try:
        await asyncio.wait_for(stop_event.wait(), timeout=interval)
        return True
    except asyncio.TimeoutError:
        return False


def _gmail_headers(payload: dict[str, Any]) -> dict[str, str]:
    headers: dict[str, str] = {}
    for header in (payload.get("payload") or {}).get("headers", []):
        headers[header["name"]] = header["value"]
    return headers


def _gmail_attachment_descriptors(payload: dict[str, Any]) -> list[AttachmentDescriptor]:
    attachments: list[AttachmentDescriptor] = []
    for part in _walk_gmail_parts(payload):
        filename = part.get("filename") or ""
        body = part.get("body") or {}
        attachment_id = body.get("attachmentId")
        if not filename and not attachment_id:
            continue
        headers: list[dict[str, str]] = part.get("headers") or []
        raw_cid = next(
            (h["value"] for h in headers if h.get("name", "").lower() in {"content-id", "x-attachment-id"}),
            None,
        )
        content_id = raw_cid.strip("<>") if raw_cid else None
        attachments.append(
            AttachmentDescriptor(
                id=attachment_id or filename,
                filename=filename or (attachment_id or "attachment"),
                mime_type=part.get("mimeType") or "application/octet-stream",
                size_bytes=int(body.get("size") or 0),
                disposition="attachment",
                content_id=content_id,
            )
        )
    return attachments


def _gmail_bodies(payload: dict[str, Any]) -> tuple[str | None, str | None]:
    text_body: str | None = None
    html_body: str | None = None
    for part in _walk_gmail_parts(payload):
        mime_type = part.get("mimeType")
        body = part.get("body") or {}
        data = body.get("data")
        if not data:
            continue
        decoded = _urlsafe_b64decode(data).decode("utf-8", errors="replace")
        if mime_type == "text/plain" and text_body is None:
            text_body = decoded
        elif mime_type == "text/html" and html_body is None:
            html_body = decoded
    if text_body is None and payload.get("mimeType") == "text/plain":
        data = (payload.get("body") or {}).get("data")
        if data:
            text_body = _urlsafe_b64decode(data).decode("utf-8", errors="replace")
    if html_body is None and payload.get("mimeType") == "text/html":
        data = (payload.get("body") or {}).get("data")
        if data:
            html_body = _urlsafe_b64decode(data).decode("utf-8", errors="replace")
    return text_body, html_body


def _walk_gmail_parts(payload: dict[str, Any]) -> list[dict[str, Any]]:
    parts: list[dict[str, Any]] = []
    for part in payload.get("parts", []) or []:
        parts.append(part)
        parts.extend(_walk_gmail_parts(part))
    return parts


def _parse_gmail_datetime(payload: dict[str, Any]):
    internal_date = payload.get("internalDate")
    if internal_date:
        return __import__("datetime").datetime.fromtimestamp(int(internal_date) / 1000, tz=__import__("datetime").timezone.utc)
    return utc_now()


def _urlsafe_b64encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _urlsafe_b64decode(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(value + padding)
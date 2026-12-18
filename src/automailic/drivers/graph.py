"""Microsoft Graph email driver implementation."""

from __future__ import annotations

import random

import asyncio
import base64
import json
from collections.abc import Awaitable
from datetime import datetime, timedelta
from email.utils import make_msgid, parsedate_to_datetime
from typing import Any, Callable

from pydantic import Field

from automailic.drivers.common import build_mime_message
from automailic.drivers.graph_auth import CredentialWriteback, GraphTokenSource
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
    EmailDriverError,
    EmailNotFoundError,
    EmailWatchEvent,
    FolderExistsError,
    FolderNode,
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
from automailic.email import EmailModel


class MicrosoftGraphDriverConfig(EmailModel):
    mailbox_id: str
    email_address: str | None = None
    user_id: str = "me"
    # Azure app registration identifiers — non-secret connection settings (the client
    # secret and delegated tokens live in the credential bundle, never here).
    tenant_id: str | None = None
    client_id: str | None = None
    base_url: str = "https://graph.microsoft.com/v1.0"
    inbox_folder: str = "inbox"
    archive_folder: str = "archive"
    deleted_folder: str = "deleteditems"
    # Throttling is normal on Graph (per-mailbox concurrency + rate limits): retry with
    # exponential backoff honouring Retry-After, and never run more than a few requests
    # against one mailbox at once (Graph's MailboxConcurrency limit is 4).
    max_retries: int = 4
    retry_delay_seconds: float = 1.0
    max_concurrency: int = 3
    timeout_seconds: float = 30.0
    watch_poll_interval_seconds: float = 30.0
    provider_metadata: dict[str, Any] = Field(default_factory=dict)


class MicrosoftGraphDriver(EmailDriver):
    def __init__(
        self,
        config: MicrosoftGraphDriverConfig,
        *,
        http_client: AsyncHttpClient | None = None,
        credential_provider: CredentialProvider | None = None,
        credential_writeback: CredentialWriteback | None = None,
        sleep_func: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        self._config = config
        self._http_client = http_client or HttpxAsyncClient(config.timeout_seconds)
        self._request_gate = asyncio.Semaphore(max(1, config.max_concurrency))
        self._credential_provider = credential_provider
        self._credential_writeback = credential_writeback
        self._sleep = sleep_func or asyncio.sleep
        self._credentials: CredentialBundle | None = None
        self._token_source: GraphTokenSource | None = None
        self._connected = False
        self._draft_message_ids: dict[str, str] = {}
        self._sent_items_id: str | None = None
        self._subscription_ids: dict[str, str] = {}
        # Expected ``clientState`` secret per subscription id, recorded on
        # create/renew so ``parse_webhook`` can authenticate notifications even
        # across a supervisor restart that re-hydrates handles.
        self._subscription_client_states: dict[str, str] = {}
        self._delta_links: dict[str, str] = {}
        # parentFolderId -> folder path ("Inbox", "Inbox/IP"). Graph reports a message's
        # folder as an opaque id; automation conditions (`folder: Inbox`) are written
        # against names.
        self._folder_names: dict[str, str] = {}
        # Well-known folder id -> its well-known name ("inbox"), looked up on first need.
        self._well_known_folder_ids: dict[str, str] | None = None
        self._watch_tasks: dict[str, asyncio.Task[None]] = {}
        self._watch_stop_events: dict[str, asyncio.Event] = {}

    async def connect(self, credentials: CredentialBundle) -> None:
        self._credentials = credentials
        self._token_source = self._build_token_source(credentials)
        await self.health_check()
        self._connected = True

    def _build_token_source(self, credentials: CredentialBundle) -> GraphTokenSource:
        # App-registration identifiers come from non-secret connection settings; the
        # secret (and any delegated token) comes from the credential bundle. Merge them
        # so the token source sees complete application credentials when a secret exists.
        identifiers = {
            key: value
            for key, value in (("tenant_id", self._config.tenant_id), ("client_id", self._config.client_id))
            if value
        }
        return GraphTokenSource(
            {**identifiers, **credentials.values},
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
        profile = await self._request_json("GET", "/me")
        return [self._mailbox_from_profile(profile)]

    async def get_mailbox(self, mailbox_id: str) -> MailboxDescriptor:
        if mailbox_id != self._config.mailbox_id:
            raise EmailNotFoundError(f"unknown mailbox {mailbox_id!r}")
        profile = await self._request_json("GET", "/me")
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
        params = {
            "$top": page_size,
            "$orderby": "receivedDateTime desc" if sort == "date_desc" else "receivedDateTime asc",
            "$select": "id,subject,receivedDateTime,bodyPreview,isRead,hasAttachments,categories,from,flag,conversationId",
        }
        if page_cursor and page_cursor.startswith("http"):
            response = await self._request_json("GET", page_cursor)
        else:
            if page_cursor:
                params["$skipToken"] = page_cursor
            response = await self._request_json(
                "GET",
                f"/me/mailFolders/{folder or self._config.inbox_folder}/messages",
                params=params,
            )
        return [self._message_list_item_from_graph(item) for item in response.get("value", [])]

    async def list_messages_page(
        self,
        mailbox_id: str,
        folder: str | None = None,
        page_cursor: str | None = None,
        page_size: int = 50,
        sort: str = "date_desc",
    ) -> tuple[list[MessageListItem], str | None]:
        """``list_messages`` plus the continuation cursor (Graph's ``@odata.nextLink``),
        so the inbox can load beyond the first page."""
        self._ensure_mailbox(mailbox_id)
        params = {
            "$top": page_size,
            "$orderby": "receivedDateTime desc" if sort == "date_desc" else "receivedDateTime asc",
            "$select": "id,subject,receivedDateTime,bodyPreview,isRead,hasAttachments,categories,from,flag,conversationId",
        }
        if page_cursor and page_cursor.startswith("http"):
            response = await self._request_json("GET", page_cursor)
        else:
            if page_cursor:
                params["$skipToken"] = page_cursor
            response = await self._request_json(
                "GET", f"/me/mailFolders/{folder or self._config.inbox_folder}/messages", params=params
            )
        items = [self._message_list_item_from_graph(item) for item in response.get("value", [])]
        return items, response.get("@odata.nextLink")

    async def get_message(self, mailbox_id: str, provider_message_id: str) -> RawMessage:
        self._ensure_mailbox(mailbox_id)
        payload = await self._request_json(
            "GET",
            f"/me/messages/{provider_message_id}",
            params={
                "$select": "id,internetMessageId,internetMessageHeaders,subject,receivedDateTime,body,uniqueBody,bodyPreview,hasAttachments,categories,conversationId,from,toRecipients,ccRecipients,parentFolderId",
            },
        )
        attachments = await self.list_attachments(mailbox_id, provider_message_id) if payload.get("hasAttachments") else []
        raw = self._raw_message_from_graph(payload, attachments)
        folder_name = await self._folder_display_name(mailbox_id, payload.get("parentFolderId"))
        if folder_name:
            raw = raw.model_copy(update={"provider_metadata": {**raw.provider_metadata, "folder_name": folder_name}})
        return raw

    async def _folder_display_name(self, mailbox_id: str, folder_id: str | None) -> str | None:
        """The folder's name as ``list_folders`` reports it — its path ("Inbox",
        "Inbox/IP") — for a Graph folder id, cached, so `folder:` conditions and moves
        compare like with like. Best effort: a lookup failure leaves the message without
        a folder name."""
        if not folder_id:
            return None
        cached = self._folder_names.get(folder_id)
        if cached is not None:
            return cached
        try:
            await self.list_folder_tree(mailbox_id)  # names every folder in one walk
        except Exception:  # noqa: BLE001 - naming is a nicety, never a reason to fail a fetch
            pass
        cached = self._folder_names.get(folder_id)
        if cached is not None:
            return cached
        # Outside the listed tree (a hidden folder): its display name will do.
        try:
            payload = await self._request_json(
                "GET", f"/me/mailFolders/{folder_id}", params={"$select": "id,displayName"}
            )
        except Exception:  # noqa: BLE001 - naming is a nicety, never a reason to fail a fetch
            return None
        name = payload.get("displayName") if isinstance(payload, dict) else None
        if isinstance(name, str) and name:
            self._folder_names[folder_id] = name
            return name
        return None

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
        page_size: int = 50,
    ) -> tuple[list[MessageListItem], str | None, int | None]:
        """One page of ``$search`` results, newest first: ``(rows, next_link, None)``.

        Graph refuses ``$filter`` (and ``$orderby``) alongside ``$search`` on messages, so
        a folder is searched through its own ``messages`` collection (an id or a
        well-known name like ``inbox``), never by filtering on ``parentFolderId``."""
        self._ensure_mailbox(mailbox_id)
        if page_cursor and page_cursor.startswith("http"):
            response = await self._request_json("GET", page_cursor)
        else:
            text = " ".join(str(query or "").split())
            params: dict[str, Any] = {
                # One KQL string: a backslash or double quote in the query is escaped so it
                # can't end the string early.
                "$search": '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"',
                "$top": max(1, min(int(page_size), 1000)),
                "$select": "id,subject,receivedDateTime,bodyPreview,isRead,hasAttachments,categories,from,flag,conversationId",
            }
            path = f"/me/mailFolders/{folder}/messages" if folder else "/me/messages"
            response = await self._request_json("GET", path, params=params)
        items = [self._message_list_item_from_graph(item) for item in response.get("value", [])]
        return items, response.get("@odata.nextLink") or None, None

    async def find_message_by_message_id(self, mailbox_id: str, message_id: str) -> str | None:
        """The current Graph id of the message whose Message-ID header is ``message_id``.

        The fallback for a stored Graph id that comes back not-found: Graph gives a message a
        new id when it moves to another folder, but its Message-ID header never changes.
        """
        self._ensure_mailbox(mailbox_id)
        value = (message_id or "").strip()
        if not value:
            return None
        # Graph stores internetMessageId with angle brackets; our ids are stripped.
        if not value.startswith("<"):
            value = f"<{value}>"
        response = await self._request_json(
            "GET",
            "/me/messages",
            params={
                "$filter": f"internetMessageId eq '{value.replace(chr(39), chr(39) * 2)}'",
                "$select": "id,isDraft,parentFolderId,lastModifiedDateTime",
                "$top": 10,
            },
        )
        found = [item for item in response.get("value", []) if item.get("id") and not item.get("isDraft")]
        if len(found) > 1:
            # Mail you sent yourself also has a copy in Sent Items: prefer the one you received.
            sent_items = await self._sent_items_folder_id()
            found = [item for item in found if item.get("parentFolderId") != sent_items] or found
        if not found:
            return None
        found.sort(key=lambda item: str(item.get("lastModifiedDateTime") or ""), reverse=True)
        return str(found[0]["id"])

    async def _sent_items_folder_id(self) -> str | None:
        if self._sent_items_id is None:
            try:
                folder = await self._request_json("GET", "/me/mailFolders/sentitems", params={"$select": "id"})
            except EmailDriverError:
                return None
            self._sent_items_id = str(folder.get("id") or "") or None
        return self._sent_items_id

    async def list_thread_candidates(
        self,
        mailbox_id: str,
        *,
        provider_conversation_id: str | None = None,
        message_ids: tuple[str, ...] = (),
    ) -> list[RawMessage]:
        self._ensure_mailbox(mailbox_id)
        # Ordered set of provider ids gathered across both recovery signals.
        provider_ids: dict[str, None] = {}

        async def _gather(filter_expr: str, top: int) -> None:
            response = await self._request_json(
                "GET",
                "/me/messages",
                params={"$filter": filter_expr, "$select": "id", "$top": top},
            )
            for item in response.get("value", []):
                if item.get("id"):
                    provider_ids[item["id"]] = None

        if provider_conversation_id:
            conv = provider_conversation_id.replace("'", "''")
            await _gather(f"conversationId eq '{conv}'", 250)
        for raw_message_id in message_ids:
            # Graph stores internetMessageId with angle brackets; our ids are stripped.
            value = raw_message_id if raw_message_id.startswith("<") else f"<{raw_message_id}>"
            await _gather(f"internetMessageId eq '{value.replace(chr(39), chr(39) * 2)}'", 10)

        return [await self.get_message(mailbox_id, provider_id) for provider_id in provider_ids]

    async def list_attachments(
        self, mailbox_id: str, provider_message_id: str
    ) -> list[AttachmentDescriptor]:
        self._ensure_mailbox(mailbox_id)
        payload = await self._request_json(
            "GET",
            f"/me/messages/{provider_message_id}/attachments",
            # contentId only exists on fileAttachment; selecting it on the base type makes
            # Graph reject the whole request ("Could not find a property named 'contentId'"),
            # which silently broke ingest of every message with an attachment.
            params={"$select": "id,name,contentType,size,isInline,microsoft.graph.fileAttachment/contentId"},
        )
        attachments: list[AttachmentDescriptor] = []
        for item in payload.get("value", []):
            raw_cid: str | None = item.get("contentId")
            content_id = raw_cid.strip("<>") if raw_cid else None
            attachments.append(
                AttachmentDescriptor(
                    id=item["id"],
                    filename=item.get("name") or item["id"],
                    mime_type=item.get("contentType") or "application/octet-stream",
                    size_bytes=int(item.get("size") or 0),
                    disposition="inline" if item.get("isInline") else "attachment",
                    content_id=content_id,
                )
            )
        return attachments

    async def get_attachment(
        self, mailbox_id: str, provider_message_id: str, attachment_id: str
    ) -> bytes:
        self._ensure_mailbox(mailbox_id)
        payload = await self._request_json("GET", f"/me/messages/{provider_message_id}/attachments/{attachment_id}")
        content = payload.get("contentBytes")
        if not content:
            raise EmailNotFoundError(f"attachment {attachment_id!r} not found")
        return base64.b64decode(content)

    async def send_message(self, mailbox_id: str, message: OutboundMessage) -> str:
        draft_id = await self.create_draft(mailbox_id, message)
        return await self.send_draft(mailbox_id, draft_id)

    async def send_reply(
        self, mailbox_id: str, in_reply_to: str, message: OutboundMessage
    ) -> str:
        parent = await self.get_message(mailbox_id, in_reply_to)
        subject = message.subject if message.subject.lower().startswith("re:") else f"Re: {message.subject}"
        references = [*filter(None, parent.raw_headers.get("References", "").split()), *( [parent.message_id] if parent.message_id else [])]
        reply = message.model_copy(
            update={
                "subject": subject,
                "in_reply_to": parent.message_id or message.in_reply_to,
                "references": references,
            }
        )
        return await self.send_message(mailbox_id, reply)

    async def create_draft(self, mailbox_id: str, message: OutboundMessage) -> str:
        self._ensure_mailbox(mailbox_id)
        payload = self._graph_message_payload(message)
        created = await self._request_json("POST", "/me/messages", json_body=payload)
        draft_id = created["id"]
        # Record Graph's assigned Message-ID (it owns it), so send_draft can report the
        # real id without an extra GET. Absent in some stub responses — send_draft falls back.
        internet_id = created.get("internetMessageId")
        if internet_id:
            self._draft_message_ids[draft_id] = internet_id
        return draft_id

    async def create_reply(self, mailbox_id: str, in_reply_to: str, message: OutboundMessage) -> str:
        """Native reply: Graph builds the reply draft (correct threading + quoted original);
        we then prepend our body above the quote and apply any explicit recipients."""
        return await self._native_draft_from(mailbox_id, in_reply_to, "createReply", message)

    async def create_forward(self, mailbox_id: str, original_message_id: str, message: OutboundMessage) -> str:
        """Native forward: Graph builds the forwarded draft (quoted original); we prepend our
        note and set the recipients (a forward always needs explicit recipients)."""
        return await self._native_draft_from(mailbox_id, original_message_id, "createForward", message)

    async def _native_draft_from(
        self, mailbox_id: str, source_message_id: str, action: str, message: OutboundMessage
    ) -> str:
        self._ensure_mailbox(mailbox_id)
        created = await self._request_json("POST", f"/me/messages/{source_message_id}/{action}")
        draft_id = created["id"]
        quoted = (created.get("body") or {}).get("content", "")
        our_html = message.html_body if message.html_body else (message.text_body or "").replace("\n", "<br>")
        patch: dict[str, object] = {"body": {"contentType": "HTML", "content": f"{our_html}{quoted}"}}
        if message.to:
            patch["toRecipients"] = [{"emailAddress": {"address": addr}} for addr in message.to]
        if message.cc:
            patch["ccRecipients"] = [{"emailAddress": {"address": addr}} for addr in message.cc]
        await self._request_json("PATCH", f"/me/messages/{draft_id}", json_body=patch)
        internet_id = created.get("internetMessageId")
        if internet_id:
            self._draft_message_ids[draft_id] = internet_id
        return draft_id

    async def update_draft(
        self, mailbox_id: str, draft_id: str, message: OutboundMessage
    ) -> None:
        self._ensure_mailbox(mailbox_id)
        await self._request_json(
            "PATCH",
            f"/me/messages/{draft_id}",
            json_body=self._graph_message_payload(message),
        )

    async def delete_draft(self, mailbox_id: str, draft_id: str) -> None:
        self._ensure_mailbox(mailbox_id)
        await self._request_json("DELETE", f"/me/messages/{draft_id}")
        self._draft_message_ids.pop(draft_id, None)

    async def send_draft(self, mailbox_id: str, draft_id: str) -> str:
        self._ensure_mailbox(mailbox_id)
        message_id = self._draft_message_ids.get(draft_id)
        if message_id is None:
            draft = await self._request_json("GET", f"/me/messages/{draft_id}")
            message_id = draft.get("internetMessageId") or make_msgid()
        await self._request_json("POST", f"/me/messages/{draft_id}/send")
        return message_id

    async def list_folders(self, mailbox_id: str) -> list[str]:
        """Every folder by path, nested ones as ``Inbox/IP`` (the naming IMAP, Gmail and the
        local driver already use). ``/me/mailFolders`` alone returns only the top level, and
        only its first page, so agents and programs couldn't see folders inside the Inbox
        and insisted folders the user could see didn't exist."""
        self._ensure_mailbox(mailbox_id)
        return [path for path, _ in self._folder_paths(await self.list_folder_tree(mailbox_id))]

    async def list_folder_tree(self, mailbox_id: str) -> list[FolderNode]:
        """Hierarchical folder tree (US-UMT-F01) with real ids and unread/total counts.

        Node ids are Graph folder ids (not display names) so message listing can address
        ``/me/mailFolders/{id}/messages`` for every folder — well-known and custom alike.
        """
        self._ensure_mailbox(mailbox_id)
        tree = await self._fetch_folder_children("/me/mailFolders", parent_id=None)
        # Every walk refreshes the names messages report their folder under.
        self._folder_names.update((node.id, path) for path, node in self._folder_paths(tree))
        return tree

    @classmethod
    def _folder_paths(cls, nodes: list[FolderNode], parent: str = "") -> list[tuple[str, FolderNode]]:
        """(path, node) for every folder, parents first; a path joins display names with "/"."""
        out: list[tuple[str, FolderNode]] = []
        for node in nodes:
            path = f"{parent}/{node.name}" if parent else node.name
            out.append((path, node))
            out.extend(cls._folder_paths(list(node.children or []), path))
        return out

    _FOLDER_SELECT = "id,displayName,parentFolderId,unreadItemCount,totalItemCount,childFolderCount"

    async def _fetch_folder_children(self, path: str, *, parent_id: str | None) -> list[FolderNode]:
        nodes: list[FolderNode] = []
        url: str | None = path
        params: dict[str, Any] | None = {"$top": 100, "$select": self._FOLDER_SELECT}
        while url:
            payload = await self._request_json("GET", url, params=params)
            for item in payload.get("value", []):
                folder_id = item["id"]
                children = (
                    await self._fetch_folder_children(f"/me/mailFolders/{folder_id}/childFolders", parent_id=folder_id)
                    if int(item.get("childFolderCount") or 0) > 0
                    else []
                )
                nodes.append(
                    FolderNode(
                        id=folder_id,
                        name=item.get("displayName") or folder_id,
                        parent_id=parent_id,
                        unread=item.get("unreadItemCount"),
                        total=item.get("totalItemCount"),
                        children=children,
                    )
                )
            # Follow pagination; the nextLink is a fully-formed URL that already carries
            # the query, so don't re-apply params to it.
            url = payload.get("@odata.nextLink")
            params = None
        return nodes

    async def list_labels(self, mailbox_id: str) -> list[str]:
        self._ensure_mailbox(mailbox_id)
        payload = await self._request_json("GET", "/me/outlook/masterCategories")
        return [item.get("displayName") or item["id"] for item in payload.get("value", [])]

    async def create_folder(self, mailbox_id: str, name: str, parent_id: str | None = None) -> str:
        self._ensure_mailbox(mailbox_id)
        path = f"/me/mailFolders/{parent_id}/childFolders" if parent_id else "/me/mailFolders"
        payload = await self._request_json("POST", path, json_body={"displayName": name})
        return payload["id"]

    async def delete_folder(self, mailbox_id: str, folder_id: str) -> None:
        """Delete a folder. Exchange moves it — subfolders and messages included — into
        Deleted Items, where it can be restored from."""
        self._ensure_mailbox(mailbox_id)
        await self._refuse_well_known_folder(folder_id, "deleted")
        await self._request_json("DELETE", f"/me/mailFolders/{folder_id}")

    async def rename_folder(self, mailbox_id: str, folder_id: str, new_name: str) -> str:
        """Rename in place (``displayName``); Graph folder ids survive a rename."""
        self._ensure_mailbox(mailbox_id)
        await self._refuse_well_known_folder(folder_id, "renamed")
        await self._request_json("PATCH", f"/me/mailFolders/{folder_id}", json_body={"displayName": new_name})
        self._folder_names.clear()  # its path and its subfolders' paths changed
        return folder_id

    # Folders Exchange itself relies on. Their display names are localized ("Posteingang"),
    # so they are told apart by id, looked up through their well-known names.
    _WELL_KNOWN_FOLDERS = (
        "inbox", "sentitems", "drafts", "deleteditems", "junkemail", "archive", "outbox",
        "msgfolderroot", "conversationhistory", "scheduled", "clutter",
    )

    async def _refuse_well_known_folder(self, folder_id: str, verb: str) -> None:
        known = self._well_known_folder_ids
        if known is None:
            async def lookup(name: str) -> tuple[str, str | None]:
                try:
                    payload = await self._request_json("GET", f"/me/mailFolders/{name}", params={"$select": "id"})
                except EmailNotFoundError:  # not every mailbox has every one (clutter, archive)
                    return name, None
                return name, payload.get("id")

            found = await asyncio.gather(*(lookup(name) for name in self._WELL_KNOWN_FOLDERS))
            known = {folder: name for name, folder in found if folder}
            self._well_known_folder_ids = known
        if folder_id in known or folder_id.lower() in self._WELL_KNOWN_FOLDERS:
            raise ProtectedFolderError(f"the {known.get(folder_id, folder_id)!r} folder is a system folder and cannot be {verb}")

    async def search_contacts(self, mailbox_id: str, query: str, *, limit: int = 10) -> list[dict[str, str]]:
        # Graph /me/people is relevance-ranked and spans contacts + frequent
        # correspondents — exactly the address-book surface we want (T05.B1).
        self._ensure_mailbox(mailbox_id)
        params: dict[str, Any] = {"$top": limit}
        if query:
            params["$search"] = f'"{query}"'
        payload = await self._request_json("GET", "/me/people", params=params)
        results: list[dict[str, str]] = []
        for person in payload.get("value", []):
            emails = person.get("scoredEmailAddresses") or []
            address = emails[0].get("address") if emails else None
            if address:
                results.append({"name": person.get("displayName") or "", "email": address})
        return results

    async def get_free_busy(
        self, mailbox_id: str, schedules: list[str], start: datetime, end: datetime
    ) -> list[dict[str, Any]]:
        self._ensure_mailbox(mailbox_id)
        body = {
            "schedules": schedules,
            "startTime": {"dateTime": start.isoformat(), "timeZone": "UTC"},
            "endTime": {"dateTime": end.isoformat(), "timeZone": "UTC"},
        }
        payload = await self._request_json("POST", "/me/calendar/getSchedule", json_body=body)
        return payload.get("value", [])

    _INVITE_ACTIONS = {"accept": "accept", "tentative": "tentativelyAccept", "decline": "decline"}

    async def respond_to_invite(
        self, mailbox_id: str, event_id: str, response: str, *, comment: str | None = None
    ) -> None:
        self._ensure_mailbox(mailbox_id)
        action = self._INVITE_ACTIONS.get(response.lower())
        if action is None:
            raise EmailDriverError(f"invalid invite response: {response}")
        body: dict[str, Any] = {"sendResponse": True}
        if comment:
            body["comment"] = comment
        await self._request_json("POST", f"/me/events/{event_id}/{action}", json_body=body)

    async def set_flags(
        self, mailbox_id: str, provider_message_id: str, flags: dict[str, bool]
    ) -> None:
        self._ensure_mailbox(mailbox_id)
        payload: dict[str, Any] = {}
        if "read" in flags:
            payload["isRead"] = flags["read"]
        if "starred" in flags:
            payload["flag"] = {"flagStatus": "flagged" if flags["starred"] else "notFlagged"}
        if payload:
            await self._request_json("PATCH", f"/me/messages/{provider_message_id}", json_body=payload)

    async def get_flags(self, mailbox_id: str, provider_message_id: str) -> dict[str, bool]:
        self._ensure_mailbox(mailbox_id)
        payload = await self._request_json(
            "GET",
            f"/me/messages/{provider_message_id}",
            params={"$select": "isRead,flag"},
        )
        return {
            "read": bool(payload.get("isRead")),
            "starred": (payload.get("flag") or {}).get("flagStatus") == "flagged",
        }

    # Graph's well-known folder names — accepted as destinationId as-is.
    _WELL_KNOWN_FOLDERS = frozenset({
        "inbox", "drafts", "sentitems", "deleteditems", "junkemail", "archive", "outbox",
        "recoverableitemsdeletions", "scheduled", "searchfolders", "clutter", "conflicts",
        "conversationhistory", "localfailures", "msgfolderroot", "serverfailures", "syncissues",
    })

    async def move_message(
        self, mailbox_id: str, provider_message_id: str, target_folder: str
    ) -> str | None:
        """Move one message; returns its new id (Graph gives a moved message a new id)."""
        self._ensure_mailbox(mailbox_id)
        moved = await self._request_json(
            "POST",
            f"/me/messages/{provider_message_id}/move",
            json_body={"destinationId": await self._resolve_folder_id(mailbox_id, target_folder)},
        )
        new_id = moved.get("id") if isinstance(moved, dict) else None
        return new_id if isinstance(new_id, str) and new_id else None

    async def _resolve_folder_id(self, mailbox_id: str, folder: str) -> str:
        """Accept what callers actually have — a path as ``list_folders`` reports it
        ("Junk Email", "Inbox/IP"), a nested folder's own name when only one folder has it
        ("IP"), a well-known name ("junkemail") or a real folder id — and return what
        Graph's move/copy need (an id or well-known name). Passing a listed name straight
        through got Graph's "Id is malformed"."""
        target = folder.strip()
        if not target:
            raise ValueError("folder is required")
        if target.lower() in self._WELL_KNOWN_FOLDERS:
            return target.lower()
        wanted = target.strip("/").lower()
        folders = self._folder_paths(await self.list_folder_tree(mailbox_id))
        for path, node in folders:
            if path.lower() == wanted or node.id == target:
                return node.id
        named = [(path, node) for path, node in folders if node.name.lower() == wanted]
        if len(named) == 1:
            return named[0][1].id
        if named:
            raise ValueError(
                f"folder {folder!r} is ambiguous; name it by path: {', '.join(path for path, _ in named)}"
            )
        # Not a known name: assume the caller passed a real id (Graph ids are long and
        # never contain spaces); anything else is a genuinely unknown folder.
        if " " not in target and len(target) >= 40:
            return target
        raise ValueError(f"unknown folder: {folder}")

    async def archive_message(self, mailbox_id: str, provider_message_id: str) -> str | None:
        return await self.move_message(mailbox_id, provider_message_id, self._config.archive_folder)

    async def delete_message(
        self, mailbox_id: str, provider_message_id: str, permanent: bool = False
    ) -> str | None:
        self._ensure_mailbox(mailbox_id)
        if permanent:
            await self._request_json("DELETE", f"/me/messages/{provider_message_id}")
            return None
        return await self.move_message(mailbox_id, provider_message_id, self._config.deleted_folder)

    async def add_labels(
        self, mailbox_id: str, provider_message_id: str, labels: list[str]
    ) -> None:
        await self._patch_categories(mailbox_id, provider_message_id, add=labels)

    async def remove_labels(
        self, mailbox_id: str, provider_message_id: str, labels: list[str]
    ) -> None:
        await self._patch_categories(mailbox_id, provider_message_id, remove=labels)

    async def watch(
        self,
        mailbox_id: str,
        callback: Callable[[EmailWatchEvent], None] | Callable[[EmailWatchEvent], Awaitable[None]],
    ) -> str:
        self._ensure_mailbox(mailbox_id)
        await self.stop_watch(mailbox_id)
        payload = await self._request_json(
            "POST",
            "/subscriptions",
            json_body={
                "changeType": "created",
                "notificationUrl": "https://example.invalid/automailic/graph-webhook",
                "resource": self._user_path(f"/me/mailFolders('{self._config.inbox_folder}')/messages"),
                "clientState": mailbox_id,
            },
        )
        subscription_id = payload["id"]
        self._subscription_ids[mailbox_id] = subscription_id
        stop_event = asyncio.Event()
        self._watch_stop_events[mailbox_id] = stop_event

        async def runner() -> None:
            state = self._delta_links.get(mailbox_id)
            while not await _interval_elapsed(stop_event, self._config.watch_poll_interval_seconds):
                events = await self.poll(mailbox_id, state)
                state = self._delta_links.get(mailbox_id, state)
                for event in events:
                    result = callback(event)
                    if asyncio.iscoroutine(result):
                        await result

        self._watch_tasks[mailbox_id] = asyncio.ensure_future(runner())
        return subscription_id

    async def poll(self, mailbox_id: str, since_state: str | None = None) -> list[EmailWatchEvent]:
        self._ensure_mailbox(mailbox_id)
        cursor = since_state or self._delta_links.get(mailbox_id)
        if cursor is None:
            response = await self._request_json(
                "GET",
                f"/me/mailFolders/{self._config.inbox_folder}/messages/delta",
            )
            delta_link = response.get("@odata.deltaLink") or response.get("@odata.nextLink")
            if delta_link:
                self._delta_links[mailbox_id] = delta_link
            return []
        response = await self._request_json("GET", cursor)
        delta_link = response.get("@odata.deltaLink") or response.get("@odata.nextLink") or cursor
        self._delta_links[mailbox_id] = delta_link
        events: list[EmailWatchEvent] = []
        for item in response.get("value", []):
            if "@removed" in item:
                continue
            message_id = item.get("internetMessageId")
            events.append(
                EmailWatchEvent(
                    event_type="message-received",
                    mailbox_id=mailbox_id,
                    provider_message_id=item["id"],
                    message_id=message_id,
                    occurred_at=utc_now(),
                    payload={"delta_link": delta_link},
                )
            )
        return events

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
        subscription_id = self._subscription_ids.pop(mailbox_id, None)
        if subscription_id is not None:
            await self._request_json("DELETE", f"/subscriptions/{subscription_id}")

    # --- WS-MW Component 1: supervisor-owned ingest seam ---

    async def poll_changes(
        self, mailbox_id: str, since_state: str | None = None
    ) -> MailPollResult:
        """Cursor-explicit delta poll for the MailWatchSupervisor.

        Walks the Graph ``/messages/delta`` feed and returns the authoritative
        next resume token in ``MailPollResult.cursor`` (a Graph ``@odata.deltaLink``
        when the page is drained, or an ``@odata.nextLink`` when more pages remain).
        Prefer the supervisor-supplied ``since_state`` over the in-memory
        ``_delta_links`` so the durable cursor always wins after a restart.
        """
        self._ensure_mailbox(mailbox_id)
        cursor = since_state or self._delta_links.get(mailbox_id)
        if cursor is None:
            # First-ever poll: prime the delta feed. Graph returns no messages on
            # the priming round — only the deltaLink to resume from next time.
            response = await self._request_json(
                "GET",
                f"/me/mailFolders/{self._config.inbox_folder}/messages/delta",
            )
        else:
            try:
                response = await self._request_json("GET", cursor)
            except CursorExpiredError:
                # The delta token is past what Graph keeps: forget it, so the next poll
                # with no cursor primes a fresh feed.
                self._delta_links.pop(mailbox_id, None)
                raise

        delta_link = response.get("@odata.deltaLink")
        next_link = response.get("@odata.nextLink")
        # A nextLink means there are more buffered pages: keep the supervisor
        # polling immediately (fully_drained=False) and resume from it. A
        # deltaLink means we drained the feed. Fall back to the prior cursor when
        # the provider returns neither (shouldn't happen, but keep advancing).
        next_cursor = delta_link or next_link or cursor
        fully_drained = next_link is None
        if next_cursor:
            self._delta_links[mailbox_id] = next_cursor

        events: list[EmailWatchEvent] = []
        for item in response.get("value", []):
            if "@removed" in item:
                continue
            events.append(
                EmailWatchEvent(
                    event_type="message-received",
                    mailbox_id=mailbox_id,
                    provider_message_id=item["id"],
                    message_id=item.get("internetMessageId"),
                    occurred_at=utc_now(),
                    payload={"delta_link": next_cursor},
                )
            )
        return MailPollResult(events=events, cursor=next_cursor, fully_drained=fully_drained)

    async def create_subscription(
        self, mailbox_id: str, notification_url: str, *, client_state: str
    ) -> SubscriptionHandle:
        """Create a Graph push subscription for new inbox mail.

        Graph mail subscriptions cap out around 4230 minutes; we request a margin
        under that so the supervisor's renew loop has room before expiry.
        """
        self._ensure_mailbox(mailbox_id)
        expiration = utc_now() + timedelta(minutes=_GRAPH_SUBSCRIPTION_MINUTES)
        payload = await self._request_json(
            "POST",
            "/subscriptions",
            json_body={
                "changeType": "created",
                "notificationUrl": notification_url,
                "resource": self._user_path(
                    f"/me/mailFolders('{self._config.inbox_folder}')/messages"
                ),
                "clientState": client_state,
                "expirationDateTime": _to_graph_datetime(expiration),
            },
        )
        subscription_id = payload["id"]
        self._subscription_ids[mailbox_id] = subscription_id
        self._subscription_client_states[subscription_id] = client_state
        return SubscriptionHandle(
            id=subscription_id,
            expires_at=_parse_graph_datetime(payload.get("expirationDateTime")) if payload.get("expirationDateTime") else expiration,
            client_state=client_state,
            provider_metadata={"resource": payload.get("resource")},
        )

    async def renew_subscription(
        self, mailbox_id: str, handle: SubscriptionHandle
    ) -> SubscriptionHandle:
        """Extend an existing subscription's expiry via PATCH /subscriptions/{id}."""
        self._ensure_mailbox(mailbox_id)
        expiration = utc_now() + timedelta(minutes=_GRAPH_SUBSCRIPTION_MINUTES)
        payload = await self._request_json(
            "PATCH",
            f"/subscriptions/{handle.id}",
            json_body={"expirationDateTime": _to_graph_datetime(expiration)},
        )
        # Re-record the clientState in case this driver instance is renewing a
        # handle it didn't originally create (e.g. after a supervisor restart).
        if handle.client_state is not None:
            self._subscription_client_states[handle.id] = handle.client_state
        return SubscriptionHandle(
            id=handle.id,
            expires_at=_parse_graph_datetime(payload.get("expirationDateTime")) if payload.get("expirationDateTime") else expiration,
            client_state=handle.client_state,
            provider_metadata=handle.provider_metadata,
        )

    async def delete_subscription(self, mailbox_id: str, handle: SubscriptionHandle) -> None:
        """Tear down a subscription via DELETE /subscriptions/{id}."""
        self._ensure_mailbox(mailbox_id)
        await self._request_json("DELETE", f"/subscriptions/{handle.id}")
        self._subscription_client_states.pop(handle.id, None)

    async def parse_webhook(
        self, headers: dict[str, str], body: bytes
    ) -> WebhookParseResult:
        """Authenticate + normalize a raw Graph webhook request.

        Graph drives two distinct flows through the same endpoint:

        (a) Subscription validation handshake. Graph issues the request with a
            ``validationToken`` query parameter that must be echoed back verbatim
            as ``text/plain``. That token rides the URL, not the body, so the HTTP
            route is responsible for extracting it; it can hand it to us via a
            ``validationToken``/``validation_token`` header key (or query param it
            folded into ``headers``). When present we surface it unchanged and do
            no further parsing.

        (b) Change notification. The body is JSON
            ``{"value":[{clientState, subscriptionId, resourceData:{id}}, ...]}``.
            We verify each notification's ``clientState`` against the secret stored
            at ``create_subscription`` time; a mismatch (or unknown subscription)
            sets ``verified=False`` so the route can 401/403. On success we return
            the changed message ids from ``resourceData.id``.
        """
        # (a) Validation handshake — the route passes whatever it pulled from the URL.
        validation_token = (
            headers.get("validationToken")
            or headers.get("validation_token")
            or headers.get("validationtoken")
        )
        if validation_token:
            return WebhookParseResult(validation_token=validation_token)

        # (b) Change notification — parse the JSON body (bytes).
        if not body:
            return WebhookParseResult(verified=False)
        try:
            parsed = json.loads(body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return WebhookParseResult(verified=False)

        notifications = parsed.get("value") or []
        subscription_id: str | None = None
        changed_message_ids: list[str] = []
        verified = True
        for notification in notifications:
            sub_id = notification.get("subscriptionId")
            if sub_id is not None:
                subscription_id = sub_id
            expected = self._subscription_client_states.get(sub_id) if sub_id else None
            # Reject when we have no recorded secret for this subscription or the
            # echoed clientState doesn't match what we registered.
            if expected is None or notification.get("clientState") != expected:
                verified = False
                continue
            message_id = (notification.get("resourceData") or {}).get("id")
            if message_id:
                changed_message_ids.append(message_id)

        return WebhookParseResult(
            subscription_id=subscription_id,
            changed_message_ids=changed_message_ids,
            verified=verified,
        )

    def get_capabilities(self) -> DriverCapabilities:
        return DriverCapabilities(
            push_notifications=True,
            search="full",
            labels=True,
            drafts=True,
            batch_operations=True,
            exclusive_content=True,
            delta_sync=True,
            thread_grouping=True,
            watch_mode="webhook",
            webhook_subscriptions=True,
            contacts=True,
            calendar=True,
        )

    async def health_check(self) -> bool:
        await self._request_json("GET", "/me")
        return True

    def _ensure_mailbox(self, mailbox_id: str) -> None:
        if not self.is_connected():
            raise EmailConnectionError("driver is not connected")
        if mailbox_id != self._config.mailbox_id:
            raise EmailNotFoundError(f"unknown mailbox {mailbox_id!r}")

    def _mailbox_from_profile(self, payload: dict[str, Any]) -> MailboxDescriptor:
        return MailboxDescriptor(
            id=self._config.mailbox_id,
            address=payload.get("mail") or payload.get("userPrincipalName") or self._config.email_address or "",
            display_name=payload.get("displayName"),
            capabilities=self.get_capabilities(),
        )

    async def _request_json(
        self,
        method: str,
        path_or_url: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any | None = None,
    ) -> dict[str, Any]:
        if self._credentials is None:
            raise EmailConnectionError("driver is not connected")
        request_path = self._user_path(path_or_url)
        attempts = 0
        while True:
            async with self._request_gate:
                response = await self._http_client.request(
                    method,
                    self._build_url(request_path),
                    headers=await self._auth_headers(),
                    params=params,
                    json_body=json_body,
                )
            if response.status_code == 401 and self._credential_provider is not None and attempts < self._config.max_retries:
                self._credentials = self._credential_provider.get_credentials(self._config.mailbox_id)
                self._token_source = self._build_token_source(self._credentials)
                attempts += 1
                continue
            if self._is_throttled(response) and attempts < self._config.max_retries:
                await self._sleep(self._retry_delay(response, attempts))
                attempts += 1
                continue
            if 200 <= response.status_code < 300:
                return response.json_body or {}
            raise self._map_error(response)

    @staticmethod
    def _is_throttled(response: HttpResponse) -> bool:
        if response.status_code in (429, 503):
            return True
        payload = response.json_body or {}
        error = payload.get("error") or {}
        text = f"{error.get('code') or ''} {error.get('message') or ''}"
        return "Throttled" in text or "MailboxConcurrency" in text

    def _retry_delay(self, response: HttpResponse, attempts: int) -> float:
        delay = parse_retry_after(response.headers.get("Retry-After") if response.headers else None)
        if delay is not None:
            return delay
        # Exponential backoff with a little jitter so parallel callers don't re-collide.
        base = self._config.retry_delay_seconds * (2 ** attempts)
        return base + random.uniform(0, base / 4)

    async def _auth_headers(self) -> dict[str, str]:
        if self._token_source is None:
            raise AuthenticationError("missing access token")
        token = await self._token_source.get_token()
        return {
            "Authorization": f"Bearer {token.access_token}",
            "Accept": "application/json",
        }

    def _user_segment(self) -> str:
        """Graph addressing differs by credential mode: delegated tokens use ``/me``;
        app-only (client-credentials) tokens have no user context, so they must
        address the mailbox explicitly via ``/users/{email}``."""
        if self._token_source is not None and self._token_source.mode == "application":
            return f"users/{self._config.email_address or self._config.user_id}"
        return "me"

    def _user_path(self, path: str) -> str:
        segment = self._user_segment()
        if segment == "me":
            return path
        if path == "/me":
            return f"/{segment}"
        if path.startswith("/me/"):
            return f"/{segment}/{path[len('/me/'):]}"
        return path

    def _build_url(self, path_or_url: str) -> str:
        if path_or_url.startswith("http://") or path_or_url.startswith("https://"):
            return path_or_url
        return f"{self._config.base_url.rstrip('/')}/{path_or_url.lstrip('/')}"

    def _map_error(self, response: HttpResponse) -> Exception:
        payload = response.json_body or {}
        error = payload.get("error") or {}
        code = str(error.get("code") or "")
        message = str(error.get("message") or response.text or "request failed")
        if response.status_code == 401:
            return AuthenticationError(message)
        if response.status_code == 403 or code == "SendAsDenied":
            return AuthorizationError(message)
        if response.status_code == 410 or code.lower() in _DELTA_RESYNC_CODES:
            # A delta token Graph no longer keeps (410 Gone, "syncStateNotFound").
            return CursorExpiredError(message)
        if response.status_code == 404 or code == "MailboxNotFound":
            return EmailNotFoundError(message)
        if code == "ErrorFolderExists":
            return FolderExistsError(message)
        if response.status_code == 429:
            parsed = parse_retry_after(response.headers.get("Retry-After"))
            retry_after = int(parsed) if parsed else None
            return RateLimitError(message, retry_after=retry_after)
        if response.status_code == 503:
            return EmailConnectionError(message)
        return ProviderError(message)

    def _message_list_item_from_graph(self, payload: dict[str, Any]) -> MessageListItem:
        from_email = (payload.get("from") or {}).get("emailAddress") or {}
        from_address = from_email.get("address", "")
        # Graph echoes the address into `name` when there's no real display name;
        # treat that as "no display name" so the UI doesn't show the address twice.
        from_name = from_email.get("name") or None
        if from_name and from_name.strip().lower() == from_address.strip().lower():
            from_name = None
        return MessageListItem(
            provider_message_id=payload["id"],
            from_address=from_address,
            from_name=from_name,
            subject=payload.get("subject") or "",
            date=_parse_graph_datetime(payload.get("receivedDateTime")),
            snippet=payload.get("bodyPreview"),
            thread_id=payload.get("conversationId") or None,
            flags={
                "read": bool(payload.get("isRead")),
                "starred": ((payload.get("flag") or {}).get("flagStatus") == "flagged"),
            },
            labels=list(payload.get("categories") or []),
            has_attachments=bool(payload.get("hasAttachments")),
            attachment_count=int(payload.get("attachmentCount") or 0),
        )

    def _raw_message_from_graph(
        self, payload: dict[str, Any], attachments: list[AttachmentDescriptor]
    ) -> RawMessage:
        headers = {header["name"]: header["value"] for header in payload.get("internetMessageHeaders", [])}
        headers.setdefault("Message-ID", payload.get("internetMessageId") or "")
        headers.setdefault("Subject", payload.get("subject") or "")
        body = payload.get("body") or {}
        unique_body = payload.get("uniqueBody") or {}
        html_body = body.get("content") if str(body.get("contentType", "")).lower() == "html" else None
        text_body = body.get("content") if str(body.get("contentType", "")).lower() == "text" else None
        return RawMessage(
            provider_message_id=payload["id"],
            message_id=payload.get("internetMessageId"),
            raw_headers=headers,
            text_body=text_body,
            html_body=html_body,
            attachments=attachments,
            flags={
                "read": bool(payload.get("isRead")),
                "starred": ((payload.get("flag") or {}).get("flagStatus") == "flagged"),
            },
            folders=[payload.get("parentFolderId")] if payload.get("parentFolderId") else [],
            labels=list(payload.get("categories") or []),
            provider_metadata={
                **self._config.provider_metadata,
                "conversation_id": payload.get("conversationId"),
                "unique_body": unique_body.get("content"),
            },
        )

    def _graph_message_payload(self, message: OutboundMessage) -> dict[str, Any]:
        # Graph assigns the message's `internetMessageId` (Message-ID) itself and rejects
        # `internetMessageHeaders` whose name isn't `x-`/`X-`-prefixed — setting Message-ID,
        # In-Reply-To, or References here returns "header name '…' should start with 'x-'".
        # Threading is therefore done via the native createReply/createForward actions
        # (_native_draft_from), not RFC headers on a freshly built message. We emit no
        # custom headers here (none are x- prefixed).
        attachments = [
            {
                "@odata.type": "#microsoft.graph.fileAttachment",
                "name": attachment.filename,
                "contentType": attachment.mime_type,
                "contentBytes": base64.b64encode(attachment.content).decode("ascii"),
            }
            for attachment in message.attachments
        ]
        return {
            "subject": message.subject,
            "body": {
                "contentType": "HTML" if message.html_body else "Text",
                "content": message.html_body or message.text_body or "",
            },
            "toRecipients": [{"emailAddress": {"address": address}} for address in message.to],
            "ccRecipients": [{"emailAddress": {"address": address}} for address in message.cc],
            "bccRecipients": [{"emailAddress": {"address": address}} for address in message.bcc],
            "attachments": attachments,
        }

    async def _patch_categories(
        self,
        mailbox_id: str,
        provider_message_id: str,
        *,
        add: list[str] | None = None,
        remove: list[str] | None = None,
    ) -> None:
        self._ensure_mailbox(mailbox_id)
        payload = await self._request_json(
            "GET",
            f"/me/messages/{provider_message_id}",
            params={"$select": "categories"},
        )
        categories = set(payload.get("categories") or [])
        categories.update(add or [])
        categories.difference_update(remove or [])
        await self._request_json(
            "PATCH",
            f"/me/messages/{provider_message_id}",
            json_body={"categories": sorted(categories)},
        )


# Graph error codes that mean "this delta token is gone; start the sync again".
_DELTA_RESYNC_CODES = frozenset({"syncstatenotfound", "syncstateinvalid", "resyncrequired"})

# Graph caps mail-folder subscriptions at ~4230 minutes; request just under so the
# supervisor's renew loop has a comfortable margin before the provider expires it.
_GRAPH_SUBSCRIPTION_MINUTES = 4200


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


def _to_graph_datetime(value: datetime) -> str:
    """Render a datetime as the ISO-8601 ``...Z`` (UTC) form Graph expects."""
    from datetime import timezone as _timezone

    if value.tzinfo is None:
        value = value.replace(tzinfo=_timezone.utc)
    value = value.astimezone(_timezone.utc)
    return value.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _parse_graph_datetime(value: str | None):
    if not value:
        return utc_now()
    parsed = parsedate_to_datetime(value) if "," in value else None
    if parsed is not None:
        return parsed
    return utc_now() if value is None else __import__("datetime").datetime.fromisoformat(value.replace("Z", "+00:00"))
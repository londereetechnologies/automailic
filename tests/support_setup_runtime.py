from __future__ import annotations

import asyncio
from email.utils import parsedate_to_datetime

from automailic.bootstrap import build_encrypting_persistence, build_runtime_services, bootstrap_tenant
from automailic.conversation_manager import ConversationManager
from automailic.authz import stub_owner_roles
from automailic.domain import Mailbox, Tenant, User
from automailic.drivers.manager import PersistedMailboxDriverManager
from automailic.email import (
    AttachmentDescriptor,
    CredentialBundle,
    DriverCapabilities,
    FolderNode,
    MailboxDescriptor,
    MessageListItem,
    RawMessage,
)
from automailic.events import ApprovalGrantedPayload, EventSource, EventType, create_event
from automailic.persistence import SQLitePersistenceDriver, ensure_async_persistence
from automailic.tool_framework import ToolInvocationStatus


class FakeSetupDriver:
    def __init__(self) -> None:
        self.connected = False
        self.messages: dict[str, RawMessage] = {}
        self.attachment_bytes: dict[str, bytes] = {"att-1": b"name,amount\ntravel,1200\n"}
        self.sent_messages: list[object] = []
        self.drafts: dict[str, object] = {}
        self.sent_drafts: list[str] = []
        # Quick-triage side-effect tracking (archive/trash/flag/move).
        self.archived: list[str] = []
        self.deleted: list[tuple[str, bool]] = []
        self.moved: list[tuple[str, str]] = []
        self.flags_by_id: dict[str, dict[str, bool]] = {}
        self.created_folders: list[str] = []

    def connect(self, credentials: CredentialBundle) -> None:
        self.connected = True

    def disconnect(self) -> None:
        self.connected = False

    def list_mailboxes(self) -> list[MailboxDescriptor]:
        return [
            MailboxDescriptor(
                id="mailbox_a",
                address="ops@example.com",
                display_name="Ops",
                capabilities=DriverCapabilities(search="basic", labels=True, thread_grouping=True),
            )
        ]

    def get_mailbox(self, mailbox_id: str) -> MailboxDescriptor:
        if mailbox_id != "mailbox_a":
            raise KeyError(mailbox_id)
        return self.list_mailboxes()[0]

    def list_messages(
        self,
        mailbox_id: str,
        folder: str | None = None,
        page_cursor: str | None = None,
        page_size: int = 50,
        sort: str = "date_desc",
    ) -> list[MessageListItem]:
        del mailbox_id, page_cursor
        messages = [
            self._message_list_item(raw_message)
            for raw_message in self.messages.values()
            if folder is None or folder in raw_message.folders
        ]
        reverse = sort != "date_asc"
        messages.sort(key=lambda item: item.date, reverse=reverse)
        return messages[:page_size]

    def is_connected(self) -> bool:
        return self.connected

    def get_message_body(self, mailbox_id: str, provider_message_id: str, format: str = "html") -> str | None:
        message = self.get_message(mailbox_id, provider_message_id)
        if format == "html":
            return message.html_body or message.text_body
        return message.text_body or message.html_body

    def get_message_headers(self, mailbox_id: str, provider_message_id: str) -> dict[str, str]:
        return dict(self.get_message(mailbox_id, provider_message_id).raw_headers)

    def search_messages(
        self,
        mailbox_id: str,
        query: str,
        folder: str | None = None,
        page_cursor: str | None = None,
    ) -> list[MessageListItem]:
        del mailbox_id, page_cursor
        needle = query.lower()
        results = []
        for raw_message in self.messages.values():
            if folder is not None and folder not in raw_message.folders:
                continue
            haystack = " ".join(
                [
                    raw_message.raw_headers.get("From", ""),
                    raw_message.raw_headers.get("Subject", ""),
                    raw_message.text_body or "",
                ]
            ).lower()
            if needle in haystack:
                results.append(self._message_list_item(raw_message))
        results.sort(key=lambda item: item.date, reverse=True)
        return results

    def get_message(self, mailbox_id: str, provider_message_id: str) -> RawMessage:
        return self.messages[provider_message_id]

    def list_attachments(self, mailbox_id: str, provider_message_id: str):
        return self.messages[provider_message_id].attachments

    def get_attachment(self, mailbox_id: str, provider_message_id: str, attachment_id: str) -> bytes:
        return self.attachment_bytes[attachment_id]

    def send_message(self, mailbox_id: str, message: object) -> str:
        self.sent_messages.append(message)
        return f"sent-{len(self.sent_messages)}"

    def send_reply(self, mailbox_id: str, in_reply_to: str, message: object) -> str:
        self.sent_messages.append(message)
        return f"sent-reply-{len(self.sent_messages)}"

    def create_draft(self, mailbox_id: str, message: object) -> str:
        draft_id = f"prov-draft-{len(self.drafts) + 1}"
        self.drafts[draft_id] = message
        return draft_id

    def create_reply(self, mailbox_id: str, in_reply_to: str, message: object) -> str:
        return self.create_draft(mailbox_id, message)

    def create_forward(self, mailbox_id: str, original_message_id: str, message: object) -> str:
        return self.create_draft(mailbox_id, message)

    def update_draft(self, mailbox_id: str, draft_id: str, message: object) -> None:
        self.drafts[draft_id] = message

    def send_draft(self, mailbox_id: str, draft_id: str) -> str:
        self.sent_drafts.append(draft_id)
        return f"sent-draft-{draft_id}"

    def delete_draft(self, mailbox_id: str, draft_id: str) -> None:
        self.drafts.pop(draft_id, None)

    def archive_message(self, mailbox_id: str, provider_message_id: str) -> None:
        self.archived.append(provider_message_id)

    def delete_message(self, mailbox_id: str, provider_message_id: str, permanent: bool = False) -> None:
        self.deleted.append((provider_message_id, permanent))

    def set_flags(self, mailbox_id: str, provider_message_id: str, flags: dict[str, bool]) -> None:
        current = dict(self.flags_by_id.get(provider_message_id, self.messages[provider_message_id].flags))
        current.update(flags)
        self.flags_by_id[provider_message_id] = current

    def get_flags(self, mailbox_id: str, provider_message_id: str) -> dict[str, bool]:
        return dict(self.flags_by_id.get(provider_message_id, self.messages[provider_message_id].flags))

    def move_message(self, mailbox_id: str, provider_message_id: str, target_folder: str) -> None:
        self.moved.append((provider_message_id, target_folder))

    def list_folders(self, mailbox_id: str) -> list[str]:
        return ["INBOX", "Archive", *self.created_folders]

    def create_folder(self, mailbox_id: str, name: str, parent_id: str | None = None) -> str:
        path = f"{parent_id}/{name}" if parent_id else name
        if path not in self.created_folders:
            self.created_folders.append(path)
        return path

    def list_labels(self, mailbox_id: str) -> list[str]:
        return ["ops"]

    def list_folder_tree(self, mailbox_id: str) -> list[FolderNode]:
        return [
            FolderNode(
                id="INBOX",
                name="INBOX",
                unread=2,
                total=5,
                children=[
                    FolderNode(id="INBOX/Receipts", name="Receipts", parent_id="INBOX", unread=1, total=3),
                ],
            ),
            FolderNode(id="Archive", name="Archive", unread=0, total=10),
        ]

    def _message_list_item(self, raw_message: RawMessage) -> MessageListItem:
        parsed_date = parsedate_to_datetime(raw_message.raw_headers.get("Date", "Sat, 31 May 2026 12:00:00 +0000"))
        return MessageListItem(
            provider_message_id=raw_message.provider_message_id,
            from_address=raw_message.raw_headers.get("From", "unknown@example.com"),
            subject=raw_message.raw_headers.get("Subject", "(no subject)"),
            date=parsed_date,
            snippet=(raw_message.text_body or raw_message.html_body or "")[:160],
            flags=dict(raw_message.flags),
            labels=list(raw_message.labels),
            has_attachments=bool(raw_message.attachments),
            attachment_count=len(raw_message.attachments),
        )


def make_raw_message() -> RawMessage:
    return RawMessage(
        provider_message_id="provider-msg-1",
        message_id="root@example.com",
        raw_headers={
            "Message-ID": "<root@example.com>",
            "From": "Client <client@example.com>",
            "To": "Ops <ops@example.com>",
            "Subject": "Need expense review",
            "Date": "Sat, 31 May 2026 12:00:00 +0000",
        },
        text_body="Please review the attached expenses.",
        attachments=[
            AttachmentDescriptor(
                id="att-1",
                filename="expenses.csv",
                mime_type="text/csv",
                size_bytes=24,
            )
        ],
        flags={"read": False},
        folders=["INBOX"],
        labels=["ops"],
    )


def seed_setup_runtime(tmp_path, *, admin_mode: bool = True):
    persistence = SQLitePersistenceDriver(tmp_path / "setup.db")
    persistence.upsert_tenant(Tenant(id="tenant_a", name="Tenant A"))
    # The setup conversation runs as the owner/admin context, so mirror production:
    # the owner is the org config superuser (org_admin) and may write every scope.
    persistence.upsert_user(User(id="user_a", tenant_id="tenant_a", email="ops@example.com", roles=stub_owner_roles()))
    persistence.set_config("tenant_a", "automation.default_mode", "automated")
    persistence.upsert_mailbox(
        Mailbox(
            id="mailbox_a",
            tenant_id="tenant_a",
            user_id="user_a",
            provider="fake",
            address="ops@example.com",
        )
    )

    # Wrap for secret-at-rest before building the driver manager, so the manager's credential
    # provider reads through the same decrypting layer the runtime uses (T03.E1).
    persistence = build_encrypting_persistence(persistence)
    manager = ConversationManager(ensure_async_persistence(persistence))
    result = asyncio.run(manager.ingest_message("mailbox_a", make_raw_message()))
    fake_driver = FakeSetupDriver()
    fake_driver.messages["provider-msg-1"] = make_raw_message()
    runtime = build_runtime_services(
        persistence,
        driver_manager=PersistedMailboxDriverManager(
            persistence,
            provider_builders={"fake": lambda mailbox, connection, credential_provider: fake_driver},
        ),
    )
    asyncio.run(bootstrap_tenant(runtime, "tenant_a"))
    if admin_mode:
        # Config tools are admin-gated; the setup conversation acts as an admin/config context.
        conversation = persistence.get_conversation("tenant_a", result.conversation_id)
        persistence.upsert_conversation(
            conversation.model_copy(
                update={
                    "metadata": {
                        **conversation.metadata,
                        "admin_mode": {"active": True, "requested": True, "granted_by": "test"},
                    }
                }
            )
        )
    return runtime, fake_driver, result.conversation_id


def grant_tool_approval(runtime, conversation_id: str, request_id: str) -> None:
    asyncio.run(
        runtime.conversation_manager.append_event(
            "tenant_a",
            conversation_id,
            create_event(
                conversation_id,
                EventType.APPROVAL_GRANTED,
                EventSource(kind="user", identity="user_a"),
                ApprovalGrantedPayload(request_id=request_id, granted_by="user_a"),
            ),
            dispatch_wake=False,
        )
    )


def invoke_with_approval(runtime, conversation_id: str, run_id: str, tool_name: str, arguments: dict[str, object]):
    outcome = asyncio.run(runtime.tool_registry.invoke_tool(conversation_id, run_id, tool_name, arguments))
    if outcome.status != ToolInvocationStatus.PENDING_APPROVAL:
        return outcome
    grant_tool_approval(runtime, conversation_id, outcome.approval_request_id or "missing")
    return asyncio.run(
        runtime.tool_registry.invoke_tool(
            conversation_id,
            run_id,
            tool_name,
            arguments,
            approval_request_id=outcome.approval_request_id,
            call_id=outcome.call_id,
        )
    )
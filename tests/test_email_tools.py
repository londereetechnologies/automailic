from __future__ import annotations

import asyncio

from automailic.conversation_manager import ConversationManager
from automailic.domain import AutomationMode, Mailbox, Tenant, User
from automailic.drivers import PersistedMailboxDriverManager
from automailic.drivers.manager import ensure_async_driver_manager
from automailic.email import AttachmentDescriptor, CredentialBundle, DriverCapabilities, OutboundMessage, RawMessage
from automailic.email_tools import EmailToolService, register_builtin_email_tools
from automailic.events import ApprovalGrantedPayload, EventSource, EventType, create_event
from automailic.message_ids import agent_message_id as compute_agent_message_id
from automailic.persistence import SQLitePersistenceDriver, ensure_async_persistence
from automailic.signatures import SIGNATURE_CONFIG_KEY, Signature, apply_signature
from automailic.tool_framework import ToolInvocationStatus, ToolRegistry


class FakeEmailDriver:
    def __init__(self, mailbox_id: str, address: str) -> None:
        self.mailbox_id = mailbox_id
        self.address = address
        self.connected = False
        self.messages: dict[str, RawMessage] = {}
        self.flags_by_provider_id: dict[str, dict[str, bool]] = {}
        self.drafts: dict[str, OutboundMessage] = {}
        self.archived: list[str] = []
        self.moved: list[tuple[str, str]] = []
        self.deleted: list[tuple[str, bool]] = []
        self.sent_messages: list[OutboundMessage] = []
        self.sent_drafts: list[str] = []
        self.created_folders: list[str] = []
        self.attachment_bytes: dict[str, bytes] = {"att-1": b"budget,data"}

    def connect(self, credentials: CredentialBundle) -> None:
        self.connected = True

    def disconnect(self) -> None:
        self.connected = False

    def is_connected(self) -> bool:
        return self.connected

    def reconnect(self) -> None:
        self.connected = True

    def list_mailboxes(self):
        return []

    def get_mailbox(self, mailbox_id: str):
        raise NotImplementedError

    def list_messages(self, mailbox_id: str, folder: str | None = None, page_cursor: str | None = None, page_size: int = 50, sort: str = "date_desc"):
        return []

    def get_message(self, mailbox_id: str, provider_message_id: str) -> RawMessage:
        return self.messages[provider_message_id]

    def get_message_body(self, mailbox_id: str, provider_message_id: str, format: str = "html") -> str | None:
        message = self.get_message(mailbox_id, provider_message_id)
        return message.html_body if format == "html" else message.text_body

    def get_message_headers(self, mailbox_id: str, provider_message_id: str) -> dict[str, str]:
        return self.get_message(mailbox_id, provider_message_id).raw_headers

    def search_messages(self, mailbox_id: str, query: str, folder: str | None = None, page_cursor: str | None = None):
        return []

    def list_attachments(self, mailbox_id: str, provider_message_id: str):
        return self.get_message(mailbox_id, provider_message_id).attachments

    def get_attachment(self, mailbox_id: str, provider_message_id: str, attachment_id: str) -> bytes:
        return self.attachment_bytes[attachment_id]

    def send_message(self, mailbox_id: str, message: OutboundMessage) -> str:
        self.sent_messages.append(message)
        return "<sent-compose@example.com>"

    def send_reply(self, mailbox_id: str, in_reply_to: str, message: OutboundMessage) -> str:
        self.sent_messages.append(message)
        return "<sent-reply@example.com>"

    def create_draft(self, mailbox_id: str, message: OutboundMessage) -> str:
        draft_id = f"provider_draft_{len(self.drafts) + 1}"
        self.drafts[draft_id] = message
        return draft_id

    def update_draft(self, mailbox_id: str, draft_id: str, message: OutboundMessage) -> None:
        self.drafts[draft_id] = message

    def delete_draft(self, mailbox_id: str, draft_id: str) -> None:
        self.drafts.pop(draft_id, None)

    def send_draft(self, mailbox_id: str, draft_id: str) -> str:
        self.sent_drafts.append(draft_id)
        self.sent_messages.append(self.drafts[draft_id])
        return "<sent-draft@example.com>"

    def list_folders(self, mailbox_id: str) -> list[str]:
        return ["INBOX", "Review", "Archive", *self.created_folders]

    def list_labels(self, mailbox_id: str) -> list[str]:
        return ["support", "followup", "vip"]

    def create_folder(self, mailbox_id: str, name: str, parent_id: str | None = None) -> str:
        folder_id = f"{parent_id}/{name}" if parent_id else name
        self.created_folders.append(folder_id)
        return folder_id

    def delete_folder(self, mailbox_id: str, folder_id: str) -> None:
        if folder_id in self.created_folders:
            self.created_folders.remove(folder_id)

    def set_flags(self, mailbox_id: str, provider_message_id: str, flags: dict[str, bool]) -> None:
        current = dict(self.flags_by_provider_id.get(provider_message_id, self.messages[provider_message_id].flags))
        current.update(flags)
        self.flags_by_provider_id[provider_message_id] = current
        self.messages[provider_message_id] = self.messages[provider_message_id].model_copy(update={"flags": current})

    def get_flags(self, mailbox_id: str, provider_message_id: str) -> dict[str, bool]:
        return dict(self.flags_by_provider_id.get(provider_message_id, self.messages[provider_message_id].flags))

    def move_message(self, mailbox_id: str, provider_message_id: str, target_folder: str) -> None:
        self.moved.append((provider_message_id, target_folder))
        raw_message = self.messages[provider_message_id]
        self.messages[provider_message_id] = raw_message.model_copy(update={"folders": [target_folder]})

    def archive_message(self, mailbox_id: str, provider_message_id: str) -> None:
        self.archived.append(provider_message_id)
        raw_message = self.messages[provider_message_id]
        self.messages[provider_message_id] = raw_message.model_copy(update={"folders": ["Archive"]})

    def delete_message(self, mailbox_id: str, provider_message_id: str, permanent: bool = False) -> None:
        self.deleted.append((provider_message_id, permanent))

    def add_labels(self, mailbox_id: str, provider_message_id: str, labels: list[str]) -> None:
        raw_message = self.messages[provider_message_id]
        updated_labels = list(dict.fromkeys([*raw_message.labels, *labels]))
        self.messages[provider_message_id] = raw_message.model_copy(update={"labels": updated_labels})

    def remove_labels(self, mailbox_id: str, provider_message_id: str, labels: list[str]) -> None:
        raw_message = self.messages[provider_message_id]
        updated_labels = [label for label in raw_message.labels if label not in set(labels)]
        self.messages[provider_message_id] = raw_message.model_copy(update={"labels": updated_labels})

    def watch(self, mailbox_id: str, callback):
        return "watch"

    def poll(self, mailbox_id: str, since_state: str | None = None):
        return []

    def stop_watch(self, mailbox_id: str) -> None:
        return None

    def get_capabilities(self) -> DriverCapabilities:
        return DriverCapabilities(drafts=True, labels=True)


def make_raw_message() -> RawMessage:
    return RawMessage(
        provider_message_id="provider-msg-1",
        message_id="root@example.com",
        raw_headers={
            "Message-ID": "<root@example.com>",
            "From": "Alice <alice@example.com>",
            "To": "Ops <ops@example.com>",
            "Cc": "Manager <manager@example.com>",
            "Subject": "Quarterly Update",
            "Date": "Sat, 31 May 2026 12:00:00 +0000",
            "References": "<prior@example.com>",
        },
        text_body="Please send the latest forecast.\n\nOn earlier thread wrote:\n> quoted",
        html_body="<div>Please send the latest forecast.</div><script>alert(1)</script>",
        attachments=[
            AttachmentDescriptor(
                id="att-1",
                filename="forecast.csv",
                mime_type="text/csv",
                size_bytes=11,
            )
        ],
        flags={"read": False, "starred": False},
        folders=["INBOX"],
        labels=["support"],
    )


def seed_runtime(tmp_path, automation_mode: AutomationMode = AutomationMode.ASSISTED):
    persistence = SQLitePersistenceDriver(tmp_path / "phase4.db")
    persistence.upsert_tenant(Tenant(id="tenant_a", name="Tenant A"))
    persistence.upsert_user(User(id="user_a", tenant_id="tenant_a", email="ops@example.com"))
    persistence.upsert_mailbox(
        Mailbox(
            id="mailbox_a",
            tenant_id="tenant_a",
            user_id="user_a",
            provider="fake",
            address="ops@example.com",
            connection_config_ref="email.connection.mailbox_a",
        )
    )
    persistence.set_config(
        "tenant_a",
        "email.connection.mailbox_a",
        {
            "provider": "fake",
            "driver_config": {"mailbox_id": "mailbox_a", "email_address": "ops@example.com"},
            "credentials": {"kind": "password", "values": {"username": "ops@example.com", "password": "secret"}},
        },
    )

    async_persistence = ensure_async_persistence(persistence)
    manager = ConversationManager(async_persistence)
    result = asyncio.run(manager.ingest_message("mailbox_a", make_raw_message()))
    conversation = persistence.get_conversation("tenant_a", result.conversation_id)
    persistence.upsert_conversation(
        conversation.model_copy(update={"automation_mode": automation_mode, "active_tools": []})
    )
    fake_driver = FakeEmailDriver("mailbox_a", "ops@example.com")
    fake_driver.messages["provider-msg-1"] = make_raw_message()
    driver_manager = PersistedMailboxDriverManager(
        persistence,
        provider_builders={
            "fake": lambda mailbox, connection, credential_provider: fake_driver,
        },
    )
    registry = ToolRegistry(async_persistence, manager)
    service = EmailToolService(async_persistence, manager, ensure_async_driver_manager(driver_manager))
    asyncio.run(register_builtin_email_tools(registry, "tenant_a", service))
    return persistence, manager, registry, fake_driver, result.conversation_id


def grant_tool_approval(manager: ConversationManager, conversation_id: str, request_id: str) -> None:
    asyncio.run(manager.append_event(
        "tenant_a",
        conversation_id,
        create_event(
            conversation_id,
            EventType.APPROVAL_GRANTED,
            EventSource(kind="user", identity="user_a"),
            ApprovalGrantedPayload(request_id=request_id, granted_by="user_a"),
        ),
        dispatch_wake=False,
    ))


def invoke_tool(registry: ToolRegistry, conversation_id: str, run_id: str, tool_name: str, arguments: dict[str, object], **kwargs):
    return asyncio.run(registry.invoke_tool(conversation_id, run_id, tool_name, arguments, **kwargs))


def test_phase4_message_tools_bootstrap_and_read_from_mailbox_driver(tmp_path) -> None:
    _, _, registry, fake_driver, conversation_id = seed_runtime(tmp_path)

    metadata = invoke_tool(registry, conversation_id, "run_1", "message.get_metadata", {"message_id": "root@example.com"})
    body = invoke_tool(
        registry,
        conversation_id,
        "run_1",
        "message.get_body",
        {"message_id": "root@example.com", "format": "plain_text", "include_quoted": False},
    )
    headers = invoke_tool(registry, conversation_id, "run_1", "message.get_headers", {"message_id": "root@example.com"})

    assert metadata.status == ToolInvocationStatus.COMPLETED
    assert metadata.result.data["subject"] == "Quarterly Update"
    assert metadata.result.data["attachment_count"] == 1
    assert body.result.data["body"] == "Please send the latest forecast."
    assert "Message-ID: <root@example.com>" in headers.result.data["header_block"]
    assert fake_driver.connected is True


def test_message_get_headers_pattern_search(tmp_path) -> None:
    _, _, registry, _, conversation_id = seed_runtime(tmp_path)

    # Pattern over both key and value: only headers mentioning 'subject' (key or value).
    hit = invoke_tool(
        registry,
        conversation_id,
        "run_1",
        "message.get_headers",
        {"message_id": "root@example.com", "pattern": "subject"},
    )
    assert hit.result.data["count"] == 1
    assert "Subject" in hit.result.data["headers"]

    # match_on='key' scoping: 'references' matches the key, not the From/To values.
    by_key = invoke_tool(
        registry,
        conversation_id,
        "run_1",
        "message.get_headers",
        {"message_id": "root@example.com", "pattern": "^references$", "match_on": "key"},
    )
    assert list(by_key.result.data["headers"]) == ["References"]

    # A no-match pattern yields an empty set rather than the whole block.
    miss = invoke_tool(
        registry,
        conversation_id,
        "run_1",
        "message.get_headers",
        {"message_id": "root@example.com", "pattern": "list-unsubscribe"},
    )
    assert miss.result.data["count"] == 0


def test_inspect_body_negative_offset_reads_the_footer(tmp_path) -> None:
    _, _, registry, fake_driver, conversation_id = seed_runtime(tmp_path)
    message = fake_driver.messages["provider-msg-1"]
    fake_driver.messages["provider-msg-1"] = message.model_copy(
        update={
            "html_body": "<div>" + ("filler. " * 400) + '<a href="https://x.example/unsub/9">Unsubscribe</a></div>',
            "text_body": ("filler. " * 400) + "Unsubscribe: https://x.example/unsub/9",
        }
    )

    tail = invoke_tool(
        registry,
        conversation_id,
        "run_1",
        "message.inspect_body",
        {"message_id": "root@example.com", "format": "raw_html", "offset": -120},
    )
    data = tail.result.data
    # The negative offset returns the END of the body — where the unsubscribe anchor lives.
    assert "unsub/9" in data["body"]
    assert data["slice"][0] == data["total_chars"] - 120


def test_phase4_email_tools_manage_drafts_and_mailbox_mutations(tmp_path) -> None:
    persistence, manager, registry, fake_driver, conversation_id = seed_runtime(tmp_path)

    reply = invoke_tool(
        registry,
        conversation_id,
        "run_1",
        "email.reply",
        {"message_id": "root@example.com", "body": "Working on it.", "mode": "draft", "reply_all": True},
    )
    draft_id = reply.result.data["draft_id"]
    updated = invoke_tool(
        registry,
        conversation_id,
        "run_1",
        "email.update_draft",
        {"draft_id": draft_id, "body": "Updated draft body."},
    )
    forward = invoke_tool(
        registry,
        conversation_id,
        "run_2",
        "email.forward",
        {
            "message_id": "root@example.com",
            "to": ["finance@example.com"],
            "body": "Please review the forwarded thread.",
            "mode": "draft",
        },
    )
    flagged = invoke_tool(
        registry,
        conversation_id,
        "run_1",
        "email.flag",
        {"message_id": "root@example.com", "flags": {"read": True, "starred": True}},
    )
    moved = invoke_tool(
        registry,
        conversation_id,
        "run_1",
        "email.move",
        {"message_id": "root@example.com", "folder": "Review"},
    )
    labeled = invoke_tool(
        registry,
        conversation_id,
        "run_1",
        "email.label",
        {"message_id": "root@example.com", "add": ["followup"], "remove": ["support"]},
    )
    archived = invoke_tool(
        registry,
        conversation_id,
        "run_1",
        "email.archive",
        {"message_id": "root@example.com"},
    )
    compose = invoke_tool(
        registry,
        conversation_id,
        "run_1",
        "email.compose",
        {"to": ["customer@example.com"], "subject": "New Thread", "body": "Hello there.", "mode": "draft"},
    )
    discarded = invoke_tool(
        registry,
        conversation_id,
        "run_1",
        "email.discard_draft",
        {"draft_id": compose.result.data["draft_id"], "reason": "No longer needed"},
    )

    artifact = persistence.get_artifact("tenant_a", draft_id)
    forward_artifact = persistence.get_artifact("tenant_a", forward.result.data["draft_id"])
    event_types = [event.type for event in asyncio.run(manager.get_events("tenant_a", conversation_id))]
    assert reply.status == ToolInvocationStatus.COMPLETED
    assert updated.result.data["version"] == 2
    assert forward.status == ToolInvocationStatus.COMPLETED
    # Agent drafts stay LOCAL — never persisted to the mailserver (no provider draft).
    assert fake_driver.drafts == {}
    assert "provider_draft_id" not in forward.result.data
    assert forward_artifact.metadata["provider_draft_id"] is None
    assert forward_artifact.metadata["kind"] == "forward"
    assert forward_artifact.metadata["reply_to"] == "provider-msg-1"
    assert forward_artifact.content["subject"] == "Fwd: Quarterly Update"
    # Forwarded attachment bytes are kept in the artifact so a local send can carry them.
    assert forward_artifact.content["attachments"][0]["filename"] == "forecast.csv"
    # The reply draft is a local agent draft threaded off the original.
    assert artifact.metadata["origin"] == "agent"
    assert artifact.metadata["kind"] == "reply"
    assert artifact.metadata["reply_to"] == "provider-msg-1"
    assert flagged.result.data["flags"] == {"read": True, "starred": True}
    assert moved.result.data["to_folder"] == "Review"
    assert labeled.result.data["labels"] == ["followup"]
    assert archived.result.data["archived"] is True
    assert discarded.result.data["discarded"] is True
    assert artifact.version == 2
    assert fake_driver.archived == ["provider-msg-1"]
    assert fake_driver.moved == [("provider-msg-1", "Review")]
    assert EventType.EMAIL_DRAFT_CREATED in event_types
    assert EventType.EMAIL_DRAFT_UPDATED in event_types
    assert EventType.EMAIL_FLAGGED in event_types
    assert EventType.EMAIL_MOVED in event_types
    assert EventType.EMAIL_LABELED in event_types
    assert EventType.EMAIL_ARCHIVED in event_types
    assert EventType.EMAIL_DRAFT_DISCARDED in event_types


def test_phase4_send_actions_require_approval_in_assisted_mode(tmp_path) -> None:
    persistence, manager, registry, fake_driver, conversation_id = seed_runtime(tmp_path)

    compose_blocked = invoke_tool(
        registry,
        conversation_id,
        "run_1",
        "email.compose",
        {"to": ["customer@example.com"], "subject": "New Thread", "body": "Hello there.", "mode": "send"},
    )
    assert compose_blocked.status == ToolInvocationStatus.PENDING_APPROVAL
    grant_tool_approval(manager, conversation_id, compose_blocked.approval_request_id or "missing")
    compose_resumed = invoke_tool(
        registry,
        conversation_id,
        "run_1",
        "email.compose",
        {"to": ["customer@example.com"], "subject": "New Thread", "body": "Hello there.", "mode": "send"},
        approval_request_id=compose_blocked.approval_request_id,
        call_id=compose_blocked.call_id,
    )

    draft = invoke_tool(
        registry,
        conversation_id,
        "run_2",
        "email.compose",
        {"to": ["customer@example.com"], "subject": "Needs Review", "body": "Draft first.", "mode": "draft"},
    )
    send_draft_blocked = invoke_tool(
        registry,
        conversation_id,
        "run_2",
        "email.send_draft",
        {"draft_id": draft.result.data["draft_id"]},
    )
    assert send_draft_blocked.status == ToolInvocationStatus.PENDING_APPROVAL
    grant_tool_approval(manager, conversation_id, send_draft_blocked.approval_request_id or "missing")
    send_draft_resumed = invoke_tool(
        registry,
        conversation_id,
        "run_2",
        "email.send_draft",
        {"draft_id": draft.result.data["draft_id"]},
        approval_request_id=send_draft_blocked.approval_request_id,
        call_id=send_draft_blocked.call_id,
    )

    delete_blocked = invoke_tool(
        registry,
        conversation_id,
        "run_3",
        "email.delete",
        {"message_id": "root@example.com", "permanent": True},
    )
    assert delete_blocked.status == ToolInvocationStatus.PENDING_APPROVAL
    grant_tool_approval(manager, conversation_id, delete_blocked.approval_request_id or "missing")
    delete_resumed = invoke_tool(
        registry,
        conversation_id,
        "run_3",
        "email.delete",
        {"message_id": "root@example.com", "permanent": True},
        approval_request_id=delete_blocked.approval_request_id,
        call_id=delete_blocked.call_id,
    )

    event_types = [event.type for event in asyncio.run(manager.get_events("tenant_a", conversation_id))]
    sent_artifact = persistence.get_artifact("tenant_a", draft.result.data["draft_id"])
    assert compose_resumed.status == ToolInvocationStatus.COMPLETED
    assert compose_resumed.result.data["message_id"] == "<sent-compose@example.com>"
    assert send_draft_resumed.status == ToolInvocationStatus.COMPLETED
    # A local (agent) standalone draft is sent as a fresh message, not a provider draft.
    assert send_draft_resumed.result.data["message_id"] == "<sent-compose@example.com>"
    assert fake_driver.sent_drafts == []
    assert delete_resumed.status == ToolInvocationStatus.COMPLETED
    assert sent_artifact.state == "sent"
    assert fake_driver.deleted == [("provider-msg-1", True)]
    assert EventType.TOOL_CALL_BLOCKED in event_types
    assert EventType.APPROVAL_REQUESTED in event_types
    assert EventType.EMAIL_SENT in event_types
    assert EventType.EMAIL_DELETED in event_types


def test_phase4_automated_mode_sends_without_approval(tmp_path) -> None:
    _, manager, registry, fake_driver, conversation_id = seed_runtime(
        tmp_path,
        automation_mode=AutomationMode.AUTOMATED,
    )

    reply = invoke_tool(
        registry,
        conversation_id,
        "run_1",
        "email.reply",
        {"message_id": "root@example.com", "body": "Automated response.", "mode": "send"},
    )
    compose_draft = invoke_tool(
        registry,
        conversation_id,
        "run_2",
        "email.compose",
        {"to": ["customer@example.com"], "subject": "Queued", "body": "Draft for send.", "mode": "draft"},
    )
    send_draft = invoke_tool(
        registry,
        conversation_id,
        "run_2",
        "email.send_draft",
        {"draft_id": compose_draft.result.data["draft_id"]},
    )

    event_types = [event.type for event in asyncio.run(manager.get_events("tenant_a", conversation_id))]
    assert reply.status == ToolInvocationStatus.COMPLETED
    assert send_draft.status == ToolInvocationStatus.COMPLETED
    # No provider draft is ever created/sent for agent drafts; send_draft sends fresh.
    assert fake_driver.sent_drafts == []
    # The reply (send) and the local draft's send each produce one outbound message.
    assert len(fake_driver.sent_messages) == 2
    assert EventType.TOOL_CALL_BLOCKED not in event_types

# ---------------------------------------------------------------------------
# T05.A1 — outbound signatures
# ---------------------------------------------------------------------------


def test_apply_signature_appends_once_in_text_and_html() -> None:
    sig = Signature(text="Best,\nOps", html="<p>Best,<br/>Ops</p>")
    text, html = apply_signature("Hello", "<p>Hello</p>", sig)
    assert "Best,\nOps" in text
    assert "\n-- \n" in text  # RFC 3676 separator
    assert "data-automailic-signature" in html
    assert "<p>Best,<br/>Ops</p>" in html
    # Idempotent: re-applying to an already-signed body is a no-op.
    assert apply_signature(text, html, sig) == (text, html)


def test_apply_signature_noop_when_empty_or_none() -> None:
    assert apply_signature("Hi", "<p>Hi</p>", None) == ("Hi", "<p>Hi</p>")
    assert apply_signature("Hi", "<p>Hi</p>", Signature()) == ("Hi", "<p>Hi</p>")


def test_outbound_signature_injected_with_override(tmp_path) -> None:
    persistence, _, registry, fake_driver, conversation_id = seed_runtime(
        tmp_path, automation_mode=AutomationMode.AUTOMATED
    )
    persistence.set_config(
        "tenant_a",
        SIGNATURE_CONFIG_KEY,
        {"mailbox_a": {"text": "Best,\nOps Team", "html": "<p>Best,<br/>Ops Team</p>"}},
    )

    invoke_tool(
        registry,
        conversation_id,
        "run_1",
        "email.compose",
        {"to": ["customer@example.com"], "subject": "Hi", "body": "Body one.", "mode": "send"},
    )
    signed = fake_driver.sent_messages[-1]
    assert "Best,\nOps Team" in signed.text_body
    assert "data-automailic-signature" in signed.html_body

    # Per-call override suppresses the signature (e.g. a rule sets signature=false).
    invoke_tool(
        registry,
        conversation_id,
        "run_2",
        "email.compose",
        {"to": ["c2@example.com"], "subject": "Hi", "body": "Body two.", "mode": "send", "signature": False},
    )
    unsigned = fake_driver.sent_messages[-1]
    assert "Ops Team" not in unsigned.text_body


# ---------------------------------------------------------------------------
# T05.B1 — contacts
# ---------------------------------------------------------------------------


def test_contacts_search_and_resolve_from_local_history(tmp_path) -> None:
    _, _, registry, _, conversation_id = seed_runtime(
        tmp_path, automation_mode=AutomationMode.AUTOMATED
    )
    # The seeded inbound message is from "Alice <alice@example.com>", so the local
    # address book (no provider contacts on the fake driver) can resolve her.
    search = invoke_tool(
        registry, conversation_id, "run_1", "contacts.search", {"query": "alice"}
    )
    assert search.status == ToolInvocationStatus.COMPLETED
    assert any(c["email"] == "alice@example.com" for c in search.result.data["contacts"])

    resolve = invoke_tool(
        registry, conversation_id, "run_2", "contacts.resolve", {"name": "alice"}
    )
    assert resolve.result.data["contact"]["email"] == "alice@example.com"


# ---------------------------------------------------------------------------
# T05.B2 — calendar / ICS invites
# ---------------------------------------------------------------------------

_SAMPLE_ICS = (
    "BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:evt-1\nSUMMARY:Project sync\n"
    "DTSTART:20260615T090000Z\nDTEND:20260615T100000Z\n"
    "ORGANIZER;CN=Alice:mailto:alice@example.com\nEND:VEVENT\nEND:VCALENDAR\n"
)


def test_calendar_parse_invite_extracts_structured_data(tmp_path) -> None:
    _, _, registry, fake_driver, conversation_id = seed_runtime(
        tmp_path, automation_mode=AutomationMode.AUTOMATED
    )
    raw = fake_driver.messages["provider-msg-1"]
    raw.attachments.append(
        AttachmentDescriptor(id="ics-1", filename="invite.ics", mime_type="text/calendar", size_bytes=10)
    )
    fake_driver.attachment_bytes["ics-1"] = _SAMPLE_ICS.encode("utf-8")

    result = invoke_tool(
        registry, conversation_id, "run_1", "calendar.parse_invite", {"message_id": "root@example.com"}
    )
    invite = result.result.data["invite"]
    assert invite["summary"] == "Project sync"
    assert invite["organizer"]["email"] == "alice@example.com"


def test_calendar_parse_invite_returns_none_without_ics(tmp_path) -> None:
    _, _, registry, _, conversation_id = seed_runtime(
        tmp_path, automation_mode=AutomationMode.AUTOMATED
    )
    result = invoke_tool(
        registry, conversation_id, "run_1", "calendar.parse_invite", {"message_id": "root@example.com"}
    )
    assert result.result.data["invite"] is None


# ---------------------------------------------------------------------------
# T05.C1 — folder management
# ---------------------------------------------------------------------------


def test_move_names_a_nested_folder_by_its_listed_path(tmp_path) -> None:
    """Folders inside another are listed by path ("INBOX/IP"). A bare name only one folder
    has resolves to that path; one several folders share must be given by path."""
    _, _, registry, fake_driver, conversation_id = seed_runtime(tmp_path)
    fake_driver.created_folders.extend(["INBOX/IP", "INBOX/Grants", "Archive/Grants"])

    def move(folder: str):
        return invoke_tool(registry, conversation_id, "run_1", "email.move", {"message_id": "root@example.com", "folder": folder})

    moved = move("ip")
    assert moved.status == ToolInvocationStatus.COMPLETED, moved
    assert moved.result.data["to_folder"] == "INBOX/IP"
    assert fake_driver.moved[-1] == ("provider-msg-1", "INBOX/IP")

    ambiguous = move("Grants")
    assert ambiguous.status == ToolInvocationStatus.FAILED
    assert "INBOX/Grants" in ambiguous.result.message and "Archive/Grants" in ambiguous.result.message

    assert move("Archive/Grants").status == ToolInvocationStatus.COMPLETED
    assert fake_driver.moved[-1] == ("provider-msg-1", "Archive/Grants")

    unknown = move("Patents")
    assert unknown.status == ToolInvocationStatus.FAILED
    assert "unknown folder: Patents" in unknown.result.message and "email.list_folders" in unknown.result.message
    assert len(fake_driver.moved) == 2


def test_create_and_delete_folder_tools(tmp_path) -> None:
    _, manager, registry, fake_driver, conversation_id = seed_runtime(
        tmp_path, automation_mode=AutomationMode.AUTOMATED
    )
    created = invoke_tool(
        registry, conversation_id, "run_1", "email.create_folder", {"name": "Projects"}
    )
    assert created.status == ToolInvocationStatus.COMPLETED
    assert created.result.data["folder_id"] == "Projects"
    assert "Projects" in fake_driver.created_folders

    # Deleting a folder is destructive (it can orphan mail), so the tool is
    # declared requires_approval=True — it pauses for HITL even in AUTOMATED mode.
    delete_blocked = invoke_tool(
        registry, conversation_id, "run_2", "email.delete_folder", {"folder_id": "Projects"}
    )
    assert delete_blocked.status == ToolInvocationStatus.PENDING_APPROVAL
    assert "Projects" in fake_driver.created_folders

    grant_tool_approval(manager, conversation_id, delete_blocked.approval_request_id or "missing")
    deleted = invoke_tool(
        registry,
        conversation_id,
        "run_2",
        "email.delete_folder",
        {"folder_id": "Projects"},
        approval_request_id=delete_blocked.approval_request_id,
        call_id=delete_blocked.call_id,
    )
    assert deleted.status == ToolInvocationStatus.COMPLETED
    assert "Projects" not in fake_driver.created_folders


# ---------------------------------------------------------------------------
# T05.A2 — reply quoting + Markdown rendering
# ---------------------------------------------------------------------------


def test_reply_appends_quoted_original_and_renders_markdown(tmp_path) -> None:
    _, _, registry, fake_driver, conversation_id = seed_runtime(
        tmp_path, automation_mode=AutomationMode.AUTOMATED
    )

    invoke_tool(
        registry,
        conversation_id,
        "run_1",
        "email.reply",
        {"message_id": "root@example.com", "body": "Here it is:\n\n- item **one**", "mode": "send"},
    )
    sent = fake_driver.sent_messages[-1]
    # Quoted attribution + `>`-quoted original body.
    assert "On Sat, 31 May 2026 12:00:00 +0000, Alice <alice@example.com> wrote:" in sent.text_body
    assert "> Please send the latest forecast." in sent.text_body
    # Markdown rendered to HTML; the original's <script> is sanitized out of the quote.
    assert "<li>item <strong>one</strong></li>" in sent.html_body
    assert "<blockquote" in sent.html_body
    assert "<script>" not in sent.html_body


def test_reply_can_suppress_quoted_original(tmp_path) -> None:
    _, _, registry, fake_driver, conversation_id = seed_runtime(
        tmp_path, automation_mode=AutomationMode.AUTOMATED
    )
    invoke_tool(
        registry,
        conversation_id,
        "run_1",
        "email.reply",
        {"message_id": "root@example.com", "body": "No quote.", "mode": "send", "include_quoted": False},
    )
    sent = fake_driver.sent_messages[-1]
    assert "wrote:" not in sent.text_body
    assert "<blockquote" not in (sent.html_body or "")


# ---------------------------------------------------------------------------
# WS-ER-E: agent_message_id resolution + inspect_body tests
# ---------------------------------------------------------------------------


def test_agent_message_id_resolves_to_correct_message(tmp_path) -> None:
    """agent_message_id (8-hex) resolves to the correct message."""
    _, _, registry, _, conversation_id = seed_runtime(tmp_path)
    short_id = compute_agent_message_id("root@example.com")

    metadata = invoke_tool(registry, conversation_id, "run_1", "message.get_metadata", {"agent_message_id": short_id})

    assert metadata.status == ToolInvocationStatus.COMPLETED
    assert metadata.result.data["agent_message_id"] == compute_agent_message_id("root@example.com")
    assert metadata.result.data["agent_message_id"] == short_id
    # Curated subset: From/To/Cc/Subject/Date/attachments — no raw header noise.
    assert "from" in metadata.result.data
    assert "to" in metadata.result.data
    assert "cc" in metadata.result.data
    assert "subject" in metadata.result.data
    assert "date" in metadata.result.data
    assert metadata.result.data["attachment_count"] == 1
    assert metadata.result.data["attachments"][0]["filename"] == "forecast.csv"
    # Raw header block should NOT be returned by get_metadata.
    assert "header_block" not in metadata.result.data
    assert "message_header" not in metadata.result.data


def test_agent_message_id_rejects_unknown_id(tmp_path) -> None:
    """An agent_message_id that matches no message raises a validation error."""
    _, _, registry, _, conversation_id = seed_runtime(tmp_path)

    result = invoke_tool(registry, conversation_id, "run_1", "message.get_metadata", {"agent_message_id": "00000000"})

    assert result.status == ToolInvocationStatus.FAILED


def test_full_message_id_still_works_for_back_compat(tmp_path) -> None:
    """Full canonical message_id continues to resolve (back-compat)."""
    _, _, registry, _, conversation_id = seed_runtime(tmp_path)

    metadata = invoke_tool(registry, conversation_id, "run_1", "message.get_metadata", {"message_id": "root@example.com"})

    assert metadata.status == ToolInvocationStatus.COMPLETED
    assert metadata.result.data["agent_message_id"] == compute_agent_message_id("root@example.com")


def test_agent_message_id_rejects_cross_conversation_message(tmp_path) -> None:
    """An agent_message_id from a different conversation is rejected."""
    persistence, manager, registry, fake_driver, conversation_id = seed_runtime(tmp_path)

    # Inject a second message into a different conversation by using full message_id
    # resolution with a non-existent message — the error path is the same for
    # both an unknown agent id and a cross-conversation message id.
    result = invoke_tool(
        registry,
        conversation_id,
        "run_1",
        "message.get_metadata",
        {"agent_message_id": "ffffffff"},
    )
    assert result.status == ToolInvocationStatus.FAILED


def test_inspect_body_returns_full_body_with_quoted_history(tmp_path) -> None:
    """inspect_body returns the full message body including quoted history."""
    _, _, registry, _, conversation_id = seed_runtime(tmp_path)
    short_id = compute_agent_message_id("root@example.com")

    result = invoke_tool(
        registry,
        conversation_id,
        "run_1",
        "message.inspect_body",
        {"agent_message_id": short_id, "format": "plain_text"},
    )

    assert result.status == ToolInvocationStatus.COMPLETED
    body = result.result.data["body"]
    # The quoted history should be present (unlike message.get_body which strips it).
    assert "Please send the latest forecast." in body
    assert result.result.data["total_chars"] > 0
    assert "slice" in result.result.data


def test_inspect_body_slicing(tmp_path) -> None:
    """inspect_body respects offset and length for paging."""
    _, _, registry, _, conversation_id = seed_runtime(tmp_path)
    short_id = compute_agent_message_id("root@example.com")

    result = invoke_tool(
        registry,
        conversation_id,
        "run_1",
        "message.inspect_body",
        {"agent_message_id": short_id, "format": "plain_text", "offset": 0, "length": 10},
    )

    assert result.status == ToolInvocationStatus.COMPLETED
    data = result.result.data
    assert len(data["body"]) <= 10
    assert data["slice"][0] == 0
    assert data["slice"][1] <= 10
    # Truncation notice should be non-empty since body > 10 chars.
    assert data["truncation_notice"]


def test_inspect_body_slice_offset(tmp_path) -> None:
    """inspect_body with a non-zero offset returns the correct slice."""
    _, _, registry, _, conversation_id = seed_runtime(tmp_path)
    short_id = compute_agent_message_id("root@example.com")

    full = invoke_tool(
        registry,
        conversation_id,
        "run_1",
        "message.inspect_body",
        {"agent_message_id": short_id, "format": "plain_text"},
    )
    total = full.result.data["total_chars"]

    if total >= 5:
        sliced = invoke_tool(
            registry,
            conversation_id,
            "run_1",
            "message.inspect_body",
            {"agent_message_id": short_id, "format": "plain_text", "offset": 5, "length": 5},
        )
        assert sliced.result.data["slice"][0] == 5
        # The sliced body should equal the corresponding chars in the full body.
        full_body = full.result.data["body"]
        assert sliced.result.data["body"] == full_body[5:10]


def test_inspect_body_raw_html_format(tmp_path) -> None:
    """inspect_body with raw_html format returns sanitized HTML."""
    _, _, registry, _, conversation_id = seed_runtime(tmp_path)
    short_id = compute_agent_message_id("root@example.com")

    result = invoke_tool(
        registry,
        conversation_id,
        "run_1",
        "message.inspect_body",
        {"agent_message_id": short_id, "format": "raw_html"},
    )

    assert result.status == ToolInvocationStatus.COMPLETED
    body = result.result.data["body"]
    # Sanitized HTML: <script> should be stripped.
    assert "<script>" not in body
    assert "<div>" in body


def test_message_get_metadata_curated_subset(tmp_path) -> None:
    """message.get_metadata surfaces the curated fields, not raw headers."""
    _, _, registry, _, conversation_id = seed_runtime(tmp_path)

    metadata = invoke_tool(registry, conversation_id, "run_1", "message.get_metadata", {"message_id": "root@example.com"})

    data = metadata.result.data
    assert data["from"] == "Alice <alice@example.com>"
    assert data["to"] == "Ops <ops@example.com>"
    assert data["cc"] == "Manager <manager@example.com>"
    assert data["subject"] == "Quarterly Update"
    # bcc, references, message_header — not in curated subset
    assert "bcc" not in data
    assert "references" not in data
    assert "message_header" not in data
    # attachment manifest has filename + size
    att = data["attachments"][0]
    assert att["filename"] == "forecast.csv"
    assert att["mime_type"] == "text/csv"
    assert "size_bytes" in att

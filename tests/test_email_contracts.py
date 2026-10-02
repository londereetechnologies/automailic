from __future__ import annotations

from datetime import datetime, timezone

from automailic.email import (
    CredentialBundle,
    CredentialProvider,
    DriverCapabilities,
    EmailDriver,
    EmailWatchEvent,
    MailboxDescriptor,
    MessageListItem,
    OutboundMessage,
    RawMessage,
)


class FakeCredentialProvider:
    def get_credentials(self, mailbox_id: str) -> CredentialBundle:
        return CredentialBundle(kind="oauth2", values={"mailbox_id": mailbox_id})


class FakeEmailDriver(EmailDriver):
    def __init__(self) -> None:
        self.connected = False
        self.capabilities = DriverCapabilities(push_notifications=True, search="full", drafts=True)

    def connect(self, credentials: CredentialBundle) -> None:
        self.connected = credentials.kind == "oauth2"

    def disconnect(self) -> None:
        self.connected = False

    def is_connected(self) -> bool:
        return self.connected

    def reconnect(self) -> None:
        self.connected = True

    def list_mailboxes(self) -> list[MailboxDescriptor]:
        return [MailboxDescriptor(id="mbx_1", address="user@example.com")]

    def get_mailbox(self, mailbox_id: str) -> MailboxDescriptor:
        return MailboxDescriptor(id=mailbox_id, address="user@example.com")

    def list_messages(self, mailbox_id: str, folder: str | None = None, page_cursor: str | None = None, page_size: int = 50, sort: str = "date_desc") -> list[MessageListItem]:
        return [
            MessageListItem(
                provider_message_id="provider_1",
                from_address="sender@example.com",
                subject="Hello",
                date=datetime.now(timezone.utc),
                snippet="World",
            )
        ]

    def get_message(self, mailbox_id: str, provider_message_id: str) -> RawMessage:
        return RawMessage(provider_message_id=provider_message_id, message_id="msg@example.com")

    def get_message_body(self, mailbox_id: str, provider_message_id: str, format: str = "html") -> str | None:
        return "body"

    def get_message_headers(self, mailbox_id: str, provider_message_id: str) -> dict[str, str]:
        return {"Message-ID": "<msg@example.com>"}

    def search_messages(self, mailbox_id: str, query: str, folder: str | None = None, page_cursor: str | None = None) -> list[MessageListItem]:
        return self.list_messages(mailbox_id)

    def list_thread_candidates(self, mailbox_id: str, *, provider_conversation_id: str | None = None, message_ids: tuple[str, ...] = ()) -> list:
        return []

    def list_attachments(self, mailbox_id: str, provider_message_id: str) -> list:
        return []

    def get_attachment(self, mailbox_id: str, provider_message_id: str, attachment_id: str) -> bytes:
        return b"data"

    def send_message(self, mailbox_id: str, message: OutboundMessage) -> str:
        return "sent_1"

    def send_reply(self, mailbox_id: str, in_reply_to: str, message: OutboundMessage) -> str:
        return "reply_1"

    def create_draft(self, mailbox_id: str, message: OutboundMessage) -> str:
        return "draft_1"

    def update_draft(self, mailbox_id: str, draft_id: str, message: OutboundMessage) -> None:
        return None

    def delete_draft(self, mailbox_id: str, draft_id: str) -> None:
        return None

    def send_draft(self, mailbox_id: str, draft_id: str) -> str:
        return "sent_draft_1"

    def list_folders(self, mailbox_id: str) -> list[str]:
        return ["Inbox"]

    def list_labels(self, mailbox_id: str) -> list[str]:
        return ["important"]

    def set_flags(self, mailbox_id: str, provider_message_id: str, flags: dict[str, bool]) -> None:
        return None

    def get_flags(self, mailbox_id: str, provider_message_id: str) -> dict[str, bool]:
        return {"read": True}

    def move_message(self, mailbox_id: str, provider_message_id: str, target_folder: str) -> None:
        return None

    def archive_message(self, mailbox_id: str, provider_message_id: str) -> None:
        return None

    def delete_message(self, mailbox_id: str, provider_message_id: str, permanent: bool = False) -> None:
        return None

    def add_labels(self, mailbox_id: str, provider_message_id: str, labels: list[str]) -> None:
        return None

    def remove_labels(self, mailbox_id: str, provider_message_id: str, labels: list[str]) -> None:
        return None

    def watch(self, mailbox_id: str, callback) -> str:
        callback(EmailWatchEvent(event_type="message-received", mailbox_id=mailbox_id))
        return "sub_1"

    def poll(self, mailbox_id: str, since_state: str | None = None) -> list[EmailWatchEvent]:
        return [EmailWatchEvent(event_type="message-received", mailbox_id=mailbox_id)]

    def stop_watch(self, mailbox_id: str) -> None:
        return None

    def get_capabilities(self) -> DriverCapabilities:
        return self.capabilities


def test_email_driver_protocol_is_runtime_checkable() -> None:
    provider = FakeCredentialProvider()
    driver = FakeEmailDriver()

    assert isinstance(provider, CredentialProvider)
    assert isinstance(driver, EmailDriver)

    driver.connect(provider.get_credentials("mbx_1"))
    assert driver.is_connected() is True
    assert driver.get_capabilities().search == "full"


def test_email_models_capture_transport_contract() -> None:
    outbound = OutboundMessage(
        to=["to@example.com"],
        subject="Subject",
        text_body="Plain text",
        references=["root@example.com"],
    )
    raw = RawMessage(
        provider_message_id="provider_1",
        message_id="msg@example.com",
        raw_headers={"Message-ID": "<msg@example.com>"},
        text_body="Hello",
    )

    assert outbound.references == ["root@example.com"]
    assert raw.raw_headers["Message-ID"] == "<msg@example.com>"

"""Tests for the per-conversation virtual file system (automailic.vfs)."""

from __future__ import annotations

import asyncio

import pytest

from automailic.conversation_manager import ConversationManager
from automailic.domain import Mailbox, Tenant, User
from automailic.drivers import PersistedMailboxDriverManager
from automailic.drivers.manager import ensure_async_driver_manager
from automailic.email import AttachmentDescriptor, CredentialBundle, DriverCapabilities, RawMessage
from automailic.message_ids import agent_message_id as compute_agent_message_id
from automailic.persistence import SQLitePersistenceDriver, ensure_async_persistence
from automailic.vfs import (
    MOUNT_MAIL,
    MOUNT_WORKSPACE,
    VFSNotFoundError,
    VFSReadOnlyError,
    VirtualFileSystem,
    normalize_path,
)


class FakeEmailDriver:
    def __init__(self) -> None:
        self.connected = False
        self.messages: dict[str, RawMessage] = {}
        self.attachment_bytes: dict[str, bytes] = {}

    def connect(self, credentials: CredentialBundle) -> None:
        self.connected = True

    def disconnect(self) -> None:
        self.connected = False

    def is_connected(self) -> bool:
        return self.connected

    def reconnect(self) -> None:
        self.connected = True

    def get_message(self, mailbox_id, provider_message_id):
        return self.messages[provider_message_id]

    def list_attachments(self, mailbox_id, provider_message_id):
        return self.messages[provider_message_id].attachments

    def get_attachment(self, mailbox_id, provider_message_id, attachment_id):
        return self.attachment_bytes[attachment_id]

    def get_capabilities(self) -> DriverCapabilities:
        return DriverCapabilities(drafts=True, labels=True)


def make_raw_message(attachments: list[AttachmentDescriptor]) -> RawMessage:
    return RawMessage(
        provider_message_id="provider-msg-1",
        message_id="root@example.com",
        raw_headers={
            "Message-ID": "<root@example.com>",
            "From": "Alice <alice@example.com>",
            "To": "Ops <ops@example.com>",
            "Subject": "Quote please",
            "Date": "Mon, 01 Jun 2026 10:00:00 +0000",
        },
        text_body="Hello, I'd like a quote.",
        html_body="<p>Hello, I'd like a quote.</p>",
        attachments=attachments,
        flags={"read": False, "starred": False},
        folders=["INBOX"],
        labels=[],
    )


def seed(tmp_path):
    attachments = [
        AttachmentDescriptor(id="att-1", filename="prefs.txt", mime_type="text/plain", size_bytes=11)
    ]
    persistence = SQLitePersistenceDriver(tmp_path / "vfs_test.db")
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
            "credentials": {"kind": "password", "values": {"username": "ops@example.com", "password": "x"}},
        },
    )

    async_persistence = ensure_async_persistence(persistence)
    manager = ConversationManager(async_persistence)
    raw = make_raw_message(attachments)
    result = asyncio.run(manager.ingest_message("mailbox_a", raw))

    fake_driver = FakeEmailDriver()
    fake_driver.messages["provider-msg-1"] = raw
    fake_driver.attachment_bytes = {"att-1": b"preferences"}

    driver_manager = PersistedMailboxDriverManager(
        persistence,
        provider_builders={"fake": lambda mailbox, connection, credential_provider: fake_driver},
    )
    async_driver_manager = ensure_async_driver_manager(driver_manager)
    vfs = VirtualFileSystem(async_persistence, async_driver_manager)
    agent_id = compute_agent_message_id("root@example.com")
    return vfs, result.conversation_id, agent_id


# ---------------------------------------------------------------------------
# Path normalization
# ---------------------------------------------------------------------------


def test_normalize_path_basic():
    assert normalize_path("workspace/a.txt") == "/workspace/a.txt"
    assert normalize_path("/workspace//a.txt/") == "/workspace/a.txt"
    assert normalize_path("/workspace/./a.txt") == "/workspace/a.txt"


def test_normalize_path_rejects_escape():
    with pytest.raises(Exception):
        normalize_path("/workspace/../../etc/passwd")
    with pytest.raises(Exception):
        normalize_path("   ")


# ---------------------------------------------------------------------------
# Workspace mount (read-write, versioned)
# ---------------------------------------------------------------------------


def test_workspace_write_read_and_version(tmp_path):
    vfs, conversation_id, _ = seed(tmp_path)

    rec1 = asyncio.run(
        vfs.write("tenant_a", conversation_id, "/workspace/quote.txt", b"v1 quote", mime_type="text/plain")
    )
    assert rec1.version == 1 and rec1.path == "/workspace/quote.txt"

    read1 = asyncio.run(vfs.read("tenant_a", conversation_id, "/workspace/quote.txt"))
    assert read1["content"] == "v1 quote"
    assert read1["version"] == 1

    rec2 = asyncio.run(
        vfs.write("tenant_a", conversation_id, "/workspace/quote.txt", b"v2 quote", mime_type="text/plain")
    )
    assert rec2.version == 2

    # Current resolves to the latest version; prior is superseded.
    fn, mime, data = asyncio.run(vfs.resolve_bytes("tenant_a", conversation_id, "/workspace/quote.txt"))
    assert data == b"v2 quote" and fn == "quote.txt" and mime == "text/plain"

    nodes = asyncio.run(vfs.list_dir("tenant_a", conversation_id, "/workspace"))
    paths = [n.path for n in nodes]
    assert paths == ["/workspace/quote.txt"]  # only the current version listed


def test_workspace_bytes_roundtrip(tmp_path):
    vfs, conversation_id, _ = seed(tmp_path)
    blob = bytes(range(256))
    asyncio.run(vfs.write("tenant_a", conversation_id, "/workspace/raw.bin", blob, mime_type="application/octet-stream"))
    _, _, data = asyncio.run(vfs.resolve_bytes("tenant_a", conversation_id, "/workspace/raw.bin"))
    assert data == blob


def test_workspace_delete(tmp_path):
    vfs, conversation_id, _ = seed(tmp_path)
    asyncio.run(vfs.write("tenant_a", conversation_id, "/workspace/x.txt", b"a"))
    asyncio.run(vfs.write("tenant_a", conversation_id, "/workspace/x.txt", b"b"))
    removed = asyncio.run(vfs.delete("tenant_a", conversation_id, "/workspace/x.txt"))
    assert removed == 2
    with pytest.raises(VFSNotFoundError):
        asyncio.run(vfs.stat("tenant_a", conversation_id, "/workspace/x.txt"))


# ---------------------------------------------------------------------------
# Read-only enforcement
# ---------------------------------------------------------------------------


def test_mail_mount_is_read_only(tmp_path):
    vfs, conversation_id, agent_id = seed(tmp_path)
    with pytest.raises(VFSReadOnlyError):
        asyncio.run(vfs.write("tenant_a", conversation_id, f"{MOUNT_MAIL}/{agent_id}/x.txt", b"nope"))
    with pytest.raises(VFSReadOnlyError):
        asyncio.run(vfs.delete("tenant_a", conversation_id, f"{MOUNT_MAIL}/{agent_id}/prefs.txt"))


# ---------------------------------------------------------------------------
# Mail mount (read-only overlay)
# ---------------------------------------------------------------------------


def test_root_lists_two_mounts(tmp_path):
    vfs, conversation_id, _ = seed(tmp_path)
    nodes = asyncio.run(vfs.list_dir("tenant_a", conversation_id, "/"))
    assert {n.path for n in nodes} == {MOUNT_MAIL, MOUNT_WORKSPACE}
    assert all(n.kind == "dir" for n in nodes)


def test_mail_listing_body_and_attachment(tmp_path):
    vfs, conversation_id, agent_id = seed(tmp_path)

    mail_root = asyncio.run(vfs.list_dir("tenant_a", conversation_id, MOUNT_MAIL))
    assert any(n.path == f"{MOUNT_MAIL}/{agent_id}" for n in mail_root)

    entries = asyncio.run(vfs.list_dir("tenant_a", conversation_id, f"{MOUNT_MAIL}/{agent_id}"))
    paths = {n.path for n in entries}
    assert f"{MOUNT_MAIL}/{agent_id}/body.md" in paths
    assert f"{MOUNT_MAIL}/{agent_id}/prefs.txt" in paths
    assert all(n.readonly for n in entries)


def test_mail_read_body_and_attachment(tmp_path):
    vfs, conversation_id, agent_id = seed(tmp_path)

    body = asyncio.run(vfs.read("tenant_a", conversation_id, f"{MOUNT_MAIL}/{agent_id}/body.md"))
    assert "quote" in body["content"].lower()

    fn, mime, data = asyncio.run(
        vfs.resolve_bytes("tenant_a", conversation_id, f"{MOUNT_MAIL}/{agent_id}/prefs.txt")
    )
    assert data == b"preferences" and fn == "prefs.txt" and mime == "text/plain"


def test_stat_unknown_path_raises(tmp_path):
    vfs, conversation_id, _ = seed(tmp_path)
    with pytest.raises(VFSNotFoundError):
        asyncio.run(vfs.stat("tenant_a", conversation_id, "/workspace/missing.pdf"))

"""Tests for the VFS file tools (automailic.file_tools)."""

from __future__ import annotations

import asyncio
import base64

import pytest

from automailic.conversation_manager import ConversationManager
from automailic.domain import (
    AutomationMode,
    ConversationRecord,
    ConversationState,
    Mailbox,
    Tenant,
    User,
)
from automailic.drivers import PersistedMailboxDriverManager
from automailic.drivers.manager import ensure_async_driver_manager
from automailic.file_tools import FileToolService, register_builtin_file_tools
from automailic.persistence import SQLitePersistenceDriver, ensure_async_persistence
from automailic.tool_framework import ToolExecutionContext, ToolRegistry
from automailic.vfs import VFSReadOnlyError, VirtualFileSystem


def _seed(tmp_path):
    driver = SQLitePersistenceDriver(tmp_path / "file_tools.db")
    driver.upsert_tenant(Tenant(id="t", name="T"))
    driver.upsert_user(User(id="u", tenant_id="t", email="u@e.com"))
    driver.upsert_mailbox(Mailbox(id="m", tenant_id="t", user_id="u", provider="imap", address="u@e.com"))
    driver.upsert_conversation(
        ConversationRecord(
            id="c",
            tenant_id="t",
            mailbox_id="m",
            state=ConversationState.ACTIVE,
            automation_mode=AutomationMode.AUTOMATED,
            root_message_id="r@e.com",
            subject="Quote",
            active_tools=[],
        )
    )
    async_persistence = ensure_async_persistence(driver)
    manager = ConversationManager(async_persistence)
    driver_manager = ensure_async_driver_manager(PersistedMailboxDriverManager(driver))
    vfs = VirtualFileSystem(async_persistence, driver_manager)
    service = FileToolService(vfs)
    registry = ToolRegistry(async_persistence, manager)
    return async_persistence, registry, service


def _ctx(persistence) -> ToolExecutionContext:
    return ToolExecutionContext(
        conversation_id="c", run_id="run-1", tenant_id="t", tool_name="file.write", persistence=persistence
    )


def test_write_then_list_read_stat(tmp_path):
    persistence, _, service = _seed(tmp_path)
    ctx = _ctx(persistence)

    written = asyncio.run(
        service.file_write(
            {"path": "/workspace/quote.txt", "content": "the quote", "mime_type": "text/plain"}, ctx
        )
    )
    assert written["file_ref"] == "/workspace/quote.txt"
    assert written["version"] == 1

    listed = asyncio.run(service.file_list({"path": "/workspace"}, ctx))
    assert [e["path"] for e in listed["entries"]] == ["/workspace/quote.txt"]

    stat = asyncio.run(service.file_stat({"ref": "/workspace/quote.txt"}, ctx))
    assert stat["kind"] == "file" and stat["readonly"] is False

    read = asyncio.run(service.file_read({"ref": "/workspace/quote.txt"}, ctx))
    assert read["content"] == "the quote"


def test_write_base64_and_read_bytes(tmp_path):
    persistence, _, service = _seed(tmp_path)
    ctx = _ctx(persistence)
    blob = bytes(range(64))
    asyncio.run(
        service.file_write(
            {
                "path": "/workspace/raw.bin",
                "content": base64.b64encode(blob).decode("ascii"),
                "encoding": "base64",
            },
            ctx,
        )
    )
    read = asyncio.run(service.file_read({"ref": "/workspace/raw.bin", "mode": "bytes"}, ctx))
    assert base64.b64decode(read["content"]) == blob


def test_delete_and_readonly(tmp_path):
    persistence, _, service = _seed(tmp_path)
    ctx = _ctx(persistence)
    asyncio.run(service.file_write({"path": "/workspace/x.txt", "content": "a"}, ctx))
    out = asyncio.run(service.file_delete({"ref": "/workspace/x.txt"}, ctx))
    assert out["versions_removed"] == 1

    with pytest.raises(VFSReadOnlyError):
        asyncio.run(service.file_write({"path": "/mail/abc/x.txt", "content": "no"}, ctx))


def test_tools_register(tmp_path):
    persistence, registry, service = _seed(tmp_path)
    registered = asyncio.run(register_builtin_file_tools(registry, "t", service))
    names = {d.name for d in registered}
    assert names == {"file.list", "file.stat", "file.read", "file.write", "file.delete", "file.fetch"}

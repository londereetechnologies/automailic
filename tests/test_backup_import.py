"""T03.E5 — full export/import + the agentic file-drop import flow.

Covers: (1) a full archive (program + ingested content) round-trips across a fresh store —
the migration scenario; (2) the BackupCoordinator opens a file-drop request (widget event) and
fulfils it on upload, waking the agent; (3) the backup.import tool opens that request; (4) the
HTTP import/export endpoints round-trip.
"""

from __future__ import annotations

import asyncio
import base64

from fastapi.testclient import TestClient

from automailic.api import ApiSettings, create_app
from automailic.bootstrap import bootstrap_tenant, build_runtime_services
from automailic.conversation_manager import ConversationManager
from automailic.domain import (
    ConversationRecord,
    ConversationState,
    Mailbox,
    Tenant,
    User,
)
from automailic.email import RawMessage
from automailic.events import EventType
from automailic.persistence import SQLitePersistenceDriver
from automailic.rules import RuleDefinition, RuleEffects, RuleMatchConditions, RuleScope


def _seed(path) -> SQLitePersistenceDriver:
    raw = SQLitePersistenceDriver(path)
    raw.upsert_tenant(Tenant(id="t1", name="T1"))
    raw.upsert_user(User(id="u1", tenant_id="t1", email="ops@example.com"))
    raw.upsert_mailbox(Mailbox(id="mbx", tenant_id="t1", user_id="u1", provider="fake", address="ops@example.com"))
    raw.set_config("t1", "automation.default_mode", "automated")
    return raw


def _runtime(tmp_path, name="a.db"):
    raw = _seed(tmp_path / name)
    runtime = build_runtime_services(raw)
    asyncio.run(bootstrap_tenant(runtime, "t1"))
    return runtime


def _raw_message(message_id="m1@x.com"):
    return RawMessage(
        provider_message_id=f"p-{message_id}",
        message_id=message_id,
        raw_headers={
            "Message-ID": f"<{message_id}>",
            "From": "Buyer <buyer@acme.com>",
            "To": "Ops <ops@example.com>",
            "Subject": "Order of valves",
            "Date": "Wed, 10 Jun 2026 12:00:00 +0000",
        },
        text_body="please ship valves",
        attachments=[],
        flags={"read": False},
        folders=["INBOX"],
        labels=[],
    )


async def _add_rule(runtime, rule_id="r1"):
    await runtime.rules_engine.create_rule(
        RuleDefinition(
            id=rule_id, tenant_id="t1", name=rule_id,
            scope=RuleScope.global_(), match=RuleMatchConditions(subject="x"),
            effects=RuleEffects(enable_tools=["search"]),
        )
    )


# --- full archive round-trip across a fresh store ----------------------------------------

def test_full_export_import_round_trip_to_fresh_store(tmp_path) -> None:
    src = _runtime(tmp_path, "src.db")
    # A fresh deployment: new store, tenant pre-created (the archive is per-tenant content).
    dst = _runtime(tmp_path, "dst.db")

    async def scenario():
        await _add_rule(src)
        ingest = await src.conversation_manager.ingest_message("mbx", _raw_message())
        blob = await src.backup_service.export_archive("t1", "pw-xyz", scope="full")

        assert await dst.persistence.list_conversations("t1", limit=None) == []

        result = await dst.backup_service.import_archive("t1", blob, "pw-xyz")
        assert result["kind"] == "full"

        # Content landed: the program step (via program.* config), the conversation, the message.
        assert {r.id for r in await dst.rules_engine.list_rules("t1")} == {"r1"}
        assert "r1" in (await dst.persistence.get_config("t1", "program.org") or "")
        conversations = await dst.persistence.list_conversations("t1", limit=None)
        assert any(c.id == ingest.conversation_id for c in conversations)
        messages = await dst.persistence.list_messages_by_conversation("t1", ingest.conversation_id)
        assert any("valves" in (m.unique_body or "") or m.message_id == "m1@x.com" for m in messages)

    asyncio.run(scenario())


def test_export_import_wrong_passphrase_fails(tmp_path) -> None:
    runtime = _runtime(tmp_path)

    async def scenario():
        blob = await runtime.backup_service.export_archive("t1", "right", scope="program")
        try:
            await runtime.backup_service.import_archive("t1", blob, "wrong")
        except Exception:
            return
        raise AssertionError("import with the wrong passphrase should fail")

    asyncio.run(scenario())


# --- the file-drop coordinator -----------------------------------------------------------

def test_coordinator_open_emits_request_event(tmp_path) -> None:
    runtime = _runtime(tmp_path)

    async def scenario():
        ingest = await runtime.conversation_manager.ingest_message("mbx", _raw_message())
        # backup.import is a config action: on a mail thread it is admin-gated (state
        # restore must never be reachable off the back of an email), so enter admin mode.
        conversation = await runtime.persistence.get_conversation("t1", ingest.conversation_id)
        await runtime.persistence.upsert_conversation(
            conversation.model_copy(
                update={"metadata": {**conversation.metadata, "admin_mode": {"active": True, "requested": True, "granted_by": "test"}}}
            )
        )
        request = await runtime.backup_coordinator.open_import_request("t1", ingest.conversation_id)
        assert request.status == "awaiting"
        # The request is persisted and a FILE_DROP_REQUESTED event renders the widget.
        assert (await runtime.backup_coordinator.get_request("t1", request.id)).id == request.id
        events = await runtime.persistence.list_events("t1", ingest.conversation_id)
        assert any(e.type == EventType.FILE_DROP_REQUESTED for e in events)
        assert [r.id for r in await runtime.backup_coordinator.list_pending("t1")] == [request.id]

    asyncio.run(scenario())


def test_coordinator_fulfil_runs_import_and_emits_fulfilled(tmp_path) -> None:
    runtime = _runtime(tmp_path)

    async def scenario():
        await _add_rule(runtime, "rA")
        ingest = await runtime.conversation_manager.ingest_message("mbx", _raw_message())
        blob = await runtime.backup_service.export_archive("t1", "pw", scope="program")
        request = await runtime.backup_coordinator.open_import_request("t1", ingest.conversation_id)

        outcome = await runtime.backup_coordinator.fulfil_import(
            "t1", request.id, data=blob, passphrase="pw", filename="backup.acbak"
        )
        assert outcome["ok"] is True
        # The request is marked fulfilled and a FILE_DROP_FULFILLED event wakes the agent.
        assert (await runtime.backup_coordinator.get_request("t1", request.id)).status == "fulfilled"
        events = await runtime.persistence.list_events("t1", ingest.conversation_id)
        fulfilled = [e for e in events if e.type == EventType.FILE_DROP_FULFILLED]
        assert fulfilled and fulfilled[-1].payload.ok is True

    asyncio.run(scenario())


def test_fulfil_with_bad_file_reports_failure_not_crash(tmp_path) -> None:
    runtime = _runtime(tmp_path)

    async def scenario():
        ingest = await runtime.conversation_manager.ingest_message("mbx", _raw_message())
        request = await runtime.backup_coordinator.open_import_request("t1", ingest.conversation_id)
        outcome = await runtime.backup_coordinator.fulfil_import(
            "t1", request.id, data=b"not a backup", passphrase="pw"
        )
        assert outcome["ok"] is False
        assert (await runtime.backup_coordinator.get_request("t1", request.id)).status == "failed"

    asyncio.run(scenario())


def test_file_drop_fulfilled_wakes_active_conversation(tmp_path) -> None:
    # The wake gate must treat a fulfilled drop like a provided secret.
    from automailic.events import EventSource, FileDropFulfilledPayload, create_event

    raw = _seed(tmp_path / "wake.db")
    from automailic.persistence import ensure_async_persistence

    manager = ConversationManager(ensure_async_persistence(raw))
    conversation = ConversationRecord(
        id="c1", tenant_id="t1", mailbox_id="mbx", state=ConversationState.ACTIVE,
        root_message_id="m1", subject="s", participants=[], labels=[],
    )
    event = create_event(
        "c1", EventType.FILE_DROP_FULFILLED, EventSource(kind="user", identity="u"),
        FileDropFulfilledPayload(request_id="r", purpose="backup_import", ok=True, summary="done"),
    )
    assert manager._should_wake(conversation, event) is True


# --- the agent tool ----------------------------------------------------------------------

def test_backup_import_tool_opens_request(tmp_path) -> None:
    runtime = _runtime(tmp_path)

    async def scenario():
        ingest = await runtime.conversation_manager.ingest_message("mbx", _raw_message())
        # backup.import is a config action: on a mail thread it is admin-gated (state
        # restore must never be reachable off the back of an email), so enter admin mode.
        conversation = await runtime.persistence.get_conversation("t1", ingest.conversation_id)
        await runtime.persistence.upsert_conversation(
            conversation.model_copy(
                update={"metadata": {**conversation.metadata, "admin_mode": {"active": True, "requested": True, "granted_by": "test"}}}
            )
        )
        tools = {t.name for t in runtime.tool_registry.list_tools("t1")}
        assert "backup.import" in tools
        outcome = await runtime.tool_registry.invoke_tool(ingest.conversation_id, "run-1", "backup.import", {})
        assert outcome.result.data["status"] == "awaiting_upload"
        request_id = outcome.result.data["request_id"]
        assert (await runtime.backup_coordinator.get_request("t1", request_id)) is not None

    asyncio.run(scenario())


# --- HTTP endpoints ----------------------------------------------------------------------

def test_export_then_import_over_http(tmp_path) -> None:
    runtime = _runtime(tmp_path)
    asyncio.run(_add_rule(runtime, "rHttp"))
    ingest = asyncio.run(runtime.conversation_manager.ingest_message("mbx", _raw_message()))
    request = asyncio.run(runtime.backup_coordinator.open_import_request("t1", ingest.conversation_id))

    app = create_app(runtime, ApiSettings(docs_enabled=False))
    with TestClient(app) as client:
        headers = {"X-Tenant-Id": "t1"}
        # Export a program backup.
        export = client.post("/api/backups/export", json={"passphrase": "pw", "scope": "program"}, headers=headers)
        assert export.status_code == 200
        assert export.headers["content-type"] == "application/octet-stream"
        blob_b64 = base64.b64encode(export.content).decode("ascii")

        # Pending requests are listed for the UI.
        listing = client.get("/api/backups/requests", headers=headers)
        assert request.id in {r["id"] for r in listing.json()["requests"]}

        # Drop it back in via the import endpoint → fulfils the request.
        imported = client.post(
            "/api/backups/import",
            json={"request_id": request.id, "file_base64": blob_b64, "passphrase": "pw"},
            headers=headers,
        )
        assert imported.status_code == 200
        assert imported.json()["ok"] is True

    # The request is now fulfilled.
    assert asyncio.run(runtime.backup_coordinator.get_request("t1", request.id)).status == "fulfilled"


def test_migration_export_with_handoff_over_http(tmp_path) -> None:
    from automailic.ingest.contract import get_handoff

    runtime = _runtime(tmp_path)
    ingest = asyncio.run(runtime.conversation_manager.ingest_message("mbx", _raw_message()))
    request = asyncio.run(runtime.backup_coordinator.open_import_request("t1", ingest.conversation_id))

    app = create_app(runtime, ApiSettings(docs_enabled=False))
    with TestClient(app) as client:
        headers = {"X-Tenant-Id": "t1"}
        export = client.post(
            "/api/backups/export",
            json={"passphrase": "pw-long-enough", "scope": "migration", "handoff": True},
            headers=headers,
        )
        assert export.status_code == 200
        assert export.headers["x-automailic-handoff"] == "1"
        # This deployment stops processing mail until it imports a bundle or resumes.
        assert asyncio.run(get_handoff(runtime.persistence, "t1")) is not None

        resumed = client.post("/api/backups/handoff/resume", headers=headers)
        assert resumed.status_code == 200
        assert asyncio.run(get_handoff(runtime.persistence, "t1")) is None

        # Importing a migration bundle takes the mail over (and clears any handoff here).
        asyncio.run(runtime.persistence.set_config("t1", "deployment.handoff", {"at": "earlier"}))
        imported = client.post(
            "/api/backups/import",
            json={
                "request_id": request.id,
                "file_base64": base64.b64encode(export.content).decode("ascii"),
                "passphrase": "pw-long-enough",
            },
            headers=headers,
        )
        assert imported.status_code == 200, imported.text
        assert imported.json()["result"]["kind"] == "migration"
        assert asyncio.run(get_handoff(runtime.persistence, "t1")) is None

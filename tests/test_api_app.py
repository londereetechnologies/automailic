from __future__ import annotations

import asyncio
import contextlib
import json
import re
import socket
import threading
import time

import httpx2
import uvicorn
from fastapi.testclient import TestClient

from automailic.api import ApiSettings, create_app
from automailic.domain import Mailbox
from automailic.email import AttachmentDescriptor, AuthorizationError, RawMessage
from automailic.events import ApprovalRequestedPayload, EventSource, EventType, create_event, create_user_chat_event

from tests.support_setup_runtime import make_raw_message, seed_setup_runtime


def test_phase5_app_exposes_secure_setup_and_registration_endpoints(tmp_path) -> None:
    runtime, _, _ = seed_setup_runtime(tmp_path)
    app = create_app(runtime, ApiSettings(docs_enabled=False))

    with TestClient(app) as client:
        configure_response = client.post(
            "/api/config/mailboxes/mailbox_a",
            headers={"X-Tenant-Id": "tenant_a"},
            json={
                "mailbox_id": "mailbox_a",
                "provider": "fake",
                "driver_config": {"mailbox_id": "mailbox_a", "email_address": "ops@example.com"},
                "credential_kind": "password",
                "credential_values": {"username": "ops@example.com"},
                "secret_fields": [{"name": "password", "description": "Mailbox password"}],
            },
        )
        assert configure_response.status_code == 200
        secure_request = configure_response.json()["pending_secure_inputs"][0]

        status_before = client.get("/api/config/status", headers={"X-Tenant-Id": "tenant_a"})
        assert status_before.status_code == 200
        assert status_before.json()["pending_secure_inputs"][0]["field_name"] == "password"

        provide_response = client.post(
            f"/api/config/secure-input/{secure_request['request_id']}",
            headers={"X-Tenant-Id": "tenant_a"},
            json={"value": "api-only-secret"},
        )
        assert provide_response.status_code == 200
        assert "api-only-secret" not in provide_response.text

        skill_response = client.post(
            "/api/skills",
            headers={"X-Tenant-Id": "tenant_a"},
            json={
                "id": "router",
                "name": "Router",
                "instructions": "Route requests to the right downstream tool.",
            },
        )
        assert skill_response.status_code == 200

        register_tool_response = client.post(
            "/api/tools/register",
            headers={"X-Tenant-Id": "tenant_a"},
            json={
                "manifest": {
                    "type": "mcp_server",
                    "server": {
                        "id": "billing",
                        "name": "Billing MCP",
                        "transport": "stdio",
                        "command": "npx",
                        "args": ["-y", "billing-mcp"],
                        "tools": [
                            {
                                "id": "invoice_lookup",
                                "name": "billing.invoice_lookup",
                                "description": "Look up invoices.",
                            }
                        ],
                    }
                }
            },
        )
        assert register_tool_response.status_code == 200

        tools_response = client.get("/api/tools?include_health=true", headers={"X-Tenant-Id": "tenant_a"})
        skills_response = client.get("/api/skills", headers={"X-Tenant-Id": "tenant_a"})
        status_after = client.get("/api/config/status", headers={"X-Tenant-Id": "tenant_a"})

        assert tools_response.status_code == 200
        assert any(tool["name"] == "billing.invoice_lookup" for tool in tools_response.json()["tools"])
        assert skills_response.status_code == 200
        assert any(skill["name"] == "Router" for skill in skills_response.json()["skills"])
        assert status_after.status_code == 200
        assert status_after.json()["pending_secure_inputs"] == []


def test_skill_get_and_delete_roundtrip(tmp_path) -> None:
    """T03.K3 — GET/DELETE /api/skills/{id} mirror the create/list behaviour."""
    runtime, _, _ = seed_setup_runtime(tmp_path)
    app = create_app(runtime, ApiSettings(docs_enabled=False))

    with TestClient(app) as client:
        create = client.post(
            "/api/skills",
            headers={"X-Tenant-Id": "tenant_a"},
            json={
                "id": "router",
                "name": "Router",
                "instructions": "Route requests to the right downstream tool.",
            },
        )
        assert create.status_code == 200

        got = client.get("/api/skills/router", headers={"X-Tenant-Id": "tenant_a"})
        assert got.status_code == 200
        assert got.json()["id"] == "router"
        assert got.json()["name"] == "Router"

        deleted = client.delete("/api/skills/router", headers={"X-Tenant-Id": "tenant_a"})
        assert deleted.status_code == 200

        listed = client.get("/api/skills", headers={"X-Tenant-Id": "tenant_a"})
        assert listed.status_code == 200
        assert all(skill["name"] != "Router" for skill in listed.json()["skills"])


def test_phase5_app_exposes_explicit_setup_and_mcp_routes(tmp_path) -> None:
    runtime, _, _ = seed_setup_runtime(tmp_path)
    app = create_app(runtime, ApiSettings(docs_enabled=False))

    with TestClient(app) as client:
        configure_response = client.post(
            "/api/setup/mailboxes/mailbox_a",
            headers={"X-Tenant-Id": "tenant_a"},
            json={
                "mailbox_id": "mailbox_a",
                "provider": "fake",
                "driver_config": {"mailbox_id": "mailbox_a", "email_address": "ops@example.com"},
                "credential_kind": "password",
                "credential_values": {"username": "ops@example.com"},
                "secret_fields": [{"name": "password", "description": "Mailbox password"}],
            },
        )
        assert configure_response.status_code == 200
        secure_request = configure_response.json()["pending_secure_inputs"][0]

        secure_requests_response = client.get(
            "/api/setup/secure-input-requests",
            headers={"X-Tenant-Id": "tenant_a"},
        )
        assert secure_requests_response.status_code == 200
        assert secure_requests_response.json()["requests"][0]["request_id"] == secure_request["request_id"]

        setup_status_response = client.get(
            "/api/setup/status",
            headers={"X-Tenant-Id": "tenant_a"},
        )
        assert setup_status_response.status_code == 200
        assert setup_status_response.json()["pending_secure_inputs"][0]["field_name"] == "password"

        provide_response = client.post(
            f"/api/setup/secure-input-requests/{secure_request['request_id']}",
            headers={"X-Tenant-Id": "tenant_a"},
            json={"value": "setup-route-secret"},
        )
        assert provide_response.status_code == 200

        register_mcp_response = client.post(
            "/api/mcp/servers",
            headers={"X-Tenant-Id": "tenant_a"},
            json={
                "server": {
                    "id": "crm",
                    "name": "CRM MCP",
                    "transport": "stdio",
                    "command": "npx",
                    "args": ["-y", "crm-mcp"],
                    "env": {
                        "CRM_REGION": {"value": "us-east-1"},
                        "CRM_API_TOKEN": {
                            "secure_field": {"name": "api_token", "description": "CRM API token"}
                        },
                    },
                    "tools": [
                        {
                            "id": "crm_lookup",
                            "name": "crm.lookup",
                            "description": "Look up CRM records.",
                        }
                    ],
                }
            },
        )
        assert register_mcp_response.status_code == 200
        assert register_mcp_response.json()["server_id"] == "crm"

        list_mcp_response = client.get("/api/mcp/servers", headers={"X-Tenant-Id": "tenant_a"})
        assert list_mcp_response.status_code == 200
        assert list_mcp_response.json()["servers"][0]["server_id"] == "crm"
        assert list_mcp_response.json()["servers"][0]["env"]["CRM_API_TOKEN"]["uses_secret_ref"] is True

        unregister_mcp_response = client.delete("/api/mcp/servers/crm", headers={"X-Tenant-Id": "tenant_a"})
        assert unregister_mcp_response.status_code == 200
        assert unregister_mcp_response.json()["server_id"] == "crm"

        mcp_after_delete = client.get("/api/mcp/servers", headers={"X-Tenant-Id": "tenant_a"})
        assert mcp_after_delete.status_code == 200
        assert mcp_after_delete.json()["servers"] == []


def test_rule_crud_and_dry_run_endpoints(tmp_path) -> None:
    runtime, _, _ = seed_setup_runtime(tmp_path)
    app = create_app(runtime, ApiSettings(docs_enabled=False))

    with TestClient(app) as client:
        create_response = client.post(
            "/api/rules",
            headers={"X-Tenant-Id": "tenant_a"},
            json={
                "id": "ops_approval",
                "name": "Ops approval",
                "description": "Require review for example.com senders",
                "match": {"sender_domain": "example.com"},
                "effects": {"require_approval": True},
            },
        )
        assert create_response.status_code == 200
        assert create_response.json()["id"] == "ops-approval"
        assert create_response.json()["effect_keys"] == ["require_approval"]

        list_response = client.get("/api/rules", headers={"X-Tenant-Id": "tenant_a"})
        assert list_response.status_code == 200
        assert list_response.json()["rules"][0]["id"] == "ops-approval"

        get_response = client.get("/api/rules/ops-approval", headers={"X-Tenant-Id": "tenant_a"})
        assert get_response.status_code == 200
        assert get_response.json()["name"] == "Ops approval"

        update_response = client.patch(
            "/api/rules/ops-approval",
            headers={"X-Tenant-Id": "tenant_a"},
            json={"description": "Updated description"},
        )
        assert update_response.status_code == 200
        assert update_response.json()["description"] == "Updated description"
        assert "priority" not in update_response.json()

        test_response = client.post(
            "/api/rules/test",
            headers={"X-Tenant-Id": "tenant_a"},
            json={
                "rule_id": "ops-approval",
                "context": {"sender": "client@example.com", "subject": "Need expense review"},
            },
        )
        assert test_response.status_code == 200
        assert test_response.json()["matched_rule_ids"] == ["ops-approval"]
        assert test_response.json()["merged_effects"]["require_approval"] is True

        delete_response = client.delete("/api/rules/ops-approval", headers={"X-Tenant-Id": "tenant_a"})
        assert delete_response.status_code == 200
        assert delete_response.json() == {"rule_id": "ops-approval", "removed": True}

        final_list_response = client.get("/api/rules", headers={"X-Tenant-Id": "tenant_a"})
        assert final_list_response.status_code == 200
        assert final_list_response.json()["rules"] == []


def test_health_and_ready_endpoints_report_runtime_state(tmp_path) -> None:
    runtime, _, _ = seed_setup_runtime(tmp_path)
    app = create_app(runtime, ApiSettings(docs_enabled=False, version="1.2.3"))

    with TestClient(app) as client:
        health_response = client.get("/health")
        ready_response = client.get("/ready")

        assert health_response.status_code == 200
        assert health_response.json()["status"] == "ok"
        assert health_response.json()["version"] == "1.2.3"

        assert ready_response.status_code == 200
        assert ready_response.json()["status"] == "degraded"
        assert ready_response.json()["ready"] is True
        assert ready_response.json()["version"] == "1.2.3"
        assert ready_response.json()["checks"]["persistence"]["status"] == "ok"
        assert ready_response.json()["checks"]["agent_runtime"]["status"] == "disabled"


def test_agent_runtime_bootstrap_endpoints_activate_runtime_after_secure_input(tmp_path) -> None:
    runtime, _, _ = seed_setup_runtime(tmp_path)
    app = create_app(runtime, ApiSettings(docs_enabled=False))

    with TestClient(app) as client:
        initial = client.get("/api/config/agent-runtime", headers={"X-Tenant-Id": "tenant_a"})
        assert initial.status_code == 200
        assert initial.json()["status"] == "needs_configuration"

        configured = client.post(
            "/api/config/agent-runtime",
            headers={"X-Tenant-Id": "tenant_a"},
            json={
                "enabled": True,
                "provider": "openai_compatible",
                "model": "gpt-4o-mini",
                "base_url": "https://api.openai.com/v1",
            },
        )
        assert configured.status_code == 200
        assert configured.json()["status"] == "awaiting_secret"
        assert configured.json()["pending_secure_inputs"][0]["field_name"] == "api_key"
        assert runtime.agent_runtime is None

        request_id = configured.json()["pending_secure_inputs"][0]["request_id"]
        provided = client.post(
            f"/api/config/secure-input/{request_id}",
            headers={"X-Tenant-Id": "tenant_a"},
            json={"value": "sk-api-test"},
        )
        assert provided.status_code == 200

        refreshed = client.get("/api/config/agent-runtime", headers={"X-Tenant-Id": "tenant_a"})
        assert refreshed.status_code == 200
        assert refreshed.json()["status"] == "ready"
        assert refreshed.json()["secret_configured"] is True
        assert runtime.agent_runtime is not None


def test_ready_endpoint_reports_unavailable_persistence(tmp_path) -> None:
    runtime, _, _ = seed_setup_runtime(tmp_path)
    app = create_app(runtime, ApiSettings(docs_enabled=False))

    with TestClient(app) as client:
        sync_driver = runtime.persistence.sync_driver
        original_list_tenants = sync_driver.list_tenants

        def broken_list_tenants():
            raise RuntimeError("database offline")

        sync_driver.list_tenants = broken_list_tenants
        try:
            ready_response = client.get("/ready")
        finally:
            sync_driver.list_tenants = original_list_tenants

        assert ready_response.status_code == 503
        assert ready_response.json()["status"] == "unavailable"
        assert ready_response.json()["ready"] is False
        assert ready_response.json()["checks"]["persistence"]["status"] == "unavailable"
        assert ready_response.json()["checks"]["persistence"]["error_type"] == "RuntimeError"


def test_conversation_and_plugin_endpoints_support_phase6_thread_panel(tmp_path) -> None:
    runtime, fake_driver, conversation_id = seed_setup_runtime(tmp_path)
    mailbox = asyncio.run(runtime.persistence.get_mailbox("tenant_a", "mailbox_a"))
    asyncio.run(runtime.persistence.set_config(
        "tenant_a",
        "email.credentials.mailbox_a",
        {"kind": "password", "values": {"username": "ops@example.com"}},
    ))
    asyncio.run(runtime.persistence.set_config(
        "tenant_a",
        "email.connection.mailbox_a",
        {
            "provider": "fake",
            "driver_config": {},
            "credential_ref": "email.credentials.mailbox_a",
        },
    ))
    asyncio.run(runtime.persistence.upsert_mailbox(
        mailbox.model_copy(update={"connection_config_ref": "email.connection.mailbox_a"})
    ))
    fake_driver.messages["provider-msg-2"] = fake_driver.messages["provider-msg-1"].model_copy(
        update={
            "provider_message_id": "provider-msg-2",
            "message_id": "followup@example.com",
            "raw_headers": {
                **fake_driver.messages["provider-msg-1"].raw_headers,
                "Message-ID": "<followup@example.com>",
                "Subject": "Follow-up question",
            },
            "text_body": "Can you also check the reimbursement timing?",
        }
    )

    app = create_app(runtime, ApiSettings(docs_enabled=False))

    with TestClient(app) as client:
        conversations_response = client.get(
            "/api/conversations",
            headers={"X-Tenant-Id": "tenant_a"},
        )
        assert conversations_response.status_code == 200
        assert conversations_response.json()["conversations"][0]["conversation_id"] == conversation_id
        assert conversations_response.json()["conversations"][0]["initialization_policy"] == "user_input"

        start_response = client.post(
            f"/api/conversations/{conversation_id}/start",
            headers={"X-Tenant-Id": "tenant_a"},
            json={"reason": "run from button"},
        )
        assert start_response.status_code == 200
        assert start_response.json()["event"]["type"] == "automation.start_requested"

        view_response = client.post(
            f"/api/conversations/{conversation_id}/view",
            headers={"X-Tenant-Id": "tenant_a"},
            json={"host": "plugin"},
        )
        assert view_response.status_code == 200
        assert view_response.json()["event"]["type"] == "system.conversation_viewed"
        # Viewing the thread reads its mail, in the mailbox too (not only the dot here).
        assert view_response.json()["marked_read"] >= 1
        assert fake_driver.get_flags("mailbox_a", "provider-msg-1")["read"] is True

        chat_response = client.post(
            f"/api/conversations/{conversation_id}/chat",
            headers={"X-Tenant-Id": "tenant_a"},
            json={"text": "Please summarize this thread.", "quick_action": "summarize_thread"},
        )
        assert chat_response.status_code == 200
        assert chat_response.json()["event"]["type"] == "chat.user"

        mode_response = client.patch(
            f"/api/conversations/{conversation_id}/mode",
            headers={"X-Tenant-Id": "tenant_a"},
            json={"mode": "assisted", "reason": "user review requested"},
        )
        assert mode_response.status_code == 200
        assert mode_response.json()["automation_mode"] == "assisted"

        asyncio.run(
            runtime.conversation_manager.append_event(
                "tenant_a",
                conversation_id,
                create_event(
                    conversation_id,
                    EventType.APPROVAL_REQUESTED,
                    EventSource(kind="agent", identity="run_approval"),
                    ApprovalRequestedPayload(
                        request_id="req-123",
                        action_type="tool_call",
                        description="Approve draft send",
                        target_call_id="call-123",
                        urgency="normal",
                    ),
                ),
                dispatch_wake=False,
            )
        )

        approve_response = client.post(
            f"/api/conversations/{conversation_id}/approve",
            headers={"X-Tenant-Id": "tenant_a"},
            json={"request_id": "req-123", "comment": "looks good"},
        )
        assert approve_response.status_code == 200
        assert approve_response.json()["event"]["type"] == "approval.granted"

        session_response = client.post(
            "/api/plugin/session",
            json={
                "provider": "generic",
                "auth_method": "token_exchange",
                "tenant_id": "tenant_a",
                "user_id": "user_a",
                "mailbox_ids": ["mailbox_a"],
                "external_token": "plugin-token",
            },
        )
        assert session_response.status_code == 200
        session_token = session_response.json()["session_token"]

        validate_response = client.get(
            "/api/plugin/session/validate",
            headers={"X-Plugin-Session": session_token},
        )
        assert validate_response.status_code == 200
        assert validate_response.json()["valid"] is True

        context_response = client.get(
            "/api/plugin/context",
            headers={"X-Plugin-Session": session_token},
            params={"provider": "fake", "message_id": "provider-msg-1"},
        )
        assert context_response.status_code == 200
        assert context_response.json()["conversation_id"] == conversation_id

        create_context_response = client.post(
            "/api/plugin/context/create",
            headers={"X-Plugin-Session": session_token},
            json={
                "mailbox_id": "mailbox_a",
                "provider": "fake",
                "message_id": "provider-msg-2",
            },
        )
        assert create_context_response.status_code == 200
        assert create_context_response.json()["conversation_id"] is not None

        plugin_events_response = client.get(
            f"/api/plugin/conversations/{conversation_id}/events",
            headers={"X-Plugin-Session": session_token},
        )
        assert plugin_events_response.status_code == 200
        assert any(event["type"] == "chat.user" for event in plugin_events_response.json()["events"])

        plugin_mode_response = client.patch(
            f"/api/plugin/conversations/{conversation_id}/mode",
            headers={"X-Plugin-Session": session_token},
            json={"mode": "automated", "reason": "plugin mode change"},
        )
        assert plugin_mode_response.status_code == 200
        assert plugin_mode_response.json()["automation_mode"] == "automated"

        # The standalone Thread Panel UI was retired; the plugin backend API stays.
        assert client.get("/ui/thread-panel").status_code == 404


def test_mail_api_and_ui_support_minimal_phase6_mail_shell(tmp_path) -> None:
    runtime, fake_driver, conversation_id = seed_setup_runtime(tmp_path)
    mailbox = asyncio.run(runtime.persistence.get_mailbox("tenant_a", "mailbox_a"))
    asyncio.run(runtime.persistence.set_config(
        "tenant_a",
        "email.credentials.mailbox_a",
        {"kind": "password", "values": {"username": "ops@example.com"}},
    ))
    asyncio.run(runtime.persistence.set_config(
        "tenant_a",
        "email.connection.mailbox_a",
        {
            "provider": "fake",
            "driver_config": {},
            "credential_ref": "email.credentials.mailbox_a",
        },
    ))
    asyncio.run(runtime.persistence.upsert_mailbox(
        mailbox.model_copy(update={"connection_config_ref": "email.connection.mailbox_a"})
    ))
    fake_driver.messages["provider-msg-2"] = fake_driver.messages["provider-msg-1"].model_copy(
        update={
            "provider_message_id": "provider-msg-2",
            "message_id": "new-thread@example.com",
            "raw_headers": {
                **fake_driver.messages["provider-msg-1"].raw_headers,
                "Message-ID": "<new-thread@example.com>",
                "Subject": "Second thread",
            },
            "text_body": "Please start automation for this new message.",
        }
    )

    app = create_app(runtime, ApiSettings(docs_enabled=False))

    with TestClient(app) as client:
        mailboxes_response = client.get(
            "/api/mail/mailboxes",
            headers={"X-Tenant-Id": "tenant_a"},
        )
        assert mailboxes_response.status_code == 200
        assert mailboxes_response.json()["mailboxes"][0]["mailbox_id"] == "mailbox_a"

        folders_response = client.get(
            "/api/mail/mailbox_a/folders",
            headers={"X-Tenant-Id": "tenant_a"},
        )
        assert folders_response.status_code == 200
        folders_payload = folders_response.json()
        assert "INBOX" in folders_payload["folders"]
        # WS1 (US-UMT-F01): hierarchical tree with driver-reported counts + back-compat arrays.
        tree = folders_payload["tree"]
        inbox_node = next(node for node in tree if node["id"] == "INBOX")
        assert inbox_node["unread"] == 2
        assert inbox_node["total"] == 5
        receipts = next(child for child in inbox_node["children"] if child["id"] == "INBOX/Receipts")
        assert receipts["parent_id"] == "INBOX"
        assert receipts["unread"] == 1

        # A categories/labels permission gap (Graph categories need MailboxSettings.Read,
        # which a mail-scoped token may lack) must not break folder browsing: the folder
        # tree still resolves and labels degrade to empty.
        def _forbidden_labels(_mailbox_id: str):
            raise AuthorizationError("insufficient scope for categories")

        fake_driver.list_labels = _forbidden_labels
        degraded_response = client.get(
            "/api/mail/mailbox_a/folders",
            headers={"X-Tenant-Id": "tenant_a"},
        )
        assert degraded_response.status_code == 200
        assert "INBOX" in degraded_response.json()["folders"]
        assert degraded_response.json()["labels"] == []

        messages_response = client.get(
            "/api/mail/mailbox_a/messages",
            headers={"X-Tenant-Id": "tenant_a"},
            params={"folder": "INBOX"},
        )
        assert messages_response.status_code == 200
        assert any(row["provider_message_id"] == "provider-msg-1" for row in messages_response.json()["messages"])
        existing_row = next(
            row for row in messages_response.json()["messages"] if row["provider_message_id"] == "provider-msg-1"
        )
        assert existing_row["conversation"]["conversation_id"] == conversation_id

        search_response = client.get(
            "/api/mail/mailbox_a/messages",
            headers={"X-Tenant-Id": "tenant_a"},
            params={"q": "expense"},
        )
        assert search_response.status_code == 200
        assert search_response.json()["messages"]

        # The detail body is rendered in a locked-down iframe; the endpoint must return it
        # sanitized + CSP-wrapped (no executable/loadable content), styling preserved.
        fake_driver.messages["provider-msg-1"] = fake_driver.messages["provider-msg-1"].model_copy(
            update={"html_body": "<script>evil()</script><p onclick=\"x()\">Hello <b>world</b></p>"}
        )
        detail_response = client.get(
            "/api/mail/mailbox_a/messages/provider-msg-1",
            headers={"X-Tenant-Id": "tenant_a"},
        )
        assert detail_response.status_code == 200
        assert detail_response.json()["conversation"]["conversation_id"] == conversation_id
        assert detail_response.json()["headers"]["Subject"] == "Need expense review"
        detail_html = detail_response.json()["message"]["html_body"]
        assert detail_html.startswith("<!doctype html>")
        # Scripts are admitted only by the per-render nonce (the trusted resize shim); the
        # email's own script/handlers are stripped.
        assert re.search(r"script-src 'nonce-[A-Za-z0-9_-]+'", detail_html)
        assert "evil()" not in detail_html and "onclick" not in detail_html
        assert "<b>world</b>" in detail_html

        body_response = client.get(
            "/api/mail/mailbox_a/messages/provider-msg-1/body",
            headers={"X-Tenant-Id": "tenant_a"},
            params={"format": "plain"},
        )
        assert body_response.status_code == 200
        assert "Please review" in body_response.json()["body"]

        conversation_response = client.get(
            "/api/mail/mailbox_a/messages/provider-msg-1/conversation",
            headers={"X-Tenant-Id": "tenant_a"},
        )
        assert conversation_response.status_code == 200
        assert conversation_response.json()["conversation"]["conversation_id"] == conversation_id

        create_conversation_response = client.post(
            "/api/mail/mailbox_a/messages/provider-msg-2/conversation",
            headers={"X-Tenant-Id": "tenant_a"},
        )
        assert create_conversation_response.status_code == 200
        assert create_conversation_response.json()["conversation"]["conversation_id"] is not None

        # The legacy Mail Shell UI was retired; the mail API above remains the surface.
        assert client.get("/ui/mail").status_code == 404


def test_conversation_messages_endpoint_returns_stored_records(tmp_path) -> None:
    runtime, _, conversation_id = seed_setup_runtime(tmp_path)
    app = create_app(runtime, ApiSettings(docs_enabled=False))

    with TestClient(app) as client:
        response = client.get(
            f"/api/conversations/{conversation_id}/messages",
            headers={"X-Tenant-Id": "tenant_a"},
        )
        assert response.status_code == 200
        messages = response.json()["messages"]
        assert messages, "the seeded conversation should expose its ingested email"
        record = messages[0]
        # The record carries our durable Message-ID plus the provider id used only for
        # on-demand body fetch + reply.
        assert record["message_id"]
        assert record["provider_message_id"] == "provider-msg-1"


def test_admin_overview_and_workspace_ui_surface(tmp_path) -> None:
    runtime, _, conversation_id = seed_setup_runtime(tmp_path)
    app = create_app(runtime, ApiSettings(docs_enabled=False))

    with TestClient(app) as client:
        overview_response = client.get(
            "/api/admin/overview",
            headers={"X-Tenant-Id": "tenant_a"},
        )
        assert overview_response.status_code == 200
        payload = overview_response.json()
        assert payload["tenant_id"] == "tenant_a"
        # Single surface: the workspace. config_ui is a back-compat alias pointing at it.
        assert payload["frames"]["workspace"] == "/ui?tenantId=tenant_a"
        assert payload["frames"]["config_ui"] == "/ui?tenantId=tenant_a"
        assert any(conversation["conversation_id"] == conversation_id for conversation in payload["recent_conversations"])

        workspace_response = client.get("/ui")
        assert workspace_response.status_code == 200
        assert "Automailic" in workspace_response.text
        assert "automailic-app-root" in workspace_response.text
        assert "/static/ui/assets/" in workspace_response.text

        # Legacy /ui/config redirects to the workspace; the plugin frame UI is gone.
        config_redirect = client.get("/ui/config", follow_redirects=False)
        assert config_redirect.status_code == 307
        assert config_redirect.headers["location"] == "/ui"
        assert client.get("/ui/plugin").status_code == 404

        static_response = client.get("/static/ui/manifest.json")
        assert static_response.status_code == 200
        assert "src/main.tsx" in static_response.text


def test_new_non_mail_conversation_has_no_setup_label_or_type(tmp_path) -> None:
    """WS6/US-UMT-10: POST /api/conversations must not hardcode a phantom 'setup' label/type."""
    runtime, _, _ = seed_setup_runtime(tmp_path)
    asyncio.run(
        runtime.persistence.upsert_mailbox(
            Mailbox(
                id="__system__",
                tenant_id="tenant_a",
                user_id="user_a",
                provider="system",
                address="system@local",
                settings={"system_mailbox": True},
            )
        )
    )
    app = create_app(runtime, ApiSettings(docs_enabled=False))

    with TestClient(app) as client:
        create_response = client.post(
            "/api/conversations",
            headers={"X-Tenant-Id": "tenant_a"},
            json={"subject": "New chat", "mailbox_id": "__system__"},
        )
        assert create_response.status_code == 200
        conversation = create_response.json()["conversation"]
        assert conversation["mailbox_id"] == "__system__"

        raw_conversation = asyncio.run(
            runtime.persistence.get_conversation("tenant_a", conversation["conversation_id"])
        )
        assert "setup" not in raw_conversation.labels
        assert raw_conversation.metadata.get("conversation_type") != "setup"

        list_response = client.get(
            "/api/conversations",
            headers={"X-Tenant-Id": "tenant_a"},
            params={"mailbox_id": "__system__"},
        )
        assert list_response.status_code == 200
        listed = list_response.json()["conversations"]
        assert any(row["conversation_id"] == conversation["conversation_id"] for row in listed)


def _make_thread_message(provider_message_id: str, message_id: str, subject: str) -> RawMessage:
    return RawMessage(
        provider_message_id=provider_message_id,
        message_id=message_id,
        raw_headers={
            "Message-ID": f"<{message_id}>",
            "From": "Client <client@example.com>",
            "To": "Ops <ops@example.com>",
            "Subject": subject,
            "Date": "Sat, 31 May 2026 12:00:00 +0000",
        },
        text_body=f"Body for {subject}",
        attachments=[],
        flags={"read": False},
        folders=["INBOX"],
        labels=["INBOX"],
    )


def test_conversation_list_supports_kind_folder_cursor_and_since(tmp_path) -> None:
    """WS2/US-UMT-F03: folder filter, kind filter, cursor pagination, and since-diff polling."""
    runtime, _, mail_conversation_id = seed_setup_runtime(tmp_path)
    asyncio.run(
        runtime.persistence.upsert_mailbox(
            Mailbox(
                id="__system__",
                tenant_id="tenant_a",
                user_id="user_a",
                provider="system",
                address="system@local",
                settings={"system_mailbox": True},
            )
        )
    )
    # Seed two more mail-thread conversations so we have several mail rows to paginate.
    for index in range(2, 4):
        asyncio.run(
            runtime.conversation_manager.ingest_message(
                "mailbox_a",
                _make_thread_message(f"provider-msg-{index}", f"thread{index}@example.com", f"Thread {index}"),
            )
        )

    app = create_app(runtime, ApiSettings(docs_enabled=False))

    with TestClient(app) as client:
        # Contract shape: { conversations, next_cursor, since }
        first_page = client.get(
            "/api/conversations",
            headers={"X-Tenant-Id": "tenant_a"},
            params={"kind": "mail", "limit": 2},
        )
        assert first_page.status_code == 200
        first_payload = first_page.json()
        assert set(first_payload.keys()) == {"conversations", "next_cursor", "since"}
        assert len(first_payload["conversations"]) == 2
        assert first_payload["next_cursor"] is not None
        for row in first_payload["conversations"]:
            assert row["is_mail"] is True
            assert "folder" in row
            assert "message_count" in row
            assert "unread_count" in row
            assert "cursor" in row

        # Cursor pagination: passing next_cursor back as cursor must yield the remaining row,
        # without repeating anything already seen on the first page (insert-stable).
        seen_ids = {row["conversation_id"] for row in first_payload["conversations"]}
        second_page = client.get(
            "/api/conversations",
            headers={"X-Tenant-Id": "tenant_a"},
            params={"kind": "mail", "limit": 2, "cursor": first_payload["next_cursor"]},
        )
        assert second_page.status_code == 200
        second_payload = second_page.json()
        new_ids = {row["conversation_id"] for row in second_payload["conversations"]}
        assert not (new_ids & seen_ids)
        assert second_payload["next_cursor"] is None

        # kind=chat excludes mail-keyed conversations.
        chat_create = client.post(
            "/api/conversations",
            headers={"X-Tenant-Id": "tenant_a"},
            json={"subject": "New chat", "mailbox_id": "__system__"},
        )
        assert chat_create.status_code == 200
        chat_conversation_id = chat_create.json()["conversation"]["conversation_id"]

        chat_only = client.get(
            "/api/conversations",
            headers={"X-Tenant-Id": "tenant_a"},
            params={"kind": "chat"},
        )
        assert chat_only.status_code == 200
        chat_ids = {row["conversation_id"] for row in chat_only.json()["conversations"]}
        assert chat_conversation_id in chat_ids
        assert mail_conversation_id not in chat_ids
        assert all(row["is_mail"] is False for row in chat_only.json()["conversations"])

        # folder filter: the two newly-seeded mail messages land in INBOX (the base seeded
        # conversation from seed_setup_runtime carries a different provider label, "ops").
        folder_response = client.get(
            "/api/conversations",
            headers={"X-Tenant-Id": "tenant_a"},
            params={"kind": "mail", "folder": "INBOX"},
        )
        assert folder_response.status_code == 200
        assert len(folder_response.json()["conversations"]) == 2
        assert all(row["folder"] == "INBOX" for row in folder_response.json()["conversations"])

        no_match_folder = client.get(
            "/api/conversations",
            headers={"X-Tenant-Id": "tenant_a"},
            params={"kind": "mail", "folder": "Archive"},
        )
        assert no_match_folder.status_code == 200
        assert no_match_folder.json()["conversations"] == []

        # since-diff polling: nothing new yet -> empty delta; a fresh chat appears after `since`.
        baseline = client.get("/api/conversations", headers={"X-Tenant-Id": "tenant_a"}, params={"kind": "chat"})
        since_token = baseline.json()["since"]

        no_delta = client.get(
            "/api/conversations",
            headers={"X-Tenant-Id": "tenant_a"},
            params={"kind": "chat", "since": since_token},
        )
        assert no_delta.status_code == 200
        assert no_delta.json()["conversations"] == []
        assert "next_cursor" not in no_delta.json() or no_delta.json()["next_cursor"] is None

        another_chat = client.post(
            "/api/conversations",
            headers={"X-Tenant-Id": "tenant_a"},
            json={"subject": "Second chat", "mailbox_id": "__system__"},
        )
        new_chat_id = another_chat.json()["conversation"]["conversation_id"]

        delta_response = client.get(
            "/api/conversations",
            headers={"X-Tenant-Id": "tenant_a"},
            params={"kind": "chat", "since": since_token},
        )
        assert delta_response.status_code == 200
        delta_ids = {row["conversation_id"] for row in delta_response.json()["conversations"]}
        assert delta_ids == {new_chat_id}


def _enable_fake_driver(runtime) -> None:
    mailbox = asyncio.run(runtime.persistence.get_mailbox("tenant_a", "mailbox_a"))
    asyncio.run(runtime.persistence.set_config(
        "tenant_a",
        "email.credentials.mailbox_a",
        {"kind": "password", "values": {"username": "ops@example.com"}},
    ))
    asyncio.run(runtime.persistence.set_config(
        "tenant_a",
        "email.connection.mailbox_a",
        {"provider": "fake", "driver_config": {}, "credential_ref": "email.credentials.mailbox_a"},
    ))
    asyncio.run(runtime.persistence.upsert_mailbox(
        mailbox.model_copy(update={"connection_config_ref": "email.connection.mailbox_a"})
    ))


def test_manual_send_reply_forward_emit_events_without_approval(tmp_path) -> None:
    """WS4/US-UMT-F04: user-authored send/reply/forward emit events into the thread,
    with no approval gate and no agent run."""
    runtime, fake_driver, conversation_id = seed_setup_runtime(tmp_path)
    _enable_fake_driver(runtime)
    app = create_app(runtime, ApiSettings(docs_enabled=False))

    with TestClient(app) as client:
        # Reply to the existing seeded thread message (provider-msg-1).
        reply = client.post(
            "/api/mail/mailbox_a/reply",
            headers={"X-Tenant-Id": "tenant_a"},
            json={"in_reply_to_message_id": "provider-msg-1", "body": "Thanks, will do."},
        )
        assert reply.status_code == 200
        reply_payload = reply.json()
        assert reply_payload["conversation_id"] == conversation_id
        assert reply_payload["event"]["type"] == EventType.EMAIL_SENT.value
        assert reply_payload["message_id"]

        # The event landed in the thread timeline; no approval, no agent run triggered.
        events = asyncio.run(runtime.conversation_manager.get_events("tenant_a", conversation_id))
        event_types = [event.type for event in events]
        assert EventType.EMAIL_SENT in event_types
        assert EventType.APPROVAL_REQUESTED not in event_types
        assert EventType.AGENT_RUN_STARTED not in event_types

        # Forward emits both EMAIL_SENT and EMAIL_FORWARDED.
        forward = client.post(
            "/api/mail/mailbox_a/forward",
            headers={"X-Tenant-Id": "tenant_a"},
            json={"original_message_id": "provider-msg-1", "to": ["fwd@example.com"], "body_prepended": "FYI"},
        )
        assert forward.status_code == 200
        assert forward.json()["event"]["type"] == EventType.EMAIL_FORWARDED.value
        forwarded_types = [
            event.type for event in asyncio.run(runtime.conversation_manager.get_events("tenant_a", conversation_id))
        ]
        assert EventType.EMAIL_FORWARDED in forwarded_types
        # The forward quotes the original below the note and carries its attachments
        # (was a Domain 05 gap — the endpoint referenced but didn't quote the body).
        forwarded_message = fake_driver.sent_messages[-1]
        assert "FYI" in forwarded_message.text_body
        assert "Forwarded message" in forwarded_message.text_body
        assert "Please review the attached expenses." in forwarded_message.text_body
        assert any(att.filename == "expenses.csv" for att in forwarded_message.attachments)

        # Compose a brand-new message -> new conversation thread.
        sent = client.post(
            "/api/mail/mailbox_a/send",
            headers={"X-Tenant-Id": "tenant_a"},
            json={"to": ["new@example.com"], "subject": "Hello", "body": "First contact."},
        )
        assert sent.status_code == 200
        new_conversation_id = sent.json()["conversation_id"]
        assert new_conversation_id != conversation_id
        new_types = [
            event.type for event in asyncio.run(runtime.conversation_manager.get_events("tenant_a", new_conversation_id))
        ]
        assert EventType.EMAIL_SENT in new_types
        assert EventType.AGENT_RUN_STARTED not in new_types


def test_quick_triage_endpoints_emit_events_without_approval(tmp_path) -> None:
    """T07.E3: archive/trash/flag/move are chrome actions — they perform the driver
    mutation directly and emit the matching event into the message's conversation."""
    runtime, fake_driver, conversation_id = seed_setup_runtime(tmp_path)
    _enable_fake_driver(runtime)
    app = create_app(runtime, ApiSettings(docs_enabled=False))

    with TestClient(app) as client:
        headers = {"X-Tenant-Id": "tenant_a"}

        flagged = client.post(
            "/api/mail/mailbox_a/messages/provider-msg-1/flags",
            headers=headers,
            json={"flags": {"read": True}},
        )
        assert flagged.status_code == 200
        assert flagged.json()["flags"]["read"] is True
        assert flagged.json()["event"]["type"] == EventType.EMAIL_FLAGGED.value
        assert fake_driver.get_flags("mailbox_a", "provider-msg-1")["read"] is True

        moved = client.post(
            "/api/mail/mailbox_a/messages/provider-msg-1/move",
            headers=headers,
            json={"folder": "Archive"},
        )
        assert moved.status_code == 200
        assert moved.json()["event"]["type"] == EventType.EMAIL_MOVED.value
        assert fake_driver.moved == [("provider-msg-1", "Archive")]

        archived = client.post(
            "/api/mail/mailbox_a/messages/provider-msg-1/archive",
            headers=headers,
        )
        assert archived.status_code == 200
        assert archived.json()["event"]["type"] == EventType.EMAIL_ARCHIVED.value
        assert fake_driver.archived == ["provider-msg-1"]

        trashed = client.post(
            "/api/mail/mailbox_a/messages/provider-msg-1/trash?permanent=true",
            headers=headers,
        )
        assert trashed.status_code == 200
        assert trashed.json()["event"]["type"] == EventType.EMAIL_DELETED.value
        assert fake_driver.deleted == [("provider-msg-1", True)]

        # All four landed in the thread; none triggered approval or an agent run.
        event_types = [
            event.type
            for event in asyncio.run(runtime.conversation_manager.get_events("tenant_a", conversation_id))
        ]
        assert EventType.EMAIL_FLAGGED in event_types
        assert EventType.EMAIL_MOVED in event_types
        assert EventType.EMAIL_ARCHIVED in event_types
        assert EventType.EMAIL_DELETED in event_types
        assert EventType.APPROVAL_REQUESTED not in event_types
        assert EventType.AGENT_RUN_STARTED not in event_types


def test_build_folder_tree_derives_hierarchy_with_null_counts() -> None:
    from automailic.api.app import build_folder_tree

    tree = build_folder_tree(["INBOX", "INBOX/Receipts", "INBOX/Receipts/2026", "Archive"])
    assert {node["id"] for node in tree} == {"INBOX", "Archive"}
    inbox = next(node for node in tree if node["id"] == "INBOX")
    receipts = next(child for child in inbox["children"] if child["id"] == "INBOX/Receipts")
    assert receipts["parent_id"] == "INBOX"
    assert receipts["unread"] is None  # derived path => no fabricated counts
    assert {child["id"] for child in receipts["children"]} == {"INBOX/Receipts/2026"}

def test_gated_call_requires_permission_to_approve(tmp_path) -> None:
    from automailic.tool_framework import ToolInvocationStatus

    runtime, _, conversation_id = seed_setup_runtime(tmp_path, admin_mode=False)
    # This test exercises the no-permission denial path. The setup seed makes the owner
    # an org_admin (config superuser who could approve anything), so start the acting
    # user with no roles to verify the gate actually blocks an unprivileged approver.
    owner = asyncio.run(runtime.persistence.get_user("tenant_a", "user_a"))
    asyncio.run(runtime.persistence.upsert_user(owner.model_copy(update={"roles": []})))
    # admin.enter is gated and carries required_permission="admin".
    outcome = asyncio.run(
        runtime.tool_registry.invoke_tool(conversation_id, "run_admin", "admin.enter", {"reason": "x"})
    )
    assert outcome.status == ToolInvocationStatus.PENDING_APPROVAL
    request_id = outcome.approval_request_id

    app = create_app(runtime, ApiSettings(docs_enabled=False))
    with TestClient(app) as client:
        # The blocked-call event advertises the permission an approver must hold.
        events = client.get(
            f"/api/conversations/{conversation_id}/events", headers={"X-Tenant-Id": "tenant_a"}
        ).json()["events"]
        blocked = [e for e in events if e["type"] == "tool.call_blocked"][-1]
        assert blocked["payload"]["required_permission"] == "admin"

        # The acting user has no 'admin' role → approval is rejected.
        denied = client.post(
            f"/api/conversations/{conversation_id}/approve",
            headers={"X-Tenant-Id": "tenant_a"},
            json={"request_id": request_id},
        )
        assert denied.status_code == 403

    # Granting the role lets the same user approve.
    user = asyncio.run(runtime.persistence.get_user("tenant_a", "user_a"))
    asyncio.run(runtime.persistence.upsert_user(user.model_copy(update={"roles": ["admin"]})))
    with TestClient(app) as client:
        approved = client.post(
            f"/api/conversations/{conversation_id}/approve",
            headers={"X-Tenant-Id": "tenant_a"},
            json={"request_id": request_id},
        )
        assert approved.status_code == 200


def test_current_user_endpoint_returns_roles(tmp_path) -> None:
    runtime, _, _ = seed_setup_runtime(tmp_path)
    # Give the system-mailbox owner an admin role and expose it via /api/me.
    asyncio.run(
        runtime.persistence.upsert_mailbox(
            Mailbox(id="__system__", tenant_id="tenant_a", user_id="user_a", provider="system", address="sys@local")
        )
    )
    user = asyncio.run(runtime.persistence.get_user("tenant_a", "user_a"))
    asyncio.run(runtime.persistence.upsert_user(user.model_copy(update={"roles": ["admin"]})))
    app = create_app(runtime, ApiSettings(docs_enabled=False))
    with TestClient(app) as client:
        me = client.get("/api/me", headers={"X-Tenant-Id": "tenant_a"}).json()
        assert me["roles"] == ["admin"]


def test_admin_mode_surfaces_on_summary_and_bespoke_endpoint_removed(tmp_path) -> None:
    import asyncio

    runtime, _, conversation_id = seed_setup_runtime(tmp_path, admin_mode=False)
    # Entering admin mode (what the approved `admin.enter` tool does) reflects on summary.
    asyncio.run(
        runtime.setup_service.enter_admin_mode("tenant_a", conversation_id, actor="agent", reason="update rules")
    )
    app = create_app(runtime, ApiSettings(docs_enabled=False))

    with TestClient(app) as client:
        summary = client.get(
            f"/api/conversations/{conversation_id}", headers={"X-Tenant-Id": "tenant_a"}
        ).json()
        assert summary["admin_mode"]["active"] is True

        # The bespoke consent endpoint was retired — entry now rides the tool-approval gate.
        gone = client.post(
            f"/api/conversations/{conversation_id}/admin-mode",
            headers={"X-Tenant-Id": "tenant_a"},
            json={"action": "grant"},
        )
        assert gone.status_code == 404


@contextlib.contextmanager
def _serve(app):
    """Run *app* on a real uvicorn server bound to an ephemeral port.

    The in-process ASGI test transport (sync TestClient and async
    ASGITransport alike) buffers the entire response body before returning,
    which deadlocks against an unbounded SSE generator. A real socket server
    streams incrementally and lets the client close the connection to end the
    generator, so SSE is only testable end-to-end this way.
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=lambda: server.run(sockets=[sock]), daemon=True)
    thread.start()
    try:
        # Wait for the server to come up (started flag is set after startup).
        deadline = time.monotonic() + 10.0
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.02)
        if not server.started:
            raise RuntimeError("uvicorn server failed to start")
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10.0)


def _read_event_ids_until(resp, terminal_id, *, max_lines=200):
    """Read SSE `data:` lines from a streaming response, collecting event ids,
    stopping once *terminal_id* is seen (or max_lines is exhausted)."""
    ids: list[str] = []
    for _, raw_line in zip(range(max_lines), resp.iter_lines()):
        if not raw_line.startswith("data:"):
            continue
        parsed = json.loads(raw_line.removeprefix("data:").strip())
        ids.append(parsed["id"])
        if parsed["id"] == terminal_id:
            break
    return ids


def test_sse_stream_delivers_events_and_resumes_from_cursor(tmp_path) -> None:
    """T02.1: SSE stream emits buffered events, and reconnect with after_sequence cursor
    replays exactly the missed events without duplicates."""
    import automailic.events as _ev_mod  # noqa: PLC0415

    # Reset the module-level event bus so each test starts with a fresh bus
    # and subscriptions from prior tests don't bleed through.
    _ev_mod._event_bus = None

    runtime, _, conversation_id = seed_setup_runtime(tmp_path)
    app = create_app(runtime, ApiSettings(docs_enabled=False))

    # Append two events before the stream connects so we can test cold-load replay.
    mailbox = asyncio.run(runtime.persistence.get_mailbox("tenant_a", "mailbox_a"))
    ev1 = asyncio.run(
        runtime.conversation_manager.append_event(
            "tenant_a",
            conversation_id,
            create_user_chat_event(conversation_id, mailbox.user_id, "Hello SSE"),
        )
    )
    ev2 = asyncio.run(
        runtime.conversation_manager.append_event(
            "tenant_a",
            conversation_id,
            create_user_chat_event(conversation_id, mailbox.user_id, "Second message"),
        )
    )

    stream_url = f"/api/conversations/{conversation_id}/events/stream"
    with _serve(app) as base_url, httpx2.Client(base_url=base_url, timeout=10.0) as client:
        # --- Cold load: ev1 and ev2 must appear in stream order (no cursor) ---
        with client.stream("GET", stream_url, headers={"X-Tenant-Id": "tenant_a"}) as resp:
            assert resp.status_code == 200
            assert "text/event-stream" in resp.headers["content-type"]
            seen_ids = _read_event_ids_until(resp, ev2.id)

        assert ev1.id in seen_ids, "ev1 must appear in the cold-load stream"
        assert ev2.id in seen_ids, "ev2 must appear in the cold-load stream"
        # Ordering: ev1 must come before ev2.
        assert seen_ids.index(ev1.id) < seen_ids.index(ev2.id), "Events must be in sequence order"

        # --- Cursor resume: only ev2 (sequence > ev1.sequence) must be returned ---
        with client.stream(
            "GET",
            stream_url,
            params={"after_sequence": ev1.sequence},
            headers={"X-Tenant-Id": "tenant_a"},
        ) as resp2:
            assert resp2.status_code == 200
            resumed_ids = _read_event_ids_until(resp2, ev2.id)

        assert ev1.id not in resumed_ids, "Cursor resume must not replay ev1 (no duplicates)"
        assert ev2.id in resumed_ids, "Cursor resume must include ev2"

        # --- Last-Event-ID header resume: same semantics as after_sequence ---
        with client.stream(
            "GET",
            stream_url,
            headers={"X-Tenant-Id": "tenant_a", "Last-Event-ID": str(ev1.sequence)},
        ) as resp3:
            assert resp3.status_code == 200
            lei_ids = _read_event_ids_until(resp3, ev2.id)

        assert ev1.id not in lei_ids, "Last-Event-ID resume must not replay ev1"
        assert ev2.id in lei_ids, "Last-Event-ID resume must include ev2"


def test_cancel_endpoint_signals_no_active_run(tmp_path) -> None:
    """T02.2: Cancel endpoint returns 200 with had_active_run=False when no run is active,
    and emits an AGENT_RUN_CANCELLED event."""
    runtime, _, conversation_id = seed_setup_runtime(tmp_path)
    app = create_app(runtime, ApiSettings(docs_enabled=False))

    with TestClient(app) as client:
        resp = client.post(
            f"/api/conversations/{conversation_id}/cancel",
            headers={"X-Tenant-Id": "tenant_a"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["cancelled"] is True
        assert body["had_active_run"] is False

        # A AGENT_RUN_CANCELLED event must be emitted immediately when no run is active.
        events = asyncio.run(runtime.conversation_manager.get_events("tenant_a", conversation_id))
        event_types = [e.type for e in events]
        assert EventType.AGENT_RUN_CANCELLED in event_types


def test_draft_lifecycle_standalone_create_autosave_send(tmp_path) -> None:
    runtime, fake_driver, _ = seed_setup_runtime(tmp_path)
    asyncio.run(runtime.persistence.set_config(
        "tenant_a", "email.credentials.mailbox_a",
        {"kind": "password", "values": {"username": "ops@example.com"}},
    ))
    asyncio.run(runtime.persistence.set_config(
        "tenant_a", "email.connection.mailbox_a",
        {"provider": "fake", "driver_config": {}, "credential_ref": "email.credentials.mailbox_a"},
    ))
    mailbox = asyncio.run(runtime.persistence.get_mailbox("tenant_a", "mailbox_a"))
    asyncio.run(runtime.persistence.upsert_mailbox(
        mailbox.model_copy(update={"connection_config_ref": "email.connection.mailbox_a"})
    ))

    app = create_app(runtime, ApiSettings(docs_enabled=False))
    headers = {"X-Tenant-Id": "tenant_a"}
    with TestClient(app) as client:
        created = client.post(
            "/api/drafts",
            headers=headers,
            json={
                "mailbox_id": "mailbox_a",
                "kind": "standalone",
                "to": ["bob@example.com"],
                "subject": "Hi",
                "body": "hello",
                "body_html": "<p>hello</p>",
            },
        )
        assert created.status_code == 200, created.text
        body = created.json()
        draft_id = body["draft_id"]
        draft_conv = body["conversation_id"]
        assert body["version"] == 1
        # A standalone user draft is persisted to the mailserver.
        assert body["provider_draft_id"] in fake_driver.drafts

        updated = client.put(
            f"/api/drafts/{draft_id}",
            headers=headers,
            json={
                "to": ["bob@example.com"],
                "subject": "Hi",
                "body": "hello there",
                "body_html": "<p>hello there</p>",
            },
        )
        assert updated.status_code == 200, updated.text
        assert updated.json()["version"] == 2

        events = client.get(f"/api/conversations/{draft_conv}/events", headers=headers).json()["events"]
        types = [event["type"] for event in events]
        assert "email.draft_created" in types
        assert "email.draft_updated" in types

        sent = client.post(f"/api/drafts/{draft_id}/send", headers=headers)
        assert sent.status_code == 200, sent.text
        # A user draft on the server is sent via send_draft (not a fresh send).
        assert sent.json()["message_id"].startswith("sent-draft-")
        assert fake_driver.sent_drafts


def test_reply_draft_create_threads_references_from_headers(tmp_path) -> None:
    """Creating a reply draft must thread off the original's References header.

    Regression: the endpoint read ``original.references``, but ``get_message``
    returns a ``RawMessage`` (no such field — References live in ``raw_headers``),
    so every reply/forward draft create raised AttributeError → 500.
    """
    runtime, fake_driver, _ = seed_setup_runtime(tmp_path)
    asyncio.run(runtime.persistence.set_config(
        "tenant_a", "email.credentials.mailbox_a",
        {"kind": "password", "values": {"username": "ops@example.com"}},
    ))
    asyncio.run(runtime.persistence.set_config(
        "tenant_a", "email.connection.mailbox_a",
        {"provider": "fake", "driver_config": {}, "credential_ref": "email.credentials.mailbox_a"},
    ))
    mailbox = asyncio.run(runtime.persistence.get_mailbox("tenant_a", "mailbox_a"))
    asyncio.run(runtime.persistence.upsert_mailbox(
        mailbox.model_copy(update={"connection_config_ref": "email.connection.mailbox_a"})
    ))

    original = make_raw_message()
    original.raw_headers["References"] = "<thread-root@example.com>"
    fake_driver.messages[original.provider_message_id] = original

    app = create_app(runtime, ApiSettings(docs_enabled=False))
    headers = {"X-Tenant-Id": "tenant_a"}
    with TestClient(app) as client:
        created = client.post(
            "/api/drafts",
            headers=headers,
            json={
                "mailbox_id": "mailbox_a",
                "kind": "reply",
                "reply_to": original.provider_message_id,
                "to": ["client@example.com"],
                "subject": "",  # server derives Re: from the original
                "body": "On it.",
                "body_html": "<p>On it.</p>",
            },
        )
        assert created.status_code == 200, created.text
        draft_conv = created.json()["conversation_id"]
        events = client.get(f"/api/conversations/{draft_conv}/events", headers=headers).json()["events"]
        created_event = next(e for e in events if e["type"] == "email.draft_created")
        # Subject is threaded (Re:) and the References chain extends the prior thread
        # plus the original's own Message-ID — proving the header-derived path ran.
        assert created_event["payload"]["subject"].startswith("Re: ")
        draft = asyncio.run(runtime.persistence.get_artifact("tenant_a", created.json()["draft_id"]))
        assert draft.content["references"] == ["<thread-root@example.com>", original.message_id]
        assert draft.content["in_reply_to"] == original.message_id


def test_remote_image_proxy_opt_in_and_gating(tmp_path, monkeypatch) -> None:
    runtime, fake_driver, _ = seed_setup_runtime(tmp_path)
    mailbox = asyncio.run(runtime.persistence.get_mailbox("tenant_a", "mailbox_a"))
    asyncio.run(runtime.persistence.set_config(
        "tenant_a",
        "email.credentials.mailbox_a",
        {"kind": "password", "values": {"username": "ops@example.com"}},
    ))
    asyncio.run(runtime.persistence.set_config(
        "tenant_a",
        "email.connection.mailbox_a",
        {"provider": "fake", "driver_config": {}, "credential_ref": "email.credentials.mailbox_a"},
    ))
    asyncio.run(runtime.persistence.upsert_mailbox(
        mailbox.model_copy(update={"connection_config_ref": "email.connection.mailbox_a"})
    ))
    fake_driver.messages["provider-msg-1"] = fake_driver.messages["provider-msg-1"].model_copy(
        update={"html_body": '<img src="https://track.example/p.gif"><p>hi</p>'}
    )
    app = create_app(runtime, ApiSettings(docs_enabled=False))
    headers = {"X-Tenant-Id": "tenant_a"}

    with TestClient(app) as client:
        # Default policy is now "proxy": the email renders with its images, but the remote
        # <img> is rewritten through the same-origin proxy and the proxy origin is added to
        # the CSP, so the sender's host never sees the client.
        detail = client.get("/api/mail/mailbox_a/messages/provider-msg-1", headers=headers)
        assert detail.status_code == 200
        body = detail.json()["message"]["html_body"]
        assert "/api/mail/mailbox_a/image-proxy?url=" in body
        assert "img-src data: http://testserver" in body

        # The proxy fetch itself is SSRF-guarded + bounded; patch the network helper.
        from automailic import net_guard

        async def _fake_fetch(url: str, **_kw):
            assert url == "https://track.example/p.gif"
            return b"PNGBYTES", "image/png"

        monkeypatch.setattr(net_guard, "fetch_remote_image_bytes", _fake_fetch)
        proxied = client.get(
            "/api/mail/mailbox_a/image-proxy",
            params={"url": "https://track.example/p.gif", "tenant": "tenant_a"},
        )
        assert proxied.status_code == 200
        assert proxied.content == b"PNGBYTES"
        assert proxied.headers["content-type"].startswith("image/png")
        assert proxied.headers["x-content-type-options"] == "nosniff"

        # A fetch failure (SSRF reject / oversize / non-image) surfaces as 404.
        async def _fail_fetch(url: str, **_kw):
            return None

        monkeypatch.setattr(net_guard, "fetch_remote_image_bytes", _fail_fetch)
        missing = client.get(
            "/api/mail/mailbox_a/image-proxy",
            params={"url": "https://track.example/p.gif", "tenant": "tenant_a"},
        )
        assert missing.status_code == 404

        # Opt out (mailbox scope "block"): no remote image loads — the src is left in place
        # but the CSP is img-src data: only and the proxy endpoint is disabled (403).
        asyncio.run(
            runtime.persistence.set_config(
                "tenant_a", "mail.remote_images", "block", scope_type="mailbox", scope_id="mailbox_a"
            )
        )
        detail_blocked = client.get("/api/mail/mailbox_a/messages/provider-msg-1", headers=headers)
        body_blocked = detail_blocked.json()["message"]["html_body"]
        assert "img-src data:;" in body_blocked
        assert "image-proxy" not in body_blocked
        blocked = client.get(
            "/api/mail/mailbox_a/image-proxy",
            headers=headers,
            params={"url": "https://track.example/p.gif"},
        )
        assert blocked.status_code == 403


def test_message_routes_accept_ids_whose_folder_has_a_slash(tmp_path) -> None:
    """IMAP ids are '<folder>:<uid>' and Gmail's system folders are '[Gmail]/...', so a
    message in Spam is '[Gmail]/Spam:11080'. The client encodes the slash, but routing
    sees the decoded path: every such request used to 404 (mail in Spam could not be
    opened or moved). The suffixed routes must still win over the bare message route."""
    from urllib.parse import quote

    runtime, fake_driver, _ = seed_setup_runtime(tmp_path)
    _enable_fake_driver(runtime)
    spam_id = "[Gmail]/Spam:11080"
    original = fake_driver.messages["provider-msg-1"]
    fake_driver.messages[spam_id] = original.model_copy(update={"provider_message_id": spam_id, "folders": ["[Gmail]/Spam"]})
    app = create_app(runtime, ApiSettings(docs_enabled=False))
    encoded = quote(spam_id, safe="")

    with TestClient(app) as client:
        headers = {"X-Tenant-Id": "tenant_a"}
        opened = client.get(f"/api/mail/mailbox_a/messages/{encoded}", headers=headers)
        assert opened.status_code == 200, opened.text
        body = client.get(f"/api/mail/mailbox_a/messages/{encoded}/body", headers=headers)
        assert body.status_code == 200 and body.json()["provider_message_id"] == spam_id
        attachments = client.get(f"/api/mail/mailbox_a/messages/{encoded}/attachments", headers=headers)
        assert attachments.status_code == 200, attachments.text
        assert isinstance(attachments.json(), (list, dict))
        moved = client.post(f"/api/mail/mailbox_a/messages/{encoded}/move", headers=headers, json={"folder": "INBOX"})
        assert moved.status_code == 200, moved.text
        assert fake_driver.moved == [(spam_id, "INBOX")]
        # A user folder whose own name ends in a route word is still one id.
        odd_id = "Work/move:7"
        fake_driver.messages[odd_id] = original.model_copy(update={"provider_message_id": odd_id})
        flagged = client.post(
            f"/api/mail/mailbox_a/messages/{quote(odd_id, safe='')}/flags", headers=headers, json={"flags": {"read": True}}
        )
        assert flagged.status_code == 200, flagged.text
        assert fake_driver.get_flags("mailbox_a", odd_id)["read"] is True

"""Wave 2 role gates (automailic/api/visibility.py, automailic/api/config_authority.py).

* Every mutating config route that changes the workspace's shared setup — tools, MCP servers,
  the model provider, embeddings, branding, backups, aggregate alert rules — needs a
  **workspace manager** (org_admin or the workspace owner; one rule,
  ``automailic.visibility.is_workspace_manager``). App tokens never qualify; the trusted host
  (no session) is unchanged.
* Mailbox setup needs authority over the mailbox it would configure; a secure input needs the
  right to act on the conversation that raised it plus, by what it stores, mailbox authority
  (a mailbox credential) or a workspace manager (a tool / MCP / model-provider secret).
* A tenant-level (``__system__``) chat is acted on only by the person it belongs to (an
  org_admin still reads it); an unstamped one only by a workspace manager; a bridge app in its
  owner's own chat and a task token in its delegated conversation keep working.
"""

from __future__ import annotations

import asyncio
import base64
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from automailic.api import ApiSettings, create_app
from automailic.setup.models import MailboxConfigurationRequest, SecureFieldSpec, ToolRegistrationManifest

from tests.test_conversation_visibility import (
    ADMIN,
    CHAT_A,
    CHAT_B,
    CHAT_LEGACY,
    MAILBOX_A,
    MAILBOX_B,
    SYSTEM,
    TENANT,
    TRUSTED,
    USER_A,
    USER_B,
    USER_C,
    _as,
    _login,
    _seed,
)

MANAGER_DETAIL = "only an admin or the workspace owner can change this"
SERVER = {"id": "cms", "name": "CMS", "transport": "http", "url": "http://127.0.0.1:9/mcp"}

# Every gated route with a body that passes request validation (so a 403 is the gate's).
WORKSPACE_ROUTES: list[tuple[str, str, dict | None]] = [
    ("POST", "/api/aggregate-rules", {"name": "Backlog", "category": "approval", "threshold": 5}),
    ("DELETE", "/api/aggregate-rules/agg_missing", None),
    ("POST", "/api/config/branding", {"app_name": "Castle & Compass"}),
    ("POST", "/api/config/agent-runtime", {"enabled": False}),
    ("POST", "/api/setup/agent-runtime", {"enabled": False}),
    ("POST", "/api/config/embedding", {"enabled": False}),
    ("POST", "/api/config/embedding/secret", {"value": "not-a-real-key"}),
    # Disabled first, so the secret and check routes never call out to a real endpoint.
    ("POST", "/api/config/decision", {"enabled": False}),
    ("POST", "/api/config/decision/secret", {"value": "not-a-real-key"}),
    ("POST", "/api/config/decision/check", None),
    ("POST", "/api/backups/import", {"request_id": "missing", "file_base64": "", "passphrase": "x"}),
    ("POST", "/api/backups/export", {"passphrase": "correct horse battery staple"}),
    ("POST", "/api/backups/export", {"passphrase": "correct horse battery staple", "scope": "migration", "handoff": True}),
    ("POST", "/api/backups/handoff/resume", None),
    ("POST", "/api/tools/register", {"manifest": {"type": "mcp_server", "server": SERVER}}),
    ("POST", "/api/mcp/servers", {"server": SERVER}),
    ("DELETE", "/api/mcp/servers/cms", None),
    ("POST", "/api/mcp/import", {"config": {"mcpServers": {}}}),
    ("DELETE", "/api/tools/missing_tool", None),
    ("POST", "/api/tools/email.reply/enable", {"scope_id": "conv_a"}),
    ("POST", "/api/tools/email.reply/disable", {"scope_id": "conv_a"}),
]


def _call(client: TestClient, method: str, path: str, body: dict | None, headers: dict[str, str]):
    return client.request(method, path, headers=headers, **({"json": body} if body is not None else {}))


def _app_token(runtime, user_id: str) -> str:
    _app, token = asyncio.run(runtime.bridge.apps.register(TENANT, name=f"cc-{user_id}", created_by=user_id))
    return token


# --------------------------------------------------------------------------- (b) workspace gates


def test_non_managers_are_refused_on_every_workspace_route(tmp_path) -> None:
    runtime = _seed(tmp_path)
    tokens = {user: _login(runtime, user) for user in (USER_A, USER_B, USER_C)}
    with TestClient(create_app(runtime, ApiSettings(docs_enabled=False))) as client:
        for user, token in tokens.items():
            for method, path, body in WORKSPACE_ROUTES:
                refused = _call(client, method, path, body, _as(token))
                assert refused.status_code == 403, (user, method, path, refused.status_code, refused.text)
                assert refused.json()["detail"] == MANAGER_DETAIL, (method, path)
        # An org_admin's app token never qualifies either.
        app_admin = _as(_app_token(runtime, ADMIN))
        for method, path, body in WORKSPACE_ROUTES:
            assert _call(client, method, path, body, app_admin).status_code == 403, (method, path)
    # Nothing the refused calls asked for happened.
    assert asyncio.run(runtime.persistence.get_config(TENANT, "mcp.server.cms")) is None
    branding = asyncio.run(runtime.persistence.get_config(TENANT, "config.branding"))
    assert not branding or branding.get("app_name") != "Castle & Compass"


@pytest.mark.parametrize("who", ["admin", "trusted", "owner"])
def test_managers_and_the_trusted_host_keep_working(tmp_path, who: str) -> None:
    # "owner": the workspace owner (system mailbox owner) without org_admin.
    runtime = _seed(tmp_path, system_owner=USER_C if who == "owner" else ADMIN)
    headers = {"admin": lambda: _as(_login(runtime, ADMIN)), "owner": lambda: _as(_login(runtime, USER_C)), "trusted": lambda: TRUSTED}[who]()
    # (Past the gate a route may still refuse the placeholder body — e.g. an unknown backup
    # request — so server errors come back as responses here; only a 403 would be the gate.)
    with TestClient(create_app(runtime, ApiSettings(docs_enabled=False)), raise_server_exceptions=False) as client:
        for method, path, body in WORKSPACE_ROUTES:
            response = _call(client, method, path, body, headers)
            assert response.status_code != 403, (who, method, path, response.text)
        branding = client.post("/api/config/branding", headers=headers, json={"app_name": "Castle & Compass"})
        assert branding.status_code == 200 and branding.json()["branding"]["app_name"] == "Castle & Compass"


def test_mailbox_setup_needs_authority_over_the_mailbox(tmp_path) -> None:
    runtime = _seed(tmp_path)
    tokens = {user: _login(runtime, user) for user in (USER_A, USER_B, USER_C, ADMIN)}
    body = lambda mailbox: {"mailbox_id": mailbox, "provider": "fake", "driver_config": {"mailbox_id": mailbox}}  # noqa: E731
    with TestClient(create_app(runtime, ApiSettings(docs_enabled=False))) as client:
        for path in ("/api/config/mailboxes/{m}", "/api/setup/mailboxes/{m}"):
            refused = client.post(path.format(m=MAILBOX_A), headers=_as(tokens[USER_B]), json=body(MAILBOX_A))
            assert refused.status_code == 403 and "owner" in refused.json()["detail"], refused.text
            # The system (or an unknown) id resolves to a real mailbox — never C's own: refused.
            assert client.post(path.format(m=SYSTEM), headers=_as(tokens[USER_C]), json=body(SYSTEM)).status_code == 403
        assert client.post(f"/api/config/mailboxes/{MAILBOX_A}", headers=_as(tokens[USER_A]), json=body(MAILBOX_A)).status_code == 200
        assert client.post(f"/api/config/mailboxes/{MAILBOX_B}", headers=_as(tokens[ADMIN]), json=body(MAILBOX_B)).status_code == 200
        assert client.post(f"/api/setup/mailboxes/{MAILBOX_B}", headers=TRUSTED, json=body(MAILBOX_B)).status_code == 200


def test_secure_inputs_follow_what_they_store_and_where_they_were_asked(tmp_path) -> None:
    runtime = _seed(tmp_path)
    setup = runtime.setup_service
    tokens = {user: _login(runtime, user) for user in (USER_A, USER_B, ADMIN)}
    # A workspace-level secret: an MCP server's API key.
    registered = asyncio.run(
        setup.register_tool_manifest(
            TENANT,
            ToolRegistrationManifest.model_validate(
                {
                    "type": "mcp_server",
                    "server": {
                        **SERVER,
                        "headers": {"X-Api-Key": {"secure_field": {"name": "api_key", "description": "CMS API key"}}},
                    },
                }
            ),
            actor="test",
        )
    )
    (tool_secret,) = registered["pending_secure_inputs"]
    # A mailbox credential, asked for in A's own chat.
    asyncio.run(
        setup.configure_mailbox(
            TENANT,
            MailboxConfigurationRequest(
                mailbox_id=MAILBOX_A,
                provider="fake",
                driver_config={"mailbox_id": MAILBOX_A, "email_address": "user_a@example.com"},
                credential_kind="password",
                credential_values={"username": "user_a@example.com"},
                secret_fields=[SecureFieldSpec(name="password", description="Mailbox password")],
            ),
            conversation_id=CHAT_A,
            actor="test",
        )
    )
    bundle = f"secure_input.bundle.mailbox.{MAILBOX_A}"
    (mailbox_secret,) = [r for r in asyncio.run(setup.list_secure_input_requests(TENANT)) if r.bundle_key == bundle]
    with TestClient(create_app(runtime, ApiSettings(docs_enabled=False))) as client:
        for path in ("/api/config/secure-input/{r}", "/api/setup/secure-input-requests/{r}"):
            url = path.format(r=tool_secret["request_id"])
            refused = client.post(url, headers=_as(tokens[USER_A]), json={"value": "k"})
            assert refused.status_code == 403 and refused.json()["detail"] == MANAGER_DETAIL
            url = path.format(r=mailbox_secret.id)
            assert client.post(url, headers=_as(tokens[USER_B]), json={"value": "pw"}).status_code == 403
            # The org_admin may manage A's mailbox but can't act in A's chat, where it was asked.
            refused = client.post(url, headers=_as(tokens[ADMIN]), json={"value": "pw"})
            assert refused.status_code == 403 and "belongs to" in refused.json()["detail"]
        bundle_url = f"/api/setup/secure-input-bundles/{bundle}"
        assert client.post(bundle_url, headers=_as(tokens[USER_B]), json={"values": {"password": "pw"}}).status_code == 403
        done = client.post(bundle_url, headers=_as(tokens[USER_A]), json={"values": {"password": "pw"}})
        assert done.status_code == 200 and done.json()["completed"] is True
        provided = client.post(f"/api/config/secure-input/{tool_secret['request_id']}", headers=_as(tokens[ADMIN]), json={"value": "k"})
        assert provided.status_code == 200, provided.text
        # Unknown ids still get the service's own answer; the trusted host is unchanged.
        assert client.post("/api/config/secure-input/nope", headers=_as(tokens[USER_A]), json={"value": "k"}).status_code == 404
    registered = asyncio.run(
        setup.register_tool_manifest(
            TENANT,
            ToolRegistrationManifest.model_validate(
                {
                    "type": "mcp_server",
                    "server": {
                        **SERVER,
                        "id": "crm",
                        "headers": {"X-Api-Key": {"secure_field": {"name": "api_key", "description": "CRM API key"}}},
                    },
                }
            ),
            actor="test",
        )
    )
    with TestClient(create_app(runtime, ApiSettings(docs_enabled=False))) as client:
        request_id = registered["pending_secure_inputs"][0]["request_id"]
        assert client.post(f"/api/config/secure-input/{request_id}", headers=TRUSTED, json={"value": "k"}).status_code == 200


# --------------------------------------------------------------------------- (c) acting in chats


def test_only_the_owner_acts_in_a_tenant_level_chat(tmp_path) -> None:
    runtime = _seed(tmp_path)
    admin, token_b = _as(_login(runtime, ADMIN)), _as(_login(runtime, USER_B))
    with TestClient(create_app(runtime, ApiSettings(docs_enabled=False))) as client:
        chat = lambda cid, headers: client.post(f"/api/conversations/{cid}/chat", headers=headers, json={"text": "hello"})  # noqa: E731
        # The org_admin reads B's chat …
        assert client.get(f"/api/conversations/{CHAT_B}", headers=admin).status_code == 200
        assert client.get(f"/api/conversations/{CHAT_B}/events", headers=admin).status_code == 200
        # … but can't post into it, change it, or decide its approvals.
        refused = chat(CHAT_B, admin)
        assert refused.status_code == 403 and refused.json()["detail"] == "only the person this chat belongs to can act in it"
        assert client.post(f"/api/conversations/{CHAT_B}/pause", headers=admin, json={}).status_code == 403
        # Its owner can; so can the trusted host.
        assert chat(CHAT_B, token_b).status_code == 200
        assert chat(CHAT_B, TRUSTED).status_code == 200
        # An unstamped chat (older data / the CLI): a workspace manager's.
        assert chat(CHAT_LEGACY, admin).status_code == 200


def test_unstamped_chats_are_for_workspace_managers_and_apps_act_as_their_owner(tmp_path) -> None:
    runtime = _seed(tmp_path, system_owner=USER_C)  # the workspace owner holds no org_admin
    owner, admin = _as(_login(runtime, USER_C)), _as(_login(runtime, ADMIN))
    app_b, app_c = _as(_app_token(runtime, USER_B)), _as(_app_token(runtime, USER_C))
    with TestClient(create_app(runtime, ApiSettings(docs_enabled=False))) as client:
        chat = lambda cid, headers: client.post(f"/api/conversations/{cid}/chat", headers=headers, json={"text": "hi"})  # noqa: E731
        assert chat(CHAT_LEGACY, owner).status_code == 200  # the workspace owner
        assert chat(CHAT_LEGACY, admin).status_code == 200  # an org_admin
        # Bridge apps act as their registering user in that user's own chats …
        posted = client.post(f"/api/bridge/conversations/{CHAT_B}/messages", headers=app_b, json={"text": "summary ready"})
        assert posted.status_code == 200, posted.text
        # … but never as a workspace manager, even the owner's app.
        refused = client.post(f"/api/bridge/conversations/{CHAT_LEGACY}/messages", headers=app_c, json={"text": "hi"})
        assert refused.status_code == 403

        # A task token acts on the one conversation delegated to it, whoever's app runs it.
        task = asyncio.run(runtime.bridge.tasks.create(TENANT, CHAT_A, title="Summarise", instructions="private"))

        async def worker_token() -> str:
            token, _key = await runtime.bridge.apps.mint_task_token(
                TENANT, conversation_id=CHAT_A, task_id=task.id, user_id=USER_B,
                mailbox_id=SYSTEM, app_id=None, ttl=timedelta(minutes=5),
            )
            return token

        worker = _as(asyncio.run(worker_token()))
        upload = {"filename": "summary.txt", "content_base64": base64.b64encode(b"done").decode()}
        assert client.post(f"/api/bridge/conversations/{CHAT_A}/files", headers=worker, json=upload).status_code == 200
        assert client.post(f"/api/bridge/conversations/{CHAT_B}/files", headers=worker, json=upload).status_code == 403

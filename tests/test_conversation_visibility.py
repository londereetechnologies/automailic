"""Domain 14 — per-caller conversation and mailbox visibility, end to end.

One tenant, four users: A and B each own a mailbox, the org_admin owns the system mailbox
(the operator), and C carries the grant paths (mailbox_admin role, shared-mailbox viewer).
User B must be refused (403) on every conversation route and every /api/mail read for A's
mail and A's system chat, and see only their own in listings, pending approvals, alerts,
the bridge and search; agents are confined the same way (search tools, a chat's mail tools,
drafts); the org_admin sees everything; a caller with no session — the trusted single-user
localhost posture — behaves exactly as before. Rule and status-code convention:
``automailic/visibility.py`` (the rule) and ``automailic/api/visibility.py`` (HTTP).
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from automailic.alerts import AlertSeverity, AlertSource, AudienceSpec
from automailic.api import ApiSettings, create_app
from automailic.api.visibility import OWNER_METADATA_KEY
from automailic.auth import AppSessionService
from automailic.authz import ROLE_ORG_ADMIN, mailbox_admin_role
from automailic.bootstrap import bootstrap_tenant, build_encrypting_persistence, build_runtime_services
from automailic.domain import (
    ArtifactRecord,
    AutomationMode,
    ConversationRecord,
    ConversationState,
    Mailbox,
    MailboxView,
    MessageRecord,
    Tenant,
    User,
)
from automailic.drivers.manager import PersistedMailboxDriverManager
from automailic.events import (
    ApprovalRequestedPayload,
    ConversationCreatedPayload,
    EventSource,
    EventType,
    create_event,
)
from automailic.persistence import SQLitePersistenceDriver, ensure_async_persistence
from automailic.bridge.tasks import BridgeError
from automailic.tool_framework import (
    ToolCategory,
    ToolDefinition,
    ToolExecutionContext,
    ToolInvocationStatus,
    ToolSource,
)

from tests.support_setup_runtime import FakeSetupDriver, make_raw_message

TENANT = "tenant_v"
ADMIN, USER_A, USER_B, USER_C = "user_admin", "user_a", "user_b", "user_c"
MAILBOX_A, MAILBOX_B, SYSTEM = "mailbox_a", "mailbox_b", "__system__"
CONV_A, CONV_B = "conv_a", "conv_b"
CHAT_A, CHAT_B, CHAT_LEGACY = "chat_a", "chat_b", "chat_legacy"
ALL_CONVERSATIONS = {CONV_A, CONV_B, CHAT_A, CHAT_B, CHAT_LEGACY}
TRUSTED = {"X-Tenant-Id": TENANT}
PROVIDER_MESSAGE = "provider-msg-1"
SHARED_MESSAGE_ID = "root@example.com"  # make_raw_message()'s Message-ID

# Every mailbox-content read under /api/mail/{mailbox_id}: (path, query params).
MAIL_READ_ROUTES: list[tuple[str, dict[str, str]]] = [
    ("/api/mail/{mailbox}/folders", {}),
    ("/api/mail/{mailbox}/messages", {}),
    ("/api/mail/{mailbox}/messages", {"q": "expenses"}),
    ("/api/mail/{mailbox}/messages/provider-msg-1", {}),
    ("/api/mail/{mailbox}/messages/provider-msg-1/body", {}),
    ("/api/mail/{mailbox}/messages/provider-msg-1/headers", {}),
    ("/api/mail/{mailbox}/messages/provider-msg-1/reply-recipients", {"all": "true"}),
    ("/api/mail/{mailbox}/messages/provider-msg-1/conversation", {}),
    ("/api/mail/{mailbox}/messages/provider-msg-1/attachments", {}),
    ("/api/mail/{mailbox}/messages/provider-msg-1/attachments/att-1", {"tenant": TENANT}),
    ("/api/mail/{mailbox}/image-proxy", {"url": "https://example.com/pixel.png", "tenant": TENANT}),
]

# Every conversation route that takes a conversation id: (method, path, json body).
CONVERSATION_ROUTES: list[tuple[str, str, dict | None]] = [
    ("GET", "/api/conversations/{cid}", None),
    ("GET", "/api/conversations/{cid}/messages", None),
    ("GET", "/api/conversations/{cid}/events", None),
    ("GET", "/api/conversations/{cid}/events/stream", None),
    ("GET", "/api/conversations/{cid}/files", None),
    ("GET", "/api/conversations/{cid}/files/content?ref=/workspace/report.txt", None),
    ("POST", "/api/conversations/{cid}/files", {"filename": "x.txt", "content_base64": "eA=="}),
    ("POST", "/api/conversations/{cid}/chat", {"text": "what did the CFO say?"}),
    ("POST", "/api/conversations/{cid}/start", {}),
    ("POST", "/api/conversations/{cid}/view", {}),
    ("POST", "/api/conversations/{cid}/approve", {"request_id": "req-{cid}"}),
    ("POST", "/api/conversations/{cid}/deny", {"request_id": "req-{cid}"}),
    ("POST", "/api/conversations/{cid}/pause", {}),
    ("POST", "/api/conversations/{cid}/resume", None),
    ("POST", "/api/conversations/{cid}/complete", {}),
    ("PATCH", "/api/conversations/{cid}/mode", {"mode": "manual"}),
    ("POST", "/api/conversations/{cid}/cancel", None),
    ("POST", "/api/conversations/{cid}/skills/builtin.claude_code/activate", None),
]
READ_ROUTES = [route for route in CONVERSATION_ROUTES if route[0] == "GET" and not route[1].endswith("/stream")]


def _read_routes(cid: str) -> list[tuple[str, str, dict | None]]:
    """The non-streaming reads; the file download only where the seeded file lives (conv_a)."""
    return [route for route in READ_ROUTES if cid == CONV_A or "/files/content" not in route[1]]


# --------------------------------------------------------------------------- fixtures


def _seed(tmp_path, *, system_owner: str = ADMIN):
    persistence = SQLitePersistenceDriver(tmp_path / "visibility.db")
    persistence.upsert_tenant(Tenant(id=TENANT, name="Visibility"))
    for user_id, roles in ((ADMIN, [ROLE_ORG_ADMIN]), (USER_A, []), (USER_B, []), (USER_C, [])):
        persistence.upsert_user(User(id=user_id, tenant_id=TENANT, email=f"{user_id}@example.com", roles=roles))
    drivers: dict[str, FakeSetupDriver] = {}
    for mailbox_id, user_id in ((MAILBOX_A, USER_A), (MAILBOX_B, USER_B)):
        address = f"{user_id}@example.com"
        persistence.set_config(
            TENANT,
            f"email.connection.{mailbox_id}",
            {
                "provider": "fake",
                "driver_config": {"mailbox_id": mailbox_id, "email_address": address},
                "credentials": {"kind": "password", "values": {"username": address, "password": "secret"}},
            },
        )
        persistence.upsert_mailbox(
            Mailbox(
                id=mailbox_id,
                tenant_id=TENANT,
                user_id=user_id,
                provider="fake",
                address=address,
                connection_config_ref=f"email.connection.{mailbox_id}",
            )
        )
        # Both mailboxes hold a copy of the same email (one Message-ID, like a CC).
        drivers[mailbox_id] = FakeSetupDriver()
        drivers[mailbox_id].messages[PROVIDER_MESSAGE] = make_raw_message()
        drivers[mailbox_id].attachment_bytes = {"att-1": f"{mailbox_id} attachment".encode()}
    persistence.upsert_mailbox(
        Mailbox(
            id=SYSTEM,
            tenant_id=TENANT,
            user_id=system_owner,
            provider="system",
            address="system@automailic.local",
            settings={"system_mailbox": True},
        )
    )
    persistence = build_encrypting_persistence(persistence)
    runtime = build_runtime_services(
        persistence,
        driver_manager=PersistedMailboxDriverManager(
            persistence,
            provider_builders={"fake": lambda mailbox, connection, credential_provider: drivers[mailbox.id]},
        ),
    )
    asyncio.run(bootstrap_tenant(runtime, TENANT))
    asyncio.run(_seed_conversations(runtime))
    _SEEDED_DRIVERS[id(runtime)] = drivers
    return runtime


_SEEDED_DRIVERS: dict[int, dict[str, FakeSetupDriver]] = {}


def _drivers(runtime) -> dict[str, FakeSetupDriver]:
    """The fake mail driver behind each seeded mailbox (to observe which one a tool used)."""
    return _SEEDED_DRIVERS[id(runtime)]


async def _seed_conversations(runtime) -> None:
    now = datetime.now(timezone.utc)
    specs = [
        (CONV_A, MAILBOX_A, "Quarterly numbers (A)", {"conversation_type": "email_thread"}),
        (CONV_B, MAILBOX_B, "Quarterly numbers (B)", {"conversation_type": "email_thread"}),
        (CHAT_A, SYSTEM, "A's chat", {"conversation_type": "general", OWNER_METADATA_KEY: USER_A}),
        (CHAT_B, SYSTEM, "B's chat", {"conversation_type": "general", OWNER_METADATA_KEY: USER_B}),
        # No owner stamp (older data / CLI / system-created): it belongs to the system mailbox's owner.
        (CHAT_LEGACY, SYSTEM, "Operator's older chat", {"conversation_type": "general"}),
    ]
    for offset, (cid, mailbox_id, subject, metadata) in enumerate(specs):
        await runtime.persistence.upsert_conversation(
            ConversationRecord(
                id=cid,
                tenant_id=TENANT,
                mailbox_id=mailbox_id,
                state=ConversationState.ACTIVE,
                automation_mode=AutomationMode.ASSISTED,
                root_message_id=f"root-{cid}",
                subject=subject,
                metadata=metadata,
                last_activity_at=now - timedelta(minutes=offset),
            )
        )
        await runtime.conversation_manager.append_event(
            TENANT,
            cid,
            create_event(
                cid,
                EventType.CONVERSATION_CREATED,
                EventSource(kind="system", identity="test"),
                ConversationCreatedPayload(
                    conversation_type=str(metadata["conversation_type"]),
                    initial_message_id=f"root-{cid}",
                    mailbox_id=mailbox_id,
                    automation_mode=AutomationMode.ASSISTED,
                ),
            ),
            dispatch_wake=False,
        )
    for cid in (CONV_A, CONV_B, CHAT_A):
        await runtime.conversation_manager.append_event(
            TENANT,
            cid,
            create_event(
                cid,
                EventType.APPROVAL_REQUESTED,
                EventSource(kind="agent", identity="run-test"),
                ApprovalRequestedPayload(
                    request_id=f"req-{cid}", action_type="tool_call", description=f"send from {cid}", urgency="normal"
                ),
            ),
            dispatch_wake=False,
        )
    # conv_a is the canonical thread of the email both mailboxes hold (found by Message-ID).
    for cid, mailbox_id, message_id in ((CONV_A, MAILBOX_A, SHARED_MESSAGE_ID), (CONV_B, MAILBOX_B, "msg-conv_b@example.com")):
        await runtime.persistence.upsert_message(
            MessageRecord(
                tenant_id=TENANT,
                message_id=message_id,
                conversation_id=cid,
                mailbox_id=mailbox_id,
                subject=f"Quarterly numbers ({cid})",
                from_address="cfo@example.com",
                to=[f"{mailbox_id}@example.com"],
                snippet=f"confidential figures for {cid}",
            )
        )
    await runtime.vfs.write(
        TENANT, CONV_A, "/workspace/report.txt", b"A's confidential report", mime_type="text/plain", filename="report.txt"
    )


def _login(runtime, user_id: str) -> str:
    """A session exactly as ``/api/auth/oauth/*`` mints it: bound to the user's own mailboxes."""

    async def mint() -> str:
        persistence = ensure_async_persistence(runtime.persistence)
        mailbox_ids = [mailbox.id for mailbox in await persistence.list_mailboxes(TENANT, user_id=user_id)]
        token, _record = await AppSessionService(persistence).mint(
            tenant_id=TENANT,
            user_id=user_id,
            email=f"{user_id}@example.com",
            mailbox_ids=mailbox_ids,
            auth_source="microsoft",
        )
        return token

    return asyncio.run(mint())


def _as(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _call(client: TestClient, method: str, path: str, body: dict | None, headers: dict[str, str]):
    kwargs = {"json": body} if body is not None else {}
    return client.request(method, path, headers=headers, **kwargs)


def _route(path: str, body: dict | None, cid: str) -> tuple[str, dict | None]:
    resolved_body = None if body is None else {k: (v.format(cid=cid) if isinstance(v, str) else v) for k, v in body.items()}
    return path.format(cid=cid), resolved_body


def _listed(response) -> set[str]:
    assert response.status_code == 200, response.text
    return {row["conversation_id"] for row in response.json()["conversations"]}


def _pending(response) -> set[str]:
    assert response.status_code == 200, response.text
    return {row["conversation"]["conversation_id"] for row in response.json()["pending_approvals"]}


def _snapshot(runtime, cid: str) -> tuple[int, str, str, int]:
    async def read() -> tuple[int, str, str, int]:
        conversation = await runtime.persistence.get_conversation(TENANT, cid)
        events = await runtime.conversation_manager.get_events(TENANT, cid)
        files = await runtime.vfs.list_dir(TENANT, cid, "/workspace")
        return len(events), str(conversation.state), str(conversation.automation_mode), len(files)

    return asyncio.run(read())


# --------------------------------------------------------------------------- user B vs user A


@pytest.mark.parametrize("target", [CONV_A, CHAT_A])
def test_user_b_is_refused_on_every_conversation_route(tmp_path, target: str) -> None:
    """A's mail thread and A's system chat: every route 403s for B, and nothing changes."""
    runtime = _seed(tmp_path)
    token_b = _login(runtime, USER_B)
    before = _snapshot(runtime, target)
    with TestClient(create_app(runtime, ApiSettings(docs_enabled=False))) as client:
        for method, template, body in CONVERSATION_ROUTES:
            path, resolved_body = _route(template, body, target)
            response = _call(client, method, path, resolved_body, _as(token_b))
            assert response.status_code == 403, (method, path, response.status_code, response.text)
            assert "accessible" in response.json()["detail"]
    assert _snapshot(runtime, target) == before, "a refused call must not touch the conversation"


def test_user_a_keeps_full_access_to_their_own_conversations(tmp_path) -> None:
    """Positive control: the owner's reads succeed, with their content; own mutations work."""
    runtime = _seed(tmp_path)
    token_a = _login(runtime, USER_A)
    with TestClient(create_app(runtime, ApiSettings(docs_enabled=False))) as client:
        for target in (CONV_A, CHAT_A):
            for method, template, body in _read_routes(target):
                path, resolved_body = _route(template, body, target)
                response = _call(client, method, path, resolved_body, _as(token_a))
                assert response.status_code == 200, (path, response.text)
        messages = client.get(f"/api/conversations/{CONV_A}/messages", headers=_as(token_a)).json()["messages"]
        assert [m["snippet"] for m in messages] == ["confidential figures for conv_a"]
        download = client.get(f"/api/conversations/{CONV_A}/files/content?ref=/workspace/report.txt", headers=_as(token_a))
        assert download.content == b"A's confidential report"
        mode = client.patch(f"/api/conversations/{CONV_A}/mode", headers=_as(token_a), json={"mode": "manual"})
        assert mode.status_code == 200 and mode.json()["automation_mode"] == "manual"
        upload = client.post(
            f"/api/conversations/{CHAT_A}/files", headers=_as(token_a), json={"filename": "notes.txt", "content_base64": "eA=="}
        )
        assert upload.status_code == 200, upload.text


def test_listing_shows_each_user_only_their_own_conversations(tmp_path) -> None:
    runtime = _seed(tmp_path)
    token_a, token_b = _login(runtime, USER_A), _login(runtime, USER_B)
    with TestClient(create_app(runtime, ApiSettings(docs_enabled=False))) as client:
        assert _listed(client.get("/api/conversations", headers=_as(token_b))) == {CONV_B, CHAT_B}
        assert _listed(client.get("/api/conversations", headers=_as(token_a))) == {CONV_A, CHAT_A}
        b = _as(token_b)
        assert _listed(client.get("/api/conversations", params={"kind": "mail"}, headers=b)) == {CONV_B}
        assert _listed(client.get("/api/conversations", params={"kind": "chat"}, headers=b)) == {CHAT_B}
        assert _listed(client.get("/api/conversations", params={"mailbox_id": MAILBOX_A}, headers=b)) == set()
        assert _listed(client.get("/api/conversations", params={"search": "Quarterly"}, headers=b)) == {CONV_B}
        assert _listed(client.get("/api/conversations", params={"pending_approvals": "true"}, headers=b)) == {CONV_B}
        since = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
        assert _listed(client.get("/api/conversations", params={"since": since}, headers=b)) == {CONV_B, CHAT_B}

        # Paging filters before it pages: full pages of visible rows, cursors on visible rows.
        seen: list[str] = []
        cursor = None
        for _ in range(4):
            params = {"limit": 1, **({"cursor": cursor} if cursor else {})}
            page = client.get("/api/conversations", params=params, headers=b).json()
            seen += [row["conversation_id"] for row in page["conversations"]]
            if page["conversations"]:
                assert page["next_cursor"] == page["conversations"][-1]["cursor"]
            cursor = page["next_cursor"]
            if cursor is None:
                break
        assert sorted(seen) == sorted([CONV_B, CHAT_B])


def test_pending_approvals_are_filtered_to_the_caller(tmp_path) -> None:
    runtime = _seed(tmp_path)
    tokens = {user: _login(runtime, user) for user in (USER_A, USER_B, ADMIN)}
    with TestClient(create_app(runtime, ApiSettings(docs_enabled=False))) as client:
        pending = lambda user: _pending(client.get("/api/conversations/pending-approvals", headers=_as(tokens[user])))  # noqa: E731
        assert pending(USER_B) == {CONV_B}
        assert pending(USER_A) == {CONV_A, CHAT_A}
        assert pending(ADMIN) == {CONV_A, CONV_B, CHAT_A}


def test_a_chat_created_through_the_api_belongs_to_its_creator(tmp_path) -> None:
    runtime = _seed(tmp_path)
    tokens = {user: _login(runtime, user) for user in (USER_A, USER_B, ADMIN)}
    with TestClient(create_app(runtime, ApiSettings(docs_enabled=False))) as client:
        created = client.post(
            "/api/conversations", headers=_as(tokens[USER_A]), json={"subject": "New chat", "mailbox_id": SYSTEM}
        )
        assert created.status_code == 200, created.text
        chat_id = created.json()["conversation"]["conversation_id"]
        stored = asyncio.run(runtime.persistence.get_conversation(TENANT, chat_id))
        assert stored.metadata[OWNER_METADATA_KEY] == USER_A
        assert client.get(f"/api/conversations/{chat_id}", headers=_as(tokens[USER_B])).status_code == 403
        assert chat_id not in _listed(client.get("/api/conversations", headers=_as(tokens[USER_B])))
        assert client.get(f"/api/conversations/{chat_id}", headers=_as(tokens[USER_A])).status_code == 200
        assert client.get(f"/api/conversations/{chat_id}", headers=_as(tokens[ADMIN])).status_code == 200
        # Creating on someone else's mailbox stays refused (the pre-existing binding check).
        foreign = client.post("/api/conversations", headers=_as(tokens[USER_B]), json={"mailbox_id": MAILBOX_A})
        assert foreign.status_code == 403


# --------------------------------------------------------------------------- org_admin


def test_org_admin_sees_every_conversation_in_the_tenant(tmp_path) -> None:
    runtime = _seed(tmp_path)
    token = _login(runtime, ADMIN)  # bound only to the system mailbox it owns
    with TestClient(create_app(runtime, ApiSettings(docs_enabled=False))) as client:
        assert _listed(client.get("/api/conversations", headers=_as(token))) == ALL_CONVERSATIONS
        for target in ALL_CONVERSATIONS:
            for suffix in ("", "/events", "/messages", "/files"):
                response = client.get(f"/api/conversations/{target}{suffix}", headers=_as(token))
                assert response.status_code == 200, (target, suffix, response.text)
        download = client.get(f"/api/conversations/{CONV_A}/files/content?ref=/workspace/report.txt", headers=_as(token))
        assert download.status_code == 200


def test_org_admin_reads_everything_but_acts_only_where_its_session_is_bound(tmp_path) -> None:
    """Visibility is read access; acting as a mailbox keeps the session-to-mailbox binding."""
    runtime = _seed(tmp_path)
    token = _login(runtime, ADMIN)
    with TestClient(create_app(runtime, ApiSettings(docs_enabled=False))) as client:
        refused = client.patch(f"/api/conversations/{CONV_A}/mode", headers=_as(token), json={"mode": "manual"})
        assert refused.status_code == 403
        assert "mailbox" in refused.json()["detail"]
        # Wave 2 (ConversationVisibility._require_chat_actor, automailic/api/visibility.py): a
        # tenant-level chat is acted on only by the person it belongs to — the admin reads B's
        # chat but can't post into it (its agent uses B's own sign-ins) …
        refused = client.patch(f"/api/conversations/{CHAT_B}/mode", headers=_as(token), json={"mode": "manual"})
        assert refused.status_code == 403 and "belongs to" in refused.json()["detail"]
        assert client.get(f"/api/conversations/{CHAT_B}", headers=_as(token)).status_code == 200
        # … while an unstamped one (older data, the CLI) is a workspace manager's to act on.
        allowed = client.patch(f"/api/conversations/{CHAT_LEGACY}/mode", headers=_as(token), json={"mode": "manual"})
        assert allowed.status_code == 200, allowed.text


# --------------------------------------------------------------------------- grants


def test_mailbox_admin_role_and_shared_viewer_grant_read_access(tmp_path) -> None:
    runtime = _seed(tmp_path)

    async def grant() -> None:
        user = await runtime.persistence.get_user(TENANT, USER_C)
        await runtime.persistence.upsert_user(user.model_copy(update={"roles": [mailbox_admin_role(MAILBOX_A)]}))

    asyncio.run(grant())
    token_c = _login(runtime, USER_C)  # owns nothing: the session is bound to no mailbox
    with TestClient(create_app(runtime, ApiSettings(docs_enabled=False))) as client:
        assert _listed(client.get("/api/conversations", headers=_as(token_c))) == {CONV_A}
        # Shared-mailbox viewer grant, registered through the org API (trusted operator host).
        shared = client.post(
            "/api/org/shared-mailboxes",
            headers={**TRUSTED, "X-Actor-Roles": ROLE_ORG_ADMIN},
            json={"mailbox_id": MAILBOX_B, "address": f"{USER_B}@example.com", "viewer_user_ids": [USER_C]},
        )
        assert shared.status_code == 200, shared.text
        assert _listed(client.get("/api/conversations", headers=_as(token_c))) == {CONV_A, CONV_B}
        assert _pending(client.get("/api/conversations/pending-approvals", headers=_as(token_c))) == {CONV_A, CONV_B}
        assert client.get(f"/api/conversations/{CONV_B}/messages", headers=_as(token_c)).status_code == 200
        # Grants are read access: acting still needs the session to be bound to the mailbox.
        acted = client.post(f"/api/conversations/{CONV_A}/chat", headers=_as(token_c), json={"text": "hi"})
        assert acted.status_code == 403
        # Tenant-level chats stay owner-only.
        assert client.get(f"/api/conversations/{CHAT_A}", headers=_as(token_c)).status_code == 403


def test_a_fanout_mailbox_view_makes_the_thread_visible_to_that_mailbox(tmp_path) -> None:
    runtime = _seed(tmp_path)
    token_b = _login(runtime, USER_B)
    asyncio.run(
        runtime.persistence.upsert_mailbox_view(MailboxView(tenant_id=TENANT, conversation_id=CONV_A, mailbox_id=MAILBOX_B))
    )
    with TestClient(create_app(runtime, ApiSettings(docs_enabled=False))) as client:
        assert CONV_A in _listed(client.get("/api/conversations", headers=_as(token_b)))
        assert client.get(f"/api/conversations/{CONV_A}", headers=_as(token_b)).status_code == 200
        assert client.get(f"/api/conversations/{CONV_A}/events", headers=_as(token_b)).status_code == 200
        acted = client.post(f"/api/conversations/{CONV_A}/chat", headers=_as(token_b), json={"text": "hi"})
        assert acted.status_code == 403  # origin mailbox is A's: B's session isn't bound to it


def test_unstamped_system_chats_belong_to_the_system_mailbox_owner(tmp_path) -> None:
    runtime = _seed(tmp_path, system_owner=USER_C)  # an operator without org_admin
    token_a, token_c = _login(runtime, USER_A), _login(runtime, USER_C)
    with TestClient(create_app(runtime, ApiSettings(docs_enabled=False))) as client:
        assert client.get(f"/api/conversations/{CHAT_LEGACY}", headers=_as(token_c)).status_code == 200
        assert client.get(f"/api/conversations/{CHAT_LEGACY}", headers=_as(token_a)).status_code == 403
        assert CHAT_LEGACY not in _listed(client.get("/api/conversations", headers=_as(token_a)))


# --------------------------------------------------------------------------- app tokens


def test_app_tokens_see_their_owners_conversations_without_org_admin_reach(tmp_path) -> None:
    runtime = _seed(tmp_path)

    def register(user_id: str) -> str:
        _app, token = asyncio.run(runtime.bridge.apps.register(TENANT, name=f"cc-{user_id}", created_by=user_id))
        return token

    token_b, token_admin = register(USER_B), register(ADMIN)
    client = TestClient(create_app(runtime, ApiSettings(docs_enabled=False)))
    status = lambda token, cid: client.get(f"/api/conversations/{cid}", headers=_as(token)).status_code  # noqa: E731
    assert status(token_b, CONV_B) == 200 and status(token_b, CHAT_B) == 200
    assert status(token_b, CONV_A) == 403 and status(token_b, CHAT_A) == 403
    # An org_admin's app acts as that user over its own mailboxes only — never tenant-wide.
    assert status(token_admin, CONV_A) == 403
    assert status(token_admin, CHAT_LEGACY) == 200  # the operator owns unstamped system chats


# --------------------------------------------------------------------------- mail routes


def _mail_path(template: str, mailbox: str) -> str:
    return template.format(mailbox=mailbox)


def test_user_b_cannot_read_user_a_mailbox(tmp_path) -> None:
    runtime = _seed(tmp_path)
    token_b = _login(runtime, USER_B)
    with TestClient(create_app(runtime, ApiSettings(docs_enabled=False))) as client:
        for template, params in MAIL_READ_ROUTES:
            response = client.get(_mail_path(template, MAILBOX_A), params=params, headers=_as(token_b))
            assert response.status_code == 403, (template, response.status_code, response.text)
            assert "mailbox is not accessible" in response.json()["detail"]
        assert b"mailbox_a attachment" not in client.get(
            _mail_path("/api/mail/{mailbox}/messages/provider-msg-1/attachments/att-1", MAILBOX_A), headers=_as(token_b)
        ).content


def test_mailbox_owner_reads_their_mail_and_foreign_threads_are_not_attached(tmp_path) -> None:
    """A reads mailbox_a. B reads their own copy of the same email, but the canonical thread
    found by its Message-ID is A's conversation, so B gets no conversation summary for it,
    until a fan-out view puts that thread in B's mailbox."""
    runtime = _seed(tmp_path)
    token_a, token_b = _login(runtime, USER_A), _login(runtime, USER_B)
    with TestClient(create_app(runtime, ApiSettings(docs_enabled=False))) as client:
        for template, params in MAIL_READ_ROUTES:
            if "image-proxy" in template:
                continue  # its success path fetches a remote URL
            response = client.get(_mail_path(template, MAILBOX_A), params=params, headers=_as(token_a))
            assert response.status_code == 200, (template, response.text)
        attachment = client.get(_mail_path("/api/mail/{mailbox}/messages/provider-msg-1/attachments/att-1", MAILBOX_A), headers=_as(token_a))
        assert attachment.content == b"mailbox_a attachment"

        detail = lambda token, mailbox: client.get(f"/api/mail/{mailbox}/messages/provider-msg-1", headers=_as(token)).json()  # noqa: E731
        assert detail(token_a, MAILBOX_A)["conversation"]["conversation_id"] == CONV_A
        assert detail(token_b, MAILBOX_B)["message"]["provider_message_id"] == PROVIDER_MESSAGE
        assert detail(token_b, MAILBOX_B)["conversation"] is None
        thread = client.get(f"/api/mail/{MAILBOX_B}/messages/provider-msg-1/conversation", headers=_as(token_b))
        assert thread.json() == {"conversation": None}
        rows = client.get(f"/api/mail/{MAILBOX_B}/messages", headers=_as(token_b)).json()["messages"]
        assert [row["conversation"] for row in rows] == [None]

        asyncio.run(
            runtime.persistence.upsert_mailbox_view(
                MailboxView(tenant_id=TENANT, conversation_id=CONV_A, mailbox_id=MAILBOX_B)
            )
        )
        assert detail(token_b, MAILBOX_B)["conversation"]["conversation_id"] == CONV_A


def test_mailbox_directory_lists_only_visible_mailboxes(tmp_path) -> None:
    runtime = _seed(tmp_path)
    tokens = {user: _login(runtime, user) for user in (USER_B, ADMIN)}
    with TestClient(create_app(runtime, ApiSettings(docs_enabled=False))) as client:
        listed = lambda headers: {m["mailbox_id"] for m in client.get("/api/mail/mailboxes", headers=headers).json()["mailboxes"]}  # noqa: E731
        assert listed(_as(tokens[USER_B])) == {MAILBOX_B, SYSTEM}
        assert listed(_as(tokens[ADMIN])) == {MAILBOX_A, MAILBOX_B, SYSTEM}
        assert listed(TRUSTED) == {MAILBOX_A, MAILBOX_B, SYSTEM}
        # org_admin reads every mailbox.
        folders = client.get(f"/api/mail/{MAILBOX_A}/folders", headers=_as(tokens[ADMIN]))
        assert folders.status_code == 200, folders.text


def test_folders_are_managed_only_in_mailboxes_the_caller_can_reach(tmp_path) -> None:
    """Creating, renaming and deleting folders changes a mailbox: another user's session is
    refused before any driver call; the owner's goes through."""
    runtime = _seed(tmp_path)
    tokens = {user: _login(runtime, user) for user in (USER_A, USER_B)}
    with TestClient(create_app(runtime, ApiSettings(docs_enabled=False))) as client:
        intruder = _as(tokens[USER_B])
        assert client.post(f"/api/mail/{MAILBOX_A}/folders", json={"name": "Loot"}, headers=intruder).status_code == 403
        assert client.patch(f"/api/mail/{MAILBOX_A}/folders/Archive", json={"name": "X"}, headers=intruder).status_code == 403
        assert client.delete(f"/api/mail/{MAILBOX_A}/folders/Archive", headers=intruder).status_code == 403
        assert _drivers(runtime)[MAILBOX_A].created_folders == []

        created = client.post(f"/api/mail/{MAILBOX_A}/folders", json={"name": "Receipts"}, headers=_as(tokens[USER_A]))
        assert created.status_code == 200, created.text
        assert _drivers(runtime)[MAILBOX_A].created_folders == ["Receipts"]


# --------------------------------------------------------------------------- mailbox connection authority


def test_only_owner_mailbox_admin_or_org_admin_manage_a_mailbox_connection(tmp_path) -> None:
    """SSO callback + confirm-connection: live authority over the mailbox the setup service
    will touch (checked at call time, not via the sign-in binding); the chat to wake must be
    the caller's; the trusted host is unchanged."""
    runtime = _seed(tmp_path)
    tokens = {user: _login(runtime, user) for user in (USER_A, USER_B, USER_C, ADMIN)}
    app = create_app(runtime, ApiSettings(docs_enabled=False))
    restarted: list[str] = []

    async def fake_restart(tenant_id: str, mailbox_id: str) -> bool:  # no real mail-watch in tests
        restarted.append(mailbox_id)
        return True

    app.state.mail_watch_supervisor.restart_mailbox = fake_restart  # type: ignore[method-assign]
    with TestClient(app) as client:

        def sso(user: str | None, mailbox: str, **extra):
            headers = _as(tokens[user]) if user else TRUSTED
            return client.post(f"/api/mail/{mailbox}/sso-callback", headers=headers, json={"access_token": "t", **extra})

        def confirm(user: str | None, mailbox: str, **extra):
            headers = _as(tokens[user]) if user else TRUSTED
            return client.post(f"/api/mail/{mailbox}/confirm-connection", headers=headers, json=extra)

        for call in (sso, confirm):
            refused = call(USER_B, MAILBOX_A)
            assert refused.status_code == 403, (call.__name__, refused.text)
            assert "owner" in refused.json()["detail"]
            # The system (or an unknown) id resolves to a real mailbox — never C's: refused.
            assert call(USER_C, SYSTEM).status_code == 403
            assert call(USER_C, "no-such-mailbox").status_code == 403
            assert call(USER_A, MAILBOX_A).status_code == 200  # the owner
            assert call(ADMIN, MAILBOX_B).status_code == 200  # org_admin
            assert call(None, MAILBOX_A).status_code == 200  # trusted host: unchanged
            # Waking another user's chat is refused even on your own mailbox.
            assert call(USER_B, MAILBOX_B, conversation_id=CHAT_A).status_code == 403

        async def grant() -> None:
            user = await runtime.persistence.get_user(TENANT, USER_C)
            await runtime.persistence.upsert_user(user.model_copy(update={"roles": [mailbox_admin_role(MAILBOX_A)]}))

        asyncio.run(grant())  # read live: no re-login needed
        assert sso(USER_C, MAILBOX_A).status_code == 200
        assert sso(USER_C, MAILBOX_B).status_code == 403


def test_alert_claim_records_the_signed_in_user(tmp_path) -> None:
    runtime = _seed(tmp_path)
    token_b = _login(runtime, USER_B)
    app = create_app(runtime, ApiSettings(docs_enabled=False))
    alert_b = _raise_alert(app, dedup_key="b-alert", conversation_id=CONV_B, title="B's alert")
    alert_a = _raise_alert(app, dedup_key="a-alert", conversation_id=CONV_A, title="A's alert")
    with TestClient(app) as client:
        claimed = client.post(f"/api/alerts/{alert_b.id}/claim", headers=_as(token_b), json={"user_id": ADMIN})
        assert claimed.status_code == 200 and claimed.json()["alert"]["claimed_by"] == USER_B
        trusted = client.post(f"/api/alerts/{alert_a.id}/claim", headers=TRUSTED, json={"user_id": USER_A})
        assert trusted.json()["alert"]["claimed_by"] == USER_A  # trusted host: the body still names the claimer


# --------------------------------------------------------------------------- tool layer (agents)


def _tool_ctx(runtime, conversation_id: str, tool_name: str = "search.query") -> ToolExecutionContext:
    return ToolExecutionContext(
        conversation_id=conversation_id,
        run_id="run-visibility",
        tenant_id=TENANT,
        tool_name=tool_name,
        persistence=runtime.persistence,
    )


def test_search_tools_only_reach_what_the_conversations_owner_may_see(tmp_path) -> None:
    """An agent's search.query / search.retrieve: a mail thread searches its own mailbox, a
    chat its owner's mailboxes (org_admin's: all), whatever mailbox_ids the model asks for."""
    runtime = _seed(tmp_path)
    service = runtime.search_service

    def searched(conversation_id: str, args: dict | None = None) -> set[str]:
        result = asyncio.run(service.query(args or {}, _tool_ctx(runtime, conversation_id)))
        return {row["mailbox_id"] for row in result["results"]}

    assert searched(CHAT_B) == {MAILBOX_B}
    assert searched(CHAT_B, {"mailbox_ids": [MAILBOX_A]}) == set()
    assert searched(CHAT_B, {"mailbox_ids": [MAILBOX_A, MAILBOX_B]}) == {MAILBOX_B}
    assert searched(CONV_A) == {MAILBOX_A}  # a mail thread: its own mailbox only
    assert searched(CHAT_LEGACY) == {MAILBOX_A, MAILBOX_B}  # the operator (org_admin)
    retrieved = asyncio.run(service.retrieve({}, _tool_ctx(runtime, CHAT_B, "search.retrieve")))
    assert {doc["mailbox_id"] for doc in retrieved["documents"]} == {MAILBOX_B}
    assert all("conv_a" not in doc["body"] for doc in retrieved["documents"])


def test_a_chats_mail_tools_resolve_to_the_chat_owners_own_mailbox(tmp_path) -> None:
    """On the system-mailbox (chat) surface, mail tools mean "the user's real mailbox": the
    chat owner's, never the tenant's default when that belongs to someone else."""
    runtime = _seed(tmp_path)
    drivers = _drivers(runtime)
    drivers[MAILBOX_A].list_folders = lambda mailbox_id: ["A-private"]  # type: ignore[method-assign]
    drivers[MAILBOX_B].list_folders = lambda mailbox_id: ["B-private"]  # type: ignore[method-assign]

    def folders(conversation_id: str):
        return asyncio.run(runtime.tool_registry.invoke_tool(conversation_id, "run-folders", "email.list_folders", {}))

    assert folders(CHAT_B).result.data["folders"] == ["B-private"]
    assert folders(CHAT_A).result.data["folders"] == ["A-private"]
    asyncio.run(
        runtime.persistence.upsert_conversation(
            ConversationRecord(
                id="chat_c",
                tenant_id=TENANT,
                mailbox_id=SYSTEM,
                state=ConversationState.ACTIVE,
                root_message_id="root-chat_c",
                subject="C's chat",
                metadata={"conversation_type": "general", OWNER_METADATA_KEY: USER_C},
            )
        )
    )
    no_mailbox = folders("chat_c")  # C owns no mailbox: refused, not handed someone else's
    assert no_mailbox.result is not None and not no_mailbox.result.success
    assert "none of your mailboxes" in (no_mailbox.result.message or "")


def test_draft_tools_refuse_another_users_draft(tmp_path) -> None:
    runtime = _seed(tmp_path)
    draft = asyncio.run(
        runtime.persistence.create_artifact(
            ArtifactRecord(
                id="draft_a",
                tenant_id=TENANT,
                conversation_id=CONV_A,
                type="email_draft",
                content={"to": ["cfo@example.com"], "subject": "A's confidential draft", "body": "numbers"},
                metadata={"mailbox_id": MAILBOX_A, "provider_draft_id": None, "kind": "standalone", "origin": "agent"},
            )
        )
    )

    def send(conversation_id: str):
        return asyncio.run(
            runtime.tool_registry.invoke_tool(conversation_id, "run-draft", "email.send_draft", {"draft_id": draft.id})
        )

    refused = send(CONV_B)  # B's own mail thread: scoped to mailbox_b
    assert refused.status == ToolInvocationStatus.FAILED, refused
    assert "not reachable" in (refused.result.message or "")
    assert "confidential" not in refused.model_dump_json()
    assert send(CONV_A).status == ToolInvocationStatus.PENDING_APPROVAL  # its own draft: reviewable


def test_replay_tools_refuse_conversations_the_chat_owner_cannot_see(tmp_path) -> None:
    """program.explain / changeset.practice / workflow.test read the conversation or message
    they are pointed at: from B's chat, A's thread (by id, or by one of its message ids) is
    refused before any replay runs; B's own thread is fine."""
    runtime = _seed(tmp_path)
    for skill in ("builtin.workflow_automation", "builtin.skill_authoring"):
        asyncio.run(runtime.setup_service.activate_skill(TENANT, CHAT_B, skill, actor="test"))

    def run(tool: str, args: dict):
        return asyncio.run(runtime.tool_registry.invoke_tool(CHAT_B, "run-replay", tool, args))

    refused = [
        run("program.explain", {"conversation_id": CONV_A}),
        run("program.explain", {"message_id": SHARED_MESSAGE_ID}),  # conv_a's message
        run("changeset.practice", {"change_set_id": "cs-unknown", "conversation_id": CONV_A}),
        run("workflow.test", {"change_set_id": "cs-unknown", "conversation_id": CONV_A}),
    ]
    for outcome in refused:
        assert outcome.status == ToolInvocationStatus.FAILED, outcome
        assert "not reachable" in (outcome.result.message or ""), outcome.result
    own = run("program.explain", {"conversation_id": CONV_B})
    assert "not reachable" not in (own.result.message or ""), own.result


def test_tools_in_a_users_chat_act_as_that_user(tmp_path) -> None:
    """ToolExecutionContext.actor_user_id (the config-authority identity) is the chat's owner,
    not the system mailbox's owner; an unstamped chat keeps the operator; a thread its owner."""
    runtime = _seed(tmp_path)
    asyncio.run(
        runtime.tool_registry.register_tool(
            ToolDefinition(
                id="probe_actor",
                tenant_id=TENANT,
                name="probe.actor",
                description="Report the acting user",
                source=ToolSource.BUILTIN,
                category=ToolCategory.CUSTOM,
                parameters={"type": "object", "properties": {}, "additionalProperties": False},
            ),
            executor=lambda args, ctx: {"actor": ctx.actor_user_id},
            persist=False,
        )
    )

    def actor(conversation_id: str) -> str | None:
        outcome = asyncio.run(runtime.tool_registry.invoke_tool(conversation_id, "run-probe", "probe.actor", {}))
        return outcome.result.data["actor"]

    assert actor(CHAT_B) == USER_B
    assert actor(CHAT_A) == USER_A
    assert actor(CHAT_LEGACY) == ADMIN  # unstamped: the system mailbox's owner, as before
    assert actor(CONV_B) == USER_B  # a mail thread: its mailbox's owner, as before


def test_delegation_only_reaches_apps_whose_owner_can_see_the_conversation(tmp_path) -> None:
    runtime = _seed(tmp_path)
    bridge = runtime.bridge
    app_a, _ = asyncio.run(bridge.apps.register(TENANT, name="A's Claude Code", created_by=USER_A))
    app_b, _ = asyncio.run(bridge.apps.register(TENANT, name="B's Claude Code", created_by=USER_B))

    def delegate(conversation_id: str, **kwargs):
        return asyncio.run(bridge.delegate(TENANT, conversation_id, title="Brief", instructions="Write it", **kwargs))

    for mode in ("queue", "spawn"):
        with pytest.raises(BridgeError) as refused:
            delegate(CONV_A, app_id=app_b.id, mode=mode)  # B's app for A's thread
        assert "can't see this conversation" in refused.value.message
    task, hints = delegate(CONV_A)  # no app named: offered only to the owner's app
    assert hints["connected_apps"] == ["A's Claude Code"]
    assert task.app_id is None
    task_b, hints_b = delegate(CHAT_B, app_id=app_b.id)  # B's app for B's own chat
    assert task_b.app_id == app_b.id
    asyncio.run(bridge.apps.revoke(TENANT, app_a.id))
    with pytest.raises(BridgeError) as nobody:
        delegate(CONV_A)  # only B's app is left, and B can't see A's thread
    assert "None of the connected Claude Code apps" in nobody.value.message


# --------------------------------------------------------------------------- alerts + admin overview


def _raise_alert(app, *, dedup_key: str, conversation_id: str | None, title: str):
    return app.state.alert_store.raise_alert(
        tenant_id=TENANT,
        audience=AudienceSpec(kind="role", ref="operator"),
        severity=AlertSeverity.WARNING,
        category="test",
        dedup_key=dedup_key,
        source=AlertSource(kind="system" if conversation_id is None else "agent", conversation_id=conversation_id),
        title=title,
    )


def test_alerts_follow_conversation_visibility(tmp_path) -> None:
    """Approval alerts (projected from each conversation's pending approval) show to whoever
    may see that conversation; a tenant-wide alert only to org_admin / the trusted host."""
    runtime = _seed(tmp_path)
    tokens = {user: _login(runtime, user) for user in (USER_A, USER_B, ADMIN)}
    app = create_app(runtime, ApiSettings(docs_enabled=False))
    tenant_wide = _raise_alert(app, dedup_key="queue-breach", conversation_id=None, title="Approval queue over threshold")
    with TestClient(app) as client:

        def alerts(headers: dict[str, str]) -> tuple[set[str | None], int]:
            body = client.get("/api/alerts", headers=headers).json()
            return {alert["source"]["conversation_id"] for alert in body["alerts"]}, body["badge"]

        assert alerts(_as(tokens[USER_B])) == ({CONV_B}, 1)
        assert alerts(_as(tokens[USER_A])) == ({CONV_A, CHAT_A}, 2)
        assert alerts(_as(tokens[ADMIN])) == ({CONV_A, CONV_B, CHAT_A, None}, 4)
        assert alerts(TRUSTED) == ({CONV_A, CONV_B, CHAT_A, None}, 4)
        assert client.get("/api/alerts/badge", headers=_as(tokens[USER_B])).json() == {"count": 1}

        listed_a = client.get("/api/alerts", headers=_as(tokens[USER_A])).json()["alerts"]
        alert_a = next(alert for alert in listed_a if alert["source"]["conversation_id"] == CONV_A)
        for action in ("ack", "claim", "resolve"):
            refused = client.post(f"/api/alerts/{alert_a['id']}/{action}", headers=_as(tokens[USER_B]))
            assert refused.status_code == 403, (action, refused.text)
        refused = client.post(f"/api/alerts/{tenant_wide.id}/resolve", headers=_as(tokens[USER_B]))
        assert refused.status_code == 403
        assert client.post(f"/api/alerts/{alert_a['id']}/ack", headers=_as(tokens[USER_A])).status_code == 200
        assert client.post(f"/api/alerts/{tenant_wide.id}/ack", headers=_as(tokens[ADMIN])).status_code == 200


def test_alert_stream_only_carries_visible_alerts(tmp_path) -> None:
    """The SSE cold-load is filtered too: user A's alert is the newest in the store, yet the
    first alert user B's stream carries is B's own (the admin's stream shows A's first)."""
    import httpx2

    from tests.test_api_app import _serve

    runtime = _seed(tmp_path)
    tokens = {user: _login(runtime, user) for user in (USER_B, ADMIN)}
    app = create_app(runtime, ApiSettings(docs_enabled=False))

    def first_alert(http, headers: dict[str, str]) -> dict:
        with http.stream("GET", "/api/alerts/stream", headers=headers) as response:
            assert response.status_code == 200
            for line in response.iter_lines():
                if line.startswith("data:"):
                    return json.loads(line.removeprefix("data:").strip())
        raise AssertionError("the stream carried no alert")

    with _serve(app) as base_url, httpx2.Client(base_url=base_url, timeout=10.0) as http:
        assert http.get("/api/alerts", headers=_as(tokens[ADMIN])).status_code == 200  # projects approvals
        newest = _raise_alert(app, dedup_key="a-latest", conversation_id=CONV_A, title="A's newest alert")
        assert first_alert(http, _as(tokens[ADMIN]))["id"] == newest.id
        assert first_alert(http, _as(tokens[USER_B]))["source"]["conversation_id"] == CONV_B


def test_admin_overview_requires_org_admin(tmp_path) -> None:
    runtime = _seed(tmp_path)
    tokens = {user: _login(runtime, user) for user in (USER_B, ADMIN)}
    with TestClient(create_app(runtime, ApiSettings(docs_enabled=False))) as client:
        refused = client.get("/api/admin/overview", headers=_as(tokens[USER_B]))
        assert refused.status_code == 403 and "org_admin" in refused.json()["detail"]
        admin = client.get("/api/admin/overview", headers=_as(tokens[ADMIN]))
        assert admin.status_code == 200, admin.text
        assert {row["conversation"]["conversation_id"] for row in admin.json()["pending_approvals"]} == {CONV_A, CONV_B, CHAT_A}
        assert client.get("/api/admin/overview", headers=TRUSTED).status_code == 200  # trusted host


# --------------------------------------------------------------------------- bridge


def test_bridge_apps_only_reach_their_owners_chats_and_visible_mail(tmp_path) -> None:
    runtime = _seed(tmp_path)

    def register(user_id: str) -> str:
        _app, token = asyncio.run(runtime.bridge.apps.register(TENANT, name=f"cc-{user_id}", created_by=user_id))
        return token

    token_a, token_b = register(USER_A), register(USER_B)
    task_a = asyncio.run(runtime.bridge.tasks.create(TENANT, CHAT_A, title="Summarise A's chat", instructions="private"))
    client = TestClient(create_app(runtime, ApiSettings(docs_enabled=False)))
    b = _as(token_b)

    listed = {row["conversation_id"] for row in client.get("/api/bridge/conversations", headers=b).json()["conversations"]}
    assert listed == {CONV_B, CHAT_B}
    for path in (f"/api/bridge/conversations/{CHAT_A}", f"/api/bridge/conversations/{CHAT_A}/files"):
        assert client.get(path, headers=b).status_code == 403, path
    posted = client.post(f"/api/bridge/conversations/{CHAT_A}/messages", headers=b, json={"text": "hi"})
    assert posted.status_code == 403
    approvals = client.get("/api/bridge/approvals", headers=b).json()["pending_approvals"]
    assert {row["conversation_id"] for row in approvals} == {CONV_B}
    events = client.get("/api/bridge/events", headers=b, params={"timeout_s": 0}).json()
    assert {row["conversation_id"] for row in events["approvals"]} == {CONV_B}
    assert task_a.id not in {task["id"] for task in events["tasks"]}
    assert task_a.id not in {task["id"] for task in client.get("/api/bridge/tasks", headers=b).json()["tasks"]}
    assert client.get(f"/api/bridge/tasks/{task_a.id}", headers=b).status_code == 404
    assert client.post(f"/api/bridge/tasks/{task_a.id}/claim", headers=b, json={}).status_code == 404

    # A's own app sees A's chat and the task delegated from it.
    assert client.get(f"/api/bridge/conversations/{CHAT_A}", headers=_as(token_a)).status_code == 200
    assert task_a.id in {task["id"] for task in client.get("/api/bridge/tasks", headers=_as(token_a)).json()["tasks"]}

    # A task token is granted exactly its delegated conversation, whoever's app runs it.
    async def worker_token() -> str:
        token, _key = await runtime.bridge.apps.mint_task_token(
            TENANT,
            conversation_id=CHAT_A,
            task_id=task_a.id,
            user_id=USER_B,
            mailbox_id=SYSTEM,
            app_id=None,
            ttl=timedelta(minutes=5),
        )
        return token

    worker = _as(asyncio.run(worker_token()))
    assert client.get(f"/api/bridge/conversations/{CHAT_A}", headers=worker).status_code == 200
    assert client.get(f"/api/bridge/conversations/{CHAT_B}", headers=worker).status_code == 403


# --------------------------------------------------------------------------- search


def _create_search(client: TestClient, headers: dict[str, str]) -> str:
    response = client.post("/api/search", headers=headers, json={"text": "find the quarterly numbers"})
    assert response.status_code == 200, response.text
    return response.json()["conversation"]["conversation_id"]


def test_search_conversations_are_owner_only(tmp_path) -> None:
    runtime = _seed(tmp_path)
    tokens = {user: _login(runtime, user) for user in (USER_A, USER_B, ADMIN)}
    with TestClient(create_app(runtime, ApiSettings(docs_enabled=False))) as client:
        search_id = _create_search(client, _as(tokens[USER_A]))
        stored = asyncio.run(runtime.persistence.get_conversation(TENANT, search_id))
        assert stored.metadata[OWNER_METADATA_KEY] == USER_A
        b = _as(tokens[USER_B])
        refused = [
            client.get(f"/api/search/{search_id}/events", headers=b),
            client.post(f"/api/search/{search_id}/chat", headers=b, json={"text": "and the CFO?"}),
            client.post(f"/api/search/{search_id}/requery", headers=b, json={"filter": {}}),
            client.post(
                f"/api/search/{search_id}/approve", headers=b, json={"approval_request_id": "r1", "decision": "approve"}
            ),
            client.delete(f"/api/search/{search_id}", headers=b),
        ]
        assert [response.status_code for response in refused] == [403] * len(refused)
        assert client.get(f"/api/search/{search_id}/events", headers=_as(tokens[USER_A])).status_code == 200
        assert client.get(f"/api/search/{search_id}/events", headers=_as(tokens[ADMIN])).status_code == 200
        assert client.get(f"/api/conversations/{search_id}", headers=b).status_code == 403


def test_search_stream_socket_applies_the_session_and_visibility(tmp_path) -> None:
    runtime = _seed(tmp_path)
    tokens = {user: _login(runtime, user) for user in (USER_A, USER_B)}
    with TestClient(create_app(runtime, ApiSettings(docs_enabled=False))) as client:
        search_id = _create_search(client, _as(tokens[USER_A]))
        url = f"/api/search/{search_id}/stream"

        def close_code(headers: dict[str, str], path: str = url) -> int:
            with pytest.raises(WebSocketDisconnect) as refused:
                with client.websocket_connect(path, headers=headers):
                    pass
            return refused.value.code

        assert close_code(_as(tokens[USER_B])) == 4403
        assert close_code(_as(tokens[USER_A]), f"/api/search/{CONV_A}/stream") == 4404  # not a search
        _app, app_token = asyncio.run(runtime.bridge.apps.register(TENANT, name="cc", created_by=USER_A))
        assert close_code(_as(app_token)) == 4403  # no socket is on the app-token allowlist
        with client.websocket_connect(url, headers=_as(tokens[USER_A])) as socket:
            assert socket.receive_json()["conversation_id"] == search_id
    enforced = TestClient(create_app(runtime, ApiSettings(docs_enabled=False, require_session=True)))
    with pytest.raises(WebSocketDisconnect) as unauthenticated:
        with enforced.websocket_connect(f"/api/search/{search_id}/stream"):
            pass
    assert unauthenticated.value.code == 4401


def test_search_requery_only_replays_over_the_callers_mailboxes(tmp_path) -> None:
    runtime = _seed(tmp_path)
    tokens = {user: _login(runtime, user) for user in (USER_B, ADMIN)}
    with TestClient(create_app(runtime, ApiSettings(docs_enabled=False))) as client:
        search_b = _create_search(client, _as(tokens[USER_B]))

        def mailboxes(filter_: dict, token: str, search_id: str = search_b) -> set[str]:
            response = client.post(f"/api/search/{search_id}/requery", headers=_as(token), json={"filter": filter_})
            assert response.status_code == 200, response.text
            return {row["mailbox_id"] for row in response.json()["results"]}

        assert mailboxes({}, tokens[USER_B]) == {MAILBOX_B}
        assert mailboxes({"mailbox_ids": [MAILBOX_A]}, tokens[USER_B]) == set()
        assert mailboxes({"mailbox_ids": [MAILBOX_A, MAILBOX_B]}, tokens[USER_B]) == {MAILBOX_B}
        search_admin = _create_search(client, _as(tokens[ADMIN]))
        assert mailboxes({}, tokens[ADMIN], search_admin) == {MAILBOX_A, MAILBOX_B}


# --------------------------------------------------------------------------- trusted localhost


def test_single_user_local_mode_is_unchanged(tmp_path) -> None:
    """No session (trusted localhost): every conversation stays visible, as before."""
    runtime = _seed(tmp_path)
    with TestClient(create_app(runtime, ApiSettings(docs_enabled=False))) as client:
        assert _listed(client.get("/api/conversations", headers=TRUSTED)) == ALL_CONVERSATIONS
        assert _pending(client.get("/api/conversations/pending-approvals", headers=TRUSTED)) == {CONV_A, CONV_B, CHAT_A}
        for target in ALL_CONVERSATIONS:
            for method, template, body in _read_routes(target):
                path, resolved_body = _route(template, body, target)
                response = _call(client, method, path, resolved_body, TRUSTED)
                assert response.status_code == 200, (path, response.text)
        mode = client.patch(f"/api/conversations/{CONV_B}/mode", headers=TRUSTED, json={"mode": "manual"})
        assert mode.status_code == 200
        created = client.post("/api/conversations", headers=TRUSTED, json={"subject": "Local chat", "mailbox_id": SYSTEM})
        chat_id = created.json()["conversation"]["conversation_id"]
        # Attributed to the operator (the system mailbox owner), as _actor_id does without a session.
        stored = asyncio.run(runtime.persistence.get_conversation(TENANT, chat_id))
        assert stored.metadata[OWNER_METADATA_KEY] == ADMIN
        search_id = _create_search(client, TRUSTED)
        requery = client.post(f"/api/search/{search_id}/requery", headers=TRUSTED, json={"filter": {}})
        assert {row["mailbox_id"] for row in requery.json()["results"]} == {MAILBOX_A, MAILBOX_B}
        assert client.delete(f"/api/search/{search_id}", headers=TRUSTED).status_code == 200

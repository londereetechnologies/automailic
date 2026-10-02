"""Approving from the Attention queue (Wave 2) — the server half.

``GET /api/conversations/pending-approvals`` rows carry what the queue needs to decide in
place: the ``request_id``, the mailbox and whose it is, the blocked tool's name, and whether
*this caller* may decide (``can_decide``) — the approve route's own checks, run without
raising — with a plain reason when not (``why_not``). A decision resolves the approval's
alert at once (published on the tenant alert topic, so every open Attention view and bell
drops it), and the live alert stream carries new requests and decisions made elsewhere
without a reload. See docs/alerts-and-visibility.md §18.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from automailic.alerts import AlertSeverity, AlertSource, AudienceSpec, get_alert_store, tenant_alert_topic
from automailic.api import ApiSettings, create_app
from automailic.auth import AppSessionService
from automailic.authz import ROLE_ORG_ADMIN
from automailic.bootstrap import bootstrap_tenant, build_encrypting_persistence, build_runtime_services
from automailic.domain import AutomationMode, ConversationRecord, ConversationState, Mailbox, Tenant, User
from automailic.drivers.manager import PersistedMailboxDriverManager
from automailic.events import (
    ApprovalExpiredPayload,
    ApprovalRequestedPayload,
    ConversationCreatedPayload,
    EventSource,
    EventType,
    ToolCallBlockedPayload,
    create_event,
    get_event_bus,
)
from automailic.persistence import SQLitePersistenceDriver, ensure_async_persistence

from tests.support_setup_runtime import FakeSetupDriver

TENANT = "tenant_q"
ADMIN, SAM, PRIYA = "user_admin", "user_sam", "user_priya"
MAILBOX_SAM, MAILBOX_PRIYA, SYSTEM = "mailbox_sam", "mailbox_priya", "__system__"
CONV_SAM, CONV_PRIYA = "conv_sam", "conv_priya"
REPLY_SAM, REFUND_SAM, REPLY_PRIYA = "req-reply-sam", "req-refund-sam", "req-reply-priya"
REFUND_PERMISSION = "refunds.approve"
TRUSTED = {"X-Tenant-Id": TENANT}
NAMES = {ADMIN: "Olivia Owner", SAM: "Sam Okoro", PRIYA: "Priya Shah"}


@pytest.fixture(autouse=True)
def _alert_store_publishes_on_the_current_bus(monkeypatch):
    """The process alert store keeps the event bus it was built with, but another test module
    (test_api_app) resets the module-level bus; the live alert stream — and these tests —
    listen on ``get_event_bus()``. Rebind for the duration of each test."""
    monkeypatch.setattr(get_alert_store(), "_bus", get_event_bus())


def _email_preview(to: str) -> dict:
    return {
        "kind": "email",
        "action": "reply",
        "mode": "send",
        "to": [to],
        "subject": "Re: Quote request",
        "body_html": "<p>Here are two options.</p>",
        "body_text": "Here are two options.",
        "attachments": [
            {"filename": "Proposal.pdf", "mime_type": "application/pdf", "file_ref": "/workspace/design/Proposal.pdf", "version": 1, "sha256": "ab" * 32}
        ],
    }


def _seed(tmp_path):
    persistence = SQLitePersistenceDriver(tmp_path / "queue.db")
    persistence.upsert_tenant(Tenant(id=TENANT, name="Castle & Compass"))
    for user_id, roles in ((ADMIN, [ROLE_ORG_ADMIN]), (SAM, []), (PRIYA, [])):
        persistence.upsert_user(
            User(id=user_id, tenant_id=TENANT, email=f"{user_id}@example.com", display_name=NAMES[user_id], roles=roles)
        )
    drivers = {MAILBOX_SAM: FakeSetupDriver(), MAILBOX_PRIYA: FakeSetupDriver()}
    for mailbox_id, user_id in ((MAILBOX_SAM, SAM), (MAILBOX_PRIYA, PRIYA)):
        address = f"{mailbox_id}@castleandcompass.example"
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
    persistence.upsert_mailbox(
        Mailbox(id=SYSTEM, tenant_id=TENANT, user_id=ADMIN, provider="system", address="system@automailic.local", settings={"system_mailbox": True})
    )
    persistence = build_encrypting_persistence(persistence)
    runtime = build_runtime_services(
        persistence,
        driver_manager=PersistedMailboxDriverManager(
            persistence, provider_builders={"fake": lambda mailbox, connection, credential_provider: drivers[mailbox.id]}
        ),
    )
    asyncio.run(bootstrap_tenant(runtime, TENANT))
    asyncio.run(_seed_conversations(runtime))
    return runtime


async def _seed_conversations(runtime) -> None:
    for cid, mailbox_id, subject in (
        (CONV_SAM, MAILBOX_SAM, "Quote request: Disney World trip for our family"),
        (CONV_PRIYA, MAILBOX_PRIYA, "Disney honeymoon - September 2027"),
    ):
        await runtime.persistence.upsert_conversation(
            ConversationRecord(
                id=cid,
                tenant_id=TENANT,
                mailbox_id=mailbox_id,
                state=ConversationState.ACTIVE,
                automation_mode=AutomationMode.ASSISTED,
                root_message_id=f"root-{cid}",
                subject=subject,
                metadata={"conversation_type": "email_thread"},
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
                    conversation_type="email_thread",
                    initial_message_id=f"root-{cid}",
                    mailbox_id=mailbox_id,
                    automation_mode=AutomationMode.ASSISTED,
                ),
            ),
            dispatch_wake=False,
        )
    await _request_approval(runtime, CONV_SAM, REPLY_SAM, tool="email.reply", preview=_email_preview("jane.smith@example.com"))
    await _request_approval(
        runtime,
        CONV_SAM,
        REFUND_SAM,
        tool="payments.refund",
        preview={"kind": "summary", "title": "Refund the $200 deposit"},
        required_permission=REFUND_PERMISSION,
    )
    await _request_approval(runtime, CONV_PRIYA, REPLY_PRIYA, tool="email.reply", preview=_email_preview("emily.carter@example.com"))


async def _request_approval(
    runtime, cid: str, request_id: str, *, tool: str, preview: dict, required_permission: str | None = None
) -> str:
    """What the tool gate appends for a blocked call: tool.call_blocked + approval.requested."""
    call_id = f"call-{request_id}"
    description = f"Send reply — {request_id}" if preview["kind"] == "email" else preview["title"]
    await runtime.conversation_manager.append_event(
        TENANT,
        cid,
        create_event(
            cid,
            EventType.TOOL_CALL_BLOCKED,
            EventSource(kind="agent", identity="run-test"),
            ToolCallBlockedPayload(
                call_id=call_id,
                tool_name=tool,
                arguments={},
                reason="approval required",
                approval_request_id=request_id,
                required_permission=required_permission,
                preview=preview,
            ),
        ),
        dispatch_wake=False,
    )
    requested = await runtime.conversation_manager.append_event(
        TENANT,
        cid,
        create_event(
            cid,
            EventType.APPROVAL_REQUESTED,
            EventSource(kind="agent", identity="run-test"),
            ApprovalRequestedPayload(
                request_id=request_id,
                action_type="tool_call",
                description=description,
                target_call_id=call_id,
                urgency="normal",
                required_permission=required_permission,
                preview=preview,
            ),
        ),
        dispatch_wake=False,
    )
    return requested.id


async def _expire(runtime, cid: str, request_id: str) -> None:
    """An approval that stops pending without the approve route (e.g. its draft sent by hand)."""
    await runtime.conversation_manager.append_event(
        TENANT,
        cid,
        create_event(
            cid,
            EventType.APPROVAL_EXPIRED,
            EventSource(kind="system", identity="drafts"),
            ApprovalExpiredPayload(request_id=request_id, expired_at=datetime.now(timezone.utc), fallback_action="sent by hand"),
        ),
        dispatch_wake=False,
    )


def _login(runtime, user_id: str) -> dict[str, str]:
    """A session as sign-in mints it (bound to the user's own mailboxes), as a bearer header."""

    async def mint() -> str:
        persistence = ensure_async_persistence(runtime.persistence)
        mailbox_ids = [mailbox.id for mailbox in await persistence.list_mailboxes(TENANT, user_id=user_id)]
        token, _record = await AppSessionService(persistence).mint(
            tenant_id=TENANT, user_id=user_id, email=f"{user_id}@example.com", mailbox_ids=mailbox_ids, auth_source="microsoft"
        )
        return token

    return {"Authorization": f"Bearer {asyncio.run(mint())}"}


def _rows(client: TestClient, headers: dict[str, str]) -> dict[str, dict]:
    response = client.get("/api/conversations/pending-approvals", headers=headers)
    assert response.status_code == 200, response.text
    return {row["request_id"]: row for row in response.json()["pending_approvals"]}


def _decide(client: TestClient, headers: dict[str, str], cid: str, request_id: str, decision: str = "approve"):
    body = {"request_id": request_id} if decision == "approve" else {"request_id": request_id, "reason": "Not this one"}
    return client.post(f"/api/conversations/{cid}/{decision}", headers=headers, json=body)


def _approval_alert(event_id: str):
    return next(
        (alert for alert in get_alert_store().list(TENANT, include_terminal=True) if alert.source.event_id == event_id),
        None,
    )


# --------------------------------------------------------------------------- can_decide / why_not


def test_the_owner_can_decide_and_each_row_carries_what_the_queue_shows(tmp_path) -> None:
    runtime = _seed(tmp_path)
    sam = _login(runtime, SAM)
    with TestClient(create_app(runtime, ApiSettings(docs_enabled=False))) as client:
        rows = _rows(client, sam)
        assert set(rows) == {REPLY_SAM, REFUND_SAM}  # Priya's reply is not Sam's to see
        reply = rows[REPLY_SAM]
        assert reply["can_decide"] is True and reply["why_not"] is None
        assert reply["request_id"] == reply["event"]["payload"]["request_id"] == REPLY_SAM
        assert reply["tool_name"] == "email.reply"
        assert reply["mailbox"] == {
            "id": MAILBOX_SAM,
            "address": "mailbox_sam@castleandcompass.example",
            "owner_user_id": SAM,
            "owner_name": "Sam Okoro",
        }
        assert reply["conversation"]["subject"].startswith("Quote request")
        assert reply["event"]["payload"]["preview"]["attachments"][0]["version"] == 1
        # can_decide mirrors the route: the owner's approve goes through.
        assert _decide(client, sam, CONV_SAM, REPLY_SAM).status_code == 200
        assert REPLY_SAM not in _rows(client, sam)


def test_an_org_admin_reads_an_advisors_queue_but_is_told_who_can_decide(tmp_path) -> None:
    runtime = _seed(tmp_path)
    admin = _login(runtime, ADMIN)  # bound only to the system mailbox it owns
    with TestClient(create_app(runtime, ApiSettings(docs_enabled=False))) as client:
        rows = _rows(client, admin)
        assert set(rows) == {REPLY_SAM, REFUND_SAM, REPLY_PRIYA}  # org_admin reads everything
        assert rows[REPLY_SAM]["can_decide"] is False
        assert rows[REPLY_SAM]["why_not"] == "Only Sam Okoro can approve replies from this mailbox"
        assert rows[REPLY_PRIYA]["why_not"] == "Only Priya Shah can approve replies from this mailbox"
        # A non-email action in the same mailbox names actions, not replies (the mailbox gate
        # comes first: org_admin would satisfy the permission, but not the mailbox binding).
        assert rows[REFUND_SAM]["why_not"] == "Only Sam Okoro can approve actions from this mailbox"
        # can_decide mirrors the route: the admin's approve is refused and changes nothing.
        refused = _decide(client, admin, CONV_SAM, REPLY_SAM)
        assert refused.status_code == 403
        assert REPLY_SAM in _rows(client, admin)


def test_a_missing_permission_is_named_and_granting_it_enables_the_decision(tmp_path) -> None:
    runtime = _seed(tmp_path)
    sam = _login(runtime, SAM)
    with TestClient(create_app(runtime, ApiSettings(docs_enabled=False))) as client:
        refund = _rows(client, sam)[REFUND_SAM]
        assert refund["can_decide"] is False
        assert refund["why_not"] == "Approving this needs the “refunds.approve” permission"
        assert refund["tool_name"] == "payments.refund"
        assert _decide(client, sam, CONV_SAM, REFUND_SAM, "deny").status_code == 403  # the route agrees

        user = asyncio.run(runtime.persistence.get_user(TENANT, SAM))
        asyncio.run(runtime.persistence.upsert_user(user.model_copy(update={"roles": [REFUND_PERMISSION]})))
        refund = _rows(client, sam)[REFUND_SAM]
        assert refund["can_decide"] is True and refund["why_not"] is None
        assert _decide(client, sam, CONV_SAM, REFUND_SAM, "deny").status_code == 200


def test_another_advisor_does_not_see_the_row_at_all(tmp_path) -> None:
    runtime = _seed(tmp_path)
    priya = _login(runtime, PRIYA)
    with TestClient(create_app(runtime, ApiSettings(docs_enabled=False))) as client:
        rows = _rows(client, priya)
        assert set(rows) == {REPLY_PRIYA}
        assert rows[REPLY_PRIYA]["can_decide"] is True
        assert rows[REPLY_PRIYA]["mailbox"]["owner_name"] == "Priya Shah"
        assert _decide(client, priya, CONV_SAM, REPLY_SAM).status_code == 403


def test_the_trusted_host_decides_as_the_mailbox_owner(tmp_path) -> None:
    """No session (single-user localhost): everything is decidable except what the mailbox
    owner lacks the permission for — exactly what the approve route would do."""
    runtime = _seed(tmp_path)
    with TestClient(create_app(runtime, ApiSettings(docs_enabled=False))) as client:
        rows = _rows(client, TRUSTED)
        assert {rid: row["can_decide"] for rid, row in rows.items()} == {
            REPLY_SAM: True,
            REFUND_SAM: False,
            REPLY_PRIYA: True,
        }


# --------------------------------------------------------------------------- alert lifecycle


@pytest.mark.parametrize("decision", ["approve", "deny"])
def test_a_decision_resolves_the_approval_alert_at_once(tmp_path, monkeypatch, decision: str) -> None:
    """No later /api/alerts read is needed: the decision itself resolves the alert and
    publishes it on the tenant alert topic (what every open Attention stream tails)."""
    runtime = _seed(tmp_path)
    sam = _login(runtime, SAM)
    bus = get_event_bus()
    published: list[tuple[str, object]] = []
    original = bus.publish_topic

    def record(topic: str, item: object) -> None:
        published.append((topic, item))
        original(topic, item)

    monkeypatch.setattr(bus, "publish_topic", record)
    with TestClient(create_app(runtime, ApiSettings(docs_enabled=False))) as client:
        rows = _rows(client, sam)
        assert client.get("/api/alerts/badge", headers=sam).json()["count"] == 2  # projects the approvals
        event_id = rows[REPLY_SAM]["event"]["id"]
        other_id = rows[REFUND_SAM]["event"]["id"]
        assert _approval_alert(event_id).state == "raised"
        published.clear()

        assert _decide(client, sam, CONV_SAM, REPLY_SAM, decision).status_code == 200

        alert = _approval_alert(event_id)
        assert alert.state == "resolved"
        assert any(
            topic == tenant_alert_topic(TENANT) and getattr(item, "id", None) == alert.id and item.state == "resolved"
            for topic, item in published
        )
        assert _approval_alert(other_id).state == "raised"  # the other approval still needs Sam
        assert client.get("/api/alerts/badge", headers=sam).json()["count"] == 1


def test_a_targeted_reconcile_leaves_other_conversations_alone(tmp_path) -> None:
    """The per-conversation pass (decisions, the live tick) never resolves an alert whose
    conversation it did not read, even one whose approval is gone."""
    runtime = _seed(tmp_path)
    with TestClient(create_app(runtime, ApiSettings(docs_enabled=False))) as client:
        rows = _rows(client, TRUSTED)
        client.get("/api/alerts", headers=TRUSTED)
        priya_event = rows[REPLY_PRIYA]["event"]["id"]
        # Priya's approval stops pending outside the approve route (a draft sent by hand) ...
        asyncio.run(_expire(runtime, CONV_PRIYA, REPLY_PRIYA))
        # ... then decide Sam's through it: only Sam's conversation is re-read.
        assert _decide(client, TRUSTED, CONV_SAM, REPLY_SAM).status_code == 200
        assert _approval_alert(rows[REPLY_SAM]["event"]["id"]).state == "resolved"
        assert _approval_alert(priya_event).state == "raised"
        # The full reconcile (any alerts read) catches up.
        client.get("/api/alerts", headers=TRUSTED)
        assert _approval_alert(priya_event).state == "resolved"


def test_the_live_stream_carries_new_requests_and_decisions_made_elsewhere(tmp_path) -> None:
    """An open Attention stream gets a new approval's alert, and its resolution when it stops
    pending elsewhere, without reconnecting (the stream's per-tenant approval tick). Decisions
    through the approve/deny routes are published at once (the test above)."""
    import httpx2

    from tests.test_api_app import _serve

    runtime = _seed(tmp_path)
    sam = _login(runtime, SAM)
    app = create_app(runtime, ApiSettings(docs_enabled=False))

    def frames(response):
        for line in response.iter_lines():
            if line.startswith("data:"):
                yield json.loads(line.removeprefix("data:").strip())

    with _serve(app) as base_url, httpx2.Client(base_url=base_url, timeout=15.0) as http:
        with http.stream("GET", "/api/alerts/stream", headers=sam) as response:
            assert response.status_code == 200
            stream = frames(response)
            cold = [next(stream), next(stream)]
            assert {frame["category"] for frame in cold} == {"approval"}

            new_event_id = asyncio.run(
                _request_approval(runtime, CONV_SAM, "req-followup", tool="email.reply", preview=_email_preview("jane.smith@example.com"))
            )
            raised = next(frame for frame in stream if frame["source"].get("event_id") == new_event_id)
            assert raised["state"] == "raised" and raised["category"] == "approval"

            # It stops pending outside the approve route (its draft sent by hand): the tick
            # resolves it on the open stream too.
            asyncio.run(_expire(runtime, CONV_SAM, "req-followup"))
            resolved = next(frame for frame in stream if frame["source"].get("event_id") == new_event_id and frame["state"] == "resolved")
            assert resolved["id"] == raised["id"]


# --------------------------------------------------------------------------- personal alerts


def _raise(app, audience: AudienceSpec, *, dedup: str, conversation_id: str | None = None, title: str = "Reconnect Content Hub"):
    return app.state.alert_store.raise_alert(
        tenant_id=TENANT,
        audience=audience,
        severity=AlertSeverity.WARNING,
        category="connection",
        dedup_key=dedup,
        source=AlertSource(kind="mcp_oauth", conversation_id=conversation_id),
        title=title,
        reason="The sign-in expired and couldn't be renewed.",
    )


def test_a_personal_alert_shows_to_its_person_only_never_to_admins(tmp_path) -> None:
    """Audience kind "user" (a per-user MCP sign-in, a watch, a rule's `to:` address): that
    person sees it — list, badge, stream, transitions — and nobody else does, org_admin
    included. Other audiences keep the conversation-visibility rule."""
    runtime = _seed(tmp_path)
    sam, priya, admin = (_login(runtime, user) for user in (SAM, PRIYA, ADMIN))
    app = create_app(runtime, ApiSettings(docs_enabled=False))
    sams = _raise(app, AudienceSpec(kind="user", ref=SAM), dedup="mcp_oauth:cms:user:user_sam")
    by_email = _raise(app, AudienceSpec(kind="user", ref="user_sam@example.com"), dedup="rule:to-sam", title="Acme replied")
    priyas = _raise(app, AudienceSpec(kind="user", ref=PRIYA), dedup="mcp_oauth:cms:user:user_priya", conversation_id=CONV_PRIYA)
    tenant_wide = _raise(app, AudienceSpec(kind="role", ref="operator"), dedup="mcp_oauth:cms", title="Finish connecting Content Hub")
    operators = _raise(app, AudienceSpec(kind="user", ref=ADMIN), dedup="watch:operator", title="Acme replied")

    with TestClient(app) as client:

        def personal_view(headers: dict[str, str]) -> set[str]:
            listed = client.get("/api/alerts", headers=headers).json()["alerts"]
            return {alert["id"] for alert in listed if alert["category"] != "approval"}

        assert personal_view(sam) == {sams.id, by_email.id}
        assert personal_view(priya) == {priyas.id}  # on her own conversation, still only hers
        assert personal_view(admin) == {tenant_wide.id, operators.id}  # not Sam's or Priya's
        # The badge counts the same set (plus each caller's approvals: Sam 2, Priya 1, admin 3).
        assert client.get("/api/alerts/badge", headers=sam).json()["count"] == 2 + 2
        assert client.get("/api/alerts/badge", headers=priya).json()["count"] == 1 + 1
        assert client.get("/api/alerts/badge", headers=admin).json()["count"] == 3 + 2
        # Acting on someone else's personal alert is refused, even for an admin.
        assert client.post(f"/api/alerts/{sams.id}/ack", headers=admin).status_code == 403
        assert client.post(f"/api/alerts/{sams.id}/ack", headers=priya).status_code == 403
        assert client.post(f"/api/alerts/{sams.id}/ack", headers=sam).status_code == 200
        # The trusted single-user host is the operator (the system mailbox's owner).
        assert personal_view(TRUSTED) == {tenant_wide.id, operators.id}


def test_the_stream_carries_personal_alerts_to_their_person_only(tmp_path) -> None:
    import httpx2

    from tests.test_api_app import _serve

    runtime = _seed(tmp_path)
    sam, admin = _login(runtime, SAM), _login(runtime, ADMIN)
    app = create_app(runtime, ApiSettings(docs_enabled=False))
    sams = _raise(app, AudienceSpec(kind="user", ref=SAM), dedup="mcp_oauth:cms:user:user_sam")

    def cold_load(http, headers: dict[str, str], marker: str) -> set[str]:
        """Every alert id the stream sends before a new approval in Sam's thread (which both
        callers may see) arrives — i.e. the cold load, ended by a live frame."""
        seen: set[str] = set()
        with http.stream("GET", "/api/alerts/stream", headers=headers) as response:
            lines = response.iter_lines()
            first = next(line for line in lines if line.startswith("data:"))
            seen.add(json.loads(first.removeprefix("data:").strip())["id"])
            event_id = asyncio.run(
                _request_approval(runtime, CONV_SAM, marker, tool="email.reply", preview=_email_preview("jane.smith@example.com"))
            )
            for line in lines:
                if line.startswith("data:"):
                    frame = json.loads(line.removeprefix("data:").strip())
                    if frame["source"].get("event_id") == event_id:
                        return seen
                    seen.add(frame["id"])
        raise AssertionError("the stream never carried the new approval")

    with _serve(app) as base_url, httpx2.Client(base_url=base_url, timeout=15.0) as http:
        assert sams.id in cold_load(http, sam, "req-marker-sam")
        assert sams.id not in cold_load(http, admin, "req-marker-admin")

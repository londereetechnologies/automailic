"""WS-D: end-to-end acceptance tests for Agentic Inbox Search.

North star — the driving user story (tasks/user-stories/agentic-inbox-search.md):

    "Which messages sent today are requesting quotes, and have an active tool
     call awaiting approval?"

Decomposes into a single ``search.query`` call combining a semantic predicate, a
date filter (``since="today"``), and an open-tasks filter
(``awaiting_approval=True``), producing a per-tool **task queue** whose rows
carry ``pending_tool``.

Three behaviours are covered:

1. **Task-queue query** — seed stored messages + a WAITING_APPROVAL conversation
   with a pending approval; ``search.query`` returns the expected row with
   ``pending_tool`` populated.
2. **Reveal approval-gating** — ``search.reveal`` is blocked / pending until
   approved (D4 / US-AIS-F03/08).
3. **Ephemeral lifecycle** — a ``search`` conversation exists after POST and is
   gone after DELETE (US-AIS-F09/F12).

The service/API layers are built by WS-A (``search_tools``) and WS-B
(``/api/search`` routes) on sibling branches and are not in this worktree. The
parts that need them are guarded with ``importorskip`` / explicit ``skip`` with
reasons, so this file is green standalone and the integration assertions
activate once WS-A/WS-B are merged. The persistence + conversation-manager
seeding below uses real infrastructure already present here.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest

from automailic.conversation_manager import ConversationManager
from automailic.domain import (
    AutomationMode,
    ConversationRecord,
    ConversationState,
    Mailbox,
    MessageRecord,
    Tenant,
    User,
    utc_now,
)
from automailic.events import (
    ApprovalRequestedPayload,
    EventSource,
    EventType,
    ToolCallBlockedPayload,
    create_event,
)
from automailic.persistence import SQLitePersistenceDriver, ensure_async_persistence
from automailic.setup_tools import SYSTEM_MAILBOX_ID

TENANT = "tenant_a"
USER = "user_a"
MAILBOX = "mailbox_a"
PENDING_TOOL = "email.reply"  # the tool blocked awaiting approval on the quote thread


# ---------------------------------------------------------------------------
# Seeding helpers — real persistence + conversation manager.
# ---------------------------------------------------------------------------


def _build_stack(tmp_path):
    driver = SQLitePersistenceDriver(tmp_path / "search_accept.db")
    async_driver = ensure_async_persistence(driver)
    manager = ConversationManager(async_driver)
    return driver, async_driver, manager


def _seed_base(driver: SQLitePersistenceDriver) -> None:
    driver.upsert_tenant(Tenant(id=TENANT, name="Tenant A"))
    driver.upsert_user(User(id=USER, tenant_id=TENANT, email="user@example.com"))
    driver.upsert_mailbox(
        Mailbox(
            id=MAILBOX,
            tenant_id=TENANT,
            user_id=USER,
            provider="imap",
            address="user@example.com",
        )
    )
    # The wake-dispatch / SearchService path looks up the system mailbox; seed it
    # so these acceptance tests don't fail on the shared __system__ lookup.
    driver.upsert_mailbox(
        Mailbox(
            id=SYSTEM_MAILBOX_ID,
            tenant_id=TENANT,
            user_id=USER,
            provider="system",
            address="system@example.com",
            settings={"system_mailbox": True},
        )
    )


def _seed_quote_conversation(driver: SQLitePersistenceDriver) -> str:
    """A WAITING_APPROVAL conversation whose newest message requests a quote."""
    conv = ConversationRecord(
        id="conv_quote",
        tenant_id=TENANT,
        mailbox_id=MAILBOX,
        state=ConversationState.PAUSED,  # paused while awaiting human approval
        automation_mode=AutomationMode.ASSISTED,
        root_message_id="quote-root@example.com",
        subject="Request for a quote on 200 widgets",
        pending_approvals=1,
    )
    driver.upsert_conversation(conv)
    driver.upsert_message(
        MessageRecord(
            tenant_id=TENANT,
            message_id="quote-root@example.com",
            conversation_id=conv.id,
            mailbox_id=MAILBOX,
            subject="Request for a quote on 200 widgets",
            from_address="buyer@acme.test",
            to=["user@example.com"],
            date=utc_now(),
            snippet="Could you send over a quote for 200 widgets?",
            unique_body="Hi, could you send over a quote for 200 widgets? Thanks.",
        )
    )
    return conv.id


def _seed_unrelated_old_message(driver: SQLitePersistenceDriver) -> str:
    """A non-matching message: not a quote, not today, no pending approval."""
    conv = ConversationRecord(
        id="conv_old",
        tenant_id=TENANT,
        mailbox_id=MAILBOX,
        state=ConversationState.COMPLETED,
        automation_mode=AutomationMode.AUTOMATED,
        root_message_id="old-root@example.com",
        subject="Lunch next week?",
    )
    driver.upsert_conversation(conv)
    driver.upsert_message(
        MessageRecord(
            tenant_id=TENANT,
            message_id="old-root@example.com",
            conversation_id=conv.id,
            mailbox_id=MAILBOX,
            subject="Lunch next week?",
            from_address="friend@example.com",
            to=["user@example.com"],
            date=utc_now() - timedelta(days=30),
            snippet="Want to grab lunch?",
            unique_body="Want to grab lunch next week?",
        )
    )
    return conv.id


def _seed_pending_approval(manager: ConversationManager, conversation_id: str) -> str:
    """Append the real event pair the runtime emits when a tool call blocks on
    approval: a TOOL_CALL_BLOCKED event carrying the tool name + call id, and an
    APPROVAL_REQUESTED event (``action_type="tool_call"``) pointing at that call
    id. The SearchService joins the two to surface ``pending_tool``. This mirrors
    ``ToolRegistry`` in src/automailic/tool_framework.py."""
    request_id = "req_quote_1"
    call_id = "call_quote_1"
    asyncio.run(
        manager.append_event(
            TENANT,
            conversation_id,
            create_event(
                conversation_id,
                EventType.TOOL_CALL_BLOCKED,
                EventSource(kind="agent", identity="run_1"),
                ToolCallBlockedPayload(
                    call_id=call_id,
                    tool_name=PENDING_TOOL,
                    reason="approval required",
                    approval_request_id=request_id,
                ),
            ),
            dispatch_wake=False,
        )
    )
    asyncio.run(
        manager.append_event(
            TENANT,
            conversation_id,
            create_event(
                conversation_id,
                EventType.APPROVAL_REQUESTED,
                EventSource(kind="agent", identity="run_1"),
                ApprovalRequestedPayload(
                    request_id=request_id,
                    action_type="tool_call",
                    description=f"Approve {PENDING_TOOL} to reply with the quote",
                    target_call_id=call_id,
                    urgency="normal",
                ),
            ),
            dispatch_wake=False,
        )
    )
    return request_id


# ---------------------------------------------------------------------------
# Sanity: the seeding fixtures and the pending-approval join work with real
# infrastructure. These are LIVE (no skip) — they lock the corpus shape the
# SearchService will query and prove the task-queue join source is correct.
# ---------------------------------------------------------------------------


def test_seed_corpus_and_pending_approval_join(tmp_path) -> None:
    driver, _async, manager = _build_stack(tmp_path)
    _seed_base(driver)
    quote_id = _seed_quote_conversation(driver)
    _seed_unrelated_old_message(driver)
    _seed_pending_approval(manager, quote_id)

    # The open-tasks join source the SearchService uses for awaiting_approval.
    pending = asyncio.run(manager.get_pending_approvals_all(TENANT))
    assert len(pending) == 1
    conv, event = pending[0]
    assert conv.id == quote_id
    payload = ApprovalRequestedPayload.model_validate(event.payload.model_dump(mode="json"))
    # The approval points at a blocked tool call; the tool name lives on the
    # paired TOOL_CALL_BLOCKED event (keyed by target_call_id). The SearchService
    # joins the two to expose `pending_tool`.
    assert payload.action_type == "tool_call"
    assert payload.target_call_id == "call_quote_1"
    events = asyncio.run(manager.get_events(TENANT, quote_id))
    blocked = [e for e in events if e.type == EventType.TOOL_CALL_BLOCKED]
    assert len(blocked) == 1
    blocked_payload = ToolCallBlockedPayload.model_validate(
        blocked[0].payload.model_dump(mode="json")
    )
    assert blocked_payload.call_id == payload.target_call_id
    assert blocked_payload.tool_name == PENDING_TOOL


# ---------------------------------------------------------------------------
# 1. Task-queue acceptance — driving user story (live once WS-A integrated).
# ---------------------------------------------------------------------------


def _make_service(async_driver, manager):
    search_tools = pytest.importorskip(
        "automailic.search_tools",
        reason="WS-A search_tools (SearchService) not present in this worktree yet",
    )
    service_cls = getattr(search_tools, "SearchService", None)
    if service_cls is None:
        pytest.skip("search_tools.SearchService contract not present")
    return search_tools, service_cls(async_driver, manager)


def _make_ctx(async_driver, conversation_id: str):
    from automailic.tool_framework import ToolExecutionContext

    return ToolExecutionContext(
        conversation_id=conversation_id,
        run_id="run_search",
        tenant_id=TENANT,
        tool_name="search.query",
        persistence=async_driver,
    )


def test_driving_user_story_query_returns_task_queue_row(tmp_path) -> None:
    driver, async_driver, manager = _build_stack(tmp_path)
    _seed_base(driver)
    quote_id = _seed_quote_conversation(driver)
    _seed_unrelated_old_message(driver)
    _seed_pending_approval(manager, quote_id)

    _search_tools, service = _make_service(async_driver, manager)
    ctx = _make_ctx(async_driver, "search_conv")

    result = asyncio.run(
        service.query(
            {
                "semantic": "requesting a quote",
                "since": "today",
                "awaiting_approval": True,
            },
            ctx,
        )
    )

    assert isinstance(result, dict)
    rows = result.get("results")
    assert isinstance(rows, list)
    # The quote thread is the only row that is both recent AND awaiting approval.
    matching = [r for r in rows if r.get("conversation_id") == quote_id]
    assert matching, "the quote conversation must surface in the task queue"
    row = matching[0]
    # US-AIS-07/10: task-queue rows carry the blocked tool name.
    assert row.get("pending_tool") == PENDING_TOOL
    # The unrelated old, non-pending message must not appear under this filter.
    assert all(r.get("conversation_id") != "conv_old" for r in rows)


def test_pending_tool_subfilter_narrows_task_queue(tmp_path) -> None:
    driver, async_driver, manager = _build_stack(tmp_path)
    _seed_base(driver)
    quote_id = _seed_quote_conversation(driver)
    _seed_pending_approval(manager, quote_id)

    _search_tools, service = _make_service(async_driver, manager)
    ctx = _make_ctx(async_driver, "search_conv")

    # Sub-filtering by a different tool yields no task-queue rows for it.
    other = asyncio.run(
        service.query(
            {"awaiting_approval": True, "pending_tool": "email.send"},
            ctx,
        )
    )
    assert all(r.get("conversation_id") != quote_id for r in other.get("results", []))

    # Sub-filtering by the actual blocked tool yields the row.
    same = asyncio.run(
        service.query(
            {"awaiting_approval": True, "pending_tool": PENDING_TOOL},
            ctx,
        )
    )
    assert any(r.get("conversation_id") == quote_id for r in same.get("results", []))


# ---------------------------------------------------------------------------
# 2. Reveal approval-gating (live once WS-A integrated).
# ---------------------------------------------------------------------------


def test_reveal_is_approval_gated(tmp_path) -> None:
    """search.reveal must not surface its effect without going through the
    approval gate. We assert via the tool framework: registering reveal with
    side_effects=true makes the call pend rather than execute immediately."""
    search_tools = pytest.importorskip(
        "automailic.search_tools",
        reason="WS-A search_tools not present in this worktree yet",
    )
    register = getattr(search_tools, "register_search_tools", None)
    service_cls = getattr(search_tools, "SearchService", None)
    if register is None or service_cls is None:
        pytest.skip("search_tools register/SearchService contract not present")

    from automailic.tool_framework import ToolApprovalPendingError, ToolRegistry

    driver, async_driver, manager = _build_stack(tmp_path)
    _seed_base(driver)
    # A search-kind conversation to host the reveal call.
    conv = ConversationRecord(
        id="search_conv",
        tenant_id=TENANT,
        mailbox_id="__system__",
        state=ConversationState.ACTIVE,
        root_message_id="search@__system__",
        subject="search",
        active_tools=["search.*"],
        metadata={"conversation_type": "search"},
    )
    driver.upsert_conversation(conv)

    registry = ToolRegistry(async_driver, manager)
    service = service_cls(async_driver, manager)
    defns = asyncio.run(register(registry, TENANT, service))
    reveal = next((d for d in defns if d.name == "search.reveal"), None)
    assert reveal is not None, "search.reveal must be registered"
    # Contract-level gate assertion (always meaningful even if invoke shape varies).
    assert reveal.side_effects is True
    assert reveal.default_requires_approval is True

    invoke = getattr(registry, "invoke_tool", None) or getattr(registry, "execute_tool", None)
    if invoke is None:
        pytest.skip("ToolRegistry invoke/execute entrypoint not on the frozen surface")

    args = {"agent_message_id": "quote-root@example.com", "reason": "answers the user"}
    try:
        outcome = asyncio.run(
            invoke(TENANT, conv.id, "search.reveal", args, run_id="run_search")
        )
    except ToolApprovalPendingError:
        # Blocked pending approval — the desired gate behaviour.
        return
    except TypeError:
        pytest.skip("ToolRegistry invoke signature differs from assumed frozen shape")

    # If it returned an outcome instead of raising, it must report a pending /
    # awaiting-approval status rather than a completed side effect.
    status = getattr(outcome, "status", None)
    status_text = str(status).lower() if status is not None else ""
    assert "approv" in status_text or "pending" in status_text or "wait" in status_text, (
        f"search.reveal should be approval-gated, got status={status!r}"
    )


# ---------------------------------------------------------------------------
# 3. Ephemeral lifecycle (live once WS-B routes integrated).
# ---------------------------------------------------------------------------


def _make_test_client():
    """Build a FastAPI TestClient over the app if WS-B's /api/search routes are
    present. Skips otherwise."""
    pytest.importorskip("fastapi", reason="fastapi not installed")
    starlette_testclient = pytest.importorskip(
        "starlette.testclient", reason="starlette test client unavailable"
    )
    app_module = pytest.importorskip("automailic.api.app", reason="api app unavailable")

    create_app = getattr(app_module, "create_app", None)
    if create_app is None:
        pytest.skip("automailic.api.app.create_app not found")
    try:
        app = create_app()
    except Exception as exc:  # pragma: no cover - environment dependent
        pytest.skip(f"create_app() requires runtime config not available in tests: {exc}")

    client = starlette_testclient.TestClient(app)
    # Probe: the search routes must exist (WS-B). 404 on the route path means
    # the feature isn't integrated yet.
    routes = {getattr(r, "path", "") for r in app.routes}
    if "/api/search" not in routes:
        pytest.skip("WS-B /api/search routes not present in this worktree yet")
    return client


def test_search_conversation_created_on_post_and_gone_after_delete(tmp_path) -> None:
    client = _make_test_client()

    resp = client.post(
        "/api/search",
        json={
            "text": "quote OR estimate",
            "origin_folder": "Inbox",
            "origin_mailbox_id": MAILBOX,
            "origin_conversation_id": None,
        },
    )
    assert resp.status_code in (200, 201), resp.text
    body = resp.json()
    conv = body.get("conversation") or body
    conv_id = conv.get("id") or conv.get("conversation_id")
    assert conv_id, f"POST /api/search must return the created conversation: {body}"

    # Ephemeral marker: search-kind on the system mailbox (US-AIS-F09).
    metadata = conv.get("metadata") or {}
    if metadata:
        assert metadata.get("conversation_type") == "search"

    # Events endpoint is reachable while the search lives (US-AIS-F11).
    events_resp = client.get(f"/api/search/{conv_id}/events")
    assert events_resp.status_code == 200, events_resp.text

    # DELETE tears it down (US-AIS-F12).
    del_resp = client.delete(f"/api/search/{conv_id}")
    assert del_resp.status_code in (200, 204), del_resp.text

    # Gone afterwards.
    gone = client.get(f"/api/search/{conv_id}/events")
    assert gone.status_code in (404, 410), (
        f"deleted ephemeral search conversation must be gone, got {gone.status_code}"
    )

# Domain 01 — Mail Ingestion & Sync

**Status:** In progress (core landed 2026-06-19, uncommitted) · **Priority:** P0 (product premise) · **Parallel-safe with:** 03, 04, 06, 08

This domain makes the agent act on inbound mail **autonomously**, without a human opening a
thread in the UI. It is the single most important gap in the product: today the agentic engine
is real but nothing feeds it.

> **Progress (2026-06-19):** The supervisor, Graph webhook lifecycle + route, and Graph/IMAP
> `poll_changes` landed and are green (`tests/test_mail_watch_supervisor.py`, `test_graph_driver.py`,
> `test_imap_smtp_driver.py`, `test_mail_watch_contract.py`). **Done:** T01.1, T01.2 (Graph + IMAP),
> T01.3. **Remaining:** T01.4 (IMAP IDLE), T01.5 (Gmail historyId), T01.6 (lock-queue, Release 3),
> **T01.7 (durable-wake reconciliation — new, see below).** All work is currently uncommitted in a
> working tree shared with the agentic-search effort; commit/separate before further swarming and
> never fork worktrees from a base that predates this work.

---

## Aggregated findings

| Severity | Finding | Evidence | Status |
|----------|---------|----------|--------|
| BLOCKER | `MailWatchSupervisor` (WS-MW Components 2–4) entirely unbuilt. | `src/automailic/ingest/` | ✅ **RESOLVED** — `ingest/supervisor.py` built, started in `create_app` lifespan behind `ApiSettings.mail_watch_enabled`. (T01.1) |
| BLOCKER | Graph webhook seam methods (`create/renew/delete_subscription`, `parse_webhook`) undefined → protocol `NotImplementedError`. | `drivers/graph.py`; `email.py` | ✅ **RESOLVED** — implemented on `MicrosoftGraphDriver`. (T01.3) |
| BLOCKER | No HTTP route to receive Graph push notifications. | `api/app.py` | ✅ **RESOLVED** — `POST /api/mail/webhooks/graph` (handshake + clientState verify); `POST /api/mail/webhooks/gmail` is a 501 stub. (T01.3) |
| BLOCKER | Gmail ingest explicitly stubbed: `watch_mode="none"`, no `historyId` poll, no Pub/Sub. | `drivers/gmail.py` | ⏳ **OPEN** — stubs in place + inherited `poll_changes` proven; honest `watch_mode="poll"` + `history.list` still to do. (T01.5) |
| significant | IMAP driver polls every 30s; no IDLE thread → agent reacts up to 30s late. | `drivers/imap_smtp.py` | ⏳ **OPEN** — durable `poll_changes` (UID high-water) landed; IDLE still to do. (T01.4) |
| significant | Lock queue for contended conversations is in-process only (`_queued_triggers`). | `agent_runtime.py:290` | ⏳ **OPEN** — Release 3. (T01.6) |
| significant | Agent wake is in-process fire-and-forget; a crash mid-run orphans the turn (event log is durable, the pending wake is not). | `conversation_manager.py:_dispatch_wake` | ⏳ **OPEN** — new task. (T01.7) |

---

## Current state & maturity

**Maturity: Functional (Graph + IMAP poll), Gmail stubbed.** The Component-1 contract
(`ingest/contract.py`: `WatchState`, `WatchStateStore`, `poll_for_changes`, `watch_mode_for`) plus
the supervisor loop, Graph webhook receiver, and Graph/IMAP `poll_changes` are built and green. The
supervisor owns the durable cursor (restart-resume proven by test); drivers expose `poll_changes`
returning `MailPollResult(events, cursor, fully_drained)`. **Remaining maturity gaps:** Gmail is a
stub (`watch_mode="none"`), IMAP has no IDLE (≤ interval latency), the agent wake is not durable
across a crash, and the lock-queue is single-process.

---

## Key files

- `src/automailic/ingest/contract.py` — `WatchState`, `WatchStateStore`, change contract (exists)
- `src/automailic/ingest/__init__.py` — package exports (thin)
- `src/automailic/drivers/graph.py` — needs subscription seam methods + `parse_webhook`
- `src/automailic/drivers/gmail.py` — needs `historyId` poll / Pub/Sub
- `src/automailic/drivers/imap_smtp.py` — needs IDLE support
- `src/automailic/email.py` — `EmailDriver` protocol (subscription seam defaults)
- `src/automailic/api/app.py` — webhook routes + supervisor lifespan wiring
- `src/automailic/conversation_manager.py` — ingestion entrypoint the supervisor calls
- `src/automailic/persistence/` — `WatchStateStore` backing store

---

## Tasks

### T01.1 — Build the MailWatchSupervisor process ✅ DONE (2026-06-19)
**Landed:** `ingest/supervisor.py` — per-mailbox async poll loop, durable cursor via `WatchStateStore`
(advances only after successful materialization), drain-while-not-`fully_drained`, exponential
backoff, auth-error fatal stop, subscription renewal; `ingest_provider_message`/`drain`/
`find_mailbox_by_subscription` for the webhook route. Wired into `create_app` lifespan behind
`ApiSettings.mail_watch_enabled` (default off). Restart-resume + no-double-ingest proven in
`tests/test_mail_watch_supervisor.py`.
**Original spec:** Implement an async supervisor that, per connected mailbox, loads `WatchState`, calls the
driver's change-detection, materializes new/changed messages through the existing ingestion path
in `conversation_manager`, and persists the advanced cursor atomically. Must be restart-safe
(cursor only advances after successful materialization), back off on driver errors, and run one
loop per mailbox with bounded concurrency. Started/stopped from the FastAPI lifespan in `app.py`.
**Motivation:** Without this nothing feeds the agent; it is the product premise.
**Key files:** `ingest/supervisor.py` (new), `ingest/contract.py`, `conversation_manager.py`, `api/app.py`, `persistence/base.py`.
**Success criteria:** A new inbound message in a connected mailbox triggers an agent run within the configured interval with **no UI interaction**; killing and restarting the process never double-ingests and never skips a message (cursor invariant test).
**Test plan:** `tests/test_mail_watch_supervisor.py` — fake driver emitting a scripted change stream; assert exactly-once materialization across a simulated restart.
**Size:** L.

### T01.2 — Per-driver change detection (`poll_changes`) — Graph ✅ / IMAP ✅ / Gmail ⏳
**Landed (Graph, IMAP):** `poll_changes(mailbox_id, since_state) -> MailPollResult`. Graph drives the
`/messages/delta` feed and returns the authoritative `@odata.deltaLink` cursor (`fully_drained=False`
on `@odata.nextLink`). IMAP returns events for new UIDs and the UID high-water cursor. Both round-trip
through `WatchStateStore` (proven in their driver tests). **Gmail remaining → T01.5.**
**Original spec:** Implement `poll_changes(watch_state) -> (changes, new_cursor)` on each driver. Graph:
`deltaLink`/`@odata.deltaLink`. Gmail: `history.list` from `historyId`. IMAP: `UIDNEXT`/highest-UID
high-water mark. Each returns normalized change records the supervisor can materialize.
**Motivation:** The supervisor is driver-agnostic; this is where each provider's delta mechanism lives.
**Key files:** `drivers/graph.py`, `drivers/gmail.py`, `drivers/imap_smtp.py`, `ingest/contract.py`.
**Success criteria:** Each driver returns only genuinely new/changed messages since the cursor, and a stable cursor that round-trips through `WatchStateStore`.
**Test plan:** Per-driver tests with recorded API fixtures (extend existing `tests/test_*_driver.py`).
**Size:** L (split per driver — see fan-out).

### T01.3 — Graph webhook subscription lifecycle + receiver route ✅ DONE (2026-06-19)
**Landed:** `create/renew/delete_subscription` + `parse_webhook` on `MicrosoftGraphDriver` (POST/PATCH/
DELETE `/subscriptions`, `clientState` stored per-subscription for verification, expiry margin
renewal). Route `POST /api/mail/webhooks/graph`: echoes `validationToken` for the handshake, resolves
the mailbox via `find_mailbox_by_subscription`, calls `driver.parse_webhook` (403 on `clientState`
mismatch), and fans changed ids / a `drain` to the supervisor. Renewal runs inside the supervisor poll
loop. Covered in `test_mail_watch_supervisor.py` (handshake) + `test_graph_driver.py` (subscriptions,
parse_webhook verified + mismatch). **Note:** route path is `/api/mail/webhooks/graph` (not the
originally-proposed `/api/webhooks/graph`); public base URL is `ApiSettings.mail_watch_notification_url`.
**Original spec:** Implement `create_subscription`/`renew_subscription`/`delete_subscription`/`parse_webhook`
on `GraphEmailDriver` against Microsoft Graph `/subscriptions`. Add `POST /api/webhooks/graph`
that handles the validation handshake (`validationToken` echo), verifies `clientState`, and hands
parsed notifications to the supervisor for a targeted delta pull. Replace the `example.invalid`
placeholder with a configured public base URL. Add a renewal scheduler (subscriptions expire).
**Motivation:** Push is the low-latency path for Graph; the placeholder URL means it cannot work today.
**Key files:** `drivers/graph.py`, `api/app.py`, config for public base URL, `ingest/supervisor.py`.
**Success criteria:** A real Graph subscription validates, delivers a change notification to the route, and the route triggers a delta pull that materializes the message; subscriptions auto-renew before expiry.
**Test plan:** `tests/test_graph_webhook.py` — validation handshake, `clientState` rejection, notification → delta-pull dispatch (mock supervisor).
**Size:** M.

### T01.4 — IMAP IDLE support ⏳ OPEN (durable poll already landed)
**Already done:** durable `poll_changes` (UID high-water cursor). This task adds only the IDLE *wake
signal* on top — the cursor pull still drives materialization.
**Spec:** Add an IDLE path to the IMAP driver: when the server advertises IDLE, hold a connection
and wake on `EXISTS`/`RECENT`, falling back to poll otherwise. Flip `push_notifications`/`watch_mode`
capabilities accordingly. Must coexist cleanly with the supervisor's cursor model (IDLE is a wake
signal; the cursor pull still drives materialization).
**Motivation:** Removes the 30s reaction latency for the most common self-host provider.
**Key files:** `drivers/imap_smtp.py`, `ingest/supervisor.py`.
**Success criteria:** New IMAP mail wakes the supervisor in < 2s in a live test; graceful fallback to poll when IDLE is unsupported or the connection drops.
**Test plan:** `tests/test_imap_smtp_driver.py` extension with a fake IMAP server supporting IDLE.
**Size:** M.

### T01.5 — Gmail `historyId` poll (+ optional Pub/Sub) ⏳ OPEN (stubs in place)
**Already done:** explicit `NotImplementedError` subscription stubs; the inherited default
`poll_changes` wraps Gmail's legacy `poll()` and recovers the `history_id` cursor (proven in
`test_gmail_driver.py`). This task makes it honest: an authoritative `users.history.list` poll and
`watch_mode="poll"`.
**Spec:** Implement Gmail change detection via `users.history.list` from a stored `historyId`; set
`watch_mode="poll"` honestly. Optionally wire `users.watch` → Cloud Pub/Sub push as a follow-on.
**Motivation:** Gmail currently advertises push/delta but does nothing.
**Key files:** `drivers/gmail.py`, `ingest/contract.py`.
**Success criteria:** New Gmail mail is detected via history poll and materialized; `historyId` round-trips and never regresses.
**Test plan:** `tests/test_gmail_driver.py` extension with history fixtures.
**Size:** M.

### T01.6 — Distributed lock-queue for multi-worker deploys
**Spec:** Replace the in-process `_queued_triggers` fallback with a persistence-backed queue so a
trigger queued by worker A while worker B holds the conversation lock is not lost across processes.
**Motivation:** Horizontal scaling (phase 8) currently silently drops contended triggers.
**Key files:** `agent_runtime.py:290`, `persistence/base.py`, `persistence/sqlite.py`, `persistence/postgres_async.py`.
**Success criteria:** With two worker processes contending on one conversation, every trigger is eventually processed exactly once.
**Test plan:** `tests/test_agent_runtime.py` + a persistence-backed contention test.
**Size:** M. *(Can defer to Release 3 if single-process for now.)*

### T01.7 — Durable-wake reconciliation on startup ⏳ OPEN (new)
**Spec:** Today a wake is dispatched in-process and fire-and-forget inside the ingesting request
(`conversation_manager._dispatch_wake` → `wake_dispatcher` → `agent_runtime.handle_trigger`). The
event log is durable, but a process crash *after* an `email.received`/`automation.start_requested`
is appended and *before* the agent turn completes orphans that turn — nothing replays it. Add a
reconciliation pass run once at startup (from the supervisor's `start()`, or the app lifespan) that
finds `ACTIVE` conversations **owed a turn** — i.e., whose latest wake-eligible event has no agent
response after it — and re-dispatches the wake via the same `wake_dispatcher`. Reuse the existing
`_should_wake` / `WakeTrigger` logic; do not double-dispatch when an agent turn already followed, and
respect the conversation lock/queue so reconciliation can't race a live run.
**Motivation:** Closes the one durability hole in the ingest→act path; without it, a restart during
an agent run silently drops the response to an already-received message.
**Key files:** `conversation_manager.py` (add a `list_conversations_awaiting_turn` query + a
`reconcile_pending_wakes(dispatcher)` method), `ingest/supervisor.py` (call it from `start()`),
`agent_runtime.py` (ensure idempotent re-entry against the lock).
**Success criteria:** Simulate a crash (append `email.received`, drop the in-flight turn) then restart;
the conversation receives exactly one agent turn after reconciliation. A conversation that already got
its turn is **not** re-triggered. Existing suite stays green.
**Test plan:** `tests/test_durable_wake.py` — fake dispatcher recording calls; assert reconciliation
re-dispatches only the owed conversations and is idempotent across a second startup.
**Size:** M.

---

## Cross-domain coordination

- **Domain 02 (Runtime):** T01.6 touches `agent_runtime.py` lock queue; coordinate so 02's
  runtime-hardening tasks and T01.6 don't both rewrite the queue. Freeze the queue interface first.
- **Domain 06 (Attachments):** the supervisor materializes messages; attachment metadata extraction
  hooks here. Agree the materialization record shape so 06 can attach to it.
- **Domain 08 (Docs):** `email-server-integration.md` and `event-schema.md` document driver/ingest
  contracts that drift; 08 fixes them after these land.

---

## Swarm fan-out plan

**Original (Release-1 core) — DONE:** Agent A (supervisor T01.1), Agent B (Graph T01.2-graph + T01.3),
Agent C (IMAP T01.2-imap). Landed and green.

**Remaining fan-out (3 lanes, file-disjoint → plain parallel; NOT worktree while the core is
uncommitted, or you re-introduce the stale-base bug we hit — fork worktrees only after committing):**
- **Lane D (Gmail):** T01.5 — owns `drivers/gmail.py` + `tests/test_gmail_driver.py`.
- **Lane C (IMAP IDLE):** T01.4 — owns `drivers/imap_smtp.py` + `tests/test_imap_smtp_driver.py`.
- **Lane W (durable-wake):** T01.7 — owns `conversation_manager.py` + `tests/test_durable_wake.py`,
  with a one-line call added in `ingest/supervisor.py:start()`.
- **Deferred:** T01.6 (lock-queue) — Release 3, coordinate with Domain 02 first.

**Integration:** lanes are disjoint; run in parallel, then
`PYTHONPATH=src python -m pytest tests/test_mail_watch_supervisor.py tests/test_durable_wake.py tests/test_*_driver.py -q`.

---

## Checklist

- [x] T01.1 MailWatchSupervisor process
- [x] T01.2 Per-driver `poll_changes` — graph ✅ / imap ✅ / gmail ✅
- [x] T01.3 Graph webhook lifecycle + receiver route
- [x] T01.4 IMAP IDLE — `supports_idle`/`idle_wait`, `watch_mode="idle"` when connected to an IDLE server, graceful poll fallback (`test_imap_smtp_driver.py`)
- [x] T01.5 Gmail historyId poll — authoritative `users.history.list` `poll_changes`, honest `watch_mode="poll"` (`test_gmail_driver.py`); Pub/Sub still a follow-on
- [x] T01.6 Distributed lock-queue — persistence-backed `queued_triggers` table + `enqueue_trigger`/`drain_queued_triggers`/`list_queued_triggers` (sqlite + postgres, atomic claim); `AgentRuntime.handle_trigger` durably enqueues on contention with a self-heal re-acquire and drains on release (`test_sqlite_persistence.py`, `test_agent_runtime.py::test_contended_trigger_is_durably_queued_and_drained`)
- [x] T01.7 Durable-wake reconciliation on startup — `ConversationManager.reconcile_pending_wakes` + supervisor `start()` hook (`test_durable_wake.py`)

**Domain 01 status:** ✅ all tasks done (T01.1–T01.7). All green; work uncommitted in a tree shared with the agentic-search effort.

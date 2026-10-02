# Domain 02 — Realtime & Agent Runtime

**Status:** Draft · **Priority:** P0 (visible UX) · **Parallel-safe with:** 01, 04, 06

This domain replaces 3-second polling with real streaming, makes the agent interruptible, and
closes correctness holes in the runtime loop. The runtime engine itself is solid; these are
targeted hardening and a delivery-layer upgrade.

---

## Aggregated findings

| Severity | Finding | Evidence |
|----------|---------|----------|
| BLOCKER (UX) | No SSE/WebSocket anywhere. Frontend polls events + branding + secure-inputs every 3s. Agent text appears all-at-once after the poll fires; no token streaming. | `WorkspacePage.tsx:805-811`; `events.py` is record-only |
| BLOCKER (UX) | Stop button is inert — `// no cancel endpoint yet, so inert`; no kill-signal path; a runaway agent cannot be interrupted. | `WorkspacePage.tsx:1687-1698` |
| significant | Multi-tool-call turn is serial; a single `PENDING_APPROVAL` aborts the remaining tool calls in that turn — they are silently dropped and never retried. | `agent_runtime.py:546-556` |
| significant | `PydanticAIModelRunner` ignores `model_override`; rule-assigned models are a silent no-op under that runner. | `agent_runtime.py:146` |
| low | `duration_ms` hardcoded to `0` in `AGENT_RUN_COMPLETED`. | `agent_runtime.py:956` |
| low | `import datetime` possibly missing at module top while `_emit_lock_event` type-hints `datetime` — verify no latent `NameError`. | `agent_runtime.py:21,1019,380` |
| significant | Docs claim a `WS /api/plugin/conversations/{id}/stream` exists; it does not. | `docs/email-client-integration.md` |

---

## Current state & maturity

**Maturity: Solid runtime, missing delivery layer.** The loop, lock-based concurrency, approval
pause/resume, budget guards, and typed event emission are real and tested. The gap is (a) there
is no push transport from the event log to the client, and (b) a handful of edge-case correctness
bugs in tool dispatch and model selection.

---

## Key files

- `src/automailic/agent_runtime.py` — the loop, tool dispatch, model runners
- `src/automailic/events.py` — event records (needs a subscribe/stream seam)
- `src/automailic/api/app.py` — `/api/conversations/{id}/events` (add SSE + cancel)
- `src/automailic/conversation_manager.py` — wake logic
- `frontend/src/pages/WorkspacePage.tsx`, `frontend/src/lib/api.ts` — consumer (coordinate w/ Domain 07)

---

## Tasks

### T02.1 — Server-Sent Events stream for conversation events
**Spec:** Add `GET /api/conversations/{id}/events/stream` (SSE) that emits new events as they are
appended, resuming from a `Last-Event-ID`/`after_sequence` cursor so reconnects don't miss or
duplicate. Back it with an in-process pub/sub fed by the event-append path in `events.py`; for
multi-worker, fall back to a persistence-poll tailer behind the same interface. Keep the existing
GET-list endpoint for cold load.
**Motivation:** Eliminates 3s latency and the triple-poll; foundation for token streaming.
**Key files:** `api/app.py`, `events.py`, `conversation_manager.py`.
**Success criteria:** A connected client receives a new event within ~200ms of append; reconnect
with `Last-Event-ID` replays exactly the missed events; no duplicates.
**Test plan:** `tests/test_api_app.py` SSE test — append events, assert stream ordering and resume.
**Size:** M.

### T02.2 — Cancel / interrupt endpoint
**Spec:** Add `POST /api/conversations/{id}/cancel` that signals the active run to stop at the next
turn boundary (cooperative cancellation), emits a `SYSTEM_NOTE`/`AGENT_RUN_CANCELLED` event, and
releases the conversation lock. Wire the runtime loop to check a cancellation flag between turns
and after tool dispatch. Frontend Stop button (Domain 07) calls this.
**Motivation:** A runaway or wrong-path agent must be stoppable; today it cannot be.
**Key files:** `agent_runtime.py`, `api/app.py`, `events.py` (new event type), `conversation_manager.py`.
**Success criteria:** Cancelling mid-run stops further turns within one turn boundary, releases the
lock, and surfaces a terminal cancelled event; an in-flight tool call completes or is abandoned
safely (no partial side effects beyond the current call).
**Test plan:** `tests/test_agent_runtime.py` — long scripted run, cancel after turn 1, assert no turn 2.
**Size:** M.

### T02.3 — Parallel tool dispatch + approval-safe multi-call turns
**Spec:** When the model returns multiple tool calls in one turn, dispatch independent calls
concurrently (bounded), and when one returns `PENDING_APPROVAL`, **do not drop** the siblings:
either resolve the independent ones and re-queue the pending branch, or hold the whole turn and
resume all calls after approval. Preserve ordering guarantees for calls with side effects.
**Motivation:** Anthropic models routinely emit parallel tool calls; today siblings after a pending
approval are silently lost. Correctness + latency.
**Key files:** `agent_runtime.py:546-556`.
**Success criteria:** A turn with 3 tool calls where call #1 needs approval still executes #2/#3 (if
independent) or resumes all on approval; no call is silently dropped; existing approval tests pass.
**Test plan:** `tests/test_agent_runtime.py` — multi-call turn with a mid-list approval gate.
**Size:** M.

### T02.4 — Honor `model_override` in all model runners
**Spec:** Make `PydanticAIModelRunner.run` respect the `model_override` parameter (or remove the
runner if redundant), so the `assign_model` rule effect is never a silent no-op regardless of which
runner is wired.
**Motivation:** Rule-assigned models silently ignored under the test/default runner.
**Key files:** `agent_runtime.py:146`.
**Success criteria:** A rule with `assign_model` routes the run to the named model under every runner; asserted in tests.
**Test plan:** `tests/test_agent_runtime.py` — assert the runner receives the overridden model id.
**Size:** S.

### T02.5 — Runtime instrumentation fixes
**Spec:** Track real wall-clock `duration_ms` on `AGENT_RUN_COMPLETED`; fix/verify the `datetime`
import; ensure token usage shape matches the corrected event schema (coordinate with Domain 08).
**Motivation:** Observability + removing a latent `NameError` risk.
**Key files:** `agent_runtime.py:956,21,1019`.
**Success criteria:** Completed runs report nonzero, plausible duration; no import/NameError path; event payload shape matches schema doc.
**Test plan:** assertion in existing runtime tests.
**Size:** S.

### T02.6 — (Stretch) Token-level streaming
**Spec:** Stream partial agent text as it generates (pydantic-ai streaming) over the SSE channel as
incremental `AGENT_RESPONSE_DELTA` events, coalesced into the final `AGENT_RESPONSE`.
**Motivation:** Best-in-class chat feel; depends on T02.1.
**Key files:** `agent_runtime.py` (run vs run_stream), `events.py`, `api/app.py`.
**Success criteria:** Text appears progressively; final assembled text equals the concatenated deltas.
**Test plan:** streaming runner test.
**Size:** L. *(Release 3.)*

---

## Cross-domain coordination

- **Domain 07 (Frontend):** owns the consumer side (EventSource, Stop button onClick). Freeze the
  SSE event shape and the cancel endpoint contract (T02.1/T02.2) **before** 07 wires them.
- **Domain 01 (Ingestion):** T01.6 and T02.x both touch the lock queue in `agent_runtime.py`;
  agree who owns the queue refactor (recommend Domain 01 owns the queue, Domain 02 owns the loop).
- **Domain 08 (Docs):** corrects the event-schema shapes and removes the ghost `WS .../stream`
  route after the real SSE lands.

---

## Swarm fan-out plan

Run as **one chat, two agents** (low file overlap — same file `agent_runtime.py`, so coordinate
or use sequential lanes):
- **Agent A (delivery):** T02.1, T02.2 — SSE + cancel (api/app.py + events.py + loop hooks).
- **Agent B (loop correctness):** T02.3, T02.4, T02.5 — tool dispatch, model override, instrumentation.

Because both touch `agent_runtime.py`, prefer **worktree isolation** and integrate B before A's
loop hooks, or run them sequentially in one agent if collision risk is high. T02.6 is a follow-on.

**Verification:** `PYTHONPATH=src python -m pytest tests/test_agent_runtime.py tests/test_api_app.py`.

---

## Checklist

- [x] T02.1 SSE stream
- [x] T02.2 Cancel endpoint
- [x] T02.3 Parallel/approval-safe tool dispatch
- [x] T02.4 Honor `model_override`
- [x] T02.5 Instrumentation fixes
- [x] T02.6 Token streaming — ephemeral `AGENT_RESPONSE_DELTA` event/payload published to the SSE bus (no sequence, never persisted) and coalesced into the durable `AGENT_RESPONSE`; opt-in `AgentRuntimeConfig.stream_tokens`; `StreamingModelRunner` protocol + `PydanticAIModelRunner.run_stream` (pydantic-ai `run_stream`/`stream_text`); runtime `_run_model_turn` falls back cleanly for non-streaming runners (`test_agent_runtime.py::test_token_streaming_emits_deltas_coalesced_into_final_response`)

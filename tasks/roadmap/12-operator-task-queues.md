# Domain 12 — Operator Task Queues

**Status:** In progress (started 2026-06-25) · **Priority:** P1 · **Parallel-safe with:** 01–08, 11

Builds directly on **Domain 09's** agentic search (`docs/agentic-search.md`, the `search.query`/
`search.reveal` tools, the ephemeral `search` conversation). That search renders a **frozen
snapshot** of results. This domain turns the result set into a **live operator task queue**: a
working set the operator churns through that **drains as work completes** — a row that stops
matching the query is evicted, but only at **navigation boundaries** so the operator is never
yanked mid-interaction.

Companion story: `tasks/user-stories/operator-task-queues.md` (`US-OTQ-##` / `US-OTQ-F##`).

---

## Driving scenario

An operator runs a classifier tagging inbound messages that are **placing an order**, and a
`place_order` tool that **requires approval** in the current config. They query *every
conversation from the last day awaiting their acceptance on `place_order`* — one existing
`search.query` call (`tags:["order"]`, `awaiting_approval:true`, `pending_tool:"place_order"`,
`since:"1d"`). They work each row; approving an order makes that conversation stop matching, so
it **disappears as they navigate away**. The queue drains toward empty.

---

## Aggregated findings

| Severity | Finding | Evidence | Status |
|----------|---------|----------|--------|
| significant | Search results are a frozen snapshot — they only change when the **agent** runs another `search.query`; nothing re-evaluates membership. | `useAgenticSearch.ts:45` `extractSearchResults` (latest event wins) | ⏳ T12.2/T12.3 |
| significant | A queued conversation isn't workable from the queue — rows only expand a read-only body on an approved reveal; no path to open the thread and approve `place_order`. | `SearchResults.tsx` (reveal-only inline body) | ⏳ T12.3 |
| significant | The launch filter is never retained, so the queue can't be re-run deterministically without re-asking the LLM. | `search.query` output carries no filter echo | ⏳ T12.1 |
| info | The query itself already supports the whole scenario (`tags` + `awaiting_approval` + `pending_tool` + `since`). | `search_tools.py:163` `SearchService.query` | ✅ reused as-is |

---

## Current state & maturity

**Maturity: brownfield on a solid base.** `SearchService.query(args, ctx)` (`search_tools.py:163`)
is a pure function of the filter dict + ctx, so re-evaluation is "call it again with the same
args" — no agent turn. The frontend search hook (`useAgenticSearch.ts`) already owns the
four-state machine, the ephemeral conversation, and the result list. The work is **one additive
backend echo + one agent-less requery endpoint**, then the frontend live-queue behaviour layered
over the existing hook. No change to the `search.query` filter contract.

---

## Key files

- `src/automailic/search_tools.py` — echo the **resolved filter** in `search.query`'s output (T12.1).
- `src/automailic/api/app.py` — new agent-less `POST /api/search/{id}/requery` (T12.1).
- `frontend/src/lib/api.ts` / `types.ts` — `requerySearch` helper + `SearchSession.filter` (T12.2).
- `frontend/src/features/workspace/useAgenticSearch.ts` — capture filter, live `queueResults`,
  `requery()` + diff, pin/evict (T12.2/T12.3).
- `frontend/src/components/SearchResults.tsx` / `pages/WorkspacePage.tsx` — clickable rows that
  open the thread; navigate-away re-evaluation; pinned open row (T12.3).
- `tests/test_search_api.py` / `test_search_service.py` — requery membership + echo (T12.1).

---

## Tasks

### T12.1 — Deterministic re-query (backend)
**Spec:** Echo the resolved `_QueryParams` as `filter` in `search.query`'s output. Add
`POST /api/search/{id}/requery` taking `{filter}`, building a `ToolExecutionContext` and calling
`SearchService.query(filter, ctx)` directly (no agent/LLM turn), returning `{results, total,
truncated}` — the identical code path the agent uses.
**Success criteria:** requery with a captured filter returns current membership; approving a
queued `place_order` makes that conversation absent on the next requery.
**Test plan:** echo present in `query` output; requery endpoint returns fresh rows; awaiting →
approved drops the row.
**Size:** S.

### T12.2 — Capture filter + live queue state (frontend)
**Spec:** Extend `SearchSession` with the captured `filter`; pull it from the latest completed
`search.query` event. Add a `requerySearch` API helper and a `queueResults` state seeded from the
agent's first results, with a `requery()` that calls the endpoint and **diffs**.
**Success criteria:** after the agent's first query, the session holds a replayable filter and a
manual `requery()` refreshes `queueResults` without an agent turn.
**Size:** M.

### T12.3 — Navigate-away eviction + pinned open row (frontend)
**Spec:** Queue rows become clickable → open the conversation thread (`ExpandedThread`) with the
queue still active behind it. On navigate-away (back-to-list / row→row) call `requery()`, diff,
and **evict** non-matching rows **except** the row being left, which stays **pinned** until fully
off it. Re-evaluation is navigation-triggered, never polled.
**Success criteria:** approving a queued order then navigating back removes that row; the open row
is never pulled mid-interaction; the queue drains to empty.
**Size:** M.

### T12.4 — Polish & guardrails
**Spec:** Empty-queue "Queue clear ✓" state; wire the insertion policy (full-diff so new matches
appear — the story's proposed default); RTL tests for evict-on-navigate, pin-open, drain-to-empty.
**Size:** S.

---

## Cross-domain coordination

- **Domain 09 (Search/RAG):** owns `search.query`/`search_tools.py`. T12.1 is purely additive
  (an output echo + a new endpoint); the filter contract is unchanged.
- **Domain 07 (Frontend):** the queue reuses `ExpandedThread` + its approval gate when a row is
  opened; coordinate on the WorkspacePage search/thread coexistence.
- **Domain 04 (Rules):** the `order` tag is a classifier signal ([[rules-engine-classifier-design]]);
  the queue only filters on it.

---

## Checklist

- [x] T12.1 Deterministic re-query — `search.query` echoes the resolved `filter`
  (`_params_to_filter`); agent-less `POST /api/search/{id}/requery` replays it via
  `SearchService.query` directly (`test_search_service.py` echo + replay-drops-approved-row;
  `test_search_api.py` endpoint + non-search-conversation rejection).
- [x] T12.2 Capture filter + live `queueResults` state — `SearchSession.filter` +
  `requerySearch` helper + `useAgenticSearch` seeds the queue from the agent and replaces
  it only on a NEW agent query (content-signature guard), never while a row is open.
- [x] T12.3 Navigate-away eviction + pinned open row — clickable rows open a
  `QueuedConversationView` (reuses `ConversationTimeline` + the conversation approve route,
  so the operator can approve `place_order` in place); `onBack`/row-switch calls
  `leaveQueueConversation` → clears the pin → `requeryQueue` (full diff) → stale row drops.
  Re-evaluation is navigation-triggered, never polled.
- [x] T12.4 Polish — empty "Queue clear ✓" state; full-diff insertion (new matches appear,
  the story's default). **No RTL:** the frontend has no test harness (zero `*.test.*`, no
  vitest/RTL); verified via `npm run check` (typecheck + vite build, green).

**Domain 12 status:** ✅ complete (T12.1–T12.4). Backend green
(`test_search_service.py` + `test_search_api.py`, 45 passed with `test_tool_schemas.py`);
frontend typechecks + builds. The one deliberate scope note: the queued conversation is
worked through its `ConversationTimeline` (full agentic interaction incl. approvals) rather
than the folder-bound `ExpandedThread`, which is keyed to the main `conversationId` machinery
and would need a larger generalization to host an arbitrary conversation.

# Agentic Inbox Search — Implementation Plan & Swarm Decomposition

Companion to `docs/agentic-search.md` and `tasks/user-stories/agentic-inbox-search.md`.
This plan partitions the build into work streams sized for **parallel worktree agents**,
with a frozen contract so streams can build concurrently against the spec and be merged
by an integrator.

## Frozen contracts (the seam — every stream builds to this)

These are the interface boundaries. Implement to them exactly; do not change a shared
signature without updating this section first.

### Backend

```python
# persistence/base.py  (sync Protocol + async Protocol; impl in sqlite.py, postgres.py)
def search_messages(self, tenant_id: str, *, mailbox_ids: list[str] | None = None,
    folders: list[str] | None = None, tags: list[str] | None = None,
    since: datetime | None = None, until: datetime | None = None,
    text: str | None = None, conversation_ids: list[str] | None = None,
    limit: int = 200) -> list[MessageRecord]: ...

# search_tools.py (NEW)
class SearchService:
    def __init__(self, persistence, conversation_manager): ...
    async def query(self, args: dict, ctx: ToolExecutionContext) -> dict   # search.query
    async def reveal(self, args: dict, ctx: ToolExecutionContext) -> dict   # search.reveal
async def register_search_tools(tool_registry, tenant_id, service) -> list[ToolDefinition]

# search.query I/O and search.reveal I/O: see docs/agentic-search.md §4.2
```

```
# api/app.py routes
POST   /api/search                  body {text, origin_folder, origin_mailbox_id, origin_conversation_id} -> {conversation}
GET    /api/search/{id}/events
WS     /api/search/{id}/stream
POST   /api/search/{id}/chat        body {text}
POST   /api/search/{id}/approve     body {approval_request_id, decision}
DELETE /api/search/{id}
```

Search conversation marker: `metadata["conversation_type"] = "search"`, mailbox
`__system__`, excluded from `mail` and `chat` list filters (`api/app.py` ~601 and
`conversation_manager.list_conversations`).

### Frontend (`frontend/src/lib/types.ts`, `api.ts`, `pages/WorkspacePage.tsx`)

```ts
type SearchState = "idle" | "running" | "collapsed" | "expanded";
interface SearchResult { agentMessageId, conversationId, mailboxId, subject, snippet,
  from, date, tags: string[], pendingTool: string|null, score: number }
interface SearchSession { conversationId, query, originFolder, originMailboxId }
// api.ts: createSearch(), searchEvents(), searchStream(), searchChat(), searchApprove(), dismissSearch()
```

Reveal event contract (backend → frontend over the stream): an event of type
`search.reveal` (or tool result tagged so) carrying `agent_message_id`; the frontend
collapses + expands + scrolls to that row.

---

## Work streams (swarm)

Four parallel streams, each a worktree agent. Ownership is partitioned to minimize file
collisions: **WorkspacePage.tsx is owned only by WS-C; api/app.py only by WS-B;
persistence + search_tools only by WS-A; tests only by WS-D.** `builtin_skills.py` is
touched by WS-A only.

### WS-A — Search corpus + `search.query`/`search.reveal` tools (backend data layer)
**Owns:** `persistence/base.py`, `persistence/sqlite.py`, `persistence/postgres_async.py`,
`search_tools.py` (new), `builtin_skills.py`.
1. Add `search_messages` to sync + async persistence protocols (US-AIS-F06).
2. Implement in SQLite (indexed filters + boolean/substring text) and Postgres
   (same semantics, `tsvector`-ready) (US-AIS-F07/F08).
3. `SearchService.query` — apply filters; for `awaiting_approval`, join
   `conversation_manager.get_pending_approvals_all` and surface `pending_tool`
   (US-AIS-F01/F02). Agent-driven ranking now; stable schema for vector later (F04).
4. `SearchService.reveal` — `side_effects=true`, returns the reveal payload (F03).
5. Register both via `register_search_tools`; add a `Search` skill bundle in
   `builtin_skills.py` that auto-activates for `search`-kind conversations (F05).
6. Unit tests for `search_messages` (sqlite) + `SearchService.query` filter logic.
**Depends on:** nothing (pure backend). **Blocks:** WS-B (tool wiring), WS-D.

### WS-B — Ephemeral search conversation + API/streaming (backend service layer)
**Owns:** `api/app.py`, `conversation_manager.py`, `domain.py` (search-kind bits),
`agent_runtime.py` (tool loading for search kind).
1. Introduce `search` conversation kind (metadata marker) + exclusion from `mail`/`chat`
   filters in `conversation_manager.list_conversations` and `api/app.py` (US-AIS-F09).
2. Wire the search agent to load **only** `search.query` + `search.reveal` for
   search-kind conversations (auto-activate the Search skill) (US-AIS-F05).
3. `POST /api/search` — create conv, seed origin context as a system event, append user
   chat event, dispatch wake (US-AIS-F10).
4. `GET events`, `WS stream`, `POST chat`, `POST approve` as thin wrappers over existing
   conversation plumbing (US-AIS-F11).
5. `DELETE /api/search/{id}` — delete ephemeral conversation (US-AIS-F12).
6. Route-level tests (create → wake → event present; delete → gone).
**Depends on:** WS-A tool names/registration (build to the frozen contract; integrate
after WS-A merges). **Blocks:** WS-C (API shape), WS-D.

### WS-C — Frontend search bar, results, reveal (frontend)
**Owns:** `frontend/src/lib/types.ts`, `frontend/src/lib/api.ts`,
`frontend/src/pages/WorkspacePage.tsx`, new components under `frontend/src/`.
1. Add `SearchState`/`SearchResult`/`SearchSession` types + `api.ts` helpers.
2. `<SearchBar>` four-state machine + `x` dismiss in the toolbar (US-AIS-01..05).
3. On submit: `createSearch` with current folder/mailbox/conversation as origin;
   subscribe to stream; deselect (but remember) folder/chat (US-AIS-02/11).
4. `<SearchResults>` rendered in the message-list area while a search is active; row
   shows subject/sender/date/snippet/tags/pendingTool (US-AIS-07/10).
5. EXPANDED state reuses the existing timeline + chat component scoped to the search
   conversation (US-AIS-03/04/06).
6. On `search.reveal` approval event: collapse, expand the target row inline (full body
   via existing inspect-body parity), scroll into view (US-AIS-08/09).
7. `x`: `dismissSearch` (DELETE), restore remembered selection (US-AIS-05).
**Depends on:** WS-B API shape (build to frozen contract; integrate after WS-B).

### WS-D — Tests, acceptance & docs glue
**Owns:** `tests/` (new files only), minor doc cross-links.
1. Extend `tests/test_tool_schemas.py` (already present, uncommitted) to cover
   `search.query` + `search.reveal` strict schemas.
2. Integration test of the driving user story end-to-end at the service layer:
   stored messages + a `WAITING_APPROVAL` conversation → `search.query({semantic, since,
   awaiting_approval})` returns the expected task-queue row with `pending_tool`.
3. `search.reveal` approval-gating test (blocked until approved).
4. Ephemeral lifecycle test (created on POST, gone after DELETE).
**Depends on:** WS-A + WS-B (integrate last).

---

## Sequencing & integration

```
        WS-A ──┐
               ├──► integrate ──► WS-B ──┐
        (spec) │                          ├──► integrate ──► WS-C ──► WS-D ──► merge to branch
        WS-C ──┘ (builds to frozen FE contract in parallel, integrated after WS-B)
```

- All four start in parallel **worktrees** against the frozen contracts above.
- Integration order: **A → B → C → D** (data → service → UI → tests).
- Integrator (the orchestrator) resolves the few expected seams: tool registration
  call site (A↔B), API helper names (B↔C), test fixtures (A/B↔D).
- Each stream must keep `PYTHONPATH=src` tests green for the files it owns before handoff
  (see `[[dev-workflow]]`).

## Risk notes

- **Only real new infra:** `search_messages` persistence query (WS-A). Everything else
  reuses existing conversation/event/approval/stream machinery.
- **Highest-churn file:** `WorkspacePage.tsx` (1.9k lines) — sole-owned by WS-C to avoid
  merge thrash.
- Keep `search.query` ranking dumb-but-correct now; the schema is the contract that lets
  a vector backend land later without UI/agent changes.

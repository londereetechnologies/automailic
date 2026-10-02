# Agentic Inbox Search

> **Status: partially implemented (as of 2026-06-25).** The agentic search bar, the short-lived
> search agent, the `search.query`/`search.reveal` tools, and the ephemeral result-set conversation
> are **built**. The **RAG / hybrid-vector retrieval** described here (semantic ranking, embeddings,
> index-at-ingest) is **planned, not yet implemented** — it is Domain 09 of the hardening roadmap.
> Treat retrieval-quality claims below as the target design, not current behaviour.

## 1. Overview

The inbox gains a search bar that is not a search bar. Typing into it and pressing
enter does not run a provider query — it spins up a short-lived **search agent** and
hands it the user's natural-language request. The agent calls a single rich
`search.query` tool (boolean + tag + metadata + RAG-style filters, plus an
"open-tasks awaiting review" filter sub-keyed by tool name) and renders its findings
into the email conversation list, which temporarily stops showing the selected folder
and shows the result set instead.

The interaction is designed to feel like a fast filter but behave like a conversation:

- The user types what looks like a boolean query and hits enter.
- The agent runs, the typed text **collapses into the bar** as a compact summary, the
  current folder/chat is **deselected**, and the **conversation list shows results**.
- If unsatisfied, the user **clicks the bar to expand** it, revealing the live agentic
  search state (the timeline of the agent's tool calls + a chat input). They can ask
  follow-ups; the agent can refine, **reveal** specific messages (an approval-gated
  action), or just answer questions.
- The user **dismisses** the search with an `x` to the right of the bar, restoring the
  previously selected folder/chat.

The agent always knows **which folder/chat the user was looking at before searching**,
so "messages like the ones in this folder" and "narrow to what I'm looking at" work.

### Driving user story

> "I want to get into the weeds of responding to quote requests from customers. I want
> to know which messages sent today are requesting quotes, and have an active tool call
> that is awaiting approval."

This decomposes into a single `search.query` call combining: a RAG/semantic predicate
("requesting quotes"), a date filter (`since=today`), and an open-tasks filter
(`awaiting_approval=true`) optionally sub-filtered by tool name. The result is a
working **task queue** the user can churn through.

## 2. Design decisions (locked)

| # | Decision | Choice |
|---|----------|--------|
| D1 | RAG retrieval strategy | **Hybrid, index later.** Ship agent-driven retrieval now behind a stable tool contract; a vector backend can slot in behind `search.query` later without changing the UI or agent contract. |
| D2 | Search corpus | **Stored/ingested messages only** — `MessageRecord`s already persisted by Automailic, enriched with our tags + automation state. (Future: optional live-mailbox fan-out behind the same tool.) |
| D3 | Agent conversation model | **New ephemeral `search` conversation kind.** Transient, not listed in the chats tab; its event stream powers the expandable search panel. |
| D4 | Result reveal | **Approval-gated.** The agent's `search.reveal` is a tool call the user approves. On approval the panel collapses to results, the target message expands, and the results list scrolls/navigates to it. |
| D5 | Tool shape | **One `search.query` + one `search.reveal`.** All filters live on `search.query`; reveal is a separate approval-gated tool. |
| D6 | Panel UI | **Reuse the thread-panel timeline + chat component**, scoped to the search conversation, for the expanded state. |

## 3. UX states

The search bar is a small state machine. One component, four states.

```
            type + Enter                  click bar
 ┌────────┐ ──────────────► ┌──────────┐ ─────────► ┌──────────┐
 │ IDLE   │                 │ COLLAPSED │            │ EXPANDED  │
 │ (empty │ ◄────────────── │ (summary  │ ◄───────── │ (timeline │
 │  bar)  │   click x       │  + spinner│   reveal/  │  + chat)  │
 └────────┘                 │  /results)│   click bar└──────────┘
      ▲                     └──────────┘
      │            click x (dismiss) from any active state
      └──────────────────────────────────────────────────────────
```

- **IDLE** — empty bar reading `Search your inbox…`. Folder/chat selection is normal.
  No search conversation exists.
- **RUNNING → COLLAPSED** — on submit, the bar shows the compressed query (chips:
  `quotes`, `today`, `awaiting approval`) + a working spinner. The previously selected
  folder/chat is deselected (visually) but remembered. The conversation list area shows
  the agent's results as they stream in.
- **EXPANDED** — clicking the collapsed bar drops a panel that renders the search
  conversation's timeline (tool calls, agent messages) plus a chat input for follow-ups.
  Results remain visible below/behind. Clicking the bar again re-collapses.
- **DISMISSED** — the `x` to the right tears down the ephemeral search conversation,
  clears results, and restores the remembered folder/chat selection.

### Reveal interaction (D4)

When the agent decides a specific message answers the user, it calls
`search.reveal(agent_message_id)`. This is approval-gated:

1. An approval widget appears in the expanded timeline.
2. User approves.
3. Panel collapses to COLLAPSED; the results list scrolls to the target row and expands
   it inline (full body via existing `message.inspect_body` parity); focus/scroll
   navigates to it.

Reveal never silently yanks the user somewhere — it always passes through the approval
gate, consistent with `[[approval-authorization]]` (all HITL rides the tool-approval gate).

## 4. Architecture

### 4.1 Data flow

```
User types ──► POST /api/search (creates ephemeral `search` conversation,
                                  seeds context with prior folder/chat,
                                  appends user chat event, dispatches wake)
                         │
                         ▼
               Agent runtime runs the search conversation
                         │  loads only: search.query, search.reveal
                         ▼
               search.query(filters) ──► SearchService
                         │                    │
                         │                    ├─ Persistence.search_messages(filters)   ◄── NEW
                         │                    ├─ tag / mailbox / metadata / date filters
                         │                    ├─ boolean text match
                         │                    ├─ open-tasks join (get_pending_approvals_all)
                         │                    │    └─ sub-filter by pending tool name
                         │                    └─ semantic rank (agent-driven now; vector later)
                         ▼
               Tool result = ranked [{agent_message_id, conversation_id, snippet,
                                       mailbox, tags, pending_tool?}]
                         │
            SSE/WS stream of events ──► Frontend renders results + timeline
                         │
               search.reveal(agent_message_id)  (approval-gated)
                         ▼
               Event tells UI to expand + navigate to that message
```

### 4.2 Backend contracts

**New conversation kind.** Today `kind` is inferred as `mail` vs `chat` from whether
`mailbox_id == __system__` (`api/app.py:601`). We add an explicit ephemeral kind.

- `ConversationRecord.metadata["conversation_type"] = "search"`.
- Search conversations are created on `__system__` mailbox (like chats) but tagged
  `search` so they are **excluded** from both the `chat` and `mail` listing filters and
  never appear in the chats tab.
- Lifecycle: created on `POST /api/search`, torn down (deleted) on dismiss
  (`DELETE /api/search/{id}`) via existing `delete_conversation`. Ephemeral — no history.
- Seeded context: a `CONVERSATION_CREATED`-adjacent system event records
  `origin_folder` / `origin_mailbox_id` / `origin_conversation_id` so the agent prompt
  can state "the user was viewing folder X".

**New persistence method** (the one real gap — no cross-conversation message query exists):

```python
# persistence/base.py — sync + async protocols, implemented in sqlite.py & postgres.py
def search_messages(
    self,
    tenant_id: str,
    *,
    mailbox_ids: list[str] | None = None,
    folders: list[str] | None = None,
    tags: list[str] | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    text: str | None = None,          # naive boolean/substring now; FTS/vector later
    conversation_ids: list[str] | None = None,
    limit: int = 200,
) -> list[MessageRecord]: ...
```

SQLite implementation: a `LIKE`-based boolean evaluator over subject/body + indexed
filters. Postgres: same semantics, leaving room for `tsvector` / `pgvector` later (D1).
The signature is the **stable contract**; the body can be upgraded without touching
callers.

**`search.query` tool** (`search_tools.py`, new module; registered via a `Search`
built-in skill bundle in `builtin_skills.py`, but **auto-activated** for `search`-kind
conversations so it's always available there).

```jsonc
// search.query input
{
  "text": "string | null",            // boolean expression, e.g. "quote OR estimate"
  "semantic": "string | null",         // RAG-style intent, e.g. "requesting a quote"
  "tags": ["string"],                  // message tags (any-of)
  "mailbox_ids": ["string"],
  "folders": ["string"],
  "since": "ISO8601 | relative (today, 7d) | null",
  "until": "ISO8601 | null",
  "awaiting_approval": "bool | null",  // open tasks: WAITING_APPROVAL + pending_approvals>0
  "pending_tool": "string | null",     // sub-filter task queue by the blocked tool name
  "scope_to_origin": "bool",           // narrow to the folder the user came from
  "limit": "int (default 50)"
}
// search.query output
{
  "results": [{
    "agent_message_id": "string",
    "conversation_id": "string",
    "mailbox_id": "string",
    "subject": "string",
    "snippet": "string",
    "from": "string",
    "date": "ISO8601",
    "tags": ["string"],
    "pending_tool": "string | null",   // present when this row is an open task
    "score": "number"
  }],
  "total": "int",
  "truncated": "bool"
}
```

Open-tasks path: when `awaiting_approval=true`, join against
`conversation_manager.get_pending_approvals_all(tenant_id)` →
`list[(ConversationRecord, Event)]`; expose the blocked tool name as `pending_tool`
(and filter by it if `pending_tool` set). This makes the result list behave as a
per-tool task queue.

> **Contract note (resolved during impl — WS-D finding #1).**
> `ApprovalRequestedPayload` (events.py:251) has **no** `tool_name` field — it carries
> `action_type`, `description`, `target_call_id`. Resolve `pending_tool` by following
> `target_call_id` to the matching tool-call event (`ToolCallBlockedPayload` /
> `ToolCallStartedPayload` at events.py:214/240, both carry `tool_name`) within the
> conversation's event list. Fall back to `action_type` only if `target_call_id` is null.
>
> Two more WS-D findings to honor at integration: (2) the registry execution entrypoint
> is `ToolRegistry.invoke_tool` (tool_framework.py:408); (3) the `search.query` output
> `from` key is a Python keyword — the Pydantic output model must declare
> `Field(alias="from")`.

**`search.reveal` tool** — input `{ "agent_message_id": "string", "reason": "string" }`,
`side_effects=true` so it is approval-gated by default; emits a domain event the UI
listens for. `required_permission` left null (single-user) per `[[approval-authorization]]`.

**API routes** (`api/app.py`):

```
POST   /api/search                     → create ephemeral search conv, seed origin, wake agent
                                          body: { text, origin_folder, origin_mailbox_id,
                                                  origin_conversation_id }
GET    /api/search/{id}/events          → event history (reuses conversation events)
WS     /api/search/{id}/stream          → live stream (reuses plugin stream machinery)
POST   /api/search/{id}/chat            → follow-up message (reuses chat append)
POST   /api/search/{id}/approve         → approve/deny a reveal (reuses approval route)
DELETE /api/search/{id}                 → dismiss + delete ephemeral conversation
```

Where possible these are thin wrappers over the existing
`/api/conversations/{id}/...` plumbing — search reuses the conversation event/stream/
approval machinery rather than forking it.

### 4.3 Frontend contracts

New types in `frontend/src/lib/types.ts` + helpers in `api.ts`:

```ts
type SearchState = "idle" | "running" | "collapsed" | "expanded";
interface SearchResult { agentMessageId: string; conversationId: string;
  mailboxId: string; subject: string; snippet: string; from: string; date: string;
  tags: string[]; pendingTool: string | null; score: number; }
interface SearchSession { conversationId: string; query: string;
  originFolder: {id:string;name:string}|null; originMailboxId: string|null; }
```

`WorkspacePage.tsx` changes (the toolbar currently has **no** search bar — greenfield):

- Add `<SearchBar>` to the toolbar with the four-state machine and an `x` dismiss button.
- On submit: `POST /api/search` with the current `currentFolder` / `currentMailboxId` /
  `conversationId` as origin; transition to RUNNING; subscribe to the stream.
- While a search is active: the message-list area renders `<SearchResults>` instead of
  the folder's `messages`; the sidebar selection is visually deselected but state is
  retained for restore.
- EXPANDED renders the **existing thread-panel timeline + chat** component
  (`buildTimeline(events)` + chat input), pointed at the search conversation.
- On a `search.reveal` approval event: collapse to COLLAPSED, expand the target row in
  `<SearchResults>`, scroll it into view.
- `x`: `DELETE /api/search/{id}`, restore remembered folder/chat selection, back to IDLE.

## 5. Security & guardrails

- The search agent loads **only** `search.query` + `search.reveal` — no compose/send/
  mutate tools — so a search can never take an outbound action.
- `search.query` is read-only and tenant-scoped; all persistence queries pass `tenant_id`.
- `search.reveal` rides the standard approval gate; nothing navigates the user without an
  approved tool call (D4).
- Ephemeral conversations are deleted on dismiss; no accumulation of search history (D3).
- Corpus is stored messages only — no live provider calls from search, so no new
  exfiltration surface.

## 6. Future (explicitly deferred)

- Vector/`pgvector` backend behind `search.query` (D1 hybrid promise).
- Live-mailbox fan-out as an opt-in corpus expansion.
- Saved/resumable searches (persisted `search` kind).
- Cross-mailbox multi-tenant search.

## 7. Related

- `[[unified-mail-timeline-ui]]` — the timeline+chat component reused here.
- `[[approval-authorization]]` — the gate `search.reveal` rides.
- `[[email-representation-design]]` — `agent_message_id`, snippets, body inspection parity.
- `docs/mail-ui.md` §Search — supersedes the "delegate to provider search" sketch.

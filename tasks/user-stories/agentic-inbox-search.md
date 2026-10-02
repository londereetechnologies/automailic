# Agentic Inbox Search — Requirements

**Status:** Draft for implementation (2026-06-19). Companion to `docs/agentic-search.md`.
Supersedes the "delegate to provider search" sketch in `docs/mail-ui.md` §Search.

**Thesis.** The inbox search bar is a disguised agent launcher. Typing a boolean-looking
query starts an ephemeral **search agent** that calls one rich `search.query` tool and
renders results into the conversation-list area. The bar collapses to a summary while the
agent works, expands on click to reveal the live agent timeline + chat for refinement, and
is dismissed with an `x`. Revealing a specific message is an approval-gated tool call.

**ID scheme:** `US-AIS-##` (scenario/experience stories), `US-AIS-F##` (net-new functional/
backend capabilities). Grouped into Epics A–E.

---

## Scope Boundary

Per [[scope-boundary-domain-tools]]: email + chat-automation surface only. `search.query`
retrieves and ranks email/conversation records; it does **not** embed vertical logic. The
corpus is **stored/ingested messages only** (D2). Search is **read-only** plus one
approval-gated reveal — no compose/send/mutate tools are loaded.

---

## Epic A — The search bar state machine (experience)

- **US-AIS-01** — As a user, I see a search bar in the inbox toolbar reading
  "Search your inbox…". The bar is empty and inert until I click it. *(IDLE)*
- **US-AIS-02** — As a user, when I type a query and press Enter, the typed text
  **collapses into the bar** as a compact summary (chips for recognized facets), a
  spinner shows the agent is working, the current folder/chat is **deselected**, and the
  conversation-list area begins showing results. *(RUNNING → COLLAPSED)*
- **US-AIS-03** — As a user, when I click the collapsed bar, it **expands** to show the
  live agentic search state: the agent's tool-call timeline plus a chat input. Results
  stay visible. Clicking the bar again re-collapses it. *(EXPANDED)*
- **US-AIS-04** — As a user, I can type follow-up questions in the expanded panel; the
  agent may refine the search, answer questions, or reveal messages.
- **US-AIS-05** — As a user, I dismiss the search with an `x` to the right of the bar.
  Results clear and my **previously selected folder/chat is restored**. *(DISMISSED)*
- **US-AIS-06** — As a user, the expanded panel uses the **same timeline + chat
  component** as the thread panel, so the interaction feels identical to chatting with
  the agent elsewhere. *(reuse, D6)*

## Epic B — Results & reveal (experience)

- **US-AIS-07** — As a user, the result list shows, per row: subject, sender, date,
  snippet, tags, and (for task-queue rows) the pending tool awaiting approval.
- **US-AIS-08** — As a user, when the agent wants to surface a specific message, an
  **approval widget** appears in the expanded timeline. *(reveal is approval-gated, D4)*
- **US-AIS-09** — As a user, when I approve the reveal, the panel collapses to results,
  the target message **expands inline** with its full body, and the list **scrolls to
  it**. Nothing navigates me without my approval.
- **US-AIS-10** — As a user, the result list behaves as a **task queue**: I can ask for
  "open quote requests awaiting approval" and work each row, optionally narrowed to a
  specific tool. *(driving user story)*
- **US-AIS-11** — As a user, the agent knows **which folder/chat I was viewing** before I
  searched, so "narrow to what I'm looking at" works.

## Epic C — The search tool (functional)

- **US-AIS-F01** — `search.query` tool accepting `text` (boolean), `semantic` (RAG
  intent), `tags`, `mailbox_ids`, `folders`, `since`/`until`, `awaiting_approval`,
  `pending_tool`, `scope_to_origin`, `limit`; returns ranked results with snippets and
  `pending_tool`. Read-only.
- **US-AIS-F02** — `search.query` supports an **open-tasks filter**: `awaiting_approval`
  joins `WAITING_APPROVAL` conversations with `pending_approvals>0` and exposes the
  blocked tool name as `pending_tool`, filterable by it. *(task queue)*
- **US-AIS-F03** — `search.reveal(agent_message_id, reason)` tool with `side_effects=true`
  so it is **approval-gated** by default; emits a domain event the UI consumes.
- **US-AIS-F04** — Stable tool contract: `search.query` ranking can be upgraded from
  agent-driven to a vector backend without changing the input/output schema. *(D1)*
- **US-AIS-F05** — The search agent loads **only** `search.query` + `search.reveal`; it
  cannot compose, send, or mutate. *(guardrail)*

## Epic D — Search corpus & persistence (functional)

- **US-AIS-F06** — New `Persistence.search_messages(tenant_id, *, mailbox_ids, folders,
  tags, since, until, text, conversation_ids, limit)` on the sync + async protocols,
  implemented in `sqlite.py` and `postgres.py`. *(fills the cross-conversation gap)*
- **US-AIS-F07** — SQLite implementation: indexed metadata filters + boolean/substring
  text match over subject/body. Postgres: same semantics, room for `tsvector`/`pgvector`.
- **US-AIS-F08** — All corpus queries are tenant-scoped; no live-provider calls.

## Epic E — Ephemeral search conversation & API (functional)

- **US-AIS-F09** — New ephemeral `search` conversation kind: `metadata.conversation_type
  = "search"`, created on `__system__`, **excluded** from both `mail` and `chat` listing
  filters and from the chats tab.
- **US-AIS-F10** — `POST /api/search` creates the conversation, records origin
  (`origin_folder`, `origin_mailbox_id`, `origin_conversation_id`) for prompt seeding,
  appends the user chat event, and wakes the agent.
- **US-AIS-F11** — `GET /api/search/{id}/events`, `WS /api/search/{id}/stream`,
  `POST /api/search/{id}/chat`, `POST /api/search/{id}/approve` reuse existing
  conversation event/stream/chat/approval plumbing.
- **US-AIS-F12** — `DELETE /api/search/{id}` tears down (deletes) the ephemeral
  conversation on dismiss. No search history is retained.

---

## Acceptance — driving user story

> "Which messages sent today are requesting quotes, and have an active tool call awaiting
> approval?"

1. User types it, presses Enter → search agent starts (US-AIS-02).
2. Agent calls `search.query({ semantic: "requesting a quote", since: "today",
   awaiting_approval: true })` (US-AIS-F01/F02).
3. Results render as a task queue with `pending_tool` per row (US-AIS-07/10).
4. User expands the bar, asks "show me the first one" → agent calls `search.reveal`,
   approval widget appears (US-AIS-08), user approves, message expands + navigates
   (US-AIS-09).
5. User dismisses with `x`, lands back on the folder they started in (US-AIS-05/11).

---

## Refinements (2026-06-25)

Four follow-ups raised after the operator-task-queue work (`[[operator-task-queues-story]]`).
Three are **built**; one is **proposed** because it reverses a locked decision.

### US-AIS-12 — Continue the conversation across navigation *(built)*
As a user, opening a result / queued conversation and returning to the search keeps the
**same** search agent conversation — its timeline and context persist; only `x` (dismiss)
tears it down. *(Already held: only `dismissActiveSearch` closes the stream/conversation;
`leaveQueueConversation` / expand-collapse do not.)*

### US-AIS-13 — Reset the search conversation *(built)*
As a user, a **reset** control (↻, beside the `x`) clears the current agent + results and
returns me to a clean, ready-to-type bar, starting a **fresh** conversation on my next query
— distinct from dismiss, which also restores my pre-search folder. *(`resetSearch` in
`useAgenticSearch`; `onReset` on `SearchBar`, wired through `WorkspaceToolbar` + the mobile
overlay.)*

### US-AIS-14 — Origin-folder awareness actually works *(built — bug fix)*
As the agent, I know the folder/mailbox the user was viewing before searching **both** in my
prompt (the `search_origin` system note) **and** functionally: `scope_to_origin=true` narrows
to it. *(Fix: origin is now stored on `ConversationRecord.metadata["search_origin"]` at
create-search and propagated into `ToolExecutionContext.metadata` in `invoke_tool` —
previously `scope_to_origin` read a key nothing ever set, so it was a silent no-op. The
agent-less `/requery` seeds the same metadata.)*

### US-AIS-F13 — Search previous queries *(proposed — reverses D3/F12)*
As the agent, I can look up the user's **past search queries** (`search.history(text?,
limit)` → `[{query, filter, when, result_count}]`) and re-run one by replaying its `filter`,
so "the orders query I ran this morning" is recoverable.

> **Tension to resolve first.** D3 / US-AIS-F12 make search **ephemeral** — the conversation
> is deleted on dismiss, *no history retained*. Recalling past queries needs durable storage.
> **Recommended scope (minimal, doesn't un-ephemeralize conversations):** persist only a
> per-tenant **query log** — `{query_text, filter, ts, result_count}` appended when a search
> is created / `search.query` runs — independent of the (still-ephemeral) conversation.
> The full agent transcript stays disposable; only the user's own search terms persist.
> **Open questions for the owner:** (a) retention window / cap (e.g. last 100 or 30 days);
> (b) governance — past queries can reveal intent; gate recall per
> `[[rag-and-memory-design]]`'s recallable-secret stance? (c) surface a recent-query
> typeahead in the IDLE bar too, or agent-only? Build once these are decided.

## Related

- `[[unified-mail-timeline-ui]]`, `[[approval-authorization]]`, `[[email-representation-design]]`,
  `[[operator-task-queues-story]]`, `docs/agentic-search.md`.

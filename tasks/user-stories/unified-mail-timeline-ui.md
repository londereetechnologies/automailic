# Unified Mail Timeline UI — Requirements

**Status:** Draft for implementation (2026-06-16). Supersedes the three-column "thread panel as a separate pane" layout in `docs/mail-ui.md` (that layout is retired; the timeline *is* the thread panel).

**Thesis.** There is exactly one abstraction in the UI: the **conversation event timeline**. An email thread and an agent chat are the same kind of object — an ordered stream of events on a `ConversationRecord`. Email arrival/send events (`email.received`, `email.sent`) live in the very same timeline as `chat.user`, `chat.agent`, `tool.*`, and `approval.*`. Therefore the mail conversation can be rendered **as** the agentic timeline. This UI is a frontend reinterpretation of data the event model already produces, plus a handful of backend additions (folder tree + unread counts, lazy conversation materialization, conversation pagination/diff polling, a per-rule model effect, and a manual mail-send path).

**ID scheme:** `US-UMT-##` (scenario/experience stories), `US-UMT-F##` (net-new functional/backend capabilities). Grouped into Epics A–G.

---

## Scope Boundary

Per [[scope-boundary-domain-tools]]: this is email + chat-automation surface only. No domain widgets (CRM cards, booking, pricing). Domain content that appears in the timeline arrives via integrated/generated tools rendered through the generic tool/artifact widget — the UI supplies the **renderer, navigation, draft/send affordances, approval surface, and audit view**, never vertical logic.

---

## The Unified Model (interpretation of the design brief)

1. **One timeline renderer.** The main panel renders a `ConversationRecord`'s events by dispatching each event type to a widget. Email events → **message widgets**; chat events → **bubbles**; tool/approval/draft events → **action widgets**. A conversation with only `email.*` events and no agent activity must read **nearly identically to a normal mail client thread** (stacked messages, no agent chrome).

2. **One agent for all non-mail conversations.** Every conversation **not keyed to a mail thread** uses the same agent: same system prompt, same tools. There is **no separate "setup agent" or "config agent"** — any such distinction in current code (e.g. the `"setup"` label/`conversation_type` hardcoding in `POST /api/conversations`, and a setup-only prompt preamble) is a phantom to be removed. The single agent is made **configuration-aware** by injecting current setup/config state into its system prompt (or an invisible initial turn), so it knows when to walk the user through onboarding. All such conversations appear in, and are navigable from, the **Chats tab**.

3. **Mail conversations are driven by the rules engine.** Inside an email-keyed conversation, prompts and model selection are **dynamic and rule-controlled** — rules assign prompt layers/skills today, and (net-new) may assign a **cheaper or more expensive model** per activated rule. The default policy: an inbound email creates a timeline event but triggers **no** agentic work until a **user turn** is added; rules may opt specific inbound mail into automation by criteria.

4. **Administrative-mode handoff.** Within a mail thread, a consent-gated action switches the conversation over to the main (non-mail) agent for admin/config work. This is the existing R15 "consent-gated admin-mode handoff" — surfaced here as a timeline affordance.

5. **Two distinct inputs, never confused.** (a) A **message widget's** reply/forward draft talks to the **email participants**. (b) The **bottom-of-timeline input** talks to the **agent**. They are visually and behaviorally separate.

---

## Layout

```
┌──────────────────────────────────────────────────────────────────────────┐
│  Top bar: account selector · connection status · search (minimal)          │
├───────────────┬────────────────────────────────────────────────────────────┤
│ LEFT PANEL    │  MAIN PANEL (fills available width — no phone-shaped column) │
│ tabs:         │                                                              │
│  [ Mail ]     │   • Folder selected → conversation list (≈50, infinite       │
│  [ Chats ]    │     scroll, lazy load, diff-polled)                          │
│               │   • Thread opened → inline timeline; surrounding list rows   │
│ Mail tab:     │     fade into a gradient stub above & below (click to close) │
│  folder tree  │   • Chat selected → that conversation's timeline             │
│  + unread #   │   • Nothing/no mailbox → the agent chat takes over           │
│               │                                                              │
│ Chats tab:    │   Bottom of any open timeline: agent input box               │
│  non-mail     │                                                              │
│  conversations│                                                              │
└───────────────┴────────────────────────────────────────────────────────────┘
```

**Width:** the main panel uses the full available width (timeline content may sit in a generous reading column, but there is no artificial narrow/`max-w-3xl` "phone" frame — the current ConfigPage chat width is explicitly rejected).

---

## Epic A — The Timeline Renderer

### US-UMT-01: Render a conversation as a typed event timeline
As a user, when I open any conversation (mail-keyed or not) I see its events rendered in order, each by a widget appropriate to its type, so mail and agent activity read as one continuous history.

**Acceptance**
- A single `ConversationTimeline` component consumes `/api/conversations/{id}/events` and dispatches per `EventType` to a widget registry.
- Event → widget mapping (initial): `email.received`/`email.sent`/`email.forwarded` → **MessageWidget**; `chat.user`/`chat.agent` → **bubble**; `email.draft_created`/`email.draft_updated` → **DraftWidget**; `tool.call_started`/`tool.call_completed`/`tool.call_failed`/`tool.call_blocked` → **ToolWidget**; `approval.requested`/`granted`/`denied`/`modified` → **ApprovalWidget**; `agent.run_started` (no terminal event yet) → **typing indicator**; `agent.run_failed` → **error widget** (human message, retry); `automation.mode_changed`/`automation.rule_fired`/`context.skill_activated` → compact **system chip**.
- **Noise suppression:** `system.lock_*`, `system.conversation_created`, `agent.run_started/completed`, `system.conversation_viewed` are hidden from the visible stream (may surface in a debug/provenance view).
- A conversation containing only `email.*` events renders with **no agent chrome** — visually a clean mail thread.

### US-UMT-02: Message widget
As a user, each email in the timeline is an interactive, collapsible widget showing its unique content and metadata, with its own reply controls.

**Acceptance**
- Shows from / to / cc / date / subject (subject deduplicated when identical to the conversation subject), sanitized HTML body (scripts stripped; external images blocked behind a "load images" toggle) with a plain-text toggle, and attachment chips (download/preview).
- **Collapsible** to a one-line summary (sender · date · snippet); collapse state is per-message and remembered within the session.
- Bottom **action bar**: Reply · Reply All · Forward (see US-UMT-08), plus mark-read/flag/move overflow.
- An "agent activity" affordance when the message provoked tool/approval/draft events (jumps to / expands them).

### US-UMT-03: Bubbles, tool, approval, and draft widgets
As a user, agent turns and agent actions render as first-class widgets inline with the messages.

**Acceptance**
- `chat.user` (right-aligned) and `chat.agent` (left-aligned) bubbles with readable contrast (no grey-on-grey); markdown rendered.
- **ToolWidget**: tool name, status (running/done/failed), expandable args/result; failures show error text.
- **ApprovalWidget**: action summary + Approve / Deny / Modify, wired to `/approve` `/deny`; reflects granted/denied/expired states.
- **DraftWidget**: agent-prepared reply/forward with recipients/subject/body, Edit + Approve-&-send + Discard; on approval routes through the backend send + policy gates.

---

## Epic B — Navigation Shell

### US-UMT-04: Left panel with Mail / Chats tabs
As a user, the left panel toggles between a mail folder tree and my non-mail chats.

**Acceptance**
- **Mail tab:** a collapsible folder **tree** with per-folder **unread counts**; standard folders (Inbox, Sent, Drafts, Trash, Archive) plus provider folders/labels; selecting a folder loads its conversation list in the main panel.
- **Chats tab:** a list of conversations **not keyed to a mail thread** (the unified agent's conversations, including onboarding/config), newest-active first, with a "New chat" action.
- Account selector when multiple mailboxes are connected.
- The active selection (mailbox + folder, or chat) is reflected in the URL query so the surface is linkable/refresh-stable.

### US-UMT-05: Conversation list (grouped, paginated, diff-polled)
As a user, a selected folder shows its conversations grouped by thread, loading more as I scroll and updating as new mail arrives.

**Acceptance**
- Messages are **grouped by conversation/thread**; each row shows primary participant, subject, relative time, unread/flagged/important state, message count, and (when present) automation-mode / pending-approval badges and an optional one-line summary.
- Loads ~**50** at a time, **infinitely scrollable** with **lazy loading** (cursor-based).
- **Diff polling:** new/changed conversations appear without a full reload; new inbound mail surfaces near-real-time.
- A **selection-toggle column** + **shift-click** select conversations (without opening) for **bulk actions** (mark read, move, archive, delete, enable automation).

---

## Epic C — Inline Thread Focus

### US-UMT-06: Open a thread inline with gradient stubs
As a user, clicking a conversation (not its selection toggle) makes it the focus while keeping me anchored in the folder.

**Acceptance**
- Clicking a row opens its timeline as the primary surface **in place** within the folder view.
- The conversation rows immediately **above and below** remain partly visible and **fade into a gradient mask** ("stubs") at the top and bottom of the focus region.
- Clicking a stub (or an explicit close affordance / Esc) **closes the thread** and returns to the folder list at the prior scroll position.
- Opening marks the conversation viewed (`system.conversation_viewed`) and clears unread.

---

## Epic D — Compose / Reply / Forward

### US-UMT-08: Inline draft interface from a message widget
As a user, replying or forwarding pops out a draft editor scoped to that message.

**Acceptance**
- Reply / Reply All / Forward open a draft with recipients prefilled per intent; recipients are **add/removable**; subject is editable; body editor supports basic formatting and attachments.
- Quoted prior content is included and collapsible.
- The draft pops out within the timeline (not a separate route), can be minimized, and survives folder navigation within the session.

### US-UMT-09: Manual send is direct; agent drafting is opt-in
As a user, what I type and send goes out immediately; I can instead ask the agent to draft.

**Acceptance**
- Sending a user-authored draft calls the manual send path and emits `email.sent` into the timeline **with no approval gate**.
- An **"Ask agent to draft"** affordance on the draft hands the intent to the agent; the resulting **agent draft appears as a DraftWidget that requires approval** before it can send.
- Send failures surface as `email.send_failed` with a retry affordance.

---

## Epic E — The Unified Agent & Zero States

### US-UMT-10: One configuration-aware agent for all non-mail chats
As the platform, every non-mail conversation uses the same agent, prompt, and tools, made aware of current configuration so it can drive onboarding.

**Acceptance**
- Remove the phantom "setup"/"config" distinction: `POST /api/conversations` no longer hardcodes a `setup` label / `conversation_type`; non-mail conversations are uniform and listed under the Chats tab.
- Current setup/config state is injected into the agent's system prompt (or an invisible initial turn) so the agent proactively guides unfinished setup without a bespoke setup-only prompt path.
- The agent has the existing config/admin tool surface (`SetupService`) available in these conversations.

### US-UMT-11: Agent input at the bottom of every open timeline
As a user, an input box at the bottom of any open conversation lets me talk to the agent about it.

**Acceptance**
- Present for both mail-keyed and non-mail conversations; posts `chat.user` and triggers an agent run.
- Visually distinct from a message widget's reply editor; placeholder makes the "talking to the agent" intent clear.
- In a mail thread, a user turn is what (by default policy) makes the conversation eligible for agentic work.

### US-UMT-12: Zero state — agent chat takes over before a mailbox is connected
As a first-run user with no mailbox, the main panel is the agent walking me through connection.

**Acceptance**
- With no connected mailbox, the main panel shows the unified agent conversation; the Mail tab shows a "connect a mailbox" affordance; the Chats tab lists the onboarding conversation.
- The agent serves the provider/credential capture **inline** in the timeline (reusing the existing secure-input widget) — no separate admin form.
- Once a mailbox connects, the Mail tab populates and selecting a folder behaves per Epic B with no reload/relogin.
- Empty-but-connected states: a folder with no mail and a brand-new chat each show a neutral, friendly empty state (not developer text).

---

## Epic F — Backend Support (net-new / extend)

### US-UMT-F01: Folder tree with unread counts
Extend `GET /api/mail/{mailbox_id}/folders` (or add `/folder-tree`) to return a hierarchical structure with per-folder unread (and optionally total) counts. Drivers expose counts where the provider supports them; degrade gracefully where they don't.

### US-UMT-F02: Lazy conversation materialization per thread
Guarantee every email thread has a `ConversationRecord`: inbound mail appends `email.received` to the thread's conversation, creating it (seeded with that event) if absent — matching the existing ingest path. Add a get-or-materialize lookup from a mailbox/thread or `provider_message_id` so opening any thread yields a renderable timeline. No agentic work runs on materialization (rules-gated; default = after first user turn).

### US-UMT-F03: Conversation list — folder filter, cursor pagination, diff polling, non-mail filter
Extend `GET /api/conversations`: add `folder`, cursor-based pagination (`limit`≈50 + `cursor`), a `since`/diff mode for polling deltas, and a filter for **non-mail** conversations (Chats tab) vs mail-keyed. Return grouped thread summaries (participant, subject, count, unread/flag/important, automation/approval badges, summary).

### US-UMT-F04: Manual mail send / reply / forward path
Add the manual send endpoints the design assumes (`POST /api/mail/{mailbox_id}/send` · `/reply` · `/forward`) routed through the email-server driver, emitting `email.sent`/`email.forwarded` into the thread's conversation timeline. Direct (no approval) for user-authored content; agent-authored sends continue through the approval gate.

### US-UMT-F05: Per-rule model assignment effect
Add an `assign_model` (and/or `model_overlay`) effect to the rules engine alongside `assign_prompt`, letting activated rules select a cheaper/more-expensive model for a mail conversation's agent runs; `agent_runtime` honors it at run assembly.

---

## Epic G — Entry Points (CLI; decided design adjustments)

### US-UMT-13: `automailic` opens the web UI; never re-prompts
As a user, running `automailic` just opens the web UI.

**Acceptance**
- `automailic` (bare) starts the server if needed and opens the web UI — **no terminal prompts at all**, even on first run. Provider/API-key capture happens via the in-chat widget (US-UMT-12).
- It never re-prompts for values it already has saved.

### US-UMT-14: `automailic chat` is the terminal chat client
As a user, `automailic chat` opens a terminal conversation with the agent.

**Acceptance**
- `automailic chat` runs the **terminal** chat UI against the unified agent.
- The terminal is the **only** place that may prompt for LLM API base URL / key, and only (a) on startup when unconfigured, or (b) when an API call fails in a way indicating a bad URL or expired/invalid key. Otherwise it never asks.

---

## Gap Analysis (grounding — what exists vs. net-new)

| # | Capability the UI needs | Status | Where / note |
|---|--------------------------|--------|--------------|
| 1 | Mail + chat events in one timeline | **Exists** | `events.py` `EventType` already unifies `email.*`, `chat.*`, `tool.*`, `approval.*`; `/api/conversations/{id}/events` |
| 2 | Conversation list with mailbox/label/search filters | **Partial** | `GET /api/conversations` has filters but no folder / cursor / `since` / non-mail filter → **US-UMT-F03** |
| 3 | Folder names | **Partial** | `/folders` returns flat names + labels; no tree, no unread → **US-UMT-F01** |
| 4 | Conversation exists per thread | **Partial** | ingest creates conversations; need explicit get-or-materialize + open-any-thread → **US-UMT-F02** |
| 5 | Manual send / reply / forward | **New** | no send/reply/forward route in `app.py` → **US-UMT-F04** |
| 6 | Approval / draft / tool widgets | **Partial** | events + `/approve` `/deny` exist; widgets to (re)build in the new renderer (Epic A) |
| 7 | Single unified non-mail agent | **Partial** | `POST /api/conversations` hardcodes `setup` label/type; remove phantom split, inject config-awareness → **US-UMT-10** |
| 8 | Per-rule prompt assignment | **Exists** | `rules.py` `assign_prompt`/`prompt_overlay`/`assign_skill` |
| 9 | Per-rule **model** assignment | **New** | no `assign_model` effect → **US-UMT-F05** |
| 10 | Consent-gated admin-mode handoff | **Planned** | existing R15 in `tasks/implementation-plan.md`; surface as a timeline affordance |
| 11 | Secure-input (provider/key) widget | **Exists** | reuse for inline onboarding (US-UMT-12) |
| 12 | Diff/near-real-time updates | **Partial** | current frontend polls; formalize diff polling (US-UMT-F03), WS/SSE optional later |

---

## Out of Scope (v1)

- WebSocket/SSE push (diff polling is sufficient for v1; keep the data layer swap-friendly).
- Rich mail search / "chat with your mail" query agent (minimal subject/sender search only for now).
- Mobile-native; calendar/contacts/tasks; offline.
- New domain widgets (rendered via the generic tool/artifact widget instead).

## Relationship to Other Docs

- Retires the split-pane layout in `docs/mail-ui.md` (timeline replaces the separate thread panel). Keep that doc's security/sanitization, auth, and driver-API guidance.
- `docs/event-schema.md`, `docs/conversation-lifecycle.md`, `docs/rules-engine.md` define the data this UI renders.
- CLI entry points (Epic G) revise the first-run flow in `docs/setup-ux.md`.

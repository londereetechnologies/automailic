# Mail UI Specification

## Overview

Automailic includes a browser-based mail client that is the primary surface for working email
threads under agent management, and the fallback when embedding a plugin into a third-party
client is impractical or blocked. It is also the reference host for the shared thread UI used by
plugin shells.

The mail UI is intentionally minimal. It is **not** a full-featured client competing with Outlook
or Gmail. It is a workstation for honing an automation safely: **the mail thread *is* the agentic
timeline** — email messages are events in the same fold as the agent's chat, tool calls, drafts,
and approvals. The user keeps their normal client for advanced work but must never be frustrated
by missing basics.

This document is the canonical design for the **whole** main UI — desktop and mobile. It reflects
what is built in `frontend/src` (not an aspirational layout) and the design memories
[[domain-07-frontend-ux]], [[unified-mail-timeline-ui]], [[email-representation-design]],
[[drafts-design]], [[agentic-inbox-search]].

## Design goals

- A complete Automailic experience with no third-party plugin required.
- The agentic timeline is permanent and first-class, never a popup or optional sidebar.
- Connect to any mailbox through the same backend drivers (IMAP/SMTP, Microsoft Graph, Gmail API).
- Reading, replying, and navigating conversations — minimal, focused, dense.
- Share the thread/timeline components identically with plugin shells (React + Tailwind, one token
  layer, narrow-sidebar-first density).
- **Reactive by construction**: the same component tree serves desktop and mobile by collapsing
  panes into a navigation stack — no separate mobile app, no forked interaction model.

---

## Governing rule — chrome vs. agent

A capability earns **chrome (dedicated UI)** only if it is one of four things; otherwise it is a
**verb the agent performs** (typed in chat, gated by the tool-approval rail):

1. **Reading & navigation** — folder tree, thread list, message body, attachments.
2. **Composing/editing prose** — new message, reply, forward, editing an agent's draft.
3. **Trust/safety controls that must bypass the agent** — Stop, automation on/off, pause.
4. **Secret entry** — passwords/keys.

Everything else (rules, skills, MCP, classifiers, triage beyond a few high-frequency verbs) is
**agentic only** — there are no management screens. This keeps the surface small enough to fold
onto a phone.

---

## Core invariant — one scroller per pane

The single most important rule for both desktop polish and mobile usability:

> **A pane contains exactly one scroll container at any instant.** That scroller is `flex-1`;
> everything else in the pane is `flex-none` (pinned). Nothing *inside* the scroller scrolls —
> children lay out at natural height and contribute to that one scroll.

This forbids the nested-scroll antipattern (a message scrolling inside a conversation scrolling
inside a list). Two corollaries shape the whole design:

- **A view that needs its own scroll *takes over* the pane** rather than nesting inside another
  scroller (see the thread-takeover model).
- **Content that would overflow expands in document flow** behind a disclosure, rather than
  becoming a fixed-height internal scroller (see the email expansion ladder and the draft chip).

A reviewable test: at any moment, the active pane has precisely one `overflow-y-auto` descendant.

---

## Layout

### Desktop shell (two panes)

```
main  flex h-[100dvh]
├─ aside  (sidebar)  w-64 shrink-0        Inbox (folder tree) / Chats tabs · account switcher
└─ section (main pane)  flex-1 flex-col
   ├─ toolbar           agentic search bar + "New message"
   ├─ content           ONE of: thread list │ thread-takeover │ chat timeline │ search results
   └─ composer          agent chat composer (pinned)   — in thread/chat states
```

The implemented shell is **two panes**, not the three columns earlier drafts imagined: the message
list and the agent timeline are the *same* column — a thread expands in place into its timeline.

### Main-pane states

The main pane is a small state machine; **each state presents exactly one scroller**:

| State | When | The one scroller |
|---|---|---|
| **List** | Inbox tab, no thread open | the thread-preview list |
| **Thread** | a thread is open | the conversation timeline (thread-takeover) |
| **Chat** | Chats tab | the conversation timeline |
| **Search** | search active | the search results (with an optional agent panel above) |

### Mobile shell (single pane, navigation stack)

Below the `md` breakpoint the two panes collapse into a stack. The sidebar becomes an off-canvas
drawer; the main pane fills the screen and *is* the navigation surface.

```
Drawer (off-canvas, ‹85% width)        Screen (the main pane, full width)
  Inbox/Chats tabs                       ┌───────────────────────────────┐
  account switcher                       │ ☰  Folder / thread title       │  top bar (flex-none)
  folder tree / chat list                ├───────────────────────────────┤
       ▲ hamburger toggles               │  ONE scroller (flex-1)         │
                                         ├───────────────────────────────┤
                                         │  composer / peek (flex-none)   │
                                         └───────────────────────────────┘
```

- `aside` is `hidden md:flex`; on mobile the same content renders as a `fixed inset-y-0 left-0
  z-40 w-[85%] max-w-xs` drawer with a backdrop, toggled by a hamburger in the top bar
  (`md:hidden`). Selecting a folder/chat closes the drawer.
- The shell already uses `h-[100dvh]` (dynamic viewport height) — correct for mobile browser
  chrome. Stray `vh` elsewhere migrates to `dvh`.

---

## Navigation model

The drill-down hierarchy is identical on both form factors; only presentation differs.

| Level | Desktop | Mobile |
|---|---|---|
| Folders / chats | persistent sidebar | drawer (hamburger) |
| Thread list | main-pane list state | full-screen list |
| Open thread | main-pane thread-takeover | full-screen thread; ☰/back returns to list |
| Draft a reply | popout from the message | full-screen DraftSurface pushed over the thread |

Back affordances are explicit: a thread header's **‹ All messages** returns to the list (restoring
the prior scroll position); on mobile the OS/browser back gesture maps to the same action via a
history entry, so back never blows away the whole workspace.

---

## The thread view-model (thread-takeover)

When a thread opens it **takes over the pane** — it is the focus, not a fixed-height card wedged
inside the still-scrolling list. The pane becomes a rigid three-zone flex column:

```
┌─────────────────────────────────────────┐
│ ↑  prev thread — sender (peek)           │  flex-none, ~40px, clickable
├─────────────────────────────────────────┤
│ ‹ All messages   "Subject"          ⚙   │  header: subject + controls + back
├─────────────────────────────────────────┤
│                                          │
│   [email] [agent] [tool] [email] …       │  THE one scroller (flex-1, overscroll-contain)
│                                          │
├─────────────────────────────────────────┤
│ ↓  next thread — sender (peek)           │  flex-none, clickable
├─────────────────────────────────────────┤
│  [ Message the agent about this thread ] │  composer (flex-none)
└─────────────────────────────────────────┘
```

- **Peek bars** are the previous/next thread collapsed to a single pinned line — the visible edges
  of the list that got pushed out when the thread expanded. They are *navigation affordances pinned
  to the pane edges*, not a scroll context the thread lives inside.
- **Tapping a peek returns to the message list** with a **converging animation**: the thread zone
  collapses and the top/bottom peeks slide toward each other until the list reassembles — the exact
  inverse of a list row expanding to fill the pane. A peek tap does **not** open that adjacent
  thread; you open a message only by clicking it once back in the list. (Toggling between adjacent
  threads is not a useful loop; the header **‹ All messages** is the same return-to-list action.)
  Opening reverses the animation: the tapped row expands, neighbors slide out to become the peeks.
- **The conversation is the only scroller.** Emails (from stored records) and agent events
  (chat/tool/draft/sent/approval) are merged chronologically and laid out at natural height.
  (Earlier work mis-built the thread as an `h-[90vh]` scrollable element placed *between* the
  neighbor rows inside the list scroller — producing the list-inside-thread nesting this removes.)
- **The agent chat composer** is pinned at the bottom and talks to the agent about the thread. It
  is distinct from authoring an email (see drafting): the composer is agent chat; a reply/forward
  is an email draft surfaced as a chip.

### Mark-as-read by viewport visibility

Reading is tracked by what the user actually sees, not by opening a thread. An `IntersectionObserver`
on the conversation scroller marks a message **read once its widget is sufficiently on-screen**
(≈60% visible), debounced and one-way (unread → read only). This drives the unread indicators in the
thread list and folder counts, and the read state is persisted via the message flags endpoint. It is
the natural fit for the single-scroller thread view: as the user scrolls the conversation, each email
that comes into view is marked seen.

---

## Email rendering & the expansion ladder

An email in the timeline is a block that **grows in flow**, never an internal viewport. Each card
has three states; none scrolls internally:

| State | Shows | Bottom affordance |
|---|---|---|
| **Preview** (older messages) | unique content, `line-clamp`ed to ~6–8 lines | **Show more** → Expanded |
| **Expanded** (newest message) | full **unique** content at natural height | **Show quoted text** → Full · **Show less** → Preview |
| **Full** | unique **+ non-unique** (quoted/trimmed history) | **Hide quoted text** → Expanded |

The bottom control is one persistent disclosure handle whose label depends on state.

**Rendering by content tier** (resolves the sandbox-iframe-forces-scroll tension):

- **Unique content** (preview + expanded, the common path) renders as **sanitized HTML inline in a
  normal element** using the ingest-time unique-content + sanitization pipeline
  ([[email-representation-design]]). No iframe → it flows, supports `line-clamp`, contributes its
  height to the one pane scroller.
- **Full raw original HTML** (the "open further" tier) renders in a locked-down iframe that is
  **auto-sized to its content height** (`sandbox="allow-same-origin"` *without* `allow-scripts`,
  measured via `load` + `ResizeObserver`) so it is a fixed, non-scrolling block — or, for hostile
  markup, an **"Open original ↗" escape hatch** to a dedicated full-screen reader (its own scroll,
  but as *the* pane, never nested). Today's `EmailCard` uses a fixed-height (`h-[50vh]`)
  internally-scrolling iframe; that is the scroller this ladder removes.

---

## Composition & drafting

A draft is a **first-class object represented by a compact indicator**, not embedded editor
content. The editor is a **surface you navigate to**. This unifies desktop and mobile — only the
surface's presentation differs — and converges user drafts and agent-prepared drafts
([[drafts-design]]) onto one model.

### The draft chip (in-conversation indicator)

Where the editor would unfold, render a one-row chip instead:

```
│ ✎ Reply draft · to Dana +2 · "Confirmed…"   Draft ›│   ← taps to open the surface
```

- Shows type (Reply / Reply-all / Forward), recipient summary, body snippet, status
  (`Draft` · `autosaved` · `Edited by AI`).
- Anchored in flow **below the message it replies to** (preserves reply context); a forward or
  thread-level draft pins just above the composer.
- No draft yet → the message keeps Reply/Forward buttons; pressing one creates the draft and opens
  the surface. Backing out without sending leaves the chip. Multiple drafts = multiple chips.
- **We do not render the full editor below the message.** The chip is the only inline footprint, so
  starting a reply costs ~one row of scroll instead of ~600px.

### The DraftSurface (responsive editor presentation)

One `<DraftSurface>` wrapper hosts the shared `<DraftEditor>` and adapts:

- **Desktop (`md+`)** — the intentional bottom popout anchored to the message (unchanged). The
  body keeps a capped height; the popout collapses back to the chip.
- **Mobile (`<md`)** — a **full-screen view pushed over the conversation** (`fixed inset-0 z-50`)
  with its own top bar (‹ back = save & return; **Send** = send & return). The editor obeys the
  one-scroller invariant: recipients/subject/toolbar pinned top, AI strip/actions pinned above the
  keyboard, and the **body is the sole `flex-1` scroller** (no `max-h-[42vh]` internal cap).

`DraftEditor` carries a `variant: "popout" | "surface"` to switch body layout — not a fork.

### Edit-with-AI

The shared editor includes an "edit with AI" strip: a draft-scoped, one-shot rewrite
(`POST /api/drafts/edit`) that creates no conversation and emits no timeline events. It can scope
to a highlighted selection (an amber "fake selection" that survives focus moving to the AI input).

---

## Agent timeline, controls & HITL

- **Unified fold.** `email.*` / `chat.*` / `tool.*` / `approval.*` render in one timeline
  (`ConversationTimeline` + `buildTimeline`). Inbound/outbound emails render from stored records
  (`EmailCard`); the event-stream `email.*` cards are de-duped against them.
- **HITL approvals** ride the tool-approval rail: blocked tool calls surface inline as Approve/Deny
  rows, role-gated via `GET /api/me` ([[approval-authorization]]). Admin actions are the gated
  `admin.enter` tool.
- **Trust/safety chrome** (bypasses the agent): **Stop** (cooperative cancel → `/cancel`),
  automation mode, pause/resume/complete (`ConversationControls` in the thread header).
- **Secure input** (passwords/keys, Graph bundles) renders as dedicated forms near the composer —
  values are sent directly, never through the conversation.

---

## Search

The search bar is an **agentic launcher**, not a query box ([[agentic-inbox-search]]): submitting
spins up an ephemeral `search` conversation (`search.query` / `search.reveal` tools over a
WebSocket stream) and a four-state bar (idle → running → collapsed → expanded). Results replace the
list in the main pane; an optional agent panel (timeline + follow-up composer) sits above them in
the expanded state. A reveal is always an approved tool call surfaced in the stream — it never
silently navigates.

On **desktop** the search bar is inline in the toolbar. On **mobile** the toolbar collapses it to a
**🔍 icon**; tapping it opens search **full-screen** (`fixed inset-0`) — the same SearchBar + agent
panel + results — with a Cancel that dismisses the search and restores the prior view. While
collapsed, the results fill the screen; when **expanded**, the agent panel itself fills the screen
(results sit behind it), so the agentic conversation gets the whole viewport on a phone. This keeps
the toolbar uncluttered and gives search the full screen while it runs.

---

## Scrolling & viewport rules

Concrete rules that make the invariant hold and the mobile experience feel native:

- **One `overflow-y-auto` per pane**, always `flex-1`; siblings are `flex-none`.
- **`overscroll-y-contain`** on every scroller so a thread scroll never chains to the page / causes
  rubber-band bleed.
- **Dynamic viewport units** (`dvh`) everywhere a viewport fraction is used (shell, search panel,
  compose modal) so mobile chrome and the keyboard don't mis-measure.
- **Keyboard handling**: the pinned composer/DraftSurface footer uses
  `padding-bottom: max(…, env(safe-area-inset-bottom))` and a small **VisualViewport** hook that
  translates the footer above the on-screen keyboard (the one thing `dvh` alone won't fix on iOS).
- **Touch targets** ≥ 44px on mobile (tabs, folder rows, peek bars, send) — desktop densities are
  bumped under the `md` breakpoint, not globally.
- **Flex hygiene**: `min-h-0` / `min-w-0` on flex children that contain scrollers or truncation
  (already pervasive — preserve it).

---

## Mail features (concise)

- **Thread list** — sender, subject, snippet, unread/attachment/agent-activity indicators; grouped
  by conversation; server-side pagination (`next_cursor` / `since`).
- **Folders & accounts** — sidebar folder tree per mailbox; multi-account switcher; standard
  folders plus provider labels. The Inbox tab is gated on a **live healthcheck**, not merely on
  settings existing ([[mailbox-provisioning-and-healthcheck]]).
- **Compose / reply / forward** — the shared `DraftEditor` (recipient chips + contacts
  autocomplete, Cc/Bcc, B/I/U/list/link, inline images, attachments). Send routes through the
  backend driver and any policy gates.
- **New-mail signal** — a low-frequency diff-poll badges the Inbox tab while the user is elsewhere.

---

## Interaction with backend

The mail UI talks exclusively to the Automailic backend; it never speaks IMAP/SMTP directly.

```
Browser (Mail UI)
  ├── Mail ops (list/read/search/send/move/flags) → Backend → Driver → Provider
  ├── Timeline ops (events/chat/approvals/drafts)  → Backend → Conversation Service / Runtime
  ├── Realtime → SSE (main timeline) + WebSocket (search) + low-freq mail-watch poll
  └── Auth → backend session (local token or OAuth/MSAL)
```

Representative endpoints (mail + the shared plugin-facing conversation API):

```
GET  /api/mail/mailboxes
GET  /api/mail/{id}/folders
GET  /api/mail/{id}/messages?folder=&q=
GET  /api/mail/{id}/messages/{mid}                      · /attachments[/{aid}]
POST /api/mail/{id}/send | /reply | /forward
POST /api/mail/{id}/healthcheck | /confirm-connection | /sso-*
GET  /api/conversations?kind=&since=     · /{id}/messages · /{id}/events[/stream]
POST /api/conversations/{id}/chat | approve | cancel | mode | pause | resume | complete
POST /api/drafts/edit                                   (draft-scoped AI, no timeline)
```

---

## Email rendering security

- HTML bodies are sanitized before render; scripts stripped entirely.
- External images blocked by default with a "load images" toggle.
- Raw untrusted HTML, when shown full, renders in a locked-down iframe (no `allow-scripts`) sized to
  content, or in the full-screen reader escape hatch.
- The inline (unique-content) path uses the same sanitizer as the agent-facing simplified-HTML
  variant, with opt-in allowlists for presentational CSS and `data:` images used by AI edits.

## Authentication

- **Local**: served by the local Automailic process; a local session token from setup.
- **Remote**: OAuth / username-password against the backend; MSAL redirect flow (no popup) for
  Microsoft mailboxes, with server-side code redemption and auto-resume on return.

## Performance

- Message list loads headers only; bodies/attachments load on expand.
- The timeline streams over SSE independently of the message view.
- Large mailboxes paginate server-side; attachments stream rather than buffer.

---

## Not in scope

- Calendar, contacts, or task-management UI.
- Management screens for rules/skills/MCP/classifiers/tools (agentic only).
- Offline support (relies on a live backend).
- Mobile-**native** apps — the responsive browser UI is the mobile target (this supersedes the
  earlier "mobile not a target" stance).
- Email account provisioning (the mailbox must already exist; Automailic connects via a driver).

## Relationship to other documents

- **Implementation plan:** `tasks/mobile-responsive-ui-implementation-plan.md` — the executable
  build for the view-model + mobile layout in this spec (roadmap **Task group F**,
  `tasks/roadmap/07-frontend-and-ux.md`).
- **Domain 07 plan:** `tasks/domain-07-frontend-implementation-plan.md` — the broader frontend
  build this extends.
- **Thread UI / plugin / email-server specs** — the shared timeline component, the plugin
  architecture this UI is the fallback for, and the driver interface the backend uses.
</content>
</invoke>

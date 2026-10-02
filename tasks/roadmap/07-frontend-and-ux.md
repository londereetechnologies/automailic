# Domain 07 — Frontend & UX

**Status:** Draft · **Priority:** P1 · **Depends on contracts from:** 02 (SSE/cancel), 05 (compose/search/contacts), 03 (skill/MCP CRUD), 06 (attachment shape)

The frontend is a single 1,925-line `WorkspacePage.tsx` consuming ~25 of ~55 backend endpoints.
The core agentic chat, HITL approval buttons, secure-input forms, inbox/folder tree, thread view,
inline reply, and MSAL SSO are **real and working**. The gap to shippable is: real-time delivery,
a working Stop button, compose/forward/search surfaces, conversation controls, attachment
rendering, multi-account, and breaking the monolith into maintainable components.

> This domain consumes contracts the other domains produce. Start the pieces whose contracts are
> frozen; build the rest against the documented contract and integrate last.

> **Honed direction (2026-06-22) → see `tasks/domain-07-frontend-implementation-plan.md`.**
> Product framing: a minimalist mail client whose real job is honing an automation safely; the
> mail thread *is* the agentic timeline. Chrome is reserved for reading/navigation, composing/
> editing prose, trust/safety controls, and secret entry — everything else is an agent verb.
> Forks resolved: **search bar already built (T07.B2 done)**; **config (rules/skills/MCP) is
> agentic-only → T07.D1 struck**; **basic triage gets minimal quick buttons**; **compose is one
> shared `DraftEditor` in three contexts (inline reply / agent-draft widget / new-message modal)
> with an "edit with AI" strip backed by a new draft-scoped, timeline-silent agent**.

---

## Aggregated findings

| Severity | Finding | Evidence |
|----------|---------|----------|
| BLOCKER (UX) | 3s polling for events/branding/secure-inputs; no streaming; agent text appears all at once. | `WorkspacePage.tsx:805-811` |
| BLOCKER (UX) | Stop button is inert (`// no cancel endpoint yet, so inert`); no `onClick`. | `WorkspacePage.tsx:1687-1698` |
| High | No compose-new-email UI (backend `POST /api/mail/{id}/send` exists, unused). | `WorkspacePage.tsx` |
| High | No forward UI (backend `POST /api/mail/{id}/forward` exists, unused). | `WorkspacePage.tsx` |
| High | No agentic search bar — designed in `agentic-inbox-search.md`, zero implementation; `q` param on messages endpoint unused. | `WorkspacePage.tsx` |
| significant | No conversation controls (pause/resume/complete/mode) despite backend support. | `/api/conversations/{id}/{pause,resume,complete,mode}` unused |
| significant | Attachments never rendered — `EmailReceivedPayload.attachments` typed but no list/download/inline viewer. | `types.ts:276`, `EmailCard` |
| significant | Multi-account: backend enumerates mailboxes, UI hardwires `real[0]`. | `WorkspacePage.tsx:462` |
| significant | No rules/skills/MCP/tools/admin management UI (large unused API surface). | `/api/{rules,skills,mcp,tools,admin}` |
| low | Pagination unused — single fixed `limit=50` fetch; `next_cursor`/`since` ignored. | `types.ts:41` |
| low | `console.debug` left in production paths on every API call and every render. | `api.ts:41`, `App.tsx:11` |

---

## Current state & maturity

**Maturity: Working demo shell.** A surprising amount is real (chat timeline, approvals,
secure-input bundles, SSO, thread view, inline reply). It is not a maintainable or complete app:
one giant component, polling transport, ~30 backend endpoints with no UI, and several headline
features (search, compose, controls) absent.

---

## Key files

- `frontend/src/pages/WorkspacePage.tsx` — the entire UI (decompose this)
- `frontend/src/app/App.tsx` — trivial wrapper (add routing)
- `frontend/src/lib/{api,types,context,format,cn,msal}.ts`
- `frontend/src/index.css`, `tailwind.config.ts`

---

## Tasks

### Task group A — Realtime + safety (Release 1; needs Domain 02 contracts)

#### T07.A1 — Replace polling with EventSource (SSE)
**Spec:** Consume Domain 02's `GET /api/conversations/{id}/events/stream` via `EventSource`, with
`Last-Event-ID` resume; remove the 3s `setInterval`. Pause/disconnect on tab hidden; reconnect with
backoff. Keep a cold-load GET for initial render.
**Motivation:** Removes the most visible roughness; enables token streaming later.
**Key files:** `WorkspacePage.tsx:805`, `lib/api.ts`.
**Success criteria:** Events render within ~200ms; no fixed-interval polling; reconnect replays missed events with no dupes.
**Size:** M. **Blocked on:** T02.1.

#### T07.A2 — Wire the Stop button to cancel
**Spec:** Give the Stop square an `onClick` calling Domain 02's `POST /api/conversations/{id}/cancel`;
show cancelling/cancelled state from the terminal event.
**Motivation:** Operators must be able to halt a runaway agent.
**Key files:** `WorkspacePage.tsx:1687-1698`, `lib/api.ts`.
**Success criteria:** Clicking Stop halts the run and reflects cancelled state.
**Size:** S. **Blocked on:** T02.2.

### Task group B — Mail composition & search (Release 2; needs Domain 05 contracts)

> **Domain 05 handoff notes (backend landed — product direction for the UI):**
> - **Reply is inline, attached to the message being replied to** — not a separate
>   compose pane. The reply editor renders directly under/within the replying
>   message in the timeline.
> - **The reply/draft input is a fully-featured rendered-HTML editor** (rich text).
>   It submits HTML via the existing `body_html` tool/endpoint arg; the backend
>   already sanitizes it (T05.A2 `html_email.sanitize_html`), so the UI can send
>   real editor HTML. Markdown bodies also render server-side.
> - **Contacts autocomplete** uses `GET /api/contacts/autocomplete?mailbox_id=&q=`
>   (and `contacts.search`/`contacts.resolve` tools) from T05.B1.
> - **Calendar UI stays simple / effectively read-only** — the agentic tools
>   (`calendar.free_busy`/`calendar.respond`/`calendar.parse_invite`, T05.B2) own
>   mutations; the user already has a calendar UI. Surface parsed invites and
>   free/busy read-only; route RSVP through the agent rather than a bespoke editor.

#### T07.B1 — Compose-new + forward UI
**Spec:** A compose modal/panel (To/Cc/Bcc with contacts autocomplete from T05.B1, subject, body,
attachments) posting to `/api/mail/{id}/send`; a Forward action on messages posting to
`/api/mail/{id}/forward`. Draft save/send where supported.
**Motivation:** Users can only reply today; can't start or forward mail without the agent.
**Key files:** `WorkspacePage.tsx` (new components), `lib/api.ts`, `lib/types.ts`.
**Success criteria:** A user composes and sends a new email and forwards an existing one entirely from the UI.
**Size:** L. **Blocked on:** T05.A*, T05.B1 (autocomplete optional at first).

#### T07.B2 — Agentic search bar
**Spec:** Implement the search launcher from `agentic-inbox-search.md`: a search bar that opens an
ephemeral `search` conversation, streams results, and supports `search.reveal` to jump to a message.
Wire the existing `q` param for simple cases.
**Motivation:** The inbox is unsearchable; this is a headline UX feature.
**Key files:** `WorkspacePage.tsx`, `lib/api.ts`.
**Success criteria:** A query returns ranked results the user can open; matches the design doc UX.
**Size:** L. **Blocked on:** T05.D1.

### Task group C — Controls & rendering (Release 2/3)

#### T07.C1 — Conversation controls
**Spec:** Surface pause/resume/complete and automation-mode toggle in the conversation/thread header
using the existing endpoints.
**Motivation:** Operator workflow needs to halt/redirect the agent per-conversation.
**Key files:** `WorkspacePage.tsx`, `lib/api.ts`.
**Success criteria:** Each control calls the right endpoint and reflects state.
**Size:** M.

#### T07.C2 — Attachment rendering
**Spec:** Render an attachment list per message with type icons, a download action, and inline-image
display, consuming Domain 06's attachment-content shape and the rendering endpoints.
**Motivation:** Attachments are invisible in the UI today.
**Key files:** `WorkspacePage.tsx` (`EmailCard`), `lib/api.ts`, `lib/types.ts`.
**Success criteria:** Attachments list, download, and inline images render in the thread view.
**Size:** M. **Blocked on:** Domain 06 response shape + an attachment-fetch endpoint.

#### T07.C3 — Multi-account switching
**Spec:** Replace the `real[0]` hardwire with a mailbox switcher; scope inbox/thread/compose to the
selected account; allow "send from account X".
**Motivation:** Work+personal users have no way to switch; agent can't be told which account.
**Key files:** `WorkspacePage.tsx:462`.
**Success criteria:** User switches accounts and all mail surfaces follow the selection.
**Size:** M.

### Task group D — Platform & hygiene

#### T07.D1 — Management screens (rules / skills / MCP / tools / admin)
**Spec:** Build management UIs for rules, skills, MCP servers, tools, and an admin overview,
consuming the CRUD endpoints (Domain 03 T03.K3 + existing `/api/rules`, `/api/tools`, `/api/admin/overview`).
**Motivation:** ~30 backend endpoints have no UI; operators manage via the agent only.
**Key files:** new pages/components, `lib/api.ts`.
**Success criteria:** Operators can view/create/edit/delete rules, skills, and MCP servers from the UI.
**Size:** L. **Blocked on:** T03.K3 contracts.

#### T07.D2 — Decompose the monolith + routing + hygiene
**Spec:** Break `WorkspacePage.tsx` into feature components/modules, add `react-router` for the now-
multiple pages, remove production `console.debug`, and use cursor pagination where the API offers it.
**Motivation:** 1,925 lines in one file is unmaintainable as the UI grows.
**Key files:** `WorkspacePage.tsx`, `App.tsx`, `lib/api.ts`.
**Success criteria:** Components are split by feature; routes exist; no debug logging in prod build; lists paginate.
**Size:** L. *(Do early-ish so later UI work lands in a clean structure, but after group A so it doesn't conflict with the SSE rewrite.)*

---

### Task group F — Responsive & mobile view-model (Release 3)

> Detailed build: `tasks/mobile-responsive-ui-implementation-plan.md`. Design: `docs/mail-ui.md`
> (core invariant, thread-takeover, expansion ladder, draft chip/surface, mobile shell).
> Frontend-only; **no new backend contracts**. Depends on T07.D2 component seams.

#### T07.F1 — One-scroller invariant + thread-takeover pane
**Spec:** Make the main pane a state machine where exactly one `overflow-y-auto` is mounted at a
time. A selected thread *takes over* the pane (header + back / single conversation scroller /
composer) instead of expanding as a fixed-height card inside the still-scrolling list; the
prev/next threads collapse to pinned "peek" bars. **Tapping a peek returns to the list** with a
converging animation (thread collapses, peeks slide together) — it does **not** open the adjacent
thread; open/close is one reversible animation. Restore list scroll position on return.
**Motivation:** Today list → `ExpandedThread (h-[90vh])` → iframe nest three scrollers.
**Key files:** `WorkspacePage.tsx` (list/thread split), `ExpandedThread.tsx`, new `ThreadPeek`.
**Success criteria:** At most one scroller per pane; opening a thread fills the pane; peeks step
neighbors; back restores position. **Size:** M.

#### T07.F2 — Email card expansion ladder (no internal scroll)
**Spec:** Replace the fixed-height internally-scrolling email body with a preview → expanded → full
disclosure ladder that grows in flow. Render unique content as sanitized inline HTML; reserve a
content-height-sized (or full-screen-reader) iframe for raw original HTML.
**Motivation:** `EmailCard` `iframe h-[50vh]` is scroller #3.
**Key files:** `EmailCard.tsx`; sanitizer/unique-content plumbing ([[email-representation-design]]).
**Success criteria:** No email body scrolls internally; quoted content is gated behind a handle;
untrusted HTML stays sandboxed. **Size:** M.

#### T07.F3 — Draft chip + responsive DraftSurface
**Spec:** Stop rendering the editor inline below a message. Represent reply/forward (and agent)
drafts as a compact chip in the conversation; clicking opens a `DraftSurface` — desktop bottom
popout (unchanged) vs mobile full-screen pushed view. Add `variant: "popout" | "surface"` to
`DraftEditor` so the body is the sole scroller in full-screen.
**Motivation:** Inline editor balloons the thread (~600px) and nests a 4th scroller (`max-h-[42vh]`).
**Key files:** new `DraftSurface` + `DraftChip`, `DraftEditor.tsx`, `EmailCard.tsx`, `ComposeModal.tsx`.
**Success criteria:** Drafting costs ~one chip row in the thread; mobile editor is a full view with
clear back/send; one scroller in the surface. **Size:** M. **Note:** persistence per [[drafts-design]].

#### T07.F4 — Responsive shell: drawer nav + breakpoints
**Spec:** Collapse the two-pane shell below `md`: sidebar → off-canvas drawer + hamburger;
main pane → full-screen with a top bar (back/title); OS/browser back maps to in-app back via
history entries.
**Motivation:** Fixed `w-64` sidebar leaves ~120px of content on a phone; zero breakpoints today.
**Key files:** `WorkspacePage.tsx` shell, sidebar extraction (from T07.D2), `App.tsx` routing.
**Success criteria:** Usable at 375px; drawer toggles and auto-closes on select; back navigates the
stack. **Size:** M.

#### T07.F5 — Mobile input ergonomics & polish
**Spec:** `overscroll-contain` on all scrollers; `vh → dvh`; keyboard handling
(`env(safe-area-inset-bottom)` + a VisualViewport hook lifting the pinned footer); ≥44px touch
targets under `md`; full-screen `ComposeModal` on mobile.
**Motivation:** Absolute composer hides behind the iOS keyboard; sub-44px rows; `vh` mis-measures.
**Key files:** `WorkspacePage.tsx`, `ComposeModal.tsx`, `index.css`, new `lib/useVisualViewport.ts`.
**Success criteria:** Composer stays above the keyboard; no rubber-band chaining; thumb-sized
targets; no `vh` left in viewport sizing. **Size:** S–M.

#### T07.F6 — Mark-as-read by viewport visibility
**Spec:** Track which message widget is on-screen in the conversation scroller (`IntersectionObserver`,
≈60% threshold, debounced, one-way unread→read) and persist read state via the message flags
endpoint. Drives thread-list unread indicators and folder counts.
**Motivation:** Reading should reflect what was actually seen, not merely that a thread was opened —
and it's the natural complement to the single-scroller thread view (F1).
**Key files:** `ExpandedThread.tsx` / conversation scroller, `EmailCard.tsx`, `lib/api.ts` (flags),
new `lib/useOnScreen.ts`.
**Success criteria:** Scrolling a message into view marks it read and clears its indicator; no
re-marking churn; reflected in list/folder counts. **Size:** S. **Depends on:** T07.F1.

---

### Task group G — Motion & transitions (Release 3+)

> Design: `docs/mail-ui-animation.md`. Frontend-only; progressive enhancement (degrades to instant
> under reduced-motion / unsupported browsers). Motion is layered on the existing state machine —
> it must not change navigation semantics or violate the one-scroller invariant. Depends on the
> Domain-07-F mobile work being landed.

#### T07.G1 — CSS transitions (all browsers)
**Spec:** Drawer slide + backdrop fade; overlay enter (search/message-modal/draft-surface)
fade+translate; finish the **converging thread-close** via a brief `closing` latch that keeps the
pane mounted to animate out (open already uses `ac-thread-enter`). All ≤220ms, transform/opacity
only, `prefers-reduced-motion` guarded.
**Motivation:** Reparenting swaps are instantaneous and disorienting; close currently snaps.
**Key files:** `index.css`, `WorkspacePage.tsx`, `WorkspaceSidebar.tsx`, `MessageModal.tsx`,
`DraftSurface.tsx`, `lib/useReducedMotion.ts`.
**Success criteria:** Open/close/peek animate everywhere; reduced-motion disables; no jank. **Size:** S–M.

#### T07.G2 — View Transitions foundation
**Spec:** `lib/useViewTransition.ts` — a `navigate(direction, apply)` wrapper using
`document.startViewTransition` + `flushSync`, feature-detected and reduced-motion-gated. Name the
content pane `ac-pane` (sidebar/toolbar excluded). Apply to list↔thread and tab switch with
directional `::view-transition-old/new(ac-pane)` keyframes.
**Motivation:** Browser-native FLIP/crossfade for the pane swaps with ~10 lines; the basis for
back/forward mirroring.
**Key files:** new `lib/useViewTransition.ts`, `WorkspacePage.tsx`, `index.css`.
**Success criteria:** Pane swaps animate on Chromium; instant fallback elsewhere; reduced-motion off.
**Size:** M. **Depends on:** T07.G1.

#### T07.G3 — Browser back/forward direction
**Spec:** Promote `lib/useHistoryBackClose.ts` into a `useNavStack` — indexed `history.state`
entries + direction on `popstate` (Navigation API where available) — feeding `data-nav` so Back
plays Forward's transition in reverse.
**Motivation:** Make the device/browser Back gesture the visual inverse of Forward.
**Key files:** `lib/useHistoryBackClose.ts` → `useNavStack`, `WorkspacePage.tsx`.
**Success criteria:** Back mirrors Forward across thread/drawer/search/modal/surface; no double-anim
on iOS edge-swipe. **Size:** M. **Depends on:** T07.G2.

#### T07.G4 — Shared-element morphs
**Spec:** Row → takeover via shared `view-transition-name: ac-thread-active` (peeks slide from list
positions); chip → DraftSurface morph (VT name, or adopt `framer-motion` `layoutId` if Safari/Firefox
fidelity is required).
**Motivation:** The persistence-made-visible showpiece.
**Key files:** `ThreadPreviewRow.tsx`, `WorkspacePage.tsx`, `DraftChip.tsx`, `DraftSurface.tsx`,
`index.css`; possibly add `framer-motion`.
**Success criteria:** The tapped row visibly becomes the pane; the chip becomes the editor; reverses
on Back. **Size:** M–L. **Decision:** VT-only (Chromium-first) vs `framer-motion` (cross-browser, +bundle).

---

## Cross-domain coordination

- **Domain 02:** freeze SSE event shape + cancel contract before T07.A1/A2.
- **Domain 05:** freeze compose/forward/search/contacts contracts before T07.B*.
- **Domain 06:** freeze attachment-content response + fetch endpoint before T07.C2.
- **Domain 03:** freeze skill/MCP CRUD before T07.D1.
- Recommend this domain **starts last within each release**, after the relevant backend contracts
  are frozen, or builds against the documented contract and integrates at the end.

---

## Swarm fan-out plan

Run as **one chat, but stage by dependency** (single shared file = high collision risk):
1. First land **T07.D2** (decompose + routing) so subsequent work has clean component seams —
   *unless* group A is already mid-flight, in which case do A first then D2.
2. Then fan out **two–three agents** across the now-separate components: one on realtime/controls
   (A+C1), one on compose/search (B), one on management/rendering (D1+C2).

Because everything currently lives in one file, **worktree isolation is mandatory** and integration
must be sequential until T07.D2 splits the file. After decomposition, lanes are file-disjoint and
can run truly parallel.

**Verification:** `cd frontend && npm run build` (typecheck) + manual smoke via the run/verify skill.

---

## Checklist

> Reconciled with `tasks/domain-07-frontend-implementation-plan.md` (honed 2026-06-22).

- [ ] T07.D2 Decompose monolith + routing + hygiene — *do first*
- [ ] T07.A1 EventSource (SSE) — main timeline; keep search WS
- [ ] T07.A2 Stop → cancel
- [ ] T07.C1 Conversation controls (automation/pause/resume/complete)
- [ ] T07.C3 Multi-account switching (replace `real[0]`)
- [ ] T07.B1 Compose + forward UI (via `DraftEditor`)
- [ ] T07.E1 `DraftEditor` + client editing primitives (cursor/regex/diff/metadata/attach), 3 contexts — *new*
- [ ] T07.E2 Draft-scoped AI agent + "edit with AI" strip (no timeline emission) — *new, backend contract*
- [ ] T07.C2 Attachment rendering (blocked on Domain 06 shape)
- [x] T07.F1 One-scroller invariant + thread-takeover pane — *landed (converging-exit anim follow-up)*
- [x] T07.F2 No internal scroll for email bodies — *landed: full message in a centered modal (80vw×90dvh)*
- [x] T07.F3 Draft chip + responsive DraftSurface — *mobile: chip → full-screen surface; desktop inline unchanged*
- [x] T07.F4 Responsive shell: drawer nav + breakpoints — *landed (back-history pairs with router)*
- [x] T07.F5 Mobile input ergonomics & polish — *dvh, overscroll, full-screen modal, viewport keyboard hint + safe-area, touch targets*
- [x] T07.F6 Mark-as-read by viewport visibility — *end-sentinel → /view clears mail + agent unread (thread surface)*
- [x] T07.G1 Motion: CSS transitions — *landed: converging thread-close, drawer backdrop fade, overlay enter; reduced-motion guarded*
- [x] T07.G2 Motion: View Transitions foundation — *landed: useViewTransition + ac-pane; list↔thread morph (forward/back directional); Chromium-only, degrades to instant*
- [x] T07.G3 Motion: browser back/forward — *LIFO overlay stack + thread reflected in history: Back closes & Forward re-opens (desktop + mobile); overlays inherit acThread so they don't clobber the thread*
- [x] T07.G4 Motion: shared-element morphs — *row↔thread-header and chip↔DraftSurface morph, both directions (open + close reverse, back-direction VT)*
- [ ] T07.E3 Minimal quick-triage action bar — *new*
- [x] T07.B2 Agentic search bar — already built (`SearchBar`/`SearchResults`)
- [x] ~~T07.D1 Management screens~~ — struck: config is agentic-only

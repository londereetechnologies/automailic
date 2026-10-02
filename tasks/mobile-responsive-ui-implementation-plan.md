# Mobile & Responsive UI — Implementation Plan

**Status:** Drafted 2026-06-24 · **Roadmap:** `tasks/roadmap/07-frontend-and-ux.md` (Task group F)
**Design:** `docs/mail-ui.md` · **Extends:** `tasks/domain-07-frontend-implementation-plan.md`

This plan turns the responsive/mobile design in `docs/mail-ui.md` into an executable build. It is
**frontend-only** — no new backend contracts. The work has two intertwined goals the design treats
as one: **eliminate nested scrolling** (the structural defect that also makes desktop feel off) and
**make the same component tree serve a phone** by collapsing panes into a navigation stack.

Read with the design memories [[domain-07-frontend-ux]], [[unified-mail-timeline-ui]],
[[email-representation-design]], [[drafts-design]].

---

## 0. The two governing rules (the why)

1. **One scroller per pane.** At any instant the active pane has exactly one `overflow-y-auto`
   descendant; it is `flex-1`, everything else is `flex-none`. Nothing inside the scroller scrolls.
2. **Don't make the user scroll far.** Surfaces that would balloon the page (an open email body, a
   reply editor) collapse to an indicator and *expand in flow* or *take over the pane* — never nest.

Mobile is then mostly free: the pane *is* the screen, so "one scroller per pane" becomes "one
scroller per screen," and the desktop two-pane shell folds into a drill-down stack.

---

## 1. What already exists (grounding — do not rebuild)

Verified in `frontend/src` at HEAD:

- **`pages/WorkspacePage.tsx`** — the shell: fixed `w-64` `aside` sidebar (no breakpoint), a
  `flex-1` main pane, the Inbox list (`ThreadPreviewRow` → `ExpandedThread` rendered **as a row
  inside the list scroller**), the Chats timeline + floating composer, search, secure input, SSO.
  Uses `h-[100dvh]` on the shell (good). Exactly one responsive class in the file (`hidden sm:inline`).
- **`features/mail/ExpandedThread.tsx`** — `h-[90vh]` with its own `overflow-y-auto`; rendered
  between sibling preview rows → **list-inside-thread nesting**.
- **`features/mail/EmailCard.tsx`** — body in a `sandbox=""` `iframe h-[50vh]` → **internal scroll**;
  inline Reply/Forward unfolds the full `DraftEditor` below the message.
- **`features/compose/DraftEditor.tsx`** — shared editor; body is `max-h-[42vh] overflow-y-auto`
  → a **fourth** nested scroller when inline. Mounted by `ComposeModal` (centered dialog) and
  `EmailCard` (inline).
- **`features/compose/ComposeModal.tsx`** — centered desktop dialog (`pt-[7vh]`, `max-h-[86vh]`).
- **`index.css`** — `.ac-shell` etc.; viewport sizing via `vh`/`100vw` in places.

### Scroll-nesting reality (load-bearing)
At runtime the Inbox stacks **three** scrollers — list (`WorkspacePage.tsx:1554`) →
`ExpandedThread` (`:128/:142`) → email iframe (`EmailCard.tsx:165`) — and **four** when a reply is
open (DraftEditor body `:421`). This plan removes all but one per pane.

### Dependency on T07.D2
Group F assumes the decompose work has carved the sidebar / `ThreadList` / `SearchPanel` out of
`WorkspacePage`. If D2 is incomplete, F1 and F4 extract what they touch as they go (note in PRs).

---

## 2. T07.F1 — One-scroller invariant + thread-takeover pane

**Goal:** the main pane becomes a state machine (`list | thread | chat | search`) mounting exactly
one scroller. A thread fills the pane instead of nesting in the list.

- In `WorkspacePage`, split the Inbox branch: when `openThreadKey == null` render the scrolling
  `ThreadList`; else render the thread-takeover layout — **`ExpandedThread` is the pane content, not
  a `threads.map` row.** Remove the "expanded thread is a row between previews" structure
  (`WorkspacePage.tsx:1562-1614`).
- Rework `ExpandedThread`: drop `h-[90vh]`; become `flex h-full flex-col` with three zones —
  header (`flex-none`), conversation (`flex-1 min-h-0 overflow-y-auto overscroll-y-contain`),
  composer (`flex-none`). It is the only scroller in the pane.
- New `features/mail/ThreadPeek.tsx`: the prev/next thread collapsed to a pinned ~40px line,
  rendered above the header and below the composer — the visible edges of the list pushed out when
  the thread expanded. **Tap → `closeThread()`** (return to list). At the list ends a peek reads
  "Back to list." Header **‹ All messages** is the same action.
- **Open/close is one reversible animation.** Closing: the thread zone collapses (`max-height`→0 +
  fade) while the two peeks translate toward each other; on transition end, swap to the list state.
  Opening reverses it (tapped row expands; neighbors slide out to become peeks). Respect
  `prefers-reduced-motion` (snap instead of animate). A peek tap **never** opens the adjacent thread.
- Scroll restoration: stash the list `scrollTop` when opening a thread; reapply on close (a ref +
  effect, or lift the list into its own component that remembers its offset).

**Done when:** the Inbox never mounts two scrollers; opening a thread fills the pane; tapping a peek
animates back to the list (no thread toggling) and restores position. `npm run build` green.

---

## 3. T07.F2 — Email card expansion ladder

**Goal:** an email grows in flow through preview → expanded → full; no internal scroll.

- `EmailCard` gains a 3-state disclosure (`preview | expanded | full`); newest message defaults to
  `expanded`, older to `preview`. One bottom handle whose label tracks state (`Show more` /
  `Show quoted text` / `Show less` / `Hide quoted text`).
- **Unique content** renders as **sanitized inline HTML** (not an iframe) so it flows and supports
  `line-clamp` in preview. Reuse the ingest-time unique-content + sanitizer
  ([[email-representation-design]]); confirm a sanitized inline variant is exposed on the message
  detail payload (add to the existing fetch if missing — still no *new* endpoint).
- **Full raw HTML** tier: keep the locked-down iframe but auto-size to content
  (`sandbox="allow-same-origin"` without `allow-scripts`; set height via `load` + `ResizeObserver`),
  **or** an "Open original ↗" full-screen reader for hostile markup. Pick auto-size as default;
  reader as the fallback affordance. Remove `h-[50vh]`.

**Done when:** no email body has an internal scrollbar; quoted/original content is gated; untrusted
HTML never executes. `npm run build` green.

---

## 4. T07.F3 — Draft chip + responsive DraftSurface

**Goal:** a draft is an indicator; the editor is a surface you navigate to.

- New `features/compose/DraftChip.tsx`: one row (type · recipients · snippet · status). Anchored
  below the source message for replies; pinned above the composer for forward/thread-level drafts.
  No draft → keep the Reply/Forward buttons, which now *create a draft + open the surface*.
- New `features/compose/DraftSurface.tsx`: wraps `DraftEditor`, adapts by breakpoint —
  - `md+`: bottom popout anchored to the message (current behavior); collapses back to the chip.
  - `<md`: `fixed inset-0 z-50` full-screen view with a top bar (‹ back = save & return; **Send**).
- `DraftEditor` gains `variant: "popout" | "surface"`. In `surface`, the body drops
  `max-h-[42vh]` and becomes `flex-1 min-h-0 overflow-y-auto` (the sole scroller); recipients/
  subject/toolbar pin top, AI strip/actions pin bottom.
- Remove the inline-editor unfold from `EmailCard` (`EmailCard.tsx:210-224`) — it becomes chip +
  surface. `ComposeModal` reuses `DraftSurface` (full-screen on mobile) rather than its own dialog.
- Persistence/autosave per [[drafts-design]] (chip reflects `Draft`/`autosaved`/`Edited by AI`).

**Done when:** starting a reply adds ~one chip row to the thread (not the full editor); the mobile
editor is a full view with clear back/send and a single scroller; desktop popout unchanged.

---

## 5. T07.F4 — Responsive shell: drawer nav + breakpoints

**Goal:** the two-pane shell folds to a single-pane stack below `md`.

- `aside` → `hidden md:flex`; render the same sidebar content on mobile as a drawer
  (`fixed inset-y-0 left-0 z-40 w-[85%] max-w-xs` + translate-x transition + backdrop), state
  `sidebarOpen`. Hamburger in the pane top bar (`md:hidden`); selecting a folder/chat closes it.
- Give the main pane a mobile top bar (hamburger + current folder/thread title) so "where am I /
  how do I get out" is always present; reuse the existing folder/thread header.
- Routing/back: push a history entry when opening a thread and when opening a `DraftSurface`, so the
  OS/browser back maps to in-app back (thread → list, surface → thread). Coordinate with T07.D2's
  router.

**Done when:** usable at 375px; drawer toggles/auto-closes; back navigates the stack instead of
exiting the app. `npm run build` green.

---

## 6. T07.F5 — Mobile input ergonomics & polish

- `overscroll-y-contain` on every scroller (list, conversation, search results, draft body).
- `vh → dvh` for all viewport-fraction sizing (`SearchPanel` `55vh`, `ComposeModal` `7vh`/`86vh`,
  any `index.css` `vh`).
- Keyboard: pinned footers (agent composer, `DraftSurface` actions) get
  `padding-bottom: max(…, env(safe-area-inset-bottom))`; new `lib/useVisualViewport.ts` sets a
  `--kb` offset that lifts the footer above the on-screen keyboard.
- Touch targets ≥44px under the mobile breakpoint (sidebar tabs/rows, peek bars, send, chips).
- `ComposeModal` full-screen on mobile (handled if it routes through `DraftSurface` in F3).

**Done when:** the composer stays above the keyboard on iOS; no rubber-band chaining; thumb-sized
targets; no `vh` left in viewport sizing.

---

## 6b. T07.F6 — Mark-as-read by viewport visibility

**Goal:** a message is marked read when the user actually sees it, not when a thread is opened.

- New `lib/useOnScreen.ts`: an `IntersectionObserver` hook (configurable `root`, `threshold ≈ 0.6`)
  reporting when an element is sufficiently visible.
- In the conversation scroller, each `EmailCard` registers with the observer (root = the scroller).
  On first sufficient visibility, if the message is unread, fire a debounced, **one-way** mark-read
  via the flags endpoint (`POST /api/mail/{id}/messages/{mid}/flags`), then unobserve it.
- Update local state so the card's unread indicator clears immediately; reflect the change in the
  thread-list unread badges and folder counts.
- Guard against churn: never re-mark; coalesce rapid scrolls; skip when `document.hidden`.

**Done when:** scrolling a message into view marks it read and clears its dot; counts update; no
repeated flag calls. Depends on F1's conversation structure. `npm run build` green.

---

## 7. Build waves (sequencing)

Pairs naturally with the file seams from T07.D2. Where F-tasks touch the same file (`WorkspacePage`,
`EmailCard`, `DraftEditor`) they are **not** file-disjoint — stage rather than fully parallelize.

1. **Wave 0 — T07.F1.** The invariant + thread-takeover; everything else lands into this structure.
   Establishes the pane state machine F3/F4 build on.
2. **Wave 1 (after F1):**
   - **F2** email ladder (touches `EmailCard`); **F6** read-tracking rides alongside it (same
     `EmailCard` / conversation scroller — sequence the two `EmailCard` edits, don't parallelize).
   - **F4** responsive shell/drawer (touches `WorkspacePage` shell + sidebar) — file-disjoint from F2/F6.
3. **Wave 2 — F3** draft chip + surface (touches `EmailCard` + `DraftEditor`; sequence after F2's
   `EmailCard` edits to avoid collision).
4. **Wave 3 — F5** polish (cross-cutting CSS/hook; lands last).

**Verification:** `cd frontend && npm run build` (typecheck) + manual smoke via the run/verify
skill at a 375px viewport and a desktop width. No task is done until its roadmap success criteria
are met, the one-scroller invariant holds (visually: one scrollbar per pane), and the build is green.

---

## 8. Risks & decisions

- **Sanitized-inline vs iframe for unique content (F2).** Inline is required for flow + `line-clamp`;
  it leans entirely on the sanitizer. Treat the sanitizer as the trust boundary; the iframe path is
  the fallback for raw/hostile HTML only.
- **`sandbox="allow-same-origin"` for auto-sizing (F2).** Safe *without* `allow-scripts` (no
  execution → no exfil/sandbox-escape). If security review objects, fall back to the full-screen
  reader escape hatch and skip inline auto-sizing.
- **Peek behavior (F1) — LOCKED.** Peeks **return to the list** with a converging animation; they
  do not toggle between adjacent threads (not a useful loop). Open/close is one reversible animation;
  honor `prefers-reduced-motion`.
- **Chip anchoring (F3) — LOCKED (hybrid).** Reply/reply-all chips anchor in-flow below the message
  they answer; forward / thread-level / agent-prepared drafts pin just above the composer (no source
  message to anchor to).

---

## 9. Task ledger

- [x] **T07.F1** One-scroller invariant + thread-takeover pane — *landed.* `ExpandedThread` fills the
  pane (`h-full`, no `h-[90vh]`); `WorkspacePage` renders list state and thread state as mutually
  exclusive branches (no list-inside-thread nesting); new `ThreadPeek` prev/next bars return to the
  list (do not toggle threads); list scroll position restored via `useLayoutEffect` + stashed offset;
  reduced-motion-aware `ac-thread-enter` animation. *Remaining:* converging-exit animation (currently
  snaps to the list) — a follow-up; structure + one-scroller invariant are done. Typecheck green.
- [x] **T07.F2** No internal scroll for email bodies — *landed (modal approach, owner-chosen).* The
  inline iframe is gone; `EmailCard` shows a clamped non-scrolling text preview + a **View full
  message** button (with attachment count). New `MessageModal` (80vw × 90dvh, centered) shows the
  whole message — metadata, body, attachments — with the full HTML in a `sandbox=""` iframe that
  scrolls *inside the modal* (sandbox unchanged → no security regression; no nesting in the
  conversation). **Mobile:** `MessageModal` is a full-screen viewer (`fixed inset-0`, no card) with a
  **‹ Back** to the conversation; centered 80vw×90dvh card on `md+`. *Remaining:* `SearchResults.tsx`
  has the twin `h-[50vh]` reveal iframe — apply the same modal there as a follow-up. Typecheck green.
- [x] **T07.F3** Draft chip + responsive DraftSurface — *landed.* On mobile a reply/forward draft
  collapses to a `DraftChip` (per draft); tapping opens the full-screen `DraftSurface` (back =
  return without discarding; the draft autosaves). `DraftEditor` gained `variant="surface"` so its
  body is the sole flex-1 scroller (no nested cap). Desktop keeps the inline editor unchanged. Wired
  on the `useDrafts` path (the live workspace one) reusing the agent's `DraftState`/`DraftCard`
  handlers — not a fork. *Remaining:* the legacy no-handlers `mode` path stays inline; standalone
  agent `DraftCard`s in the timeline aren't chip-collapsed yet.
- [x] **T07.F4** Responsive shell: drawer nav + breakpoints — *landed.* `aside` is an off-canvas
  drawer below `md` (backdrop + `-translate-x-full` ↔ `translate-x-0`), a static column on `md+`;
  hamburger in the toolbar (`md:hidden`); drawer auto-closes on folder/chat/new-chat select.
  **Mobile search:** the toolbar collapses the inline `SearchBar` to a 🔍 icon below `md`; tapping it
  opens the agentic search **full-screen** (`fixed inset-0`, autofocused) with the same SearchBar +
  agent panel + results and a Cancel; the in-pane search render is `hidden md:flex` so mobile uses
  only the overlay. When **expanded**, `SearchPanel` takes a `fill` prop and occupies the whole
  screen (results hidden behind it) instead of the desktop panel-over-results split. **Back gesture:**
  `useHistoryBackClose` pushes a history entry per mobile full-screen surface (thread, drawer, search,
  `MessageModal`, `DraftSurface`) so the device Back unwinds them last-opened-first toward the list
  instead of leaving the app.
- [x] **T07.F5** Mobile input ergonomics & polish — *landed.* `vh → dvh` (ComposeModal, DraftEditor
  body, SearchPanel); `overscroll-y-contain` on thread/chat/list/draft scrollers; `ComposeModal`
  full-screen on mobile / centered card on `md+`. **Keyboard:** chose the
  `interactive-widget=resizes-content` + `viewport-fit=cover` viewport hint (in `index.html` *and*
  the served `document_head.html`) over fragile JS offsets — the layout viewport shrinks for the
  keyboard so `dvh`/`bottom-0` composers sit above it; `env(safe-area-inset-bottom)` added to both
  pinned composers. **Touch targets:** `min-h-11 md:min-h-0` on sidebar tabs, folder rows, chat
  rows, New-chat. `useVisualViewport` remains available as a JS fallback if a browser ignores the
  hint. *Remaining:* wider 44px sweep across minor controls if QA wants it.
- [x] **T07.F6** Mark-as-read by viewport visibility — *landed.* `useOnScreen` drives an
  end-of-conversation sentinel in `ExpandedThread`; when on-screen it calls `onViewed` →
  `POST /api/conversations/{id}/view` (bumps `last_viewed_at`, clearing **both** mail `unread_count`
  and `agent_unread` — i.e. the latest agent turn counts as read), guarded by a per-(conversation,
  event-count) signature so it fires once per batch of new content. `closeThread` quietly reloads the
  folder so the list `StatusDot`s reflect it; `loadChats` refreshes the Chats tab. *Remaining:*
  chat-tab parity (same sentinel on the Chats timeline) + per-message provider read flags if desired.
</content>

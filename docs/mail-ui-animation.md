# Mail UI — Motion & Transitions

## Why this exists

The workspace surfaces are conceptually **persistent** — the thread list, the conversation, a
draft, the sidebar — but navigation **reparents and swaps** them: a list row becomes the whole pane,
a draft chip becomes a full-screen editor, the sidebar teleports in. Each swap is an instantaneous
DOM replacement, so the eye loses the through-line ("is this the same thing? where did it go?").

Motion here is **continuity, not decoration**. The governing rules:

> Animate the **relationship** between before/after states, keep it to **a few keyframes**
> (150–250ms, transform/opacity only), and make **Back the visual inverse of Forward**.

This complements, and never violates, the [mail-ui.md](mail-ui.md) invariants (one scroller per pane,
thread-takeover, draft chip/surface). Motion is layered on top of the existing state machine in
`pages/WorkspacePage.tsx`; it does not change navigation semantics.

## Inventory of transitions

| Transition | State (in `WorkspacePage`) | Desktop | Mobile | Motion type |
|---|---|---|---|---|
| List → thread takeover | `openThreadKey` | row → pane; neighbors → peeks | full-screen push | shared-element / FLIP |
| Thread → list (close / peek / Back) | `closeThread` | peeks converge; pane → row | pop back | reverse of above |
| Email ladder (preview→expanded→full) | `EmailCard` open | height grow in flow | same | height/auto |
| Draft chip → DraftSurface | `editing` (EmailCard) | n/a (inline) | chip → full-screen | shared-element morph |
| Sidebar drawer | `sidebarOpen` | static | slide + backdrop fade | slide (has `transition-transform`) |
| Search 🔍 → overlay | `searchMobileOpen` | inline | full-screen | fade / slide-up |
| Message modal | `showFullBody` | card zoom-in | full-screen push | fade-scale / push |
| Tab switch Inbox↔Chats | `activeTab` | content swap | content swap | directional slide / crossfade |

Three are **shared-element** (list↔thread, chip↔surface, modal-from-trigger) — hardest, highest
payoff. The rest are enter/exit (slide/fade) that plain CSS handles.

## Technique menu (trade-offs for this stack: React 18 + Vite + Tailwind, no router/anim lib yet)

- **Plain CSS transitions/keyframes** — what we use today (`ac-thread-enter`, drawer `translate-x`).
  Cheap, GPU-friendly, zero deps. Can't animate unmounting nodes or reparenting. Good for drawer +
  overlay enter, and (with a brief "closing" latch) the converging thread-close.
- **View Transitions API** (`document.startViewTransition` + `view-transition-name`) — the browser
  snapshots old & new DOM and tweens, **morphing a named element from its old box to its new box**
  across a subtree swap. Solves our reparenting problem in ~10 lines and ties into back/forward.
  Caveats: Chromium shipped; Safari 18.2+ partial; Firefox flagged → **progressive enhancement**.
  React gotcha: the DOM must mutate **inside** the callback → wrap the state update in `flushSync`.
- **Manual FLIP** — powerful, no deps, but bespoke and error-prone across reparenting.
- **Web Animations API** (`el.animate`) — good for imperative one-offs (peek converge).
- **`framer-motion`** — `layout`/`layoutId` give automatic FLIP and shared-element **across
  components** (chip in EmailCard → surface), `AnimatePresence` for real exits; works in all
  browsers. Cost ~30–40kB gz. `tailwindcss-animate` is a tiny enter/exit-only alternative.

**Direction chosen — two tiers:**
1. **Tier 1 (no deps):** CSS for drawer + overlay enter/exit and the converging thread-close; the
   **View Transitions API** as a progressive enhancement for the pane swaps (list↔thread, tab,
   search, modal), degrading to instant where unsupported.
2. **Tier 2 (decide later):** adopt `framer-motion` only if the shared-element morphs (chip↔surface,
   row↔takeover) must be pixel-perfect on Safari/Firefox too. We may find View Transitions suffices.

## Browser forward/back integration

We already push history entries in `lib/useHistoryBackClose.ts`. To make **Back play Forward's
animation in reverse**, two pieces:

**1. Detect direction.**
- *History index (works everywhere):* store an incrementing counter in `history.state`
  (`{ acIndex: n }`); on `popstate`, compare the new index to the last seen — lower = **back**,
  higher = **forward**. ~15 lines; generalizes `useHistoryBackClose` into a small nav controller.
- *Navigation API (Chromium):* `navigation.addEventListener('navigate', …)` gives `navigationType`
  and `destination.index` directly, and can drive the transition via `intercept()`. Use where
  available; fall back to the index method.

**2. Drive the animation with direction.** Set `data-nav="back|forward"` on `<html>` for the
transition's duration and key the keyframes off it:

```css
html[data-nav="forward"]::view-transition-new(ac-pane) { animation: ac-slide-in-right .22s ease; }
html[data-nav="forward"]::view-transition-old(ac-pane) { animation: ac-slide-out-left  .22s ease; }
html[data-nav="back"]   ::view-transition-new(ac-pane) { animation: ac-slide-in-left   .22s ease; }
html[data-nav="back"]   ::view-transition-old(ac-pane) { animation: ac-slide-out-right .22s ease; }
```

```ts
// One place that turns a navigation into an animated state change.
function navigate(direction: "forward" | "back", apply: () => void) {
  if (reducedMotion || !document.startViewTransition) { apply(); return; }
  document.documentElement.dataset.nav = direction;
  const vt = document.startViewTransition(() => flushSync(apply));
  vt.finished.finally(() => delete document.documentElement.dataset.nav);
}
```

Flow: **Forward** (tap a row) → push entry, `navigate("forward", () => setOpenThreadKey(key))`.
**Back** (device/browser back) → the `popstate` handler computes `direction="back"` and runs
`navigate("back", () => closeThread())`. Same keyframes, mirrored — Back *is* the inverse, driven by
the real browser Back button/gesture. Only the changing pane is named (`view-transition-name: ac-pane`
on the content wrapper) so the persistent sidebar/toolbar don't slide.

## Shared-element specifics

- **Row → takeover** (View Transitions): give the tapped `ThreadPreviewRow` and the takeover
  container the same `view-transition-name: ac-thread-active` (only one element holds a name at a
  time — old row & new pane share it → the box morphs). Peeks get their own names so they slide from
  list positions to the edges. Close reverses for free.
- **Draft chip → DraftSurface** (spans two components, want Safari too → `framer-motion` `layoutId`):
  shared `layoutId="draft-<id>"`; the chip expands into the surface and collapses on Back. View
  Transitions can also do this (shared name) if Chromium-first is acceptable.
- **Email ladder** (height auto): cheapest robust trick is `grid-template-rows: 0fr → 1fr` on a
  wrapper (animatable, unlike `height:auto`), or a short View Transition. Keep ≤160ms (high-frequency).

## Guardrails

- **Reduced motion:** `lib/useReducedMotion.ts` gates every animated path; `navigate()` no-ops under
  it. Belt-and-suspenders CSS: `@media (prefers-reduced-motion: reduce){ ::view-transition-group(*){ animation:none } }`.
- **Cheap properties only:** transform/opacity (and the grid-rows trick). Never animate
  `top/left/width/height` outside FLIP/VT.
- **Durations:** 180–220ms enter, 150–180ms exit; ease-out forward, ease-in back.
- **React + VT:** the mutation must run inside the callback → `flushSync`. The #1 footgun.
- **iOS edge-swipe** fires `popstate` with its own rubber-band; our VT may double up — verify on
  device, suppress our transition when the Navigation API reports a traversal it already animates.
- **Don't animate the data stream:** appending timeline events must *not* trigger layout transitions
  — scope `navigate()` strictly to navigation state, never to event/data updates.

## Phasing

- **Phase A — CSS, all browsers (lowest risk):** drawer slide + backdrop fade; overlay enter
  (search/modal/draft-surface) fade+translate; finish the **converging thread-close** (a brief
  `closing` latch keeps the pane mounted to animate out). Files: `index.css`, `WorkspacePage.tsx`,
  `WorkspaceSidebar.tsx`, the overlay components.
- **Phase B — View Transitions foundation:** `lib/useViewTransition.ts` (`navigate()` wrapper with
  reduced-motion + feature-detect + `flushSync`); name the content pane `ac-pane`; apply to
  list↔thread and tab switch with directional keyframes.
- **Phase C — browser back/forward direction:** promote `useHistoryBackClose` into a `useNavStack`
  (indexed entries + direction on pop; Navigation API where available) feeding `data-nav`. Back
  becomes the mirror of Forward.
- **Phase D — shared-element morphs:** row↔takeover via `view-transition-name`; chip↔surface via VT
  name or `framer-motion`. The showpiece polish.

Phase A + B kill most of the disorientation; D is the "wow."

## Relationship to other docs

- Design invariants: [mail-ui.md](mail-ui.md).
- Roadmap: `tasks/roadmap/07-frontend-and-ux.md` (**Task group G**).
- Plan: this doc is the design; the executable steps live in the roadmap group and
  `tasks/mobile-responsive-ui-implementation-plan.md`'s sibling sequencing.
</content>

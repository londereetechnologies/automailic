# Plugin Panel — Design

The plugin panel is the Automailic surface embedded **inside** a mail client
(Outlook, Gmail) as a pinned vertical companion to the message the user is
reading. This document is the authoritative design for that surface.

It builds on two existing specs and **overrides one of them** for the plugin
context:

- [email-client-integration.md](email-client-integration.md) — the thin-shell +
  user-configured-backend architecture and the per-host manifest story. Still in
  force; this doc fills in the panel's UI and host-adapter contract.
- [thread-ui.md](thread-ui.md) — the shared chat-style timeline. Still the source
  of truth for most widgets, **except email rendering**: in the plugin the host
  client already shows the email body, so emails collapse to compact event lines
  (see [§5.2](#52-emails-render-as-event-lines-not-cards)). Where this doc and
  thread-ui.md disagree about the plugin surface, this doc wins.
- [outlook-add-in-deployment.md](outlook-add-in-deployment.md) — how the Outlook
  manifest is generated and deployed. The taskpane shell that manifest points at
  is the Outlook implementation of the `HostAdapter` + vertical panel described
  here.

---

## 1. Core concept: a companion view, not a second inbox

The panel's only job is to **make the active automation state legible next to the
email the user is already reading.** The mail client owns the email; the panel
owns *what the agent is doing about it*.

That reframing is the whole design. Everything that follows — the vertical
layout, the collapsed email lines, the host adapter — falls out of "don't
re-render what the host already shows; show only the agent activity the host
can't."

Non-goals: the panel is **not** a mail reader, not a compose window, and not the
full standalone workspace. Heavy/administrative flows (setup, rule authoring,
search) stay in the browser workspace; the panel links out to them when needed.

---

## 2. Architecture: one shared panel, a thin per-host adapter

Reuse is the rule (per the 6.3/6.4 task notes and email-client-integration.md):
the timeline, chat input, approval/draft/secure-input/tool-call widgets, the
real-time client, and the entire `/api/plugin/*` contract are **shared and
identical** across hosts. The only host-specific code is a `HostAdapter`.

```
┌──────────────────────────── mail client (Outlook / Gmail) ────────────┐
│  ┌──────────────── plugin shell (per host) ─────────────────────────┐ │
│  │   HostAdapter        ── auth, current-message, navigation         │ │
│  │        │                                                          │ │
│  │        ▼                                                          │ │
│  │   Shared vertical panel  (timeline · widgets · chat · mode)       │ │
│  │        │  HTTP + WebSocket                                        │ │
│  └────────┼──────────────────────────────────────────────────────────┘ │
└───────────┼─────────────────────────────────────────────────────────────┘
            ▼
   Automailic backend  ── /api/plugin/* (already implemented)
```

`plugin_api.py` already anticipates the split: `PluginProvider {MICROSOFT,
GOOGLE, …}` and `PluginAuthMethod {MSAL_POPUP, OFFICE_JS, GOOGLE_OAUTH,
CLIENT_SESSION, TOKEN_EXCHANGE, LOCAL_DEV}`. A `HostAdapter` simply selects the
right `(provider, auth_method)` pair and feeds the panel a stream of
"current message" events.

---

## 3. The HostAdapter contract

A `HostAdapter` resolves exactly two concerns — **auth** and **navigation** —
plus a little optional chrome. Conceptually:

```ts
interface HostAdapter {
  // identity / auth
  provider(): "microsoft" | "google";
  acquireBackendSession(): Promise<SessionToken>;
  //   obtains a host token (SSO/OAuth/popup) and exchanges it at
  //   POST /api/plugin/session, returning a backend session token.

  // navigation / context
  currentMessage(): MessageRef | null;
  //   { messageId, internetMessageId?, threadId? } for the message on screen.
  onMessageChange(cb: (ref: MessageRef | null) => void): () => void;
  //   fires when the user opens a different message; returns an unsubscribe.
  revealMessage?(ref: MessageRef): void;
  //   optional: focus a message back in the host (used by email event lines).

  // chrome
  hostTheme(): "light" | "dark";
  capabilities(): { canPin: boolean; canBadge: boolean; supportsCompose: boolean };
}
```

Everything above the adapter is shared. Everything the adapter returns flows into
two backend calls the panel already has: `POST /api/plugin/session` (once, on
connect) and `GET /api/plugin/context?...` (on every message change).

---

## 4. Host implementations

### 4.1 Outlook taskpane (read surface, pinned)

- **Shell:** Office.js taskpane, pinned. The generated manifest already declares
  `SupportsPinning`, so the panel stays open as the user moves between messages.
- **Auth:** default is MSAL popup → token exchange (`provider=microsoft`,
  `auth_method=msal_popup`). When deployed with `--sso`, use Office SSO
  (`OfficeRuntime.auth.getAccessToken`, `auth_method=office_js`).
- **Current message:** `Office.context.mailbox.item.internetMessageId` (read
  mode); `item.itemId` as a fallback the backend can resolve.
- **Navigation:** `Office.context.mailbox.addHandlerAsync(ItemChanged, …)`.
- **ID → conversation:** backend resolves by `internetMessageId`.

### 4.2 Gmail — Chrome Side Panel extension (lead implementation, individual users)

Chosen first because it needs no Workspace admin and works in personal Gmail.

- **Shell:** Manifest V3 extension; the shared panel renders in the Chrome **Side
  Panel**. A content script observes Gmail; a service worker handles the badge.
- **Auth:** `chrome.identity.getAuthToken` for Google OAuth → token exchange
  (`provider=google`, `auth_method=google_oauth`). Session token stored in
  `chrome.storage.local`.
- **Current message:** message id from the Gmail URL hash / DOM; navigation
  detected via URL-change observation, relayed to the side panel over
  `chrome.runtime` messaging.
- **ID → conversation:** backend resolves the Gmail id to an RFC Message-ID
  (`GET /api/plugin/context?messageId=<gmailId>&provider=google`).

### 4.3 Gmail — Workspace add-on (org follow-on)

- **Shell:** Workspace add-on; the shared panel runs in an iframe card.
- **Auth:** OAuth scopes declared in the add-on manifest; token available via the
  add-on SDK → token exchange (`provider=google`).
- **Current message:** provided natively by the contextual trigger — no DOM
  parsing.

### 4.4 At a glance

| Concern | Outlook | Gmail (Chrome ext) | Gmail (Workspace add-on) |
|---|---|---|---|
| Shell host | Office.js taskpane, pinned | Chrome Side Panel | iframe card |
| Auth default | MSAL popup | `chrome.identity` OAuth | add-on OAuth |
| Auth (org/SSO) | Office SSO (`--sso`) | — | domain OAuth scopes |
| Current message | `internetMessageId` | URL/DOM id | native trigger |
| Navigation event | `ItemChanged` handler | URL observer → runtime msg | re-trigger |
| ID resolution | by `internetMessageId` | Gmail id → Message-ID | Gmail id → Message-ID |

Same panel, same endpoints — only the adapter differs.

---

## 5. The vertical timeline

Two deliberate overrides of thread-ui.md for this surface.

### 5.1 Vertical-first layout

A single narrow column (~320–400px), three zones:

```
┌─────────────────────────────┐
│ State strip (one bar)        │  status · mode · pending · conn dot
├─────────────────────────────┤
│ Timeline (scrolls)           │  emails = lines, agent activity = widgets
│   …                          │
├─────────────────────────────┤
│ Chat input (fixed)           │  message + quick actions
└─────────────────────────────┘
```

- The **state strip** collapses agent status, automation mode toggle, pending
  count, and connection dot into one compact bar — not stacked cards. This is
  thread-ui.md's "compact sidebar discipline" hardened into a single-column rule.
- All widgets are full-width and flat; no side-by-side. Editors (draft edit, rule
  refine) open as **bottom sheets / overlays**, never modals or split panes.
- Progressive disclosure by default: tool arguments, reasoning checkpoints, and
  full results are collapsed; one tap expands in place.

### 5.2 Emails render as event lines, not cards

This is the core change. thread-ui.md §"Email Received/Sent" specifies an
expandable card with a body snippet and click-to-read-full-body. In the plugin
that's redundant — the body is already on screen in the host. So an email
collapses to **one row of metadata only:**

- a direction glyph (`↓` received / `↑` sent)
- short sender (received) or recipient (sent) name
- truncated subject (single line, ellipsis)
- relative timestamp
- **chips only**, no prose: agent-unread dot, attachment count, send status
  (sent / pending / failed, and whether autonomous, on-approval, or manual)

What an email line **does not** have in the plugin: no body snippet, no inline
expand-to-read. Its one optional affordance is **reveal in host**
(`HostAdapter.revealMessage`) — jump the mail client to that message rather than
reproducing it in the panel.

The **currently-viewed** message gets a persistent highlight and a "viewing"
marker, so the user always sees where in the automation timeline they are
standing relative to the email open beside the panel.

### 5.3 Inverted rendering priority

The net effect is an inversion of the browser client's visual weight:

| Event class | Browser workspace | Plugin panel |
|---|---|---|
| Email received / sent | rich card + snippet + expand | **one-line marker, reveal-in-host** |
| Agent response / user chat | chat bubble | chat bubble (unchanged) |
| Tool call | structured widget | structured widget (unchanged) |
| Approval request | prominent action card | prominent action card (unchanged) |
| Draft artifact | draft card w/ actions | draft card w/ actions (unchanged) |
| Reasoning / system note | collapsible note | collapsible note (unchanged) |
| Secure input | inline form widget | inline form widget (unchanged) |

Emails shrink to markers; **the agent's actions stay full-size**, because that is
the information the panel uniquely contributes — the host shows none of it.

### 5.4 Current-message anchoring & empty states

On every `onMessageChange`:

1. Resolve the message → its conversation via `/api/plugin/context`.
2. If a conversation with automation history exists: load its timeline, scroll to
   and highlight the matching email line.
3. If none exists yet: show a one-line empty state with `[Start agent]` /
   `[Watch this thread]` — never a blank panel.

Disconnection, agent-thinking, and long-running tool states follow thread-ui.md's
real-time behavior, rendered in the compact single-column form (a thin banner /
typing indicator, not a full-width card).

---

## 6. The shared `surface` density prop

To honor "shared UI, no per-host fork," the divergence is a **render mode**, not a
separate component tree. The shared timeline takes a `surface` prop:

- `browser-wide` → email events render as cards (thread-ui.md default).
- `plugin-vertical` → email events render as lines (§5.2); layout switches to the
  single-column rules (§5.1).

Only the email-event component and the layout shell branch on it. Every other
widget is identical across surfaces.

---

## 7. Auth flow (sequence)

```
panel mounts
   │
   ▼
HostAdapter.acquireBackendSession()
   │   Outlook: MSAL popup / Office SSO    Gmail: chrome.identity / add-on OAuth
   ▼
POST /api/plugin/session  { provider, auth_method, external_token, … }
   │   ← backend session token (stored in host storage)
   ▼
GET /api/plugin/info           (capabilities, badge endpoint)
   ▼
HostAdapter.onMessageChange ──► GET /api/plugin/context?…  ──► load timeline
   │
   ▼
WS /api/plugin/conversations/{id}/stream   (live events)
```

Session-token verification on the backend is already timing-safe (T03.S3); the
adapter only ever holds the short-lived host token plus the backend session
token, never long-lived secrets.

---

## 8. Build staging

- **Reused as-is:** `/api/plugin/*` (session, context, events, badge, approve,
  deny, chat, mode, quick-action); the WS event stream; approval / draft /
  secure-input / tool-call widgets; mode toggle; chat input.
- **New, small:** the `HostAdapter` interface + Outlook and Gmail implementations;
  the vertical shell layout; current-message anchoring.
- **New, key:** the `surface` density prop + the line/card email-event renderer.

Suggested order, mirroring how the Outlook manifest is already staged:

1. Shared `plugin-vertical` panel + `surface` prop + email event line (host-agnostic, testable in the browser).
2. Outlook taskpane shell + `HostAdapter` (the `/outlook/taskpane.html` target from the manifest work).
3. Gmail Chrome Side Panel extension + `HostAdapter`.
4. Gmail Workspace add-on (org follow-on).
5. Notification badges per host (`chrome.action.setBadgeText`; Outlook pinned-panel indicator).

---

## 9. Open questions

- **Compose surface.** Outlook exposes a compose command; should the panel offer
  anything in compose (e.g., "draft with agent") or stay read-only for v1?
- **Reveal-in-host fidelity.** Gmail's DOM-based navigation is less reliable than
  Outlook's API; confirm `revealMessage` is feasible in the Chrome extension or
  degrade it to a no-op there.
- **Multi-account.** Both hosts can have several mailboxes connected; the adapter
  must report which account the current message belongs to so the backend scopes
  the session's `mailbox_ids` correctly.

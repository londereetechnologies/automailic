# Domain 07 — Frontend & UX — Implementation Plan

**Status:** Honed (design locked 2026-06-22) · **Roadmap:** `tasks/roadmap/07-frontend-and-ux.md`
**Supersedes** the task framing in the roadmap where they differ (noted inline).

This plan turns Domain 07 into an executable build. It encodes the product framing the
owner set on 2026-06-22 and the three UX forks resolved that day. Read it with
`tasks/roadmap/07-frontend-and-ux.md` (task IDs, success criteria) and the design memories
[[unified-mail-timeline-ui]], [[email-representation-design]], [[agentic-inbox-search]].

---

## 0. Product framing (the why)

Automailic is a **minimalist mail client whose real job is to let the user hone an automation
safely**, using an embedded chat UI where **email messages are events in the timeline**. The
user keeps their normal mail client for advanced work — but must not be frustrated by missing
basics. The mail thread *is* the agentic timeline.

### Governing rule — chrome vs. agent
A capability earns **chrome (dedicated UI)** only if it is one of four things; otherwise it is a
**verb the agent performs** (typed in chat, gated by the existing tool-approval rail):

1. **Reading & navigation** — folder tree, thread list, message body, attachments.
2. **Composing/editing prose** — new message, reply, forward, and editing an agent's draft.
3. **Trust/safety controls that must bypass the agent** — Stop, automation on/off, pause.
4. **Secret entry** — passwords/keys (already chrome).

### Forks resolved (2026-06-22)
- **Compose model → context-dependent, one shared editor.** (Fork 1, §3.)
- **Config UI (rules/skills/MCP/classifiers) → agentic only.** No management screens, no
  read-only panel. **This descopes roadmap T07.D1 entirely** — the agent inspects and edits all
  config conversationally. (§6.)
- **Basic triage → minimal quick buttons.** A small hover action bar for the few
  highest-frequency, unambiguous verbs; everything richer stays agentic. (§5.)

---

## 1. What already exists (grounding — do not rebuild)

Verified in `frontend/src` at HEAD:

- **`pages/WorkspacePage.tsx` (2,045 lines)** — the whole app: shell, sidebar (Inbox folder tree
  / Chats), the fused inbox thread view (`ThreadPreviewRow` → `ExpandedThread`), `EmailCard`
  (body in a locked-down `sandbox=""` iframe; inline Reply → `POST /api/mail/{id}/reply`, a
  **direct send, no approval**), the Chats timeline + floating composer, secure-input bundle/
  single forms, provider setup, and MSAL SSO (auto-launch + redirect resume).
- **`timeline/ConversationTimeline.tsx` (529) + `buildTimeline.ts` (156)** — the unified event
  fold: `email.*` / `chat.*` / `tool.*` / `approval.*` render in one timeline; HITL approvals are
  the `ToolRow` Approve/Deny surface, role-gated via `GET /api/me`.
- **`components/SearchBar.tsx` + `SearchResults.tsx`** — the agentic search launcher (4-state
  machine, ephemeral `search` conversation, `search.query`/`search.reveal`, WS stream). **This is
  roadmap T07.B2 — already built and shipping.**
- **`lib/api.ts`** — `apiRequest` + search wrappers. Leaves a `console.debug` on every call.
- **`lib/types.ts`** — `MailSendRequest` / `MailReplyRequest` / `MailForwardRequest` /
  `MailSendResponse` are **defined but unused** (no compose UI). `ConversationSummary` already
  carries `automation_mode`, `conversation_state`, `pending_approvals`, `admin_mode`.
  `EmailReceivedPayload.attachments` is `string[]` (filenames only); `ThreadMessage` has **no**
  attachment field.

### Transport reality (load-bearing)
- Main conversation timeline = **3s polling** (`loadEvents`, `since_sequence` incremental).
- Mail-watch badge = **5s polling** (`pollNewMail`, `since` cursor).
- Search = its own **WebSocket** (`/api/search/{id}/stream`) + 2s poll fallback.
- **Stop button is inert** (`ComposerButton` `working` branch, no `onClick`).
- Account is **hardwired to `real[0]`** in `runHealthcheck`, `loadFolders`, SSO, and bootstrap.

---

## 2. Realtime & safety (roadmap group A)

### T07.A1 — SSE for the main timeline
Replace the 3s `setInterval` with `EventSource` against Domain 02's
`GET /api/conversations/{id}/events/stream`, resuming with `Last-Event-ID`. Pause on
`document.hidden`; reconnect with backoff; keep one cold-load GET for initial render. **Leave the
search WebSocket as-is** — do not churn a working transport for symmetry. New `lib/realtime.ts`
`useEventStream(conversationId)` hook owns connect/resume/backoff/visibility and feeds the same
`events` reducer `loadEvents` populates today. The 5s mail-watch poll can stay until Domain 01's
push lands; it is a low-frequency badge, not the hot path.
**Blocked on:** T02.1 (SSE shape + `Last-Event-ID` frozen).

### T07.A2 — Stop → cancel
Give `ComposerButton`'s `working` branch an `onClick` → `POST /api/conversations/{id}/cancel`;
render cancelling/cancelled from the terminal event. Same Stop affordance appears in the chat
composer, the thread composer, and (later) is the natural place the run halts.
**Blocked on:** T02.2 (cancel endpoint).

---

## 3. Compose / draft editing (roadmap group B, expanded)

The single most-designed surface. There is **one reusable `DraftEditor` component** rendered in
**three host contexts**, each with the **same "edit with AI" strip**:

| Context | Host placement | Trigger |
|---|---|---|
| **Reply** to a message in an open conversation | **extends out the bottom of that email's message widget** (in-place, replaces today's plain `EmailCard` reply textarea) | per-message Reply button |
| **Agent-drafted** message | **its own widget in the timeline** (a draft card) | `email.draft_created` event |
| **New message** in a new conversation | **popup modal** (draft from scratch) | toolbar **New message** button |

All three send via the existing `/api/mail/{id}/send` · `/reply` · `/forward`. Reply stays a
direct send; an agent-originated draft sends through the approval rail. Forward is a per-message
action that opens the same editor pre-quoted.

### 3.1 The draft document + editing primitives (client-owned)
A draft is a client document: `{ to, cc, bcc, subject, body_html, attachments[] }`. A
`useDraftDocument` hook owns it and exposes the **editing primitives** — the same set the user
*and* the agent call:

- `replaceSelection(text)` / `insertAtCursor(text)` — the "replace selection or start typing at
  cursor" hook.
- `regexReplace(pattern, replacement, flags)` — a manual find-and-replace control, also an agent tool.
- `applyDiff(diff)` — a **diff-replace** system: a proposed change renders inline as red/green
  with Accept/Reject (see the draft-editor sketch).
- `setMetadata({ to?, cc?, bcc?, subject? })` — agent or user can edit recipients/subject.
- `attach(fileRef)` — assign an attachment **from the conversation filesystem** (the per-conversation
  VFS, [[virtual-file-system]]) or upload.

Formatting split: the user gets **basic style via hotkeys + super-basic style buttons** (bold,
italic, list, link). **Fonts, structure, and richer formatting are the agent's job** (asked via
the strip). Recipients autocomplete via the existing `GET /api/contacts/autocomplete`.

**HTML is auto-formatted (normalized/pretty-printed, one block per line) on every mutation and
before it's sent to the agent**, so `applyDiff` targets small line ranges instead of replacing the
whole body. This normalization is a shared util (`lib/draftHtml.ts`), used by both the editor and
the diff renderer.

### 3.2 The "edit with AI" strip — a draft-scoped agent (NET-NEW BACKEND)
The strip is **not** the timeline agent. It is a constrained, ephemeral runtime whose **state is
the draft**, with these properties:

- **Reads conversation context** (the thread it's drafting within) but **emits no timeline
  events** — the conversation event log is untouched by draft editing.
- **Acts only by thinking or calling draft-edit tools** that map 1:1 to the §3.1 primitives:
  `draft.replace_selection`, `draft.insert_at_cursor`, `draft.regex_replace`, `draft.apply_diff`,
  `draft.set_metadata`, `draft.attach_file`. No send, no mail mutation, no other tools.
- Returns its edits to the client, which applies them through `useDraftDocument` — diffs surface
  for Accept/Reject; direct cursor/selection edits apply live with undo.

This is the **critical-path new contract** and is not owned by any current domain. It is a sibling
of the `search` conversation kind: an ephemeral, tool-restricted runtime, but **even more
constrained** (no event emission, document-scoped tools). Define it with the Domain 02 runtime
owners and Domain 05 email-tool owners.

**De-risking:** the editor ships **without** the draft agent. The §3.1 primitives are pure client
ops; the manual UI (style buttons, regex box, attach picker, manual diff/undo) is fully functional
on its own. The AI strip is additive — it lights up when `POST /api/drafts/edit` (or the agreed
contract) exists. Build the editor against the documented contract; integrate the agent last.

**Blocked on:** compose/forward/reply endpoints (exist), contacts autocomplete (exists), draft-edit
runtime (new — define before T07.E2).

---

## 4. Attachment rendering (roadmap T07.C2)

Render an attachment list per message: type icons, download action, inline-image display, and a
viewer for the rendered types from Domain 06. **Blocked on a backend shape gap:** today
`ThreadMessage` and the message-detail payload carry **no manifest**. Need (a) the
`/api/conversations/{id}/messages` (or message-detail) response to carry
`attachments: [{ id, filename, size, content_type, pages? }]`, and (b) a fetch/render endpoint
returning Domain 06's content shape (image bytes / extracted text / page slices). Add `AttachmentList`
to `EmailCard`; inline images render directly, other types get an icon + download + open-in-viewer.
**Blocked on:** Domain 06 response shape + fetch endpoint.

---

## 5. Quick triage action bar (NEW — T07.E3)

A **minimal hover action bar** on message rows (`ThreadPreviewRow`) and on `EmailCard`, for the
few highest-frequency, unambiguous verbs only: **archive, delete/junk, mark read/unread, flag.**
Wire to the existing email-action endpoints/tools (thin `lib/api.ts` wrappers). Everything richer
— move-to-folder by name, bulk, conditional, rule-making — **stays agentic** (typed in chat).
Keep it visually quiet (icon-only, appears on row hover) so the client stays minimalist.

---

## 6. Config management — agentic only (descopes T07.D1)

**No management screens for rules / skills / MCP servers / tools / classifiers. No read-only
status panel.** The entire reason the product exists is to manage automations by talking to the
agent; the agent already has the CRUD tools (`SetupService`: `rules_*`, `skills_*`, `tools_*`, MCP
manifests). Inspecting state ("show me my rules", "what's this classifier doing") is a chat turn.

Roadmap T07.D1 ("Management screens") is **struck**. (Future option, explicitly out of scope now:
the agent could render config state through the existing plugin/`WidgetSlot` surface — a *rendered
answer*, not a CRUD screen. Not built.)

---

## 7. Conversation controls (roadmap T07.C1) + multi-account (T07.C3)

- **Conversation controls** — a quiet header cluster on the open thread/chat: **automation
  on/off** (`mode`), **pause/resume/complete**, using the existing
  `/api/conversations/{id}/{pause,resume,complete,mode}` endpoints and the `automation_mode` /
  `conversation_state` fields already on `ConversationSummary`. These are §0 trust controls →
  chrome. Stop (cancel, T07.A2) lives in the composer next to send.
- **Account switcher** — replace the `real[0]` hardwire with a sidebar-top selector
  (see the placement map). Scope inbox/folders/thread/compose/healthcheck/SSO to the selected
  mailbox; "send from account X" follows the selection. Touch points to del+ `currentMailboxId`:
  `runHealthcheck`, `loadFolders`, the SSO auto-launch effect, and bootstrap.

---

## 8. Decompose the monolith + routing + hygiene (T07.D2 — do FIRST)

Land this before the feature work so later lanes are file-disjoint (per the roadmap's own
sequencing note). Target structure:

```
app/            App.tsx + react-router routes (workspace; deep-link to a conversation)
pages/          WorkspacePage.tsx → slim shell/orchestrator only
features/
  mail/         Sidebar, AccountSwitcher, FolderTree, ThreadList/ThreadPreviewRow,
                ThreadView/ExpandedThread, EmailCard, MessageActionBar (triage), AttachmentList
  compose/      ComposeModal, DraftEditor (shared), AiStrip, useDraftDocument, draftHtml util
  chat/         ChatView + Composer (with Stop)
  conversation/ ConversationControls (automation/pause/resume/complete)
  search/        move SearchPanel out of WorkspacePage; keep SearchBar/SearchResults
lib/            realtime.ts (useEventStream/SSE), api split, remove console.debug, cursor pagination
```

Also: remove `console.debug` from `api.ts`/`App.tsx` in prod paths; use `next_cursor`/`since`
pagination where the API offers it (today a fixed `limit=50`).

---

## 9. Dependencies on other domains (freeze before integrating)

| Need | From | Roadmap task it unblocks |
|---|---|---|
| SSE stream + `Last-Event-ID` | Domain 02 (T02.1) | T07.A1 |
| `cancel` endpoint | Domain 02 (T02.2) | T07.A2 |
| compose/forward/reply (exist), contacts autocomplete (exist), signatures (server-side) | Domain 05 | T07.B1 |
| **draft-edit runtime** (ephemeral, tool-only, no timeline emission) | **NEW — define with Domain 02/05 owners** | T07.E2 (AI strip) |
| attachment manifest on message payload + fetch/render endpoint | Domain 06 | T07.C2 |

---

## 10. Build waves (sequencing)

1. **Wave 0 — T07.D2 decompose + routing + hygiene.** Single-file → clean seams. Worktree-isolated,
   integrate first; everything else lands into the new structure.
2. **Wave 1 (parallel after W0, file-disjoint):**
   - **Lane A — realtime/safety + controls:** T07.A1 SSE, T07.A2 Stop→cancel, T07.C1 controls, T07.C3 account switcher.
   - **Lane B — compose/editor:** T07.E1 `DraftEditor` + primitives + 3 host contexts + T07.B1 compose/forward (ships without the AI agent).
   - **Lane C — rendering/triage:** T07.C2 attachments, T07.E3 triage action bar.
3. **Wave 2 — T07.E2 draft-scoped AI agent.** After its backend contract is frozen; wire the AI
   strip to the already-shipped editor primitives.

**Verification:** `cd frontend && npm run build` (typecheck) + manual smoke via the run/verify
skill. No task is done until its roadmap success criteria are met and the build is green.

---

## 11. Task ledger (reconciled with roadmap 07)

- [x] **T07.B2** Agentic search bar — already built (`SearchBar`/`SearchResults`).
- [~] **T07.D2** Decompose monolith + routing + hygiene — *in progress.* Extracted `ComposerButton`,
  `EmailCard`, `ExpandedThread`, `ConversationControls`, `AccountSwitcher`; removed prod
  `console.debug` from the main app; `WorkspacePage` 2,045 → ~1,760 lines. Router deferred (D1 struck →
  no second route yet). Remaining: `FolderTree`/`ThreadPreviewRow`/`SearchPanel`/sidebar extraction, pagination.
- [x] **T07.A1** SSE main timeline (`lib/realtime.ts` `useEventStream`, fetch+ReadableStream; keep search WS).
- [x] **T07.A2** Stop → cancel (`ComposerButton` onStop → `/cancel`; `isAgentWorking` treats `run_cancelled` terminal;
  a `"Stopped"` notice item renders in the timeline). **True mid-call abort:** the model turn now runs as a
  cancellable task and the non-streaming call uses native `await agent.run` (not `run_sync`-in-a-thread), so
  `cancel_run` interrupts the in-flight HTTP request (saves tokens) — not just at a turn boundary. (`agent_runtime.py`.)
- [x] **T07.C1** Conversation controls (`ConversationControls`: automation mode + pause/resume/complete in thread header).
- [x] **T07.C3** Multi-account switcher (`AccountSwitcher`; `activeMailbox`/`selectedMailboxId` replace `real[0]`).
- [x] **T07.B1** Compose new + forward — `ComposeModal` (new message → `/api/mail/{id}/send`) **and** reply + forward
  now host the shared `DraftEditor` inline under the email (`EmailCard`): reply → `/reply` with rich `body_html`,
  forward → `/forward` with the note as `body_prepended`. ⚠️ backend `/forward` references the original but does
  **not quote its body** (Domain 05 gap — flag/fix later).
- [x] **T07.E1** `DraftEditor` — recipient chips + **contacts autocomplete** (`RecipientField`), collapsible Cc/Bcc,
  B/I/U/list/inline-link, contenteditable body with **persisted selection** (amber "fake selection" highlight that
  survives focus moving to the AI input), list markers restored. Remaining primitives (diff/regex/cursor-insert,
  attach-from-VFS) deferred.
- [x] **T07.E2** "Edit with AI" strip — `POST /api/drafts/edit` → tool-free `DraftEditResult` model call (no
  conversation, no timeline events). `scope=selection` edits only the highlighted snippet; sanitizer gained opt-in
  `allow_style` (presentational CSS allowlist) so fonts/colors survive; selection results inline-flattened
  (`to_inline_html`). Remaining: tool-based diff editing + conversation context for the reply host.
- [x] **T07.C2** Attachments — **draft side:** attach files (paperclip → base64 in the send request,
  1-click chip remove) + **paste inline images** (data-URL `<img>`; sanitizer keeps `data:image/` for AI edits
  via `allow_data_images`). **Message side:** new `GET …/messages/{id}/attachments` (+ `/{att_id}` byte fetch,
  image-only inline disposition + nosniff) → `EmailCard` lists non-inline attachments with image preview + download.
  Backend: `attachments` added to send/reply/forward requests → `OutboundAttachment`. Follow-ups: cid inline images
  (vs data-URL), upload endpoint for large files, rich PDF/Office preview (Domain 06).
- [ ] **T07.E3** Minimal quick-triage action bar. *(new)*
- [x] ~~**T07.D1** Management screens~~ — **struck: config is agentic-only.**

# WS0 — Shared Contracts (stable target before fan-out)

Authoritative request/response + type contracts for the Unified Mail Timeline UI (`tasks/unified-mail-timeline-implementation-plan.md`). Every other workstream codes to this. Backend Pydantic models are the source of truth; the TypeScript block at the end is the canonical mirror to commit to `frontend/src/lib/types.ts`.

Grounded in real code: `events.py` (`Event`, `EventType`, `*Payload`), `api/app.py` (`summarize_conversation`, `/api/conversations`, `/api/conversations/{id}/events`, `/api/mail/*`), `rules.py` (effects).

## Conventions

- **Tenant:** `X-Tenant-Id` header (existing `get_tenant_id`). Unchanged.
- **Timestamps:** ISO-8601 UTC strings on the wire. The event envelope field is **`timestamp`** (there is no `created_at`; remove its use in `ConfigPage.tsx`).
- **Errors:** existing FastAPI error envelope; no change.
- **Cursors:** opaque server-defined strings. Clients never parse them. `next_cursor: null` means end.
- **Two diff mechanisms (do not conflate):**
  - *Within a conversation* (the timeline): already implemented — `GET /api/conversations/{id}/events?since_sequence=N`. Poll with the last seen `Event.sequence`.
  - *Across the conversation list* (a folder/Chats): **net-new** in WS2 — `since` token returns changed/new conversation summaries.

---

## 1. Event envelope + discriminated union — *drives Epic A widget registry*

Wire shape of every event (from `Event.model_dump(mode="json")`):

```
Event {
  id: string
  conversation_id: string
  sequence: number | null      // monotonic; use as the timeline poll cursor
  type: EventType              // the discriminant
  timestamp: string           // ISO-8601
  source: { kind: string; identity: string }
  payload: <typed by type>    // see events.py *Payload models
  metadata: object | null
}
```

`TimelineEvent` is the discriminated union over `type`. Renderer dispatch (US-UMT-01); payload fields are exactly the `*Payload` models in `events.py`:

| `type` | Payload (key fields) | Widget |
|--------|----------------------|--------|
| `email.received` | from_address, from_name, to[], cc[], subject, date, snippet, attachments[], flags{}, labels[], message_id | **MessageWidget** |
| `email.sent` | to[], cc[], bcc[], subject, body_preview, sent_by, approved_by?, draft_id?, message_id | **MessageWidget** (outbound) |
| `email.forwarded` | original_message_id, new_message_id, to[], body_prepended?, forwarded_by | **MessageWidget** (forward) |
| `email.send_failed` | intended_to[], subject, error_code, error_message, retryable | **error widget** + retry |
| `email.draft_created` | draft_id, reply_to?, to[], cc[], subject, body, body_html?, version | **DraftWidget** |
| `email.draft_updated` | draft_id, version, changes_summary, body, updated_by | **DraftWidget** (update) |
| `email.draft_discarded` | draft_id, reason?, discarded_by | system chip |
| `chat.user` | text, quick_action? | **bubble** (right) |
| `chat.agent` | text, references[], model_used, token_usage?, latency_ms? | **bubble** (left, markdown) |
| `tool.call_started` | call_id, tool_name, arguments{}, reason?, requires_approval | **ToolWidget** (running) |
| `tool.call_completed` | call_id, tool_name, result, result_truncated, duration_ms, side_effects[] | **ToolWidget** (done) |
| `tool.call_failed` | call_id, tool_name, error_code, error_message, retryable, duration_ms? | **ToolWidget** (failed) |
| `tool.call_blocked` | call_id, tool_name, arguments{}, reason, approval_request_id | **ToolWidget** (blocked) |
| `approval.requested` | request_id, action_type, description, target_call_id?, target_draft_id?, urgency, expires_at? | **ApprovalWidget** |
| `approval.granted` / `denied` / `modified` / `expired` | request_id, … | **ApprovalWidget** (resolved) |
| `agent.run_failed` | run_id, error_code, error_message, recoverable, retry_scheduled, duration_ms? | **error widget** |
| `automation.mode_changed` | previous_mode, new_mode, changed_by, reason? | system chip |
| `automation.rule_fired` | rule_id, rule_name, match_reason, effects_applied[] | system chip |
| `context.skill_activated` | skill_id, skill_name, activated_by, configuration{} | system chip |
| `config.secure_input_requested` | (see SecureInputRequest) | **secure-input widget** (onboarding, US-UMT-12) |

**Suppressed** (never rendered in the visible stream; available to a debug view): `system.lock_acquired`, `system.lock_released`, `system.conversation_created`, `system.conversation_viewed`, `agent.run_started`, `agent.run_completed`, `agent.checkpoint`, `agent.reasoning`, `context.injected`, `config.tool_*`, `automation.rule_created/updated/deleted`, `system.note`, `system.error` (surface errors via the error widget instead).

> `agent.run_started` with no later `agent.run_completed`/`agent.run_failed`/`chat.agent` for that `run_id` ⇒ show the **typing indicator** (derive from the stream; do not render the event itself).

Unknown/unlisted `type` ⇒ render nothing (forward-compatible). TS keeps a generic fallback member.

---

## 2. ConversationSummary — *Chats list + conversation list rows*

Existing `summarize_conversation` already returns: `conversation_id, conversation_state, automation_mode, initialization_policy, initialization_policy_rule_id, pending_approvals, agent_status, last_activity_at, mailbox_id, subject, participants`. `agent_status ∈ {idle, thinking, waiting_approval, <run_state>}`.

WS2 extends it with thread-grouping fields (additive):

```
ConversationSummary {
  // existing
  conversation_id: string
  conversation_state: string
  automation_mode: string
  initialization_policy: string
  initialization_policy_rule_id: string | null
  pending_approvals: number
  agent_status: "idle" | "thinking" | "waiting_approval" | string
  last_activity_at: string | null
  mailbox_id: string
  subject: string | null
  participants: string[]
  // net-new (WS2)
  is_mail: boolean            // mailbox_id != the tenant's __system__ mailbox
  folder: string | null       // primary folder for grouping (mail only)
  message_count: number       // # email messages in the thread
  unread_count: number        // derived (WS2/WS3); 0 for non-mail
  flagged: boolean
  important: boolean
  primary_participant: string | null   // for the row's "who"
  snippet: string | null      // latest message snippet or agent summary
  cursor: string              // opaque list cursor for this row
}
```

Decisions (made, not asked): `is_mail` is defined by mailbox identity (system mailbox ⇒ chat). `unread_count` derivation (viewed marker vs message flags) is WS2/WS3's implementation detail, not a contract change.

---

## 3. FolderNode — *US-UMT-F01, left Mail tab*

`GET /api/mail/{mailbox_id}/folders` returns (additive — keep `folders`/`labels` for back-compat during migration, add `tree`):

```
FolderNode {
  id: string                  // provider folder id / path
  name: string                // display name
  parent_id: string | null
  unread: number | null       // null when provider can't report
  total: number | null
  children: FolderNode[]
}
FoldersResponse { mailbox_id: string; tree: FolderNode[]; folders: string[]; labels: string[] }
```

---

## 4. Conversation list — folder filter, cursor pagination, diff, kind — *US-UMT-F03*

`GET /api/conversations` adds query params (existing ones unchanged): `folder?`, `kind=mail|chat`, `cursor?`, `limit=50`, `since?`.

```
ConversationListResponse {
  conversations: ConversationSummary[]
  next_cursor: string | null   // pagination (omit/absent in `since` mode)
  since: string                // token to pass next poll for deltas
}
```
- Pagination: pass `next_cursor` back as `cursor`. Stable across inserts.
- Diff: pass prior `since`; response returns only created/changed summaries + a fresh `since`.
- `kind=chat` ⇒ non-mail (system-mailbox) conversations for the Chats tab; `kind=mail` + `folder` ⇒ that folder.

---

## 5. Timeline events (no change — document the existing contract)

`GET /api/conversations/{id}/events?since_sequence=N&limit=&type_filter=` → `{ events: Event[] }`. Poll with last `sequence`. `POST /api/conversations/{id}/chat { text, quick_action? }` → `{ event: Event }` (the bottom agent input, US-UMT-11).

---

## 6. Manual mail send / reply / forward — *US-UMT-F04*

```
POST /api/mail/{mailbox_id}/send
  body  MailSendRequest { to: string[]; cc?: string[]; bcc?: string[]; subject: string; body: string; body_html?: string }
POST /api/mail/{mailbox_id}/reply
  body  MailReplyRequest { in_reply_to_message_id: string; to?: string[]; cc?: string[]; bcc?: string[]; subject?: string; body: string; body_html?: string }
POST /api/mail/{mailbox_id}/forward
  body  MailForwardRequest { original_message_id: string; to: string[]; cc?: string[]; body_prepended?: string }

→ MailSendResponse { message_id: string; conversation_id: string; event: Event }  // email.sent / email.forwarded
```
User-authored ⇒ no approval gate, emits the event into the thread conversation. Agent-authored drafts continue through the approval flow (DraftWidget → approve → send).

---

## 7. `assign_model` rule effect — *US-UMT-F05*

Add to `RuleEffects` alongside `assign_prompt`:
```
assign_model: string | null    // model id; highest-priority winning rule sets the run's model
```
Merge semantics mirror `assign_prompt` (last-writer-by-priority). `agent_runtime` honors it at run assembly; unset ⇒ current default model. Surfaced in `agent.run_started.payload.model` (already present).

---

## 8. MailboxSummary (unchanged, documented)

`GET /api/mail/mailboxes` → `{ mailboxes: MailboxSummary[] }`, `MailboxSummary { mailbox_id, provider, address, user_id, configured }`.

---

## Canonical TypeScript (commit to `frontend/src/lib/types.ts`)

```ts
// ---- Event envelope + timeline union ----
export interface EventSource { kind: string; identity: string; }
export interface EventEnvelope<T extends string, P> {
  id: string;
  conversation_id: string;
  sequence: number | null;
  type: T;
  timestamp: string;
  source: EventSource;
  payload: P;
  metadata?: Record<string, unknown> | null;
}

export interface EmailReceivedPayload { message_id: string; in_reply_to?: string | null; references?: string[]; from_address: string; from_name?: string | null; to?: string[]; cc?: string[]; subject: string; date: string; snippet: string; attachments?: string[]; flags?: Record<string, boolean>; labels?: string[]; }
export interface EmailSentPayload { message_id: string; in_reply_to?: string | null; to?: string[]; cc?: string[]; bcc?: string[]; subject: string; body_preview: string; sent_by: string; approved_by?: string | null; draft_id?: string | null; }
export interface EmailForwardedPayload { original_message_id: string; new_message_id: string; to?: string[]; body_prepended?: string | null; forwarded_by: string; }
export interface EmailSendFailedPayload { intended_to?: string[]; subject: string; error_code: string; error_message: string; retryable: boolean; }
export interface EmailDraftCreatedPayload { draft_id: string; reply_to?: string | null; to?: string[]; cc?: string[]; subject: string; body: string; body_html?: string | null; version: number; }
export interface UserChatPayload { text: string; quick_action?: string | null; }
export interface AgentResponsePayload { text: string; references?: string[]; model_used: string; token_usage?: number | null; latency_ms?: number | null; }
export interface ToolCallStartedPayload { call_id: string; tool_name: string; arguments?: Record<string, unknown>; reason?: string | null; requires_approval: boolean; }
export interface ToolCallCompletedPayload { call_id: string; tool_name: string; result?: unknown; result_truncated: boolean; duration_ms: number; side_effects?: string[]; }
export interface ToolCallFailedPayload { call_id: string; tool_name: string; error_code: string; error_message: string; retryable: boolean; duration_ms?: number | null; }
export interface ApprovalRequestedPayload { request_id: string; action_type: string; description: string; target_call_id?: string | null; target_draft_id?: string | null; urgency: string; expires_at?: string | null; }
export interface AgentRunFailedPayload { run_id: string; error_code: string; error_message: string; recoverable: boolean; retry_scheduled: boolean; duration_ms?: number | null; }

export type TimelineEvent =
  | EventEnvelope<"email.received", EmailReceivedPayload>
  | EventEnvelope<"email.sent", EmailSentPayload>
  | EventEnvelope<"email.forwarded", EmailForwardedPayload>
  | EventEnvelope<"email.send_failed", EmailSendFailedPayload>
  | EventEnvelope<"email.draft_created", EmailDraftCreatedPayload>
  | EventEnvelope<"chat.user", UserChatPayload>
  | EventEnvelope<"chat.agent", AgentResponsePayload>
  | EventEnvelope<"tool.call_started", ToolCallStartedPayload>
  | EventEnvelope<"tool.call_completed", ToolCallCompletedPayload>
  | EventEnvelope<"tool.call_failed", ToolCallFailedPayload>
  | EventEnvelope<"approval.requested", ApprovalRequestedPayload>
  | EventEnvelope<"agent.run_failed", AgentRunFailedPayload>
  | EventEnvelope<string, Record<string, unknown>>; // forward-compatible fallback

// ---- Conversations ----
export interface ConversationSummary {
  conversation_id: string;
  conversation_state: string;
  automation_mode: string;
  initialization_policy?: string;
  initialization_policy_rule_id?: string | null;
  pending_approvals: number;
  agent_status: string;
  last_activity_at?: string | null;
  mailbox_id: string;
  subject?: string | null;
  participants: string[];
  is_mail: boolean;
  folder?: string | null;
  message_count: number;
  unread_count: number;
  flagged: boolean;
  important: boolean;
  primary_participant?: string | null;
  snippet?: string | null;
  cursor?: string;
}
export interface ConversationListResponse { conversations: ConversationSummary[]; next_cursor: string | null; since: string; }

// ---- Folders ----
export interface FolderNode { id: string; name: string; parent_id: string | null; unread: number | null; total: number | null; children: FolderNode[]; }
export interface FoldersResponse { mailbox_id: string; tree: FolderNode[]; folders: string[]; labels: string[]; }

// ---- Mail send ----
export interface MailSendRequest { to: string[]; cc?: string[]; bcc?: string[]; subject: string; body: string; body_html?: string; }
export interface MailReplyRequest { in_reply_to_message_id: string; to?: string[]; cc?: string[]; bcc?: string[]; subject?: string; body: string; body_html?: string; }
export interface MailForwardRequest { original_message_id: string; to: string[]; cc?: string[]; body_prepended?: string; }
export interface MailSendResponse { message_id: string; conversation_id: string; event: TimelineEvent; }
```

> Migration note: keep the existing loose `EventRecord` until WS8 swaps the renderer to `TimelineEvent`, so `npm run check` stays green during fan-out.

## Appendix — Frontend style baseline (Phase 3 / WS8–14)

Distilled from a claude.ai UI capture (`claud_code_dump.html`). Use as the cohesion reference so the four frontend agents converge on one look and we don't reprise the rejected phone-frame.

- **Width:** full-width shell; constrain *text* to a reading measure of **~75ch** (`max-w-[75ch]`), not a fixed narrow column. The conversation pane fills the available width; only the line length is bounded. Explicitly **do not** wrap the timeline in `max-w-3xl`/phone-frame.
- **Radius:** moderate — `rounded-md` (~6px) to `rounded-lg`/`~9px` for bubbles, widgets, and cards. Avoid `rounded-2xl` pill bubbles. `rounded-full` only for avatars/pills/status dots.
- **Type:** variable sans for body, a mono token for code/tool args/JSON (mirror `--font-mono`). Markdown in `chat.agent` renders as prose at the 75ch measure.
- **Contrast:** readable foreground on surface — no grey-on-grey. Agent bubbles sit on a near-white surface with a hairline border; user bubbles get a filled accent. (Fixes the prior ConfigPage complaint.)
- **Density:** flat, low-margin, hairline separators between timeline items; compact widget headers with progressive disclosure (collapse/expand) over deep card nesting — consistent with the density rules in `docs/mail-ui.md`.
- **Distinct inputs:** the bottom **agent** input and a message widget's **reply** editor must look different (placeholder + chrome) so "talking to the agent" vs "replying to participants" is never ambiguous (US-UMT-11 / US-UMT-08).

> When the style baseline needs to be richer, lift concrete component *structure/layout* from `claud_code_dump.html` (composer, message block, code block) — never colors, fonts, logos, or brand tokens.

### Structural conventions (non-branded — framework defaults only)

Derived from a Tailwind v4 reference build. These are framework-default scales, not branding — standardize on them so widgets feel consistent. **Do NOT copy any brand palette or typeface**: keep using this project's existing tokens (the `stone`/`teal` families already in `frontend/src/components/*`). If the project lacks a semantic token layer, define our *own* (see the pattern note below) — do not lift Anthropic's HSL values.

- **Radius:** workhorses are `--radius-md` (0.375rem) and `--radius-lg` (0.5rem); `--radius-xl` (0.75rem) for the largest cards only. Confirms "moderate radii" — no oversized pills. `rounded-full` for avatars/status dots only.
- **Line-height for reading text:** body/markdown at `leading-normal` (1.5) to `leading-relaxed` (1.625) at the 75ch measure; tighter (`leading-snug` 1.375 / `leading-tight` 1.25) only for headings/labels.
- **Motion:** standard easing `cubic-bezier(.4, 0, .2, 1)` for hovers/expands/collapses; keep durations short (~150–200ms). Used for the message-widget collapse and the gradient-stub transitions.
- **Elevation:** a 3-step shadow scale (`sm`/`md`/`lg`) — hairline/`sm` for resting timeline items, `md` for the active/opened thread and popovers. Prefer borders over heavy shadows (matches the density rules).
- **Token pattern (adopt the idea, not the values):** the reference uses *semantic, numbered* tokens (e.g. foreground emphasis `text-000…400`, `border-100…400`) so components reference roles, not raw colors. If we introduce our own scale, mirror that role-based numbering with OUR palette so light/dark theming stays centralized.

## WS0 done when
- This doc is approved as the target.
- The TS block is committed to `frontend/src/lib/types.ts` (additive; build green).
- Backend response models for §3/§4/§6/§7 are stubbed to these shapes (can return empty/501 until their workstream lands) so frontend agents integrate without guessing.

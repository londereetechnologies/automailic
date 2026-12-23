export interface FrameUrls {
  workspace: string;
  // Back-compat alias for `workspace`; older API payloads/tests may still read it.
  config_ui: string;
}


export interface UiContext {
  page_id: "workspace";
  page_title: string;
  surface?: "workspace";
  surface_label?: string;
  heading?: string;
  frame_urls: FrameUrls;
  default_tenant_id?: string;
  plugin_session_token?: string;
}


export interface ConversationSummary {
  conversation_id: string;
  subject?: string | null;
  automation_mode?: string | null;
  conversation_state?: string | null;
  initialization_policy?: string;
  initialization_policy_rule_id?: string | null;
  pending_approvals?: number;
  agent_status?: string | null;
  last_activity_at?: string | null;
  mailbox_id?: string;
  participants?: string[];
  // net-new (WS2); optional during migration until the list endpoint populates them
  is_mail?: boolean;
  folder?: string | null;
  message_count?: number;
  unread_count?: number;
  flagged?: boolean;
  important?: boolean;
  primary_participant?: string | null;
  snippet?: string | null;
  // The newest received message's model-written previews (see lib/preview.ts).
  summary?: string | null;
  brief?: string | null;
  cursor?: string;
  admin_mode?: AdminModeState | null;
  // Count of agent replies (chat.agent) since the thread was last viewed — the
  // "unread agent message" signal, distinct from unread inbound mail.
  agent_unread_count?: number;
  // Who took the most recent turn: "mail" | "agent" | "user". Drives the
  // read-state status dot's outline color.
  last_turn_actor?: string | null;
  // Domain 13 — security containment (jailbreak/prompt-injection freeze). When true the thread
  // is frozen to automation; the composer warns before letting the user submit a new turn.
  contained?: boolean;
  contained_reason?: string | null;
}


export interface AdminModeState {
  requested?: boolean;
  active?: boolean;
  reason?: string | null;
  requested_by?: string | null;
  requested_at?: string | null;
  granted_by?: string | null;
}


export interface ConversationListResponse {
  conversations: ConversationSummary[];
  next_cursor: string | null;
  since: string;
}


export interface MailboxSummary {
  mailbox_id: string;
  provider: string;
  address: string;
  user_id: string;
  configured: boolean;
  // Connected by signing in to it (lib/mailboxConnect); null for any other connection.
  server_sign_in?: "google" | "microsoft" | null;
  // "Sync now" (docs/mail-push.md): when the mail watch last synced this mailbox, and
  // whether it can sync ("needs_sign_in" once it stopped on a sign-in error).
  last_synced_at?: string | null;
  sync_status?: MailSyncStatus | null;
}


// POST /api/mail/{mailbox_id}/sync. A problem is a status, not an HTTP error; `coalesced`
// means the answer came from a sync that was already running or had just finished.
export type MailSyncStatus = "ok" | "pending" | "needs_sign_in" | "error" | "unsupported";

export interface MailSyncResult {
  mailbox_id: string;
  status: MailSyncStatus;
  new_messages: number;
  synced_at: string | null;
  error: string | null;
  coalesced: boolean;
}


// Result of a live mailbox connection check (IMAP/SMTP login). `ok` is true only
// when the connection authenticated; `reason` explains a failure (e.g.
// "no_credential", "connect_failed", "no_mailbox").
export interface MailHealthcheck {
  mailbox_id?: string;
  ok: boolean;
  reason?: string | null;
  error?: string;
}


export interface MailMessageSummary {
  provider_message_id: string;
  from_address?: string;
  // Sender display name parsed from the From header; absent for a bare address.
  from_name?: string | null;
  subject?: string;
  snippet?: string;
  // Model-written previews from the stored copy, when ingested (see lib/preview.ts).
  summary?: string | null;
  brief?: string | null;
  date?: string;
  received_at?: string;
  created_at?: string;
  has_attachments?: boolean;
  attachment_count?: number;
  // Provider-native thread grouping key (e.g. Graph conversationId); null when the
  // driver can't report one — then the message is its own thread.
  thread_id?: string | null;
  conversation?: ConversationSummary | null;
  flags?: Record<string, boolean>;
  // Tags the program's classifier gave this message on arrival (empty for older mail).
  tags?: string[];
  // The Message-ID header (stored previews are keyed by it).
  message_id?: string | null;
  // True while the row has no preview yet; the list streams one in (POST .../previews).
  preview_pending?: boolean;
}


// A stored email in a conversation (our durable record), returned by
// GET /api/conversations/{id}/messages. The canonical source the open-thread
// timeline renders emails from. `provider_message_id` is for on-demand body
// fetch + reply only (recovery), never a durable key.
export interface ThreadMessage {
  message_id: string;
  provider_message_id?: string | null;
  agent_message_id?: string | null;
  from_address?: string;
  from_name?: string | null;
  to?: string[];
  cc?: string[];
  subject?: string;
  date?: string | null;
  snippet?: string | null;
  summary?: string | null;
  brief?: string | null;
  unique_body?: string | null;
}


export interface MailMessageDetail {
  subject?: string;
  from_address?: string;
  text_body?: string | null;
  html_body?: string | null;
  received_at?: string;
}


export interface MessageDetailPayload {
  message: MailMessageDetail;
  headers: Record<string, string>;
  conversation?: ConversationSummary | null;
}


export interface EventRecord {
  id?: string;
  conversation_id?: string;
  type: string;
  created_at?: string;
  timestamp?: string;
  source?: {
    kind?: string;
    identity?: string;
  };
  payload?: Record<string, unknown>;
}


export interface SecureInputRequest {
  request_id: string;
  field_name?: string;
  name?: string;
  description?: string;
  required?: boolean;
  // Fields sharing a bundle_key are collected together in one form (e.g. a Graph
  // app's tenant_id + client_id + client_secret).
  bundle_key?: string | null;
  metadata?: Record<string, unknown>;
}


// Describes how the UI should launch interactive sign-in for a mailbox. `ready`
// is false (with a reason) until the app registration is configured.
export interface SsoDescriptor {
  mailbox_id?: string;
  provider?: string;
  ready: boolean;
  reason?: string;
  error?: string;
  flow?: "msal";
  client_id?: string;
  tenant_id?: string | null;
  authority?: string;
  scopes?: string[];
  // Backend-authoritative redirect URI (must match the Azure registration); derived
  // from the request so https deployments resolve correctly.
  redirect_uri?: string;
}


export interface AgentRuntimeBootstrapSummary {
  enabled: boolean;
  ready: boolean;
  status: string;
  provider?: string | null;
  model?: string | null;
  base_url?: string | null;
  secret_ref?: string | null;
  secret_configured?: boolean;
  blocked_reason?: string | null;
  pending_secure_inputs?: SecureInputRequest[];
}


export interface ToolSummary {
  name?: string;
  tool_id?: string;
  kind?: string;
  type?: string;
  description?: string;
}


export interface SkillSummary {
  id?: string;
  name?: string;
  description?: string;
  enabled?: boolean;
}


export interface PendingApprovalSummary {
  conversation?: ConversationSummary;
  event?: EventRecord;
}


export interface SetupMailboxSummary {
  mailbox_id: string;
  provider?: string;
  address?: string;
  configured?: boolean;
}


export interface SetupSummary {
  setup_complete?: boolean;
  mailboxes?: SetupMailboxSummary[];
  agent_runtime_bootstrap?: AgentRuntimeBootstrapSummary | null;
}


export interface AdminOverview {
  tenant_id: string;
  setup?: SetupSummary;
  secure_input_requests?: SecureInputRequest[];
  tools?: ToolSummary[];
  skills?: SkillSummary[];
  pending_approvals?: PendingApprovalSummary[];
  recent_conversations?: ConversationSummary[];
  frames?: FrameUrls;
}


// ---------------------------------------------------------------------------
// WS0 — Unified Mail Timeline contracts
// See tasks/unified-mail-timeline-ws0-contracts.md. Backend Pydantic models in
// events.py / api/app.py are the source of truth; these mirror them.
// `EventRecord` above is kept (loose) until the WS8 renderer swaps to
// `TimelineEvent`, so the build stays green during parallel fan-out.
// ---------------------------------------------------------------------------

export interface EventSource {
  kind: string;
  identity: string;
}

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

export interface EmailReceivedPayload {
  message_id: string;
  in_reply_to?: string | null;
  references?: string[];
  from_address: string;
  from_name?: string | null;
  to?: string[];
  cc?: string[];
  subject: string;
  date: string;
  snippet: string;
  attachments?: string[];
  flags?: Record<string, boolean>;
  labels?: string[];
}

export interface EmailSentPayload {
  message_id: string;
  in_reply_to?: string | null;
  to?: string[];
  cc?: string[];
  bcc?: string[];
  subject: string;
  body_preview: string;
  sent_by: string;
  approved_by?: string | null;
  draft_id?: string | null;
  author?: string | null;
  // Files that went out with the message (metadata only).
  attachments?: AttachmentMeta[];
}

export interface EmailForwardedPayload {
  original_message_id: string;
  new_message_id: string;
  to?: string[];
  body_prepended?: string | null;
  forwarded_by: string;
}

export interface EmailSendFailedPayload {
  intended_to?: string[];
  subject: string;
  error_code: string;
  error_message: string;
  retryable: boolean;
}

export interface EmailDraftCreatedPayload {
  draft_id: string;
  reply_to?: string | null;
  to?: string[];
  cc?: string[];
  bcc?: string[];
  subject: string;
  body: string;
  body_html?: string | null;
  version: number;
  origin?: string;
  kind?: string;
  // Filenames (legacy) plus per-file metadata the editor seeds its chips from.
  attachments?: string[];
  attachment_details?: AttachmentMeta[];
  provider_draft_id?: string | null;
}

export interface UserChatPayload {
  text: string;
  quick_action?: string | null;
}

export interface AgentResponsePayload {
  text: string;
  references?: string[];
  model_used: string;
  token_usage?: number | null;
  latency_ms?: number | null;
}

export interface ToolCallStartedPayload {
  call_id: string;
  tool_name: string;
  arguments?: Record<string, unknown>;
  reason?: string | null;
  requires_approval: boolean;
}

export interface ToolCallCompletedPayload {
  call_id: string;
  tool_name: string;
  result?: unknown;
  result_truncated: boolean;
  duration_ms: number;
  side_effects?: string[];
}

export interface ToolCallFailedPayload {
  call_id: string;
  tool_name: string;
  error_code: string;
  error_message: string;
  retryable: boolean;
  duration_ms?: number | null;
}

export interface ApprovalRequestedPayload {
  request_id: string;
  action_type: string;
  description: string;
  target_call_id?: string | null;
  target_draft_id?: string | null;
  urgency: string;
  expires_at?: string | null;
  required_permission?: string | null;
  preview?: ApprovalPreview | null;
}

// ---------------------------------------------------------------------------
// Approval previews + file chips (mirror tool_framework.ApprovalPreview and
// email_tools.attachments). A blocked tool call carries `preview` on its
// tool.call_blocked / approval.requested events; the timeline renders a card per kind.
// ---------------------------------------------------------------------------

// One file: an outbound attachment, a draft's stored file, or a tool's output file.
// `file_ref` + `version` address the conversation file system (exact version);
// `draft_id` + `attachment_id` address a draft's stored copy. Never carries bytes.
export interface AttachmentMeta {
  filename: string;
  mime_type?: string;
  size_bytes?: number;
  sha256?: string;
  file_ref?: string;
  version?: number | null;
  pages?: number;
  source?: string; // "file_ref" | "inline" | "forwarded" | "upload"
  id?: string; // a draft's stored attachment id
  draft_id?: string;
  attachment_id?: string;
  artifact_id?: string;
}

// The exact outbound message an approval will send.
export interface EmailApprovalPreview {
  kind: "email";
  action?: "reply" | "compose" | "forward" | "send_draft";
  mode?: "send" | "draft";
  draft_kind?: string;
  draft_id?: string;
  draft_version?: number;
  to?: string[];
  cc?: string[];
  bcc?: string[];
  subject?: string;
  body_html?: string;
  body_text?: string;
  reply_to_message_id?: string;
  reply_to_from?: string;
  quote_omitted?: boolean;
  body_truncated?: boolean;
  attachments?: AttachmentMeta[];
}

// A generic, plain-language summary any tool can attach (e.g. "turn on this workflow").
export interface SummaryApprovalPreview {
  kind: "summary";
  title?: string;
  summary?: string[];
  details?: { label: string; value: string }[];
  attachments?: AttachmentMeta[];
}

export type ApprovalPreview = EmailApprovalPreview | SummaryApprovalPreview;

export interface ToolCallBlockedPayload {
  call_id: string;
  tool_name: string;
  arguments?: Record<string, unknown>;
  reason: string;
  approval_request_id: string;
  required_permission?: string | null;
  preview?: ApprovalPreview | null;
}

export interface AgentRunFailedPayload {
  run_id: string;
  error_code: string;
  error_message: string;
  recoverable: boolean;
  retry_scheduled: boolean;
  duration_ms?: number | null;
}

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
  | EventEnvelope<"tool.call_blocked", ToolCallBlockedPayload>
  | EventEnvelope<"approval.requested", ApprovalRequestedPayload>
  | EventEnvelope<"agent.run_failed", AgentRunFailedPayload>
  | EventEnvelope<"mcp.oauth_required", McpOAuthRequiredPayload>
  | EventEnvelope<"mcp.oauth_connected", McpOAuthConnectedPayload>
  | EventEnvelope<"mcp.oauth_failed", McpOAuthFailedPayload>
  | EventEnvelope<string, Record<string, unknown>>; // forward-compatible fallback


export interface FolderNode {
  id: string;
  name: string;
  parent_id: string | null;
  unread: number | null;
  total: number | null;
  children: FolderNode[];
}

export interface FoldersResponse {
  mailbox_id: string;
  tree: FolderNode[];
  folders: string[];
  labels: string[];
}


export interface MailSendRequest {
  to: string[];
  cc?: string[];
  bcc?: string[];
  subject: string;
  body: string;
  body_html?: string;
}

export interface MailReplyRequest {
  in_reply_to_message_id: string;
  to?: string[];
  cc?: string[];
  bcc?: string[];
  subject?: string;
  body: string;
  body_html?: string;
}

export interface MailForwardRequest {
  original_message_id: string;
  to: string[];
  cc?: string[];
  body_prepended?: string;
}

export interface MailSendResponse {
  message_id: string;
  conversation_id: string;
  event: TimelineEvent;
}


// ---------------------------------------------------------------------------
// Agentic Inbox Search (WS-C). See docs/agentic-search.md §4.3. The search bar is
// a four-state machine; a search spins up an ephemeral `search`-kind conversation
// whose event stream powers the expandable panel and whose `search.query` tool
// results populate the results list.
// ---------------------------------------------------------------------------

// IDLE: empty bar, normal folder/chat selection, no search conversation.
// RUNNING: submitted; query collapsed into the bar with a spinner, results streaming.
// COLLAPSED: results visible, bar shows the compressed query (click to expand).
// EXPANDED: panel open showing the search conversation timeline + chat input.
export type SearchState = "idle" | "running" | "collapsed" | "expanded";

// One row in the search results list (mirrors a `search.query` output entry,
// camelCased). `pendingTool` is non-null when the row is an open task awaiting
// approval (the blocked tool's name), turning the list into a per-tool task queue.
export interface SearchResult {
  agentMessageId: string;
  conversationId: string;
  mailboxId: string;
  subject: string;
  snippet: string;
  summary: string | null;
  brief: string | null;
  from: string;
  fromName: string | null;
  date: string;
  tags: string[];
  pendingTool: string | null;
  score: number;
}

// The resolved `search.query` filter, echoed back in the tool output. Captured on the
// session so an operator task queue can replay this exact membership query (agent-less)
// to re-evaluate which rows still belong (US-OTQ-F05). Opaque to the UI — it is only
// ever round-tripped back to POST /api/search/{id}/requery.
export type SearchFilter = Record<string, unknown>;

// The active search: the ephemeral conversation backing it, the user's query text,
// the folder/chat the user was viewing before searching (remembered for restore), and
// the captured filter that drives live re-evaluation of the task queue.
export interface SearchSession {
  conversationId: string;
  query: string;
  originFolder: { id: string; name: string } | null;
  originMailboxId: string | null;
  filter: SearchFilter | null;
}


export interface Branding {
  app_name: string;
  accent: string;
  accent_contrast: string;
  user_bubble: string;
  user_bubble_text: string;
}

export const DEFAULT_BRANDING: Branding = {
  app_name: "Automailic",
  accent: "var(--ac-accent)",
  accent_contrast: "#ffffff",
  user_bubble: "var(--ac-accent)",
  user_bubble_text: "#ffffff",
};


// ---------------------------------------------------------------------------
// Hosted MCP sign-in (OAuth). Hosted SaaS tool servers (Figma, Canva, Drive, a hosted
// CMS…) connect through an OAuth sign-in the operator completes in a popup. Mirrors the
// backend contract: GET /api/mcp/servers (per-server `auth`), POST
// /api/mcp/servers/{id}/oauth/start|disconnect, the callback page's postMessage, and the
// mcp.oauth_* conversation events. Wrappers: features/connections/api.ts.
// ---------------------------------------------------------------------------

export type McpAuthType = "oauth" | "headers" | "none";

export type McpAuthStatus = "connected" | "needs_sign_in" | "expired" | "error" | "not_applicable";

export interface McpServerAuth {
  type: McpAuthType;
  status: McpAuthStatus;
  // Who the sign-in belongs to (an email or name), when known.
  account?: string | null;
  scopes?: string[];
  expires_at?: string | null;
  authorization_server?: string | null;
  error?: string | null;
  // The name to show people ("Castle & Compass Content Hub"), and where they approve access
  // ("mcp.figma.com").
  display_name?: string | null;
  provider_host?: string | null;
  // The background sign-in check: when it last ran and when it runs next.
  last_checked_at?: string | null;
  next_check_at?: string | null;
}

// One row of GET /api/mcp/servers. `auth` is optional until every backend populates it.
export interface McpServerSummary {
  server_id: string;
  name: string;
  transport?: string;
  enabled?: boolean;
  tool_count?: number;
  auth?: McpServerAuth;
}

// POST /api/mcp/servers/{id}/oauth/start → where to send the user (the provider's
// authorization page) and when that pending sign-in lapses.
export interface McpOAuthStartResponse {
  authorization_url: string;
  expires_at?: string | null;
  // GET /api/mcp/oauth/attempts/{attempt_id} reports how this sign-in ended (older servers
  // don't send it).
  attempt_id?: string;
}

// GET /api/mcp/oauth/attempts/{id}
export interface McpOAuthAttemptResult {
  status: "pending" | "connected" | "failed";
  server_id: string;
  error?: string;
}

// POST /api/mcp/servers/{id}/oauth/disconnect
export interface McpOAuthDisconnectResponse {
  status: "needs_sign_in";
}

export type McpOAuthRequiredReason = "not_connected" | "expired" | "insufficient_scope";

export interface McpOAuthRequiredPayload {
  server_id: string;
  // A display name ("Castle & Compass Content Hub").
  server_name: string;
  reason: McpOAuthRequiredReason;
  scopes?: string[];
  authorization_server?: string | null;
  // Where the user approves access ("mcp.figma.com", "127.0.0.1:8765").
  provider_host?: string | null;
  // Shared by every server requested in one sign-in call — they fold into one card.
  group_id?: string | null;
  // --- mcp oauth: per-user connections --- a server each person signs in to with their own
  // account: the card is `user_id`'s own sign-in (the conversation's owner); only they finish it.
  connection?: "workspace" | "per_user";
  user_id?: string | null;
}

export interface McpOAuthConnectedPayload {
  server_id: string;
  server_name: string;
  account?: string | null;
  scopes?: string[];
  // The tools the sign-in unlocked — a list of names, or just a count.
  tools?: string[] | number;
}

export interface McpOAuthFailedPayload {
  server_id: string;
  server_name: string;
  error: string;
  error_description?: string | null;
}

// What the OAuth callback page (/api/mcp/oauth/callback) posts to window.opener before it
// closes itself. Only trusted from our own origin.
export const MCP_OAUTH_MESSAGE_TYPE = "automailic:mcp-oauth";

export interface McpOAuthPopupMessage {
  type: typeof MCP_OAUTH_MESSAGE_TYPE;
  server_id: string;
  status: "connected" | "failed";
  error?: string;
}

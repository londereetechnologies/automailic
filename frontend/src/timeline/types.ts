/**
 * Timeline item types — extracted from WorkspacePage so ConversationTimeline
 * and PluginPanel can import them without a circular dependency.
 */
import type { ApprovalPreview } from "@/lib/types";
import type { FileChipData } from "./files";

// "awaiting_secret": the call returned, but it requested secure inputs (e.g. a
// mailbox password) that haven't been provided yet — so it isn't fully resolved.
// "approved" / "denied" / "expired": a blocked call's approval was resolved (granted and
// resuming, refused, or made stale — e.g. the user sent that draft by hand).
// "interrupted": the run stopped before the call returned (Stop, a restart) — it never
// finished, which is not the same as failing.
export type ToolStatus =
  | "running"
  | "done"
  | "failed"
  | "blocked"
  | "awaiting_secret"
  | "approved"
  | "denied"
  | "expired"
  | "interrupted";

// A draft reconstructed from the email.draft_* event stream (Domain 07). The latest
// created/updated snapshot for a draft_id; dropped once discarded or sent. `origin`
// "user" drafts persist to the mailserver (carry providerDraftId); "agent" drafts
// stay local until sent. `draftKind` is standalone | reply | forward — reply/forward
// surface in the originating message's reply area (keyed by replyTo); standalone
// drafts render as an editable widget in the timeline.
export interface DraftState {
  draftId: string;
  origin: string;
  draftKind: string;
  replyTo?: string;
  providerDraftId?: string;
  to: string[];
  cc: string[];
  bcc: string[];
  subject: string;
  body: string;
  bodyHtml?: string;
  attachments: string[];
  // The draft's stored files (id, name, size, source file_ref/version) — seeded into the
  // editor as chips and kept across autosaves by id.
  attachmentDetails: FileChipData[];
  version: number;
  ts?: string;
}

// One hosted MCP server's sign-in, folded from its mcp.oauth_* events.
export interface McpOAuthServerState {
  serverId: string;
  // Display name ("Castle & Compass Content Hub"); empty until an event names it.
  serverName: string;
  // Where the user approves access ("mcp.figma.com").
  providerHost?: string;
  status: "required" | "connected" | "failed";
  // Why sign-in is needed: "not_connected" | "expired" | "insufficient_scope".
  reason?: string;
  scopes: string[];
  authorizationServer?: string;
  account?: string;
  toolCount?: number;
  // OAuth error code + description from mcp.oauth_failed.
  error?: string;
  errorDescription?: string;
  // Count of folded events for this server; bumps on each one so its UI can tell a newer
  // server-side state from its own optimistic one.
  revision: number;
  // --- mcp oauth: per-user connections --- (mcp.oauth_required `connection` / `user_id`)
  // A per-user card is that person's own sign-in: only they can finish it.
  connection?: "workspace" | "per_user";
  userId?: string;
  // --- end mcp oauth: per-user connections ---
}

export type TimelineItem =
  | { kind: "user"; key: string; text: string; ts?: string }
  | { kind: "agent"; key: string; text: string; ts?: string }
  | { kind: "error"; key: string; text: string; ts?: string }
  // A neutral, centered system marker (e.g. "Stopped" after a cancelled run).
  | { kind: "notice"; key: string; text: string; ts?: string }
  | {
      kind: "email_sent";
      key: string;
      ts?: string;
      messageId?: string;
      subject?: string;
      to?: string[];
      bodyPreview?: string;
      attachments?: FileChipData[];
    }
  | {
      kind: "email_received";
      key: string;
      ts?: string;
      messageId?: string;
      fromAddress?: string;
      fromName?: string;
      subject?: string;
      snippet?: string;
      summary?: string;
      brief?: string;
      attachments?: string[];
      flags?: Record<string, boolean>;
    }
  // A standalone draft folded from the event stream into a single editable widget
  // (reply/forward drafts are surfaced in their message's reply area, not here).
  | ({ kind: "draft"; key: string } & DraftState)
  // An agentic file-drop request (T03.E5): the agent called a tool (e.g. backup.import) that
  // awaits a file. Renders a drop/browse/paste widget; flips to fulfilled/failed on the
  // file_drop_fulfilled event.
  | {
      kind: "file_drop";
      key: string;
      ts?: string;
      requestId: string;
      purpose: string;
      prompt: string;
      accept?: string;
      status: "awaiting" | "fulfilled" | "failed";
      filename?: string;
      summary?: string;
    }
  // Work the agent delegated to a local Claude Code (bridge.task_* events, folded by task id):
  // requested → claimed → completed | failed | cancelled. Completion lists the output files
  // written under /workspace/claude-code/<task-id>/…; failure/cancel carries the reason.
  | {
      kind: "claude_task";
      key: string;
      ts?: string;
      taskId: string;
      title: string;
      status: "requested" | "claimed" | "completed" | "failed" | "cancelled";
      mode?: string; // "queue" (a connected session claims it) | "spawn" (a worker is launched)
      claimedBy?: string;
      instructions?: string;
      inputs: FileChipData[];
      expectedOutputs: string[];
      summary?: string;
      outputs: FileChipData[];
      // Failure reason, or the optional cancel reason.
      reason?: string;
      // Spawned-worker stats when known.
      run?: { durationMs?: number; turns?: number; costUsd?: number };
    }
  // A hosted MCP server the user must sign in to (mcp.oauth_* events, folded by server_id):
  // required → connected | failed. A later request (e.g. the sign-in expired) re-opens the
  // same card at that request's position; results update it in place.
  | ({
      kind: "mcp_oauth";
      key: string;
      ts?: string;
      // The conversation the events belong to — the start call reports back into it.
      conversationId?: string;
    } & McpOAuthServerState)
  // Servers requested together (mcp.oauth_required sharing a group_id): one "Connect your
  // tools" card with a row per server. A server whose later request carries no (or another)
  // group moves out to that card; results update its row in place.
  | {
      kind: "mcp_oauth_group";
      key: string;
      ts?: string;
      conversationId?: string;
      groupId: string;
      servers: McpOAuthServerState[];
      // Most rows the group ever had — a group of one renders as the single-server card.
      peak: number;
    }
  | {
      kind: "tool";
      key: string;
      ts?: string;
      name: string;
      status: ToolStatus;
      reason?: string;
      args?: unknown;
      result?: unknown;
      error?: string;
      requestId?: string;
      // Permission an operator must hold to approve this blocked call (from the
      // blocked event). Undefined → any operator may approve.
      requiredPermission?: string;
      // Structured rendering of what the blocked call will do (tool.call_blocked
      // `preview`), and the approval request's human description.
      preview?: ApprovalPreview;
      approvalDescription?: string;
      // Why an approval ended without running (denial reason / expiry fallback).
      resolutionNote?: string;
      // Secure-input request ids this call spawned; while any is still pending
      // the call is shown as "awaiting_secret" rather than "done".
      secretRequestIds?: string[];
    };

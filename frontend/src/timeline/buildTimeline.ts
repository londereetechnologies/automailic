/**
 * buildTimeline — fold the raw event stream into render items.
 *
 * Tool start/complete/fail events that share a `call_id` collapse into a single
 * updating widget; chat + error events render in order. Unknown/system events
 * are dropped. Approval resolutions (granted / modified / denied / expired) fold
 * into the blocked tool's row via its approval request id, so a resolved call never
 * keeps live Approve/Deny buttons.
 *
 * Extracted from WorkspacePage so ConversationTimeline can import it directly.
 */
import type { ApprovalPreview, EventRecord } from "@/lib/types";
import { toolCountOf } from "@/features/connections/copy";
import { chipsFromMeta, chipsFromRefs } from "./files";
import type { McpOAuthServerState, TimelineItem, ToolStatus } from "./types";

// Event type discriminants — must match automailic/events.py EventType values.
const EVT = {
  userChat: "chat.user",
  agentResponse: "chat.agent",
  runStarted: "agent.run_started",
  runCompleted: "agent.run_completed",
  runFailed: "agent.run_failed",
  runCancelled: "agent.run_cancelled",
  toolStarted: "tool.call_started",
  toolCompleted: "tool.call_completed",
  toolFailed: "tool.call_failed",
  toolBlocked: "tool.call_blocked",
  approvalRequested: "approval.requested",
  approvalGranted: "approval.granted",
  approvalModified: "approval.modified",
  approvalDenied: "approval.denied",
  approvalExpired: "approval.expired",
  emailSent: "email.sent",
  emailReceived: "email.received",
  emailDraft: "email.draft_created",
  emailDraftUpdated: "email.draft_updated",
  emailDraftDiscarded: "email.draft_discarded",
  emailSendFailed: "email.send_failed",
  fileDropRequested: "config.file_drop_requested",
  fileDropFulfilled: "config.file_drop_fulfilled",
  taskRequested: "bridge.task_requested",
  taskClaimed: "bridge.task_claimed",
  taskCompleted: "bridge.task_completed",
  taskFailed: "bridge.task_failed",
  taskCancelled: "bridge.task_cancelled",
  mcpOAuthRequired: "mcp.oauth_required",
  mcpOAuthConnected: "mcp.oauth_connected",
  mcpOAuthFailed: "mcp.oauth_failed",
  ruleFired: "automation.rule_fired",
  emailMoved: "email.moved",
} as const;

const TASK_EVENTS = new Set<string>([
  EVT.taskRequested,
  EVT.taskClaimed,
  EVT.taskCompleted,
  EVT.taskFailed,
  EVT.taskCancelled,
]);

type ClaudeTaskItem = Extract<TimelineItem, { kind: "claude_task" }>;

function finite(value: unknown): number | undefined {
  return typeof value === "number" && Number.isFinite(value) ? value : undefined;
}

/** Fold one bridge.task_* event into the task's item (creating it if the request is missing). */
function foldTaskEvent(
  existing: ClaudeTaskItem | undefined,
  type: string,
  payload: Record<string, unknown>,
  ts: string | undefined,
  taskId: string,
): ClaudeTaskItem {
  const base: ClaudeTaskItem = existing ?? {
    kind: "claude_task",
    key: `claude_task-${taskId}`,
    ts,
    taskId,
    title: "",
    status: "requested",
    inputs: [],
    expectedOutputs: [],
    outputs: [],
  };
  const title = payload.title ? String(payload.title) : base.title;
  const next: ClaudeTaskItem = { ...base, ts: ts ?? base.ts, title };
  if (type === EVT.taskRequested) {
    return {
      ...next,
      status: "requested",
      mode: payload.mode ? String(payload.mode) : base.mode,
      instructions: payload.instructions ? String(payload.instructions) : base.instructions,
      inputs: chipsFromRefs(payload.input_file_refs),
      expectedOutputs: asStrings(payload.expected_outputs),
    };
  }
  if (type === EVT.taskClaimed) {
    // A late claim never rewinds a task that already finished.
    if (base.status !== "requested") return base;
    const claimedBy = payload.app_name || payload.claimed_by;
    return { ...next, status: "claimed", claimedBy: claimedBy ? String(claimedBy) : base.claimedBy };
  }
  const run = payload.run && typeof payload.run === "object" ? (payload.run as Record<string, unknown>) : null;
  const runStats = run
    ? { durationMs: finite(run.duration_ms), turns: finite(run.num_turns), costUsd: finite(run.total_cost_usd) }
    : base.run;
  if (type === EVT.taskCompleted) {
    return {
      ...next,
      status: "completed",
      summary: payload.summary ? String(payload.summary) : undefined,
      outputs: chipsFromRefs(payload.output_file_refs),
      run: runStats,
    };
  }
  if (type === EVT.taskFailed) {
    return { ...next, status: "failed", reason: payload.error ? String(payload.error) : undefined, run: runStats };
  }
  return { ...next, status: "cancelled", reason: payload.reason ? String(payload.reason) : undefined };
}

function asStrings(value: unknown): string[] {
  return Array.isArray(value) ? value.map(String) : [];
}

const MCP_OAUTH_EVENTS = new Set<string>([EVT.mcpOAuthRequired, EVT.mcpOAuthConnected, EVT.mcpOAuthFailed]);

function optionalString(value: unknown): string | undefined {
  return value != null && value !== "" ? String(value) : undefined;
}

/** Fold one mcp.oauth_* event into a server's sign-in state (a fresh one if none yet). */
function foldMcpOAuthServer(
  previous: McpOAuthServerState | undefined,
  type: string,
  payload: Record<string, unknown>,
  serverId: string,
): McpOAuthServerState {
  const base: McpOAuthServerState = previous ?? { serverId, serverName: "", status: "required", scopes: [], revision: 0 };
  const next: McpOAuthServerState = {
    ...base,
    serverName: optionalString(payload.server_name) ?? base.serverName,
    providerHost: optionalString(payload.provider_host) ?? base.providerHost,
    revision: base.revision + 1,
  };
  if (type === EVT.mcpOAuthRequired) {
    return {
      ...next,
      status: "required",
      reason: optionalString(payload.reason),
      scopes: asStrings(payload.scopes),
      authorizationServer: optionalString(payload.authorization_server) ?? base.authorizationServer,
      error: undefined,
      errorDescription: undefined,
      // --- mcp oauth: per-user connections --- whose sign-in this request is.
      connection: payload.connection === "per_user" ? "per_user" : undefined,
      userId: optionalString(payload.user_id),
    };
  }
  if (type === EVT.mcpOAuthConnected) {
    return {
      ...next,
      status: "connected",
      account: optionalString(payload.account),
      scopes: Array.isArray(payload.scopes) ? asStrings(payload.scopes) : base.scopes,
      toolCount: toolCountOf(payload.tools),
      error: undefined,
      errorDescription: undefined,
    };
  }
  return {
    ...next,
    status: "failed",
    error: optionalString(payload.error),
    errorDescription: optionalString(payload.error_description),
  };
}

/** A server's current sign-in state inside its card (its own card, or its group's row). */
function mcpServerIn(card: TimelineItem, serverId: string): McpOAuthServerState | undefined {
  if (card.kind === "mcp_oauth") {
    const { kind: _kind, key: _key, ts: _ts, conversationId: _conversationId, ...state } = card;
    return state;
  }
  if (card.kind === "mcp_oauth_group") return card.servers.find((s) => s.serverId === serverId);
  return undefined;
}

/** The card with a server's state written in (a group gains a row if it lacked one). */
function withMcpServer(card: TimelineItem, state: McpOAuthServerState, ts: string | undefined): TimelineItem {
  if (card.kind === "mcp_oauth") return { ...card, ...state, ts: ts ?? card.ts };
  if (card.kind === "mcp_oauth_group") {
    const has = card.servers.some((s) => s.serverId === state.serverId);
    const servers = has ? card.servers.map((s) => (s.serverId === state.serverId ? state : s)) : [...card.servers, state];
    return { ...card, servers, peak: Math.max(card.peak, servers.length), ts: ts ?? card.ts };
  }
  return card;
}

/** Accept only preview kinds the UI knows how to render (anything else → raw JSON). */
export function asApprovalPreview(value: unknown): ApprovalPreview | undefined {
  if (!value || typeof value !== "object") return undefined;
  const kind = (value as { kind?: unknown }).kind;
  return kind === "email" || kind === "summary" ? (value as ApprovalPreview) : undefined;
}

/** Pull any `pending_secure_inputs[].request_id` out of a tool result. */
export function extractSecretRequestIds(result: unknown): string[] {
  if (!result || typeof result !== "object") return [];
  const pending = (result as Record<string, unknown>).pending_secure_inputs;
  if (!Array.isArray(pending)) return [];
  return pending
    .map((r) => (r && typeof r === "object" ? String((r as Record<string, unknown>).request_id ?? "") : ""))
    .filter(Boolean);
}

// tool.call_failed error_code for a call cancelled mid-flight (tool_framework.INTERRUPTED_ERROR_CODE).
const INTERRUPTED_ERROR_CODE = "Interrupted";

/** A run ended: any of its tool rows still "running" will never get a result. */
function settleInterruptedTools(items: TimelineItem[], toolsByRun: Map<string, number[]>, runId: string) {
  for (const index of toolsByRun.get(runId) ?? []) {
    const row = items[index];
    if (row.kind !== "tool" || row.status !== "running") continue;
    items[index] = { ...row, status: "interrupted", error: "The run ended before this call returned." };
  }
  toolsByRun.delete(runId);
}

export function buildTimeline(events: EventRecord[]): TimelineItem[] {
  const items: TimelineItem[] = [];
  const toolIndex = new Map<string, number>();
  // Run id → the tool rows it started. When the run ends, a row still "running" never got
  // its result (the run was stopped or the server restarted mid-call): it's interrupted.
  const toolsByRun = new Map<string, number[]>();
  // Approval request id → the blocked tool row it gates (resolution events fold into it).
  const approvalIndex = new Map<string, number>();
  // Standalone drafts collapse into one updating widget keyed by draft_id (reply/
  // forward drafts surface in their message's reply area via collectDrafts, not here).
  const draftIndex = new Map<string, number>();
  // Drafts discarded or sent — their folded widget is filtered out before returning.
  const retiredDrafts = new Set<string>();
  // File-drop requests fold into one widget keyed by request_id; the fulfilled event updates
  // it in place (awaiting → fulfilled/failed).
  const fileDropIndex = new Map<string, number>();
  // Delegated Claude Code tasks fold into one item per task_id (requested → … → terminal).
  const taskIndex = new Map<string, number>();
  // Hosted-MCP sign-ins: each server lives in exactly one card — its own, or its request
  // group's ("Connect your tools") — the card of its latest request. A fresh request moves it
  // there (a card left empty is dropped before returning); results update it where it lives.
  const mcpHome = new Map<string, number>(); // server_id → index of the card it lives in
  const mcpGroupIndex = new Map<string, number>(); // group_id → index of that group's card
  const supersededSlots = new Set<number>();
  const leaveMcpHome = (serverId: string) => {
    const at = mcpHome.get(serverId);
    if (at === undefined) return;
    mcpHome.delete(serverId);
    const card = items[at];
    if (card.kind === "mcp_oauth") supersededSlots.add(at);
    else if (card.kind === "mcp_oauth_group") {
      const servers = card.servers.filter((s) => s.serverId !== serverId);
      items[at] = { ...card, servers };
      if (!servers.length) {
        supersededSlots.add(at);
        mcpGroupIndex.delete(card.groupId);
      }
    }
  };

  events.forEach((event, i) => {
    const type = event.type;
    const payload = (event.payload || {}) as Record<string, unknown>;
    const ts = event.timestamp || event.created_at;
    const key = `${type}-${i}`;

    if (type === EVT.runCompleted || type === EVT.runFailed || type === EVT.runCancelled) {
      settleInterruptedTools(items, toolsByRun, String(payload.run_id ?? ""));
    }

    if (type === EVT.userChat) {
      items.push({ kind: "user", key, text: String(payload.text ?? ""), ts });
    } else if (type === EVT.agentResponse) {
      items.push({ kind: "agent", key, text: String(payload.text ?? ""), ts });
    } else if (type === EVT.runFailed || type === EVT.emailSendFailed) {
      items.push({
        kind: "error",
        key,
        ts,
        text: String(payload.error_message ?? "Something went wrong. Try again."),
      });
    } else if (type === EVT.runCancelled) {
      items.push({ kind: "notice", key, ts, text: "Stopped" });
    } else if (type === EVT.emailSent) {
      // A sent draft becomes a real message — retire its folded widget.
      if (payload.draft_id) retiredDrafts.add(String(payload.draft_id));
      items.push({
        kind: "email_sent",
        key,
        ts,
        messageId: payload.message_id ? String(payload.message_id) : undefined,
        subject: payload.subject ? String(payload.subject) : undefined,
        to: Array.isArray(payload.to) ? (payload.to as string[]) : undefined,
        bodyPreview: payload.body_preview ? String(payload.body_preview) : undefined,
        attachments: chipsFromMeta(payload.attachments),
      });
    } else if (type === EVT.emailReceived) {
      items.push({
        kind: "email_received",
        key,
        ts,
        messageId: payload.message_id ? String(payload.message_id) : undefined,
        fromAddress: payload.from_address ? String(payload.from_address) : undefined,
        fromName: payload.from_name ? String(payload.from_name) : undefined,
        subject: payload.subject ? String(payload.subject) : undefined,
        snippet: payload.snippet ? String(payload.snippet) : undefined,
        summary: payload.summary ? String(payload.summary) : undefined,
        brief: payload.brief ? String(payload.brief) : undefined,
        attachments: Array.isArray(payload.attachments) ? (payload.attachments as string[]) : undefined,
        flags: payload.flags && typeof payload.flags === "object"
          ? (payload.flags as Record<string, boolean>)
          : undefined,
      });
    } else if (type === EVT.emailDraft) {
      const draftId = payload.draft_id ? String(payload.draft_id) : "";
      const draftKind = payload.kind ? String(payload.kind) : "standalone";
      // Reply/forward drafts are surfaced in their message's reply area (collectDrafts),
      // not as a standalone timeline widget.
      if (!draftId || draftKind === "reply" || draftKind === "forward") return;
      draftIndex.set(draftId, items.length);
      items.push({
        kind: "draft",
        key: `draft-${draftId}`,
        ts,
        draftId,
        origin: payload.origin ? String(payload.origin) : "agent",
        draftKind,
        replyTo: payload.reply_to ? String(payload.reply_to) : undefined,
        providerDraftId: payload.provider_draft_id ? String(payload.provider_draft_id) : undefined,
        to: asStrings(payload.to),
        cc: asStrings(payload.cc),
        bcc: asStrings(payload.bcc),
        subject: payload.subject ? String(payload.subject) : "",
        body: payload.body ? String(payload.body) : "",
        bodyHtml: payload.body_html != null ? String(payload.body_html) : undefined,
        attachments: asStrings(payload.attachments),
        attachmentDetails: chipsFromMeta(payload.attachment_details).map((chip) => ({ ...chip, draftId })),
        version: typeof payload.version === "number" ? payload.version : 1,
      });
    } else if (type === EVT.emailDraftUpdated) {
      const draftId = payload.draft_id ? String(payload.draft_id) : "";
      const at = draftIndex.get(draftId);
      if (at === undefined) return;
      const existing = items[at] as Extract<TimelineItem, { kind: "draft" }>;
      // The update payload carries a full content snapshot; merge it into the widget.
      items[at] = {
        ...existing,
        ts: ts ?? existing.ts,
        to: asStrings(payload.to),
        cc: asStrings(payload.cc),
        bcc: asStrings(payload.bcc),
        subject: payload.subject != null ? String(payload.subject) : existing.subject,
        body: payload.body != null ? String(payload.body) : existing.body,
        bodyHtml: payload.body_html != null ? String(payload.body_html) : existing.bodyHtml,
        attachments: asStrings(payload.attachments),
        attachmentDetails: chipsFromMeta(payload.attachment_details).map((chip) => ({ ...chip, draftId })),
        version: typeof payload.version === "number" ? payload.version : existing.version,
      };
    } else if (type === EVT.emailDraftDiscarded) {
      if (payload.draft_id) retiredDrafts.add(String(payload.draft_id));
    } else if (type === EVT.fileDropRequested) {
      const requestId = String(payload.request_id ?? "");
      if (!requestId) return;
      fileDropIndex.set(requestId, items.length);
      items.push({
        kind: "file_drop",
        key: `file_drop-${requestId}`,
        ts,
        requestId,
        purpose: String(payload.purpose ?? "file_import"),
        prompt: String(payload.prompt ?? "Drop a file."),
        accept: payload.accept ? String(payload.accept) : undefined,
        status: "awaiting",
      });
    } else if (type === EVT.fileDropFulfilled) {
      const requestId = String(payload.request_id ?? "");
      const at = fileDropIndex.get(requestId);
      if (at === undefined) return;
      const existing = items[at] as Extract<TimelineItem, { kind: "file_drop" }>;
      items[at] = {
        ...existing,
        ts: ts ?? existing.ts,
        status: payload.ok === false ? "failed" : "fulfilled",
        filename: payload.filename != null ? String(payload.filename) : existing.filename,
        summary: payload.summary != null ? String(payload.summary) : existing.summary,
      };
    } else if (type === EVT.ruleFired) {
      // What the automation program did to this mail, shown like a tool call: the step
      // that fired and why (its match, including a classifier's tags).
      items.push({
        kind: "tool",
        key,
        ts,
        name: `program · ${String(payload.rule_name ?? payload.rule_id ?? "step")}`,
        status: "done",
        reason: payload.match_reason ? String(payload.match_reason) : undefined,
        args: payload.rule_id ? { step: payload.rule_id } : undefined,
      });
    } else if (type === EVT.emailMoved) {
      // A move the program made on arrival (the agent's own moves show as its tool calls).
      const source = (event as { source?: { kind?: string } }).source;
      if (source?.kind === "tool") return;
      const from = payload.from_folder ? String(payload.from_folder) : "?";
      const to = payload.to_folder ? String(payload.to_folder) : "?";
      items.push({
        kind: "tool",
        key,
        ts,
        name: "program · move",
        status: "done",
        reason: `${from} → ${to}`,
        args: { from_folder: from, to_folder: to },
      });
    } else if (TASK_EVENTS.has(type)) {
      const taskId = String(payload.task_id ?? "");
      if (!taskId) return;
      const at = taskIndex.get(taskId);
      const existing = at !== undefined ? (items[at] as ClaudeTaskItem) : undefined;
      const folded = foldTaskEvent(existing, type, payload, ts, taskId);
      if (at !== undefined) items[at] = folded;
      else {
        taskIndex.set(taskId, items.length);
        items.push(folded);
      }
    } else if (MCP_OAUTH_EVENTS.has(type)) {
      const serverId = String(payload.server_id ?? "");
      if (!serverId) return;
      const owner = event.conversation_id || optionalString(payload.conversation_id);
      const homeAt = mcpHome.get(serverId);
      const previous = homeAt !== undefined ? mcpServerIn(items[homeAt], serverId) : undefined;
      const state = foldMcpOAuthServer(previous, type, payload, serverId);
      const groupId = type === EVT.mcpOAuthRequired ? optionalString(payload.group_id) : undefined;
      if (type !== EVT.mcpOAuthRequired && homeAt !== undefined) {
        // Results (connected/failed) update the server where it lives.
        items[homeAt] = withMcpServer(items[homeAt], state, ts);
      } else if (groupId) {
        // Requested along with others: a row in that request's "Connect your tools" card.
        const groupAt = mcpGroupIndex.get(groupId);
        if (homeAt !== groupAt) leaveMcpHome(serverId);
        if (groupAt !== undefined) {
          items[groupAt] = withMcpServer(items[groupAt], state, ts);
          mcpHome.set(serverId, groupAt);
        } else {
          mcpGroupIndex.set(groupId, items.length);
          mcpHome.set(serverId, items.length);
          items.push({
            kind: "mcp_oauth_group",
            key: `mcp_oauth_group-${owner ?? ""}-${groupId}`,
            ts,
            conversationId: owner,
            groupId,
            servers: [state],
            peak: 1,
          });
        }
      } else {
        // Its own card, where the agent is asking now — a new request (say the sign-in
        // expired weeks later) re-opens it here, out of any earlier card or group.
        leaveMcpHome(serverId);
        mcpHome.set(serverId, items.length);
        items.push({
          kind: "mcp_oauth",
          // Unique across conversations too, so a card never inherits another conversation's
          // in-flight sign-in state when the timeline switches.
          key: `mcp_oauth-${owner ?? ""}-${serverId}`,
          ts,
          conversationId: owner,
          ...state,
        });
      }
    } else if (type === EVT.toolStarted || type === EVT.toolBlocked) {
      const callId = String(payload.call_id ?? key);
      const at = toolIndex.get(callId);
      const existing = at !== undefined ? (items[at] as Extract<TimelineItem, { kind: "tool" }>) : null;
      const blocked = type === EVT.toolBlocked;
      const requestId = blocked ? String(payload.approval_request_id ?? "") || undefined : undefined;
      const item: TimelineItem = {
        kind: "tool",
        key: existing?.key ?? `tool-${callId}`,
        ts: ts ?? existing?.ts,
        name: String(payload.tool_name ?? existing?.name ?? "tool"),
        status: blocked ? "blocked" : "running",
        reason: payload.reason ? String(payload.reason) : existing?.reason,
        args: payload.arguments ?? existing?.args,
        // The blocked event carries the approval request id the operator must
        // grant/deny. A later started event (post-approval) clears it.
        requestId,
        requiredPermission: blocked
          ? (payload.required_permission ? String(payload.required_permission) : undefined)
          : existing?.requiredPermission,
        // Keep the reviewed preview on the row after it resumes (history).
        preview: blocked ? asApprovalPreview(payload.preview) : existing?.preview,
        approvalDescription: existing?.approvalDescription,
      };
      // Re-use the row for this call_id so a blocked tool that resumes after
      // approval updates in place instead of spawning a duplicate widget.
      const index = at !== undefined ? at : items.length;
      if (at !== undefined) items[at] = item;
      else {
        toolIndex.set(callId, items.length);
        items.push(item);
      }
      if (requestId) approvalIndex.set(requestId, index);
      const runId = event.source?.identity;
      if (runId) toolsByRun.set(runId, [...(toolsByRun.get(runId) ?? []), index]);
    } else if (type === EVT.approvalRequested) {
      const at = approvalIndex.get(String(payload.request_id ?? ""));
      if (at === undefined) return;
      const existing = items[at] as Extract<TimelineItem, { kind: "tool" }>;
      const description = payload.description ? String(payload.description) : undefined;
      items[at] = { ...existing, approvalDescription: description ?? existing.approvalDescription };
    } else if (
      type === EVT.approvalGranted ||
      type === EVT.approvalModified ||
      type === EVT.approvalDenied ||
      type === EVT.approvalExpired
    ) {
      const at = approvalIndex.get(String(payload.request_id ?? ""));
      if (at === undefined) return;
      const existing = items[at] as Extract<TimelineItem, { kind: "tool" }>;
      // Only a still-blocked row changes: once the call resumes (running/done/failed) the
      // tool events own its status.
      if (existing.status !== "blocked") return;
      const status: ToolStatus =
        type === EVT.approvalDenied ? "denied" : type === EVT.approvalExpired ? "expired" : "approved";
      const note =
        type === EVT.approvalDenied
          ? payload.reason
          : type === EVT.approvalExpired
            ? payload.fallback_action
            : undefined;
      items[at] = {
        ...existing,
        ts: ts ?? existing.ts,
        status,
        requestId: undefined,
        resolutionNote: note ? String(note) : undefined,
      };
    } else if (type === EVT.toolCompleted || type === EVT.toolFailed) {
      const callId = String(payload.call_id ?? key);
      const at = toolIndex.get(callId);
      const failed = type === EVT.toolFailed;
      const interrupted = failed && payload.error_code === INTERRUPTED_ERROR_CODE;
      const existing = at !== undefined ? (items[at] as Extract<TimelineItem, { kind: "tool" }>) : null;
      const merged: TimelineItem = {
        kind: "tool",
        key: existing?.key ?? `tool-${callId}`,
        ts: ts ?? existing?.ts,
        name: String(payload.tool_name ?? existing?.name ?? "tool"),
        status: (interrupted ? "interrupted" : failed ? "failed" : "done") as ToolStatus,
        reason: existing?.reason,
        args: existing?.args,
        result: payload.result,
        error: failed ? String(payload.error_message ?? "Tool failed") : undefined,
        secretRequestIds: failed ? undefined : extractSecretRequestIds(payload.result),
        requiredPermission: existing?.requiredPermission,
        preview: existing?.preview,
        approvalDescription: existing?.approvalDescription,
      };
      if (at !== undefined) items[at] = merged;
      else items.push(merged);
    }
  });

  if (retiredDrafts.size === 0 && supersededSlots.size === 0) return items;
  return items.filter(
    (item, i) => !supersededSlots.has(i) && !(item.kind === "draft" && retiredDrafts.has(item.draftId)),
  );
}

export function isAgentWorking(events: EventRecord[]): boolean {
  for (let i = events.length - 1; i >= 0; i--) {
    const t = events[i].type;
    if (t === EVT.runStarted) return true;
    if (
      t === EVT.runCompleted ||
      t === EVT.runFailed ||
      t === EVT.runCancelled ||
      t === EVT.agentResponse
    )
      return false;
  }
  return false;
}

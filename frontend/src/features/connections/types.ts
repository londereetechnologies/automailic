// The Connections screen's read model — GET /api/connections (src/automailic/api/routes/
// connections.py, docs/connections.md). Caller-scoped and secret-free: a remote tool server is
// shown by its host alone, errors are scrubbed, and nothing here ever carries a credential.

// What a row says, most pressing first. Tool servers use every value but "unknown"; mailboxes
// use connected / needs_sign_in / reconnect / error / unknown; apps have their own status.
export type ConnectionStatus =
  | "connected"
  | "needs_sign_in"
  | "reconnect"
  | "error"
  | "needs_secret"
  | "not_connected"
  | "disabled"
  | "unknown";

// What the caller may do on a row right now (the server decides; an absent action is refused).
// "disconnect_all": remove every person's own sign-in to a per-user tool (admins / the owner).
export type ConnectionAction =
  | "sign_in"
  | "reconnect"
  | "disconnect"
  | "disconnect_all"
  | "check"
  | "ask_assistant"
  | "revoke";

// Why a tool that normally asks first runs without asking (or the other way around) for mail
// a live workflow, a program step or a mailbox program's tool policy applies to.
export interface ApprovalException {
  kind: "workflow" | "step" | "policy";
  // The workflow's or the step's name ("Quote workflow", "Quote requests"); absent for a policy.
  name?: string;
  // Which automation program it lives in ("Organization program", "Mailbox program (…)").
  program: string;
}

export interface ConnectionTool {
  // The registered tool name ("cms.publish_document").
  name: string;
  // As a person reads it ("Publish document").
  label: string;
  description: string | null;
  // Callable now (false while the server waits for a sign-in, or can't be reached).
  available: boolean;
  // The server marks it read-only (a lookup).
  read_only: boolean;
  // The approval gate's decision for mail no workflow or step applies to.
  runs_without_asking: boolean;
  // Set by the organization program's tool policies rather than the tool itself.
  set_by: { kind: "policy"; program: string } | null;
  exceptions: ApprovalException[];
  // Only for tools that take files: files sent to an outside tool ask first unless a workflow or
  // an admin policy allows that tool or its server (tool_framework.file_send_approval).
  files?: ConnectionToolFiles | null;
}

export interface ConnectionToolFiles {
  // Giving it a file waits for a person (mail no workflow or step applies to).
  asks_first: boolean;
  // What lets files go without asking: the organization program's tool policy, or an admin's
  // policy for this tool / this whole server. Null when files ask first.
  allowed_by: { kind: "policy"; program: string } | { kind: "admin"; scope: "tool" | "server" } | null;
  // Live workflows, program steps and mailbox tool policies that flip it.
  exceptions: ApprovalException[];
}

export interface ToolConnectionRow {
  kind: "mcp";
  id: string;
  name: string;
  // "On this computer" (a local server) or the remote host ("mcp.figma.com", "127.0.0.1:8772").
  runs_on: string;
  local: boolean;
  enabled: boolean;
  // McpOAuthManager.describe_connection: a shared (workspace) connection or each person's own.
  connection: "workspace" | "per_user";
  auth: "none" | "token" | "oauth";
  state: "connected" | "needs_sign_in" | "expired" | "error" | "not_applicable";
  account: string | null;
  checked_at: string | null;
  error: string | null;
  can_manage: boolean;
  // People holding their own sign-in (per-user servers, shown to admins only).
  connected_users: number | null;
  status: ConnectionStatus;
  // Where a sign-in is approved ("127.0.0.1:8772"), for hosted sign-ins.
  provider_host: string | null;
  tool_count: number;
  available_tool_count: number;
  tools: ConnectionTool[];
  read_only_reason: string | null;
  actions: ConnectionAction[];
}

export interface MailboxConnectionRow {
  kind: "mailbox";
  id: string;
  address: string | null;
  provider: string;
  server_sign_in?: "google" | "microsoft" | null;
  provider_label: string;
  owned: boolean;
  status: ConnectionStatus;
  error: string | null;
  checked_at: string | null;
  can_manage: boolean;
  read_only_reason: string | null;
  actions: ConnectionAction[];
}

export interface AppConnectionRow {
  kind: "app";
  id: string;
  name: string;
  app_kind: string;
  scopes: Array<{ scope: string; label: string }>;
  // "Can read conversations, post messages and …"
  summary: string;
  last_used_at: string | null;
  created_at: string | null;
  status: "active" | "expired";
  can_manage: boolean;
  read_only_reason: string | null;
  actions: ConnectionAction[];
}

export interface ConnectionsResponse {
  tools: ToolConnectionRow[];
  mailboxes: MailboxConnectionRow[];
  apps: AppConnectionRow[];
  generated_at: string;
}

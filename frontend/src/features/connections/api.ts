import { apiRequest } from "@/lib/api";
import type {
  McpOAuthDisconnectResponse,
  McpOAuthStartResponse,
  McpServerSummary,
} from "@/lib/types";

import type { ConnectionsResponse, MailboxConnectionRow, ToolConnectionRow } from "./types";

// Hosted MCP sign-in (OAuth) — thin wrappers over the /api/mcp routes. The flow itself
// (popup, callback message, same-tab fallback) lives in useMcpSignIn.

// GET /api/mcp/servers — every registered MCP server with its sign-in state (`auth`).
export async function listMcpServers(tenantId?: string): Promise<McpServerSummary[]> {
  const res = await apiRequest<{ servers?: McpServerSummary[] }>("/api/mcp/servers", { tenantId });
  return res.servers ?? [];
}

// POST /api/mcp/servers/{id}/oauth/start — begin a sign-in. `conversationId` names the
// conversation to report the outcome into (mcp.oauth_connected / mcp.oauth_failed) and to
// wake once connected; omit it when the sign-in starts outside a conversation (an alert).
export async function startMcpOAuth(
  serverId: string,
  opts: { conversationId?: string | null } = {},
  tenantId?: string,
): Promise<McpOAuthStartResponse> {
  const res = await apiRequest<McpOAuthStartResponse>(
    `/api/mcp/servers/${encodeURIComponent(serverId)}/oauth/start`,
    {
      method: "POST",
      tenantId,
      body: opts.conversationId ? { conversation_id: opts.conversationId } : {},
    },
  );
  if (!res || typeof res.authorization_url !== "string" || !res.authorization_url) {
    throw new Error("The server didn't return a sign-in page.");
  }
  // The URL is loaded into a same-origin window (or this tab), so only ever a web page.
  let protocol = "";
  try {
    protocol = new URL(res.authorization_url, window.location.href).protocol;
  } catch {
    /* unparseable — rejected below */
  }
  if (protocol !== "https:" && protocol !== "http:") {
    throw new Error("The server returned an unusable sign-in address.");
  }
  return res;
}

// POST /api/mcp/servers/{id}/oauth/disconnect — forget the stored sign-in: the shared one, or
// (a per-user tool) the caller's own. `allUsers` removes every person's (admins / the owner).
export async function disconnectMcpOAuth(
  serverId: string,
  tenantId?: string,
  opts: { allUsers?: boolean } = {},
): Promise<McpOAuthDisconnectResponse> {
  const query = opts.allUsers ? "?all_users=true" : "";
  return apiRequest<McpOAuthDisconnectResponse>(
    `/api/mcp/servers/${encodeURIComponent(serverId)}/oauth/disconnect${query}`,
    { method: "POST", tenantId },
  );
}

// --- The Connections screen (docs/connections.md) ----------------------------------------
// GET /api/connections is a caller-scoped, secret-free read of every tool server, mailbox and
// Claude Code app; it never opens a connection. "Check now" is the only live check.

// GET /api/connections
export async function listConnections(tenantId?: string, signal?: AbortSignal): Promise<ConnectionsResponse> {
  const res = await apiRequest<Partial<ConnectionsResponse>>("/api/connections", { tenantId, signal });
  return {
    tools: res.tools ?? [],
    mailboxes: res.mailboxes ?? [],
    apps: res.apps ?? [],
    generated_at: res.generated_at ?? new Date().toISOString(),
  };
}

// POST /api/connections/mcp/{id}/check — re-check a tool server now; returns its fresh row.
export async function checkToolConnection(serverId: string, tenantId?: string): Promise<ToolConnectionRow> {
  const res = await apiRequest<{ connection: ToolConnectionRow }>(
    `/api/connections/mcp/${encodeURIComponent(serverId)}/check`,
    { method: "POST", tenantId },
  );
  return res.connection;
}

// POST /api/connections/mailboxes/{id}/check — the live mailbox check; returns its fresh row.
export async function checkMailboxConnection(mailboxId: string, tenantId?: string): Promise<MailboxConnectionRow> {
  const res = await apiRequest<{ mailbox: MailboxConnectionRow }>(
    `/api/connections/mailboxes/${encodeURIComponent(mailboxId)}/check`,
    { method: "POST", tenantId },
  );
  return res.mailbox;
}

// POST /api/bridge/apps/{id}/revoke — the app's token stops working at once.
export async function revokeApp(appId: string, tenantId?: string): Promise<void> {
  await apiRequest(`/api/bridge/apps/${encodeURIComponent(appId)}/revoke`, { method: "POST", tenantId });
}

// An expired sign-in raises a Domain 13 alert whose extra data carries
//   {"action": {"kind": "mcp_sign_in", "server_id": "...", "server_name"?: "..."}}
// The alert model doesn't pin down where that extra data lives, so look for it defensively:
// top level, a payload/metadata/data bag (or that bag being the action itself), or the source.

export interface McpSignInAlertActionSpec {
  serverId: string;
  serverName?: string;
}

function asRecord(value: unknown): Record<string, unknown> | undefined {
  if (typeof value === "string") {
    try {
      value = JSON.parse(value);
    } catch {
      return undefined;
    }
  }
  return value && typeof value === "object" && !Array.isArray(value) ? (value as Record<string, unknown>) : undefined;
}

function asSignInAction(value: unknown): McpSignInAlertActionSpec | null {
  const action = asRecord(value);
  if (!action || action.kind !== "mcp_sign_in") return null;
  const serverId = action.server_id;
  if (typeof serverId !== "string" || !serverId) return null;
  const serverName = action.server_name;
  return { serverId, serverName: typeof serverName === "string" && serverName ? serverName : undefined };
}

export function mcpSignInActionOf(alert: unknown): McpSignInAlertActionSpec | null {
  const root = asRecord(alert);
  if (!root) return null;
  const source = asRecord(root.source);
  const bags = [root.payload, root.metadata, root.data, root.extra, source?.payload, source?.metadata].map(asRecord);
  const candidates: unknown[] = [root.action, source?.action];
  for (const bag of bags) {
    if (bag) candidates.push(bag.action, bag);
  }
  for (const candidate of candidates) {
    const action = asSignInAction(candidate);
    if (action) return action;
  }
  return null;
}

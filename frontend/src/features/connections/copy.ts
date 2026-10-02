import { ApiError } from "@/lib/api";

// Operator-facing copy for hosted MCP sign-in. The audience is non-technical: say what to
// do and why, never "OAuth", "token" or a raw error code when a plain sentence exists.

/** A scope as a person would read it: Google-style URL scopes shrink to their last segment. */
export function scopeLabel(scope: string): string {
  const trimmed = scope.trim();
  if (/^https?:\/\//i.test(trimmed)) {
    const last = trimmed.replace(/\/+$/, "").split("/").pop();
    return last || trimmed;
  }
  return trimmed;
}

/** Why the sign-in is needed (mcp.oauth_required `reason`). */
export function requiredReasonCopy(reason: string | undefined, serverName: string, scopes: string[] = []): string {
  if (reason === "expired") return `Your ${serverName} sign-in expired — sign in again to keep using it`;
  if (reason === "insufficient_scope") {
    const wanted = scopes.map(scopeLabel).filter(Boolean);
    return wanted.length
      ? `${serverName} needs extra permission: ${wanted.join(", ")}`
      : `${serverName} needs extra permission`;
  }
  return "So the assistant can use its tools";
}

/** Where the user will approve access — the provider's host — or null when unknown. */
export function providerCopy(host?: string): string | null {
  return host ? `You'll approve access at ${host}` : null;
}

/** A "Connect your tools" row's reason — short, since the card itself says why. */
export function rowReasonCopy(reason: string | undefined, scopes: string[] = []): string {
  if (reason === "expired") return "Sign-in expired";
  if (reason === "insufficient_scope") {
    const wanted = scopes.map(scopeLabel).filter(Boolean);
    return wanted.length ? `Needs extra permission: ${wanted.join(", ")}` : "Needs extra permission";
  }
  return "Not connected yet";
}

/** "1 of 3 connected" — the "Connect your tools" header. */
export function groupProgressCopy(connected: number, total: number): string {
  return `${connected} of ${total} connected`;
}

/** Count the tools a sign-in unlocked (the event carries a list of names or a number). */
export function toolCountOf(tools: unknown): number | undefined {
  if (Array.isArray(tools)) return tools.length;
  return typeof tools === "number" && Number.isFinite(tools) ? tools : undefined;
}

/** "Connected as alex@acme.com · 12 tools available" — each part only when known. */
export function connectedCopy(account?: string, toolCount?: number): string {
  const head = account ? `Connected as ${account}` : "Connected";
  if (toolCount === undefined) return head;
  return `${head} · ${toolCount} tool${toolCount === 1 ? "" : "s"} available`;
}

// Standard OAuth error codes (RFC 6749 §4.1.2.1) plus the ones our callback reports, in
// plain words. Anything else falls through to the description or the code itself.
const OAUTH_ERRORS: Record<string, string> = {
  access_denied: "Sign-in was cancelled, or access wasn't allowed.",
  invalid_scope: "The service didn't accept the permissions that were asked for.",
  unauthorized_client: "This service isn't set up to allow this sign-in.",
  invalid_client: "This service isn't set up to allow this sign-in.",
  server_error: "The service had a problem finishing the sign-in.",
  temporarily_unavailable: "The service is temporarily unavailable. Try again in a moment.",
  invalid_grant: "The sign-in expired before it finished.",
  invalid_request: "The sign-in request wasn't valid.",
  state_mismatch: "The sign-in expired before it finished.",
  expired: "The sign-in expired before it finished.",
};

/** A failed sign-in (mcp.oauth_failed / the callback message) as one readable sentence. */
export function failureCopy(error?: string, description?: string): string {
  if (description && description.trim()) return description.trim();
  if (error && OAUTH_ERRORS[error]) return OAUTH_ERRORS[error];
  if (error && error.trim()) return error.trim();
  return "Sign-in didn't finish.";
}

/** The start call failed before any window opened (backend unreachable, not configured…). */
export function startErrorCopy(err: unknown): string {
  let detail = err instanceof Error ? err.message : "";
  if (err instanceof ApiError && err.payload && typeof err.payload === "object") {
    const body = err.payload as { detail?: unknown };
    if (typeof body.detail === "string" && body.detail) detail = body.detail;
  }
  return detail ? `Couldn't open the sign-in page: ${detail}` : "Couldn't open the sign-in page.";
}

// --- The Connections screen ----------------------------------------------------------------

/** A row's status, as the row says it. */
export function connectionStatusLabel(status: string): string {
  switch (status) {
    case "connected":
      return "Connected";
    case "needs_sign_in":
      return "Needs sign-in";
    case "reconnect":
      return "Reconnect needed";
    case "error":
      return "Error";
    case "needs_secret":
      return "Waiting for its key";
    case "not_connected":
      return "Not connected";
    case "disabled":
      return "Turned off";
    default:
      return "Not checked yet";
  }
}

/** "just now" · "4 min ago" · "3 h ago" · "Sep 12" — or null when unknown. */
export function relativeTime(iso?: string | null, now: number = Date.now()): string | null {
  if (!iso) return null;
  const then = new Date(iso).getTime();
  if (Number.isNaN(then)) return null;
  const seconds = Math.max(0, Math.round((now - then) / 1000));
  if (seconds < 45) return "just now";
  const minutes = Math.round(seconds / 60);
  if (minutes < 60) return `${minutes} min ago`;
  const hours = Math.round(minutes / 60);
  if (hours < 24) return `${hours} h ago`;
  return new Date(then).toLocaleDateString([], { month: "short", day: "numeric" });
}

/** "Checked 4 min ago" — or null when it was never checked. */
export function checkedCopy(iso?: string | null, now?: number): string | null {
  const when = relativeTime(iso, now);
  return when ? `Checked ${when}` : null;
}

/** "7 tools" / "1 tool". */
export function toolCountCopy(count: number): string {
  return `${count} tool${count === 1 ? "" : "s"}`;
}

/** What stops working when a hosted tool is disconnected — the confirmation's body. */
export function disconnectCopy(name: string, toolCount: number, perUser: boolean): { title: string; body: string } {
  const tools = toolCount > 0 ? `its ${toolCountCopy(toolCount)}` : "its tools";
  if (perUser) {
    return {
      title: `Sign out of ${name}?`,
      body: `The assistant can't use ${tools} for your work until you sign in again. Other people's sign-ins aren't affected.`,
    };
  }
  return {
    title: `Disconnect ${name}?`,
    body: `The assistant can't use ${tools} for anyone until someone signs in again. Work that needs them will stop and ask for a sign-in.`,
  };
}

/** "3 people connected" — a per-user tool, for whoever manages the workspace's connections. */
export function peopleConnectedCopy(count: number): string {
  return `${count} ${count === 1 ? "person" : "people"} connected`;
}

/** Signing everyone out of a per-user tool — the confirmation's body. */
export function signOutEveryoneCopy(name: string, count: number): { title: string; body: string } {
  const who = count === 1 ? "The one person signed in" : `All ${count} people signed in`;
  return {
    title: `Sign everyone out of ${name}?`,
    body: `${who} will have to sign in to their own account again before the assistant can use ${name} for them.`,
  };
}

/** Revoking a Claude Code app — the confirmation's body. */
export function revokeCopy(name: string): { title: string; body: string } {
  return {
    title: `Revoke ${name}?`,
    body: "It stops working right away and can't reach Automailic again until it is connected anew. Tasks already handed to it stay in their conversations.",
  };
}

/** Where a tool's approval default flips, in plain words. */
export function approvalExceptionCopy(
  exception: { kind: string; name?: string; program: string },
  runsWithoutAsking: boolean,
): string {
  const verb = runsWithoutAsking ? "Asks you first" : "Runs without asking";
  if (exception.kind === "workflow" && exception.name) return `${verb} in the ${exception.name} workflow`;
  if (exception.kind === "step" && exception.name) return `${verb} when “${exception.name}” applies (${exception.program})`;
  return `${verb} under the ${exception.program}`;
}

/** Whether files given to a tool go without asking (tools that take files only). */
export function fileSendingCopy(files: {
  asks_first: boolean;
  allowed_by: { kind: string; program?: string; scope?: string } | null;
}): string {
  if (files.asks_first) return "Asks before sending files";
  const by = files.allowed_by;
  if (by?.kind === "admin") {
    return `Sends files without asking — allowed by admin policy for this ${by.scope === "server" ? "server" : "tool"}`;
  }
  if (by?.kind === "policy" && by.program) return `Sends files without asking — allowed by the ${by.program}`;
  return "Sends files without asking";
}

/** Where sending files flips, in plain words ("Sends files without asking in the … workflow"). */
export function fileExceptionCopy(exception: { kind: string; name?: string; program: string }, asksFirst: boolean): string {
  const verb = asksFirst ? "Sends files without asking" : "Asks before sending files";
  if (exception.kind === "workflow" && exception.name) return `${verb} in the ${exception.name} workflow`;
  if (exception.kind === "step" && exception.name) return `${verb} when “${exception.name}” applies (${exception.program})`;
  return `${verb} under the ${exception.program}`;
}

/** The sentences the "…" links put in a new chat with the setup assistant. */
export const ASSISTANT_PROMPTS = {
  addTool: { subject: "Connect a tool", text: "I'd like to connect another tool: " },
  approvals: { subject: "What runs without asking", text: "I'd like to change which tools can run without asking me first: " },
  connectApp: { subject: "Connect Claude Code", text: "I'd like to connect Claude Code on this computer." },
} as const;

/** A tool server that needs something only the assistant can set up (a key, a fix). */
export function toolHelpPrompt(name: string, status: string): { subject: string; text: string } {
  if (status === "needs_secret") return { subject: `Finish connecting ${name}`, text: `Help me finish connecting ${name} — it's waiting for its key.` };
  return { subject: `Fix ${name}`, text: `${name} isn't working. Can you help me get it connected?` };
}

/** A mailbox that needs a sign-in or a password (entered in the chat's secure form). */
export function mailboxHelpPrompt(address: string): { subject: string; text: string } {
  return { subject: "Reconnect a mailbox", text: `My mailbox ${address} isn't connecting. Help me reconnect it.` };
}

/** A failed action on the Connections screen, as one sentence ("Couldn't check it: …"). */
export function actionErrorCopy(err: unknown, lead: string): string {
  let detail = err instanceof Error ? err.message : "";
  if (err instanceof ApiError && err.payload && typeof err.payload === "object") {
    const body = err.payload as { detail?: unknown };
    if (typeof body.detail === "string" && body.detail) detail = body.detail;
  }
  return detail ? `${lead}: ${detail}` : `${lead}.`;
}

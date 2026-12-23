import type { ConversationSummary, EventRecord } from "@/lib/types";


export class ApiError extends Error {
  payload?: unknown;
  // The HTTP status, when the server answered.
  status?: number;
}


const MUTATING_METHODS = new Set(["POST", "PUT", "PATCH", "DELETE"]);

function readCookie(name: string): string | null {
  const match = document.cookie.match(new RegExp(`(?:^|; )${name}=([^;]*)`));
  return match ? decodeURIComponent(match[1]) : null;
}


export interface ApiRequestOptions {
  method?: string;
  body?: unknown;
  tenant?: boolean;
  tenantId?: string;
  plugin?: boolean;
  pluginSessionToken?: string;
  headers?: HeadersInit;
  signal?: AbortSignal;
}


// POST `body` and call `onLine` with each JSON line of an NDJSON response as it arrives
// (e.g. list previews, which the server reads from the mailbox a few at a time).
export async function apiStreamLines<T>(
  path: string,
  body: unknown,
  onLine: (line: T) => void,
  options: Pick<ApiRequestOptions, "tenantId" | "signal"> = {},
): Promise<void> {
  const headers = new Headers({ "Content-Type": "application/json" });
  if (options.tenantId) headers.set("X-Tenant-Id", options.tenantId);
  const csrf = readCookie("ac_csrf");
  if (csrf) headers.set("X-CSRF-Token", csrf);
  const response = await fetch(path, { method: "POST", headers, body: JSON.stringify(body), signal: options.signal });
  if (!response.ok || !response.body) throw new ApiError(response.statusText || "Request failed");
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffered = "";
  for (;;) {
    const { done, value } = await reader.read();
    if (value) buffered += decoder.decode(value, { stream: true });
    let newline = buffered.indexOf("\n");
    while (newline >= 0) {
      const text = buffered.slice(0, newline).trim();
      buffered = buffered.slice(newline + 1);
      if (text) onLine(JSON.parse(text) as T);
      newline = buffered.indexOf("\n");
    }
    if (done) break;
  }
  if (buffered.trim()) onLine(JSON.parse(buffered) as T);
}

export async function apiRequest<T>(path: string, options: ApiRequestOptions = {}): Promise<T> {
  const {
    method = "GET",
    body,
    tenant = true,
    tenantId,
    plugin = false,
    pluginSessionToken,
    headers = {},
    signal,
  } = options;
  const resolvedHeaders = new Headers(headers);
  const isJsonBody = body !== undefined && !(body instanceof FormData) && typeof body !== "string";
  if (isJsonBody) {
    resolvedHeaders.set("Content-Type", "application/json");
  }
  if (tenant && tenantId) {
    resolvedHeaders.set("X-Tenant-Id", tenantId);
  }
  if (plugin && pluginSessionToken) {
    resolvedHeaders.set("X-Plugin-Session", pluginSessionToken);
  }
  // Double-submit CSRF: echo the readable ac_csrf cookie on cookie-authenticated
  // mutations so the backend's CSRF gate passes. Same-origin requests carry the
  // session cookie automatically, so no credentials flag is needed.
  if (MUTATING_METHODS.has(method.toUpperCase())) {
    const csrf = readCookie("ac_csrf");
    if (csrf) {
      resolvedHeaders.set("X-CSRF-Token", csrf);
    }
  }

  const response = await fetch(path, {
    method,
    headers: resolvedHeaders,
    body:
      body === undefined
        ? undefined
        : body instanceof FormData || typeof body === "string"
          ? body
          : JSON.stringify(body),
    signal,
  });
  const contentType = response.headers.get("content-type") || "";
  const payload = contentType.includes("application/json") ? await response.json() : await response.text();
  if (!response.ok) {
    const error = new ApiError(
      typeof payload === "object" && payload !== null && "error" in payload
        ? String((payload as { error?: { message?: string } }).error?.message || response.statusText)
        : response.statusText
    );
    error.payload = payload;
    error.status = response.status;
    throw error;
  }
  return payload as T;
}


// ---------------------------------------------------------------------------
// Agentic Inbox Search (WS-C). Thin wrappers over the frozen /api/search routes
// (docs/agentic-search.md §4.2). Each is built to the binding backend contract
// WS-B implements; they reuse the shared `apiRequest`/tenant plumbing above.
// ---------------------------------------------------------------------------

export interface CreateSearchRequest {
  text: string;
  origin_folder?: string | null;
  origin_mailbox_id?: string | null;
  origin_conversation_id?: string | null;
}

// POST /api/search — create the ephemeral search conversation, seed origin context,
// and wake the search agent. Returns the conversation to subscribe/stream against.
export async function createSearch(
  body: CreateSearchRequest,
  tenantId?: string,
): Promise<{ conversation: ConversationSummary }> {
  return apiRequest<{ conversation: ConversationSummary }>("/api/search", {
    method: "POST",
    tenantId,
    body,
  });
}

// GET /api/search/{id}/events — event history for the search conversation.
export async function searchEvents(
  conversationId: string,
  tenantId?: string,
): Promise<{ events: EventRecord[] }> {
  return apiRequest<{ events: EventRecord[] }>(
    `/api/search/${encodeURIComponent(conversationId)}/events`,
    { tenantId },
  );
}

// WS /api/search/{id}/stream — open the live event stream. Returns the raw socket so
// the caller owns the lifecycle (close on dismiss/unmount). The tenant id rides as a
// query param since WebSocket handshakes can't carry our `X-Tenant-Id` header.
export function searchStream(conversationId: string, tenantId?: string): WebSocket {
  const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
  const base = `${proto}//${window.location.host}/api/search/${encodeURIComponent(conversationId)}/stream`;
  const url = tenantId ? `${base}?tenantId=${encodeURIComponent(tenantId)}` : base;
  return new WebSocket(url);
}

// POST /api/search/{id}/chat — follow-up message to the search agent.
export async function searchChat(
  conversationId: string,
  text: string,
  tenantId?: string,
): Promise<void> {
  await apiRequest(`/api/search/${encodeURIComponent(conversationId)}/chat`, {
    method: "POST",
    tenantId,
    body: { text },
  });
}

// POST /api/search/{id}/approve — approve/deny a reveal (or any gated search tool).
export async function searchApprove(
  conversationId: string,
  approvalRequestId: string,
  decision: "approve" | "deny",
  tenantId?: string,
): Promise<void> {
  await apiRequest(`/api/search/${encodeURIComponent(conversationId)}/approve`, {
    method: "POST",
    tenantId,
    body: { approval_request_id: approvalRequestId, decision },
  });
}

// POST /api/search/{id}/requery — re-run a captured `search.query` filter agent-less to
// re-evaluate an operator task queue's membership (US-OTQ-F01). Returns the raw result
// rows (snake_case, same shape as a `search.query` tool result) for the hook to map.
export async function requerySearch(
  conversationId: string,
  filter: Record<string, unknown>,
  tenantId?: string,
): Promise<{ results: Array<Record<string, unknown>>; total: number; truncated: boolean }> {
  return apiRequest(`/api/search/${encodeURIComponent(conversationId)}/requery`, {
    method: "POST",
    tenantId,
    body: { filter },
  });
}

// DELETE /api/search/{id} — dismiss: tear down the ephemeral search conversation.
export async function dismissSearch(conversationId: string, tenantId?: string): Promise<void> {
  await apiRequest(`/api/search/${encodeURIComponent(conversationId)}`, {
    method: "DELETE",
    tenantId,
  });
}


// ---------------------------------------------------------------------------
// Session auth (inherits identity from the mail server). The cookie set by
// /api/auth/oauth/{provider} is sent automatically on same-origin requests;
// apiRequest injects the CSRF header on mutations.
// ---------------------------------------------------------------------------

export interface AuthProviderConfig {
  client_id?: string;
  authority?: string | null;
  scopes?: string[];
}

export interface AuthDescriptor {
  require_session: boolean;
  providers: Record<string, AuthProviderConfig>;
}

export interface AuthMe {
  tenant_id: string;
  user_id: string;
  email: string;
  mailbox_ids: string[];
  roles: string[];
}

// GET /api/auth/descriptor — reachable without a session; tells the login screen
// whether sign-in is required and how to launch each provider.
export async function fetchAuthDescriptor(tenantId?: string): Promise<AuthDescriptor> {
  return apiRequest<AuthDescriptor>("/api/auth/descriptor", { tenantId });
}

// GET /api/auth/me — the current principal, or throws (401) when unauthenticated.
export async function fetchAuthMe(): Promise<AuthMe> {
  return apiRequest<AuthMe>("/api/auth/me", { tenant: false });
}

// Which remembered device this sign-in is, if any: the installed phone app (standalone PWA) and
// the desktop app stay signed in (a device session: 30 days idle, 90 days at most); an ordinary
// browser tab keeps the 12-hour session. The name is only a first guess; it can be renamed.
export function rememberedDevice(): { device_platform: "pwa" | "desktop"; device_name: string } | null {
  if (typeof window === "undefined") return null;
  const ua = navigator.userAgent;
  const name = /iPhone/.test(ua)
    ? "iPhone"
    : /iPad/.test(ua)
      ? "iPad"
      : /Android/.test(ua)
        ? "Android phone"
        : /Mac OS X|Macintosh/.test(ua)
          ? "Mac"
          : /Windows/.test(ua)
            ? "Windows PC"
            : /Linux/.test(ua)
              ? "Linux computer"
              : "";
  if (/AutomailicDesktop\//.test(ua)) return { device_platform: "desktop", device_name: name || "Desktop app" };
  const standalone =
    window.matchMedia?.("(display-mode: standalone)").matches ||
    (navigator as Navigator & { standalone?: boolean }).standalone === true;
  if (standalone) return { device_platform: "pwa", device_name: name || "Phone app" };
  return null;
}

// POST /api/auth/oauth/{provider} — exchange a provider-verified access token for our
// session cookie. Returns the session summary.
export async function loginOauth(
  provider: string,
  accessToken: string,
  tenantId?: string,
): Promise<{ session: { user_id: string; email: string; mailbox_ids: string[]; device_id?: string | null } }> {
  const device = rememberedDevice();
  return apiRequest("/api/auth/oauth/" + provider, {
    method: "POST",
    body: device ? { access_token: accessToken, remember_device: true, ...device } : { access_token: accessToken },
    tenantId,
  });
}

// POST /api/auth/logout — revoke the session and clear the cookies.
export async function logout(): Promise<void> {
  await apiRequest("/api/auth/logout", { method: "POST", tenant: false });
}

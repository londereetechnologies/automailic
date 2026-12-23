import { apiRequest } from "@/lib/api";

// Connect a mailbox by signing in to it (server: automailic.mailbox_connect). The whole tab goes
// to Google or Microsoft and comes back to /ui with `mailbox` (its id) or `mailbox_error`.

export type MailboxProvider = "google" | "microsoft";

export interface MailboxConnectStatus {
  providers: MailboxProvider[];
  used: number;
  allowance: number;
  can_set_allowance: boolean;
  suggested: { provider: MailboxProvider; login_hint: string } | null;
}

export interface MailboxConnectOutcome {
  mailboxId: string | null;
  error: string | null;
}

const AUTO_TRIED_KEY = "automailic.mailbox-connect.auto";

export function fetchMailboxConnect(tenantId?: string): Promise<MailboxConnectStatus> {
  return apiRequest<MailboxConnectStatus>("/api/mailbox-connect", { tenantId });
}

export function setMailboxAllowance(allowance: number, tenantId?: string): Promise<{ used: number; allowance: number }> {
  return apiRequest("/api/mailbox-connect/allowance", { method: "PUT", tenantId, body: { allowance } });
}

export async function startMailboxConnect(
  provider: MailboxProvider,
  opts: { loginHint?: string | null; tenantId?: string } = {},
): Promise<void> {
  const res = await apiRequest<{ authorization_url: string }>("/api/mailbox-connect/start", {
    method: "POST",
    tenantId: opts.tenantId,
    body: { provider, ...(opts.loginHint ? { login_hint: opts.loginHint } : {}) },
  });
  if (!res.authorization_url.startsWith("https://")) {
    throw new Error("The server returned an unusable sign-in address.");
  }
  window.location.assign(res.authorization_url);
}

// How the last trip to the provider ended, read once from the address and then removed from it.
let outcome: MailboxConnectOutcome | null | undefined;

export function mailboxConnectOutcome(): MailboxConnectOutcome | null {
  if (outcome === undefined) {
    const url = new URL(window.location.href);
    const mailboxId = url.searchParams.get("mailbox");
    const error = url.searchParams.get("mailbox_error");
    outcome = mailboxId || error ? { mailboxId, error } : null;
    if (outcome) {
      url.searchParams.delete("mailbox");
      url.searchParams.delete("mailbox_error");
      window.history.replaceState(window.history.state, "", url);
    }
  }
  return outcome;
}

// A new account that may have a mailbox goes straight to connecting the login it just used.
// Once per tab, so declining never loops. Returns true when the tab is on its way out.
export async function connectFirstMailbox(tenantId?: string): Promise<boolean> {
  try {
    if (mailboxConnectOutcome() || sessionStorage.getItem(AUTO_TRIED_KEY)) return false;
    const status = await fetchMailboxConnect(tenantId);
    if (!status.suggested || status.used > 0 || status.allowance < 1) return false;
    sessionStorage.setItem(AUTO_TRIED_KEY, "1");
    await startMailboxConnect(status.suggested.provider, { loginHint: status.suggested.login_hint, tenantId });
    return true;
  } catch {
    return false; // the workspace still opens; Connections offers the same buttons
  }
}

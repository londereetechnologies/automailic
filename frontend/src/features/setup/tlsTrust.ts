import { apiRequest } from "@/lib/api";

// Local HTTPS (backend: automailic/tls.py). A local automailic serves a certificate from its own
// local certificate authority, which can vouch only for localhost, 127.0.0.1 and ::1. Until this
// computer trusts that authority, browsers warn. Trusting it is one click here, and then the
// operating system asks the person to confirm (macOS: password or Touch ID; Windows: a dialog).

export interface TlsStatus {
  managed: boolean;
  state?: "trusted" | "not_trusted" | "unknown";
  trusted?: boolean;
  platform?: "macos" | "windows" | "linux" | "other";
  can_trust_here?: boolean;
  asks?: string | null;
  instructions?: string;
  ca_path?: string;
  scope?: string[];
}

export interface TlsTrustResult {
  done: boolean;
  state: string;
  trusted: boolean;
  message: string;
}

export async function getTlsStatus(): Promise<TlsStatus> {
  return apiRequest<TlsStatus>("/api/system/tls", { tenant: false });
}

export async function trustThisComputer(): Promise<TlsTrustResult> {
  return apiRequest<TlsTrustResult>("/api/system/tls/trust", { method: "POST", tenant: false });
}

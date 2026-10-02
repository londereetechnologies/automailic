import { PublicClientApplication, type AuthenticationResult } from "@azure/msal-browser";

import type { SsoDescriptor } from "./types";

const SSO_PENDING_KEY = "automailic.sso.pending";
const SSO_ATTEMPTED_KEY = "automailic.sso.attempted";

export interface DelegatedToken {
  access_token: string;
  expires_at?: string;
  account_username?: string;
}

export interface SsoResume {
  mailboxId: string;
  tenantId: string;
  conversationId?: string | null;
}

function buildPca(descriptor: SsoDescriptor): PublicClientApplication {
  // Backend-authoritative origin (correct https scheme); land back on this exact page
  // so its return handler runs. Register `${origin}${pathname}` in Azure (SPA platform).
  const origin = descriptor.redirect_uri ?? window.location.origin;
  return new PublicClientApplication({
    auth: {
      clientId: descriptor.client_id as string,
      authority: descriptor.authority ?? "https://login.microsoftonline.com/common",
      redirectUri: `${origin}${window.location.pathname}`,
    },
    cache: { cacheLocation: "sessionStorage" },
  });
}

export function pendingSsoResume(): SsoResume | null {
  const raw = sessionStorage.getItem(SSO_PENDING_KEY);
  if (!raw) {
    return null;
  }
  try {
    return JSON.parse(raw) as SsoResume;
  } catch {
    return null;
  }
}

// Guard so auto-launch fires at most once per mailbox per session (survives the
// full-page redirect). A failed/cancelled sign-in won't loop; manual retry clears it.
export function ssoAttemptedFor(mailboxId: string): boolean {
  return sessionStorage.getItem(SSO_ATTEMPTED_KEY) === mailboxId;
}

export function clearSsoState(): void {
  sessionStorage.removeItem(SSO_PENDING_KEY);
  sessionStorage.removeItem(SSO_ATTEMPTED_KEY);
}

// Navigate the whole tab to Microsoft sign-in (no popup → no popup-blocker). Returns
// only if navigation fails to start; otherwise the page unloads.
export async function startSsoRedirect(descriptor: SsoDescriptor, resume: SsoResume): Promise<void> {
  if (descriptor.flow !== "msal" || !descriptor.client_id) {
    throw new Error("This mailbox is not configured for Microsoft sign-in.");
  }
  sessionStorage.setItem(SSO_PENDING_KEY, JSON.stringify(resume));
  sessionStorage.setItem(SSO_ATTEMPTED_KEY, resume.mailboxId);
  const pca = buildPca(descriptor);
  await pca.initialize();
  await pca.handleRedirectPromise();
  await pca.acquireTokenRedirect({ scopes: descriptor.scopes ?? [] });
}

// On return from Microsoft, extract the delegated token (or null if none pending).
export async function completeSsoRedirect(descriptor: SsoDescriptor): Promise<DelegatedToken | null> {
  const pca = buildPca(descriptor);
  await pca.initialize();
  const result: AuthenticationResult | null = await pca.handleRedirectPromise();
  if (!result || !result.accessToken) {
    return null;
  }
  return {
    access_token: result.accessToken,
    expires_at: result.expiresOn ? result.expiresOn.toISOString() : undefined,
    account_username: result.account?.username,
  };
}


// --- App-session sign-in (distinct from mailbox-connect SSO above) ----------
// Same MSAL redirect machinery, but for authenticating *into Automailic*: on return
// the access token is POSTed to /api/auth/oauth/microsoft to mint our session cookie.
// A separate pending marker keeps it from colliding with the mailbox-connect flow.

const SIGNIN_PENDING_KEY = "automailic.signin.pending";

export interface SignInConfig {
  client_id: string;
  authority?: string | null;
  scopes?: string[];
}

function buildSignInPca(config: SignInConfig): PublicClientApplication {
  return new PublicClientApplication({
    auth: {
      clientId: config.client_id,
      authority: config.authority ?? "https://login.microsoftonline.com/common",
      redirectUri: `${window.location.origin}${window.location.pathname}`,
    },
    cache: { cacheLocation: "sessionStorage" },
  });
}

export function signInPending(): boolean {
  return sessionStorage.getItem(SIGNIN_PENDING_KEY) === "1";
}

// Navigate the whole tab to Microsoft sign-in. Returns only if navigation fails to start.
export async function startSignInRedirect(config: SignInConfig): Promise<void> {
  if (!config.client_id) {
    throw new Error("Microsoft sign-in is not configured for this workspace.");
  }
  sessionStorage.setItem(SIGNIN_PENDING_KEY, "1");
  const pca = buildSignInPca(config);
  await pca.initialize();
  await pca.handleRedirectPromise();
  await pca.acquireTokenRedirect({ scopes: config.scopes ?? [] });
}

// On return from Microsoft, extract the access token (or null if none pending). The
// caller POSTs it to loginOauth("microsoft", token).
export async function completeSignInRedirect(config: SignInConfig): Promise<string | null> {
  const pca = buildSignInPca(config);
  await pca.initialize();
  const result: AuthenticationResult | null = await pca.handleRedirectPromise();
  sessionStorage.removeItem(SIGNIN_PENDING_KEY);
  return result?.accessToken ?? null;
}

// Sign in to Automailic with Google: a plain OpenID Connect redirect for an ID token, no
// third-party script. The whole tab goes to Google and comes back to /ui with the ID token in
// the URL fragment (never sent to any server by the browser); we check the state and nonce we
// stored before leaving, then POST the token to /api/auth/oauth/google. The server accepts it
// only if it was issued to this deployment's own client ID.
//
// The redirect URI is always `${origin}/ui`, so it is the single URI to register on the
// Google OAuth client. Where the user was (path and query) is restored after sign-in.

const PENDING_KEY = "automailic.google-signin.pending";
const GOOGLE_AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth";

export interface GoogleSignInConfig {
  client_id: string;
  scopes?: string[];
}

interface PendingSignIn {
  state: string;
  nonce: string;
  returnTo: string;
}

export function googleRedirectUri(): string {
  return `${window.location.origin}/ui`;
}

function randomToken(): string {
  const bytes = new Uint8Array(24);
  crypto.getRandomValues(bytes);
  return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}

function readPending(): PendingSignIn | null {
  try {
    const raw = sessionStorage.getItem(PENDING_KEY);
    return raw ? (JSON.parse(raw) as PendingSignIn) : null;
  } catch {
    return null;
  }
}

function jwtPayload(token: string): Record<string, unknown> | null {
  const parts = token.split(".");
  if (parts.length !== 3) return null;
  try {
    const b64 = parts[1].replace(/-/g, "+").replace(/_/g, "/");
    const padded = b64 + "=".repeat((4 - (b64.length % 4)) % 4);
    return JSON.parse(atob(padded)) as Record<string, unknown>;
  } catch {
    return null;
  }
}

export function googleSignInPending(): boolean {
  return readPending() !== null && /[#&](id_token|error)=/.test(window.location.hash);
}

// Navigate the whole tab to Google. Returns only if navigation fails to start.
export function startGoogleSignIn(config: GoogleSignInConfig): void {
  if (!config.client_id) {
    throw new Error("Google sign-in is not configured for this workspace.");
  }
  const pending: PendingSignIn = {
    state: randomToken(),
    nonce: randomToken(),
    returnTo: `${window.location.pathname}${window.location.search}`,
  };
  sessionStorage.setItem(PENDING_KEY, JSON.stringify(pending));
  const params = new URLSearchParams({
    client_id: config.client_id,
    redirect_uri: googleRedirectUri(),
    response_type: "id_token",
    scope: (config.scopes?.length ? config.scopes : ["openid", "email", "profile"]).join(" "),
    state: pending.state,
    nonce: pending.nonce,
    prompt: "select_account",
  });
  window.location.assign(`${GOOGLE_AUTHORIZE_URL}?${params.toString()}`);
}

// On return from Google: the ID token (or null when no sign-in is pending), with the
// fragment wiped from the address bar and history either way. Throws on a refused sign-in.
export function completeGoogleSignIn(): { idToken: string; returnTo: string } | null {
  const pending = readPending();
  if (!pending) return null;
  const fragment = new URLSearchParams(window.location.hash.replace(/^#/, ""));
  if (!fragment.has("id_token") && !fragment.has("error")) return null;
  sessionStorage.removeItem(PENDING_KEY);
  window.history.replaceState(null, "", pending.returnTo || "/ui");
  const error = fragment.get("error");
  if (error) {
    throw new Error(error === "access_denied" ? "Google sign-in was cancelled." : `Google sign-in failed (${error}).`);
  }
  const idToken = fragment.get("id_token") ?? "";
  if (fragment.get("state") !== pending.state) {
    throw new Error("Google sign-in could not be matched to this tab. Try again.");
  }
  if (jwtPayload(idToken)?.nonce !== pending.nonce) {
    throw new Error("Google sign-in could not be matched to this tab. Try again.");
  }
  return { idToken, returnTo: pending.returnTo };
}

import { useCallback, useEffect, useRef, useState } from "react";

import { MCP_OAUTH_MESSAGE_TYPE, type McpOAuthPopupMessage } from "@/lib/types";

import { getMcpOAuthAttempt, startMcpOAuth } from "./api";
import { failureCopy, startErrorCopy } from "./copy";

// One-click sign-in to a hosted MCP server (Figma, Canva, Drive, a hosted CMS…).
//
//   click → window.open(placeholder)  — synchronously, inside the click, so popup blockers
//         → POST …/oauth/start          see the user's gesture (the start call is async)
//         → popup → authorization_url
//         → the provider → /api/mcp/oauth/callback, which posts {type: "automailic:mcp-oauth",
//           server_id, status} to window.opener and closes itself
//
// The message only makes the card update immediately; the mcp.oauth_* conversation events
// stay authoritative (see `authoritative`). If the popup is blocked the whole tab goes to
// the provider instead, after stashing a resume marker so the app reopens the conversation
// when the callback sends the user back (takeMcpSignInResume).
//
// The message doesn't always arrive: some providers sever window.opener, and an installed web
// app may open the popup in the system browser. So while waiting, the hook also asks the
// server how the attempt ended (GET /api/mcp/oauth/attempts/{id}), whichever comes first.
//
// In the desktop app (user agent "AutomailicDesktop/…") there is no popup: the page navigates
// to the provider and the app opens that in the system browser instead (Google refuses
// sign-in inside an embedded window), and the result only ever comes from the server.

export const MCP_OAUTH_POPUP_NAME = "automailic-oauth";
export const MCP_OAUTH_POPUP_FEATURES = "popup,width=520,height=720";
// sessionStorage key for the same-tab fallback. The callback page shares this tab and
// origin, so it may read `returnUrl` from it to send the user back to where they were.
export const MCP_OAUTH_RESUME_KEY = "automailic.mcp_oauth.pending";
// A marker older than this is stale (an abandoned sign-in), never a reason to jump.
const RESUME_MAX_AGE_MS = 30 * 60 * 1000;
// How often to ask the server about a sign-in under way, and for how long at most (the
// server forgets a sign-in after 10 minutes).
const ATTEMPT_POLL_MS = 1500;
const ATTEMPT_MAX_WAIT_MS = 11 * 60 * 1000;

/** The desktop app: sign-in pages open in the system browser, not in a popup. */
export function signInOpensInSystemBrowser(): boolean {
  return typeof navigator !== "undefined" && /\bAutomailicDesktop\//.test(navigator.userAgent);
}

export type McpSignInPhase = "idle" | "starting" | "waiting" | "redirecting" | "connected" | "failed";

export interface McpSignInState {
  phase: McpSignInPhase;
  // Readable failure copy when phase is "failed".
  error?: string;
}

export interface McpSignInResume {
  serverId: string;
  serverName?: string;
  conversationId?: string;
  tenantId?: string;
  // The workspace view to reopen when the sign-in didn't start in a conversation
  // ("connections" — the Connections screen).
  view?: string;
  returnUrl: string;
  startedAt: number;
}

export interface UseMcpSignInOptions {
  serverId: string;
  serverName?: string;
  // Sent with the start call so the backend reports the outcome into this conversation.
  conversationId?: string;
  tenantId?: string;
  /**
   * The authoritative state this sign-in belongs to, when there is one — the timeline card's
   * folded mcp.oauth_* events. Every new event (a bumped `revision`) drops the local,
   * optimistic state so the server's word wins, except that a repeated request (`pending`)
   * doesn't interrupt a sign-in that is already under way.
   */
  authoritative?: { revision: number; pending: boolean };
  /** Where the workspace returns to after a same-tab sign-in that has no conversation. */
  returnView?: string;
  /** Someone else's sign-in (a per-user card for another person): signIn() does nothing. */
  locked?: boolean;
}

export interface McpSignIn {
  state: McpSignInState;
  // A sign-in is under way (starting | waiting | redirecting).
  busy: boolean;
  // Start (or restart — "Open again" / "Try again") the sign-in. Call from a click handler.
  signIn: () => void;
}

const IDLE: McpSignInState = { phase: "idle" };
const BUSY_PHASES: ReadonlySet<McpSignInPhase> = new Set(["starting", "waiting", "redirecting"]);

// One sign-in flow at a time. Every flow shares the one named popup window, so starting a
// sign-in anywhere (a card, a "Connect your tools" row, an alert) takes it over, and any
// other flow still under way drops back to its button — never two waiting on one window.
let activeFlow: symbol | null = null;
const flowListeners = new Set<() => void>();
function claimFlow(flow: symbol): void {
  activeFlow = flow;
  flowListeners.forEach((notify) => notify());
}

export function isMcpOAuthMessage(data: unknown): data is McpOAuthPopupMessage {
  if (!data || typeof data !== "object") return false;
  const msg = data as Record<string, unknown>;
  return (
    msg.type === MCP_OAUTH_MESSAGE_TYPE &&
    typeof msg.server_id === "string" &&
    (msg.status === "connected" || msg.status === "failed")
  );
}

function stashResume(resume: McpSignInResume): void {
  try {
    sessionStorage.setItem(MCP_OAUTH_RESUME_KEY, JSON.stringify(resume));
  } catch {
    /* storage blocked — the app still reloads into its saved view */
  }
}

function clearResume(): void {
  try {
    sessionStorage.removeItem(MCP_OAUTH_RESUME_KEY);
  } catch {
    /* nothing to clear */
  }
}

function readResume(): McpSignInResume | null {
  let raw: string | null;
  try {
    raw = sessionStorage.getItem(MCP_OAUTH_RESUME_KEY);
  } catch {
    return null;
  }
  if (!raw) return null;
  clearResume();
  try {
    const resume = JSON.parse(raw) as Partial<McpSignInResume> | null;
    if (!resume || typeof resume.serverId !== "string" || typeof resume.startedAt !== "number") return null;
    if (Date.now() - resume.startedAt > RESUME_MAX_AGE_MS) return null;
    return resume as McpSignInResume;
  } catch {
    return null;
  }
}

// What this page load found; `undefined` until first asked.
let pageLoadResume: McpSignInResume | null | undefined;

/**
 * The same-tab fallback's marker, if this page load is the return from one (fresh, for this
 * tenant). The workspace asks on load to reopen the conversation the sign-in started from.
 * The marker is cleared from storage on first read, but the answer holds for the whole page
 * load — StrictMode runs the asking effect twice, and both runs must agree.
 */
export function takeMcpSignInResume(tenantId?: string): McpSignInResume | null {
  if (pageLoadResume === undefined) pageLoadResume = readResume();
  const resume = pageLoadResume;
  if (!resume) return null;
  if (tenantId && resume.tenantId && resume.tenantId !== tenantId) return null;
  return resume;
}

// The popup opens blank (it must open before the start call returns); say what's happening
// in the app's own colors until the provider's page replaces it.
function paintPlaceholder(popup: Window, serverName?: string): void {
  try {
    const doc = popup.document;
    if (!doc.body) return;
    const root = getComputedStyle(document.documentElement);
    const canvas = root.getPropertyValue("--ac-canvas").trim() || "#14171c";
    const muted = root.getPropertyValue("--ac-muted").trim() || "#a3aab4";
    doc.title = "Signing in…";
    doc.body.style.cssText =
      `margin:0;height:100vh;display:flex;align-items:center;justify-content:center;` +
      `background:${canvas};color:${muted};font:14px 'Source Sans 3','Segoe UI',system-ui,sans-serif`;
    doc.body.textContent = serverName ? `Opening ${serverName} sign-in…` : "Opening sign-in…";
  } catch {
    /* a sign-in window left open on the provider's page (cross-origin) — it's navigated next */
  }
}

export function useMcpSignIn({
  serverId,
  serverName,
  conversationId,
  tenantId,
  authoritative,
  returnView,
  locked = false,
}: UseMcpSignInOptions): McpSignIn {
  const [state, setState] = useState<McpSignInState>(IDLE);
  // The server's id for the sign-in under way, to ask how it ended.
  const [attemptId, setAttemptId] = useState<string | null>(null);
  // Bumped per sign-in attempt so a slow start call from an earlier click can't clobber a
  // newer one (or a result that already arrived).
  const attemptRef = useRef(0);
  const mountedRef = useRef(true);
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  // This hook's claim on the shared sign-in window; another flow starting takes it over.
  const [flow] = useState(() => Symbol("mcp-sign-in"));
  const busy = BUSY_PHASES.has(state.phase);
  useEffect(() => {
    if (!busy) return;
    const onClaim = () => {
      if (activeFlow === flow) return;
      attemptRef.current += 1; // its pending start must not steer the window any more
      setState(IDLE);
    };
    flowListeners.add(onClaim);
    return () => {
      flowListeners.delete(onClaim);
    };
  }, [busy, flow]);

  // A newer authoritative event supersedes the optimistic state — adjusted during render
  // (not in an effect) so a stale local phase never paints over the server's.
  const revision = authoritative?.revision;
  const [seenRevision, setSeenRevision] = useState(revision);
  if (revision !== seenRevision) {
    setSeenRevision(revision);
    if (state.phase !== "idle" && !(authoritative?.pending && BUSY_PHASES.has(state.phase))) {
      setState(IDLE);
    }
  }

  // The callback page's postMessage — trusted only from our own origin, for this server,
  // and only while this card has a sign-in under way.
  const listening = state.phase === "starting" || state.phase === "waiting";
  useEffect(() => {
    if (!listening) return;
    const onMessage = (event: MessageEvent) => {
      if (event.origin !== window.location.origin) return;
      if (!isMcpOAuthMessage(event.data) || event.data.server_id !== serverId) return;
      attemptRef.current += 1; // an in-flight start is moot now
      setState(
        event.data.status === "connected"
          ? { phase: "connected" }
          : { phase: "failed", error: failureCopy(event.data.error) },
      );
    };
    window.addEventListener("message", onMessage);
    return () => window.removeEventListener("message", onMessage);
  }, [listening, serverId]);

  // Ask the server how the sign-in went, for when no message arrives: a desktop app's system
  // browser, an installed web app's, or a provider that severed window.opener. Asks again at
  // once when the user comes back to this window.
  const polling = state.phase === "waiting" && attemptId !== null;
  useEffect(() => {
    if (!polling || attemptId === null) return;
    const attempt = attemptRef.current;
    const deadline = Date.now() + ATTEMPT_MAX_WAIT_MS;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let stopped = false;
    let inFlight = false;
    const check = async () => {
      if (stopped || inFlight) return;
      inFlight = true;
      let result: Awaited<ReturnType<typeof getMcpOAuthAttempt>> | undefined;
      try {
        result = await getMcpOAuthAttempt(attemptId, tenantId);
      } catch {
        result = undefined; // offline for a moment: ask again next time
      } finally {
        inFlight = false;
      }
      if (stopped || !mountedRef.current || attempt !== attemptRef.current) return;
      if (result === null || Date.now() > deadline) {
        setState(IDLE); // the server forgot it (expired): back to the button
        return;
      }
      if (result && result.status !== "pending") {
        attemptRef.current += 1;
        setState(
          result.status === "connected" ? { phase: "connected" } : { phase: "failed", error: failureCopy(result.error) },
        );
        return;
      }
      timer = setTimeout(() => void check(), ATTEMPT_POLL_MS);
    };
    const onFocus = () => {
      if (timer !== undefined) clearTimeout(timer);
      void check();
    };
    timer = setTimeout(() => void check(), ATTEMPT_POLL_MS);
    window.addEventListener("focus", onFocus);
    return () => {
      stopped = true;
      if (timer !== undefined) clearTimeout(timer);
      window.removeEventListener("focus", onFocus);
    };
  }, [polling, attemptId, tenantId]);

  // Same-tab fallback, then Back from the provider restores this page from the bfcache with
  // its JS state intact: drop the "taking you there" state (and the unused marker).
  const redirecting = state.phase === "redirecting";
  useEffect(() => {
    if (!redirecting) return;
    const onPageShow = (event: PageTransitionEvent) => {
      if (!event.persisted) return;
      clearResume();
      setState(IDLE);
    };
    window.addEventListener("pageshow", onPageShow);
    return () => window.removeEventListener("pageshow", onPageShow);
  }, [redirecting]);

  const lockedRef = useRef(locked);
  lockedRef.current = locked;
  const signIn = useCallback(() => {
    if (lockedRef.current) return; // the start call would be refused: not this viewer's sign-in
    const attempt = ++attemptRef.current;
    claimFlow(flow);
    setAttemptId(null);
    const current = () => mountedRef.current && attempt === attemptRef.current;

    if (signInOpensInSystemBrowser()) {
      // The desktop app opens any page outside Automailic in the system browser, so navigating
      // there leaves this window where it is. The result comes back from the server.
      setState({ phase: "starting" });
      void (async () => {
        try {
          const started = await startMcpOAuth(serverId, { conversationId, openedOutside: true }, tenantId);
          if (!current()) return;
          setAttemptId(started.attempt_id ?? null);
          setState({ phase: "waiting" });
          window.location.assign(started.authorization_url);
        } catch (err) {
          if (current()) setState({ phase: "failed", error: startErrorCopy(err) });
        }
      })();
      return;
    }

    // Open the window now, inside the click: blockers allow window.open only during the
    // user's gesture, and the start call below is async. Reuses an already-open sign-in
    // window (same name) rather than stacking another.
    let popup: Window | null = null;
    try {
      popup = window.open("", MCP_OAUTH_POPUP_NAME, MCP_OAUTH_POPUP_FEATURES);
    } catch {
      popup = null;
    }
    const blocked = !popup || popup.closed;
    if (popup && !blocked) paintPlaceholder(popup, serverName);
    setState({ phase: "starting" });

    void (async () => {
      let authorizationUrl: string;
      try {
        const started = await startMcpOAuth(serverId, { conversationId }, tenantId);
        authorizationUrl = started.authorization_url;
        if (attempt === attemptRef.current) setAttemptId(started.attempt_id ?? null);
      } catch (err) {
        if (attempt !== attemptRef.current) return; // a newer click owns the window now
        if (popup && !blocked && !popup.closed) popup.close();
        if (mountedRef.current) setState({ phase: "failed", error: startErrorCopy(err) });
        return;
      }
      if (attempt !== attemptRef.current) return;

      if (popup && !blocked) {
        if (popup.closed) {
          // Closed before the sign-in page arrived — the user backed out; nothing to report.
          if (current()) setState(IDLE);
          return;
        }
        popup.location.replace(authorizationUrl);
        popup.focus();
        if (current()) setState({ phase: "waiting" });
        return;
      }

      // Blocked: sign in in this tab instead, leaving a marker so the app reopens this
      // conversation when the callback sends the user back — unless the user has moved on
      // (card gone) while the start call ran; never pull the tab out from under them.
      if (!current()) return;
      stashResume({
        serverId,
        serverName,
        conversationId,
        tenantId,
        view: returnView,
        returnUrl: window.location.href,
        startedAt: Date.now(),
      });
      setState({ phase: "redirecting" });
      window.location.assign(authorizationUrl);
    })();
  }, [serverId, serverName, conversationId, tenantId, returnView, flow]);

  return { state, busy, signIn };
}

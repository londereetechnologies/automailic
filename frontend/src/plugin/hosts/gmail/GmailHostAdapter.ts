/**
 * GmailHostAdapter — implements HostAdapter for the Gmail Chrome side-panel extension.
 *
 * Driven by the content-script → service-worker → side-panel chrome.runtime message
 * bridge. OAuth is acquired via chrome.identity.getAuthToken and exchanged for a
 * backend session at /api/plugin/session.
 */

import type {
  HostAdapter,
  HostCapabilities,
  MessageRef,
  SessionToken,
} from "@/plugin/contract";

// ---------------------------------------------------------------------------
// Internal types for the chrome.runtime message protocol
// ---------------------------------------------------------------------------

export interface GmailContextMessage {
  type: "GMAIL_CONTEXT_CHANGE";
  messageId: string | null;
  threadId?: string | null;
}

// ---------------------------------------------------------------------------
// Storage key for the cached backend session token
// ---------------------------------------------------------------------------

const STORAGE_KEY_SESSION = "automailic_plugin_session";

interface StoredSession {
  token: string;
  expiresAt?: string;
}

// ---------------------------------------------------------------------------
// GmailHostAdapter
// ---------------------------------------------------------------------------

export class GmailHostAdapter implements HostAdapter {
  private _currentRef: MessageRef | null = null;
  private _changeListeners: Array<(ref: MessageRef | null) => void> = [];
  private _backendBaseUrl: string;
  private _runtimeListener:
    | ((msg: unknown, sender: chrome.runtime.MessageSender) => void)
    | null = null;

  constructor(backendBaseUrl: string) {
    this._backendBaseUrl = backendBaseUrl;
    this._attachRuntimeListener();
  }

  // -------------------------------------------------------------------------
  // HostAdapter: provider
  // -------------------------------------------------------------------------

  provider(): "google" {
    return "google";
  }

  // -------------------------------------------------------------------------
  // HostAdapter: capabilities
  // -------------------------------------------------------------------------

  capabilities(): HostCapabilities {
    return {
      canPin: false,
      canBadge: true,
      supportsCompose: false,
    };
  }

  // -------------------------------------------------------------------------
  // HostAdapter: theme
  // -------------------------------------------------------------------------

  hostTheme(): "light" | "dark" {
    // Detect Gmail's dark mode via the prefers-color-scheme media query.
    // Gmail respects the system preference when its own dark-mode is on.
    return window.matchMedia("(prefers-color-scheme: dark)").matches
      ? "dark"
      : "light";
  }

  // -------------------------------------------------------------------------
  // HostAdapter: current message / change listener
  // -------------------------------------------------------------------------

  currentMessage(): MessageRef | null {
    return this._currentRef;
  }

  onMessageChange(cb: (ref: MessageRef | null) => void): () => void {
    this._changeListeners.push(cb);
    return () => {
      this._changeListeners = this._changeListeners.filter((l) => l !== cb);
    };
  }

  // -------------------------------------------------------------------------
  // HostAdapter: backend session
  // -------------------------------------------------------------------------

  async acquireBackendSession(): Promise<SessionToken> {
    // 1. Check cache first.
    const cached = await this._loadCachedSession();
    if (cached) {
      return cached;
    }

    // 2. Obtain a Google OAuth token from the Chrome identity API.
    const externalToken = await this._getGoogleAuthToken();

    // 3. Exchange for a backend session.
    const sessionUrl = `${this._backendBaseUrl}/api/plugin/session`;
    const response = await fetch(sessionUrl, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        provider: "google",
        auth_method: "google_oauth",
        external_token: externalToken,
      }),
    });

    if (!response.ok) {
      const text = await response.text().catch(() => response.statusText);
      throw new Error(`[GmailHostAdapter] session exchange failed: ${text}`);
    }

    const data = (await response.json()) as { token: string; expires_at?: string };
    const session: SessionToken = {
      token: data.token,
      expiresAt: data.expires_at,
    };

    // 4. Cache and return.
    await this._storeCachedSession(session);
    return session;
  }

  // -------------------------------------------------------------------------
  // HostAdapter: revealMessage — best-effort only; Gmail DOM nav is unreliable
  // -------------------------------------------------------------------------

  // TODO: implement Gmail deep-link navigation once a stable DOM hook is found.
  // Gmail's SPA does not expose a public API for programmatic message reveal;
  // the best candidate is pushing a hash change (#inbox/<hex-id>), but it is
  // fragile across Gmail layout variants. Left as a no-op for now.
  revealMessage(_ref: MessageRef): void {
    // no-op — see TODO above
  }

  // -------------------------------------------------------------------------
  // Private helpers
  // -------------------------------------------------------------------------

  /** Wire up the chrome.runtime listener that receives context messages from
   *  the content script (relayed through the service worker or direct). */
  private _attachRuntimeListener(): void {
    if (typeof chrome === "undefined" || !chrome?.runtime?.onMessage) {
      return;
    }

    this._runtimeListener = (
      msg: unknown,
      _sender: chrome.runtime.MessageSender,
    ) => {
      if (!isGmailContextMessage(msg)) return;
      const ref: MessageRef | null =
        msg.messageId !== null
          ? {
              messageId: msg.messageId,
              threadId: msg.threadId ?? undefined,
            }
          : null;
      this._currentRef = ref;
      for (const cb of this._changeListeners) {
        cb(ref);
      }
    };

    chrome.runtime.onMessage.addListener(this._runtimeListener);
  }

  private async _getGoogleAuthToken(): Promise<string> {
    return new Promise<string>((resolve, reject) => {
      chrome.identity.getAuthToken({ interactive: true }, (result) => {
        const err = chrome.runtime.lastError;
        // @types/chrome >=0.0.300 returns GetAuthTokenResult ({ token }); older
        // versions return a bare string. Handle both defensively.
        const token = typeof result === "string" ? result : result?.token;
        if (err || !token) {
          reject(
            new Error(
              `[GmailHostAdapter] getAuthToken failed: ${err?.message ?? "no token"}`,
            ),
          );
        } else {
          resolve(token);
        }
      });
    });
  }

  private async _loadCachedSession(): Promise<SessionToken | null> {
    if (typeof chrome === "undefined" || !chrome?.storage?.local) {
      return null;
    }
    return new Promise<SessionToken | null>((resolve) => {
      chrome.storage.local.get([STORAGE_KEY_SESSION], (result) => {
        const stored = result[STORAGE_KEY_SESSION] as StoredSession | undefined;
        if (!stored?.token) {
          resolve(null);
          return;
        }
        // Treat as expired if expiresAt is in the past (with 60-second buffer).
        if (stored.expiresAt) {
          const exp = new Date(stored.expiresAt).getTime();
          if (Date.now() > exp - 60_000) {
            resolve(null);
            return;
          }
        }
        resolve({ token: stored.token, expiresAt: stored.expiresAt });
      });
    });
  }

  private async _storeCachedSession(session: SessionToken): Promise<void> {
    if (typeof chrome === "undefined" || !chrome?.storage?.local) {
      return;
    }
    const stored: StoredSession = {
      token: session.token,
      expiresAt: session.expiresAt,
    };
    return new Promise<void>((resolve) => {
      chrome.storage.local.set({ [STORAGE_KEY_SESSION]: stored }, resolve);
    });
  }
}

// ---------------------------------------------------------------------------
// Type guard
// ---------------------------------------------------------------------------

function isGmailContextMessage(msg: unknown): msg is GmailContextMessage {
  return (
    typeof msg === "object" &&
    msg !== null &&
    (msg as GmailContextMessage).type === "GMAIL_CONTEXT_CHANGE"
  );
}

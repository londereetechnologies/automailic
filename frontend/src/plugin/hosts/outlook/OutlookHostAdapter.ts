/**
 * OutlookHostAdapter — implements the HostAdapter contract for the Outlook
 * taskpane surface. Loaded only after Office.onReady has resolved, so all
 * Office.* globals are available when this module runs.
 *
 * Auth path (default): MSAL popup → POST /api/plugin/session
 * Auth path (optional): OfficeRuntime.auth.getAccessToken (Office SSO, opt-in
 *   via VITE_USE_OFFICE_SSO=true) — set behind a flag because it requires the
 *   <WebApplicationInfo> block in the manifest and matching Entra "Expose an API"
 *   configuration (see manifest.py and docs/outlook-add-in-deployment.md).
 */

import { PublicClientApplication, type AuthenticationResult } from "@azure/msal-browser";

import type { HostAdapter, HostCapabilities, MessageRef, SessionToken } from "@/plugin/contract";

// ---------------------------------------------------------------------------
// MSAL configuration — pulled from Vite env vars so that local / server / org
// deployments can supply their own client_id without rebuilding.
// ---------------------------------------------------------------------------

const MSAL_CLIENT_ID = import.meta.env.VITE_MSAL_CLIENT_ID as string | undefined;
const MSAL_AUTHORITY =
  (import.meta.env.VITE_MSAL_AUTHORITY as string | undefined) ??
  "https://login.microsoftonline.com/common";
const MSAL_SCOPES: string[] = (
  (import.meta.env.VITE_MSAL_SCOPES as string | undefined) ?? "openid profile email"
).split(/\s+/);

// Feature flag: opt in to Office SSO (requires matching manifest + Entra config).
const USE_OFFICE_SSO =
  (import.meta.env.VITE_USE_OFFICE_SSO as string | undefined) === "true";

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

/**
 * Build an MSAL PublicClientApplication for popup-based sign-in from the
 * Outlook taskpane. The redirect URI points at the same taskpane URL so the
 * popup can close and hand back the token.
 */
function buildPca(): PublicClientApplication {
  if (!MSAL_CLIENT_ID) {
    throw new Error(
      "[OutlookHostAdapter] VITE_MSAL_CLIENT_ID is not set. " +
        "Add it to your .env.local so the taskpane can acquire an MSAL token.",
    );
  }
  return new PublicClientApplication({
    auth: {
      clientId: MSAL_CLIENT_ID,
      authority: MSAL_AUTHORITY,
      // The popup redirect lands back on the taskpane itself — register this URI
      // under "Authentication → Single-page application" in your Entra app.
      redirectUri: window.location.href,
    },
    cache: { cacheLocation: "sessionStorage" },
  });
}

/** Extract a MessageRef from the currently selected Outlook item. */
function itemToRef(item: Office.MessageRead | Office.MessageCompose | null): MessageRef | null {
  if (!item) return null;

  // Office.MessageRead exposes internetMessageId; MessageCompose does not.
  // We fall back to itemId (the Exchange item GUID) when internetMessageId is
  // absent so we always return a non-empty messageId.
  const readItem = item as Office.MessageRead;
  const internetMessageId: string | undefined =
    typeof readItem.internetMessageId === "string" ? readItem.internetMessageId : undefined;

  const itemId = (item as { itemId?: string }).itemId;

  const messageId = internetMessageId ?? itemId ?? "";
  if (!messageId) return null;

  return {
    messageId,
    internetMessageId,
    // threadId and mailboxId are not directly available from the item API;
    // they can be enriched by the backend via /api/plugin/session context.
  };
}

// ---------------------------------------------------------------------------
// OutlookHostAdapter
// ---------------------------------------------------------------------------

export class OutlookHostAdapter implements HostAdapter {
  // Lazily initialised so the constructor is synchronous (Office.onReady is
  // already complete when we instantiate this, but PCA.initialize() is async).
  private _pca: PublicClientApplication | null = null;

  provider(): "microsoft" {
    return "microsoft";
  }

  // ---------------------------------------------------------------------------
  // Message tracking
  // ---------------------------------------------------------------------------

  currentMessage(): MessageRef | null {
    try {
      const item = Office.context.mailbox.item as Office.MessageRead | Office.MessageCompose | null;
      return itemToRef(item);
    } catch {
      // Office context may be unavailable in some environments during tests.
      return null;
    }
  }

  onMessageChange(cb: (ref: MessageRef | null) => void): () => void {
    const handler = () => {
      cb(this.currentMessage());
    };

    Office.context.mailbox.addHandlerAsync(
      Office.EventType.ItemChanged,
      handler,
      (result) => {
        if (result.status !== Office.AsyncResultStatus.Succeeded) {
          console.warn("[OutlookHostAdapter] addHandlerAsync failed:", result.error?.message);
        }
      },
    );

    return () => {
      Office.context.mailbox.removeHandlerAsync(
        Office.EventType.ItemChanged,
        () => {
          /* best-effort unsubscribe */
        },
      );
    };
  }

  // ---------------------------------------------------------------------------
  // Authentication
  // ---------------------------------------------------------------------------

  async acquireBackendSession(): Promise<SessionToken> {
    if (USE_OFFICE_SSO) {
      return this._acquireViaOfficeSso();
    }
    return this._acquireViaMsalPopup();
  }

  /** Primary path: MSAL popup → POST /api/plugin/session. */
  private async _acquireViaMsalPopup(): Promise<SessionToken> {
    if (!this._pca) {
      this._pca = buildPca();
      await this._pca.initialize();
      // Consume any pending redirect result (shouldn't happen in popup mode, but
      // handles edge cases on mobile Outlook where popups redirect instead).
      await this._pca.handleRedirectPromise();
    }

    let result: AuthenticationResult | null = null;

    // Try silent first (cached session).
    const accounts = this._pca.getAllAccounts();
    if (accounts.length > 0) {
      try {
        result = await this._pca.acquireTokenSilent({
          scopes: MSAL_SCOPES,
          account: accounts[0],
        });
      } catch {
        // Fall through to popup.
      }
    }

    if (!result) {
      result = await this._pca.acquireTokenPopup({ scopes: MSAL_SCOPES });
    }

    return this._exchangeForBackendSession(result.accessToken);
  }

  /**
   * Optional path: Office SSO (OfficeRuntime.auth.getAccessToken).
   * Requires VITE_USE_OFFICE_SSO=true and matching manifest/Entra config.
   */
  private async _acquireViaOfficeSso(): Promise<SessionToken> {
    // OfficeRuntime is available at runtime but not in @types/office-js <1.0.
    // We access it via a cast to avoid a hard type dependency on the runtime shape.
    const officeRuntime = (globalThis as unknown as { OfficeRuntime?: { auth?: { getAccessToken?: (opts?: object) => Promise<string> } } }).OfficeRuntime;
    if (!officeRuntime?.auth?.getAccessToken) {
      console.warn(
        "[OutlookHostAdapter] OfficeRuntime.auth.getAccessToken not available; " +
          "falling back to MSAL popup.",
      );
      return this._acquireViaMsalPopup();
    }

    try {
      const bootstrapToken = await officeRuntime.auth.getAccessToken({
        allowSignInPrompt: true,
        allowConsentPrompt: true,
        forMSGraphAccess: false,
      });
      return this._exchangeForBackendSession(bootstrapToken);
    } catch (err) {
      console.warn(
        "[OutlookHostAdapter] Office SSO failed; falling back to MSAL popup:",
        err,
      );
      return this._acquireViaMsalPopup();
    }
  }

  /** POST /api/plugin/session with the acquired external token; return the backend SessionToken. */
  private async _exchangeForBackendSession(externalToken: string): Promise<SessionToken> {
    const response = await fetch("/api/plugin/session", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        provider: "microsoft",
        auth_method: USE_OFFICE_SSO ? "office_sso" : "msal_popup",
        external_token: externalToken,
      }),
    });

    if (!response.ok) {
      const text = await response.text().catch(() => response.statusText);
      throw new Error(`[OutlookHostAdapter] /api/plugin/session failed (${response.status}): ${text}`);
    }

    const data = (await response.json()) as { token?: string; expires_at?: string };
    if (!data.token) {
      throw new Error("[OutlookHostAdapter] /api/plugin/session response missing 'token' field");
    }

    return { token: data.token, expiresAt: data.expires_at };
  }

  // ---------------------------------------------------------------------------
  // Reveal
  // ---------------------------------------------------------------------------

  revealMessage(ref: MessageRef): void {
    // TODO: Office.context.mailbox does not expose a direct "select message by
    // internetMessageId" API. A best-effort approach would use EWS/Graph to look
    // up the item ID and then displayMessageForm, but that requires extra
    // permissions and async work. For now this is a no-op; the caller can check
    // capabilities().canPin to understand pinning, and the panel stays open.
    console.debug("[OutlookHostAdapter] revealMessage no-op for ref:", ref.messageId);
  }

  // ---------------------------------------------------------------------------
  // Theme & capabilities
  // ---------------------------------------------------------------------------

  hostTheme(): "light" | "dark" {
    // Office.context.officeTheme is available in some clients; fall back to light.
    try {
      const theme = Office.context.officeTheme;
      // bodyBackgroundColor darkness heuristic: if luminance < 0.4 → dark.
      if (theme?.bodyBackgroundColor) {
        const hex = theme.bodyBackgroundColor.replace("#", "");
        const r = parseInt(hex.slice(0, 2), 16) / 255;
        const g = parseInt(hex.slice(2, 4), 16) / 255;
        const b = parseInt(hex.slice(4, 6), 16) / 255;
        const luminance = 0.2126 * r + 0.7152 * g + 0.0722 * b;
        return luminance < 0.4 ? "dark" : "light";
      }
    } catch {
      /* ignore — not all hosts expose officeTheme */
    }
    return "light";
  }

  capabilities(): HostCapabilities {
    return {
      canPin: true,       // Outlook supports <SupportsPinning>true</SupportsPinning>
      canBadge: false,    // Office add-in ribbon buttons don't support badge counts
      supportsCompose: true, // MessageComposeCommandSurface included in manifest
    };
  }
}

/**
 * service-worker.ts — Chrome MV3 background service worker for the Automailic
 * Gmail extension.
 *
 * Responsibilities:
 *  1. Open the side panel when the extension action icon is clicked.
 *  2. Relay GMAIL_CONTEXT_CHANGE messages from the content script to the side panel.
 *  3. Poll /api/plugin/badge for the current badge count and update the action badge.
 */

// ---------------------------------------------------------------------------
// Constants
// ---------------------------------------------------------------------------

/** How often to poll the badge endpoint (ms). */
const BADGE_POLL_INTERVAL_MS = 30_000;

/** Backend base URL — injected at build time; falls back to a localhost default. */
const BACKEND_URL: string =
  (typeof __BACKEND_URL__ !== "undefined" ? __BACKEND_URL__ : "http://localhost:8000") as string;

const STORAGE_KEY_SESSION = "automailic_plugin_session";

// ---------------------------------------------------------------------------
// Side panel: open on action click
// ---------------------------------------------------------------------------

chrome.action.onClicked.addListener((tab) => {
  if (tab.id !== undefined) {
    chrome.sidePanel.open({ tabId: tab.id }).catch(console.error);
  }
});

// ---------------------------------------------------------------------------
// Message relay: content script → side panel
// ---------------------------------------------------------------------------

chrome.runtime.onMessage.addListener((msg, sender, _sendResponse) => {
  if (
    typeof msg !== "object" ||
    msg === null ||
    (msg as { type?: string }).type !== "GMAIL_CONTEXT_CHANGE"
  ) {
    return;
  }

  // Forward to all extension views (the side panel listens there).
  chrome.runtime.sendMessage(msg).catch(() => {
    // Side panel may not be open yet — ignore.
  });

  // Also relay to the specific tab's side panel if we have a tab id.
  if (sender.tab?.id !== undefined) {
    chrome.tabs
      .sendMessage(sender.tab.id, msg)
      .catch(() => {/* tab may not have the side panel loaded */});
  }
});

// ---------------------------------------------------------------------------
// Badge polling
// ---------------------------------------------------------------------------

async function refreshBadge(): Promise<void> {
  // Retrieve cached session token.
  const stored = await chrome.storage.local.get([STORAGE_KEY_SESSION]);
  const session = stored[STORAGE_KEY_SESSION] as
    | { token: string; expiresAt?: string }
    | undefined;

  if (!session?.token) {
    // Not authenticated yet — clear badge.
    await chrome.action.setBadgeText({ text: "" });
    return;
  }

  try {
    const resp = await fetch(`${BACKEND_URL}/api/plugin/badge`, {
      headers: {
        "X-Plugin-Session": session.token,
      },
    });

    if (!resp.ok) {
      await chrome.action.setBadgeText({ text: "" });
      return;
    }

    const data = (await resp.json()) as { count?: number };
    const count = data.count ?? 0;

    await chrome.action.setBadgeBackgroundColor({ color: "#4F46E5" });
    await chrome.action.setBadgeText({ text: count > 0 ? String(count) : "" });
  } catch {
    // Network error — silently clear badge.
    await chrome.action.setBadgeText({ text: "" });
  }
}

// Run badge refresh on install / startup.
chrome.runtime.onInstalled.addListener(() => {
  refreshBadge().catch(console.error);
});

chrome.runtime.onStartup.addListener(() => {
  refreshBadge().catch(console.error);
});

// Set up a recurring alarm for badge polling (alarms survive service worker sleep).
chrome.alarms.create("badge-poll", { periodInMinutes: BADGE_POLL_INTERVAL_MS / 60_000 });

chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === "badge-poll") {
    refreshBadge().catch(console.error);
  }
});

// ---------------------------------------------------------------------------
// TypeScript declaration for the injected build constant
// ---------------------------------------------------------------------------

declare const __BACKEND_URL__: string | undefined;

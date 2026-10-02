/**
 * content.ts — Gmail content script (Manifest V3).
 *
 * Observes Gmail SPA navigation and extracts the current message id from the
 * URL hash and/or DOM, then relays a GmailContextMessage to the side panel
 * via chrome.runtime messaging.
 *
 * Gmail is a single-page application. It updates the URL hash fragment for each
 * message/conversation view without a full page load, so we use a MutationObserver
 * on the document body as a coarse trigger and a popstate/hashchange listener for
 * the fine-grained URL events.
 */

interface GmailContextMessage {
  type: "GMAIL_CONTEXT_CHANGE";
  messageId: string | null;
  threadId: string | null;
}

// ---------------------------------------------------------------------------
// Extraction helpers
// ---------------------------------------------------------------------------

/**
 * Try to pull the Gmail message/thread hex id from the current URL hash.
 *
 * Gmail uses URL patterns like:
 *   https://mail.google.com/mail/u/0/#inbox/18a1b2c3d4e5f6
 *   https://mail.google.com/mail/u/0/#all/FMfcgzGxTgplMmkTbPHRhGqTcVJmKhZN  (long IDs)
 *   https://mail.google.com/mail/u/0/#label/Work/18a1b2c3d4e5f6
 *
 * The hex id following the last "/" in the hash is the thread/message id.
 */
function extractIdFromHash(): { messageId: string | null; threadId: string | null } {
  const hash = window.location.hash; // e.g. "#inbox/18a1b2c3d4e5f6"
  if (!hash) return { messageId: null, threadId: null };

  // Strip the leading '#'
  const fragment = hash.slice(1);
  const parts = fragment.split("/");
  const last = parts[parts.length - 1];

  // Gmail thread/message hex ids are 16 hex chars; long conversation ids are 64 chars.
  // Accept both.
  if (last && /^[0-9a-fA-F]{16,}$/.test(last)) {
    return { messageId: last, threadId: last };
  }

  return { messageId: null, threadId: null };
}

/**
 * Fallback: scan the DOM for the first Gmail message data-legacy-message-id attribute.
 * Gmail renders e-mails with data-legacy-message-id (16-char hex) on the message
 * body container in the expanded thread view.
 */
function extractIdFromDom(): { messageId: string | null; threadId: string | null } {
  const el = document.querySelector<HTMLElement>("[data-legacy-message-id]");
  if (el) {
    const id = el.getAttribute("data-legacy-message-id");
    if (id) return { messageId: id, threadId: id };
  }

  // Alternative attribute used in some Gmail builds.
  const el2 = document.querySelector<HTMLElement>("[data-message-id]");
  if (el2) {
    const id = el2.getAttribute("data-message-id");
    if (id) return { messageId: id, threadId: id };
  }

  return { messageId: null, threadId: null };
}

// ---------------------------------------------------------------------------
// State + dispatch
// ---------------------------------------------------------------------------

let _lastMessageId: string | null = null;

function detectAndRelay(): void {
  const fromHash = extractIdFromHash();
  const resolved =
    fromHash.messageId !== null ? fromHash : extractIdFromDom();

  if (resolved.messageId === _lastMessageId) {
    // No change — skip the relay to avoid noisy redundant messages.
    return;
  }

  _lastMessageId = resolved.messageId;

  const msg: GmailContextMessage = {
    type: "GMAIL_CONTEXT_CHANGE",
    messageId: resolved.messageId,
    threadId: resolved.threadId,
  };

  chrome.runtime.sendMessage(msg).catch(() => {
    // The side panel may not yet be open — ignore the "receiving end does not
    // exist" error that Chrome surfaces in this case.
  });
}

// ---------------------------------------------------------------------------
// Navigation listeners
// ---------------------------------------------------------------------------

// Hash / history-based navigation (Gmail uses both pushState and hash changes).
window.addEventListener("hashchange", detectAndRelay);
window.addEventListener("popstate", detectAndRelay);

// MutationObserver as a coarse catch-all for SPA view switches that do not
// trigger hash/history events (e.g., marking as read, thread collapse/expand).
const _observer = new MutationObserver(() => {
  detectAndRelay();
});

_observer.observe(document.body, {
  childList: true,
  subtree: true,
  // Attribute changes can be very noisy; skip them to keep the observer cheap.
  attributes: false,
  characterData: false,
});

// Initial detection on script load.
detectAndRelay();

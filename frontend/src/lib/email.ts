import { useEffect, useState, type RefObject } from "react";

// Sandbox capabilities granted to every iframe that renders an inbound email body. The card
// preview, the full-message modal, and the search-result reveal MUST share this exact posture
// — a link or behavior that differs between them, with no visual cue, is just confusing.
//
// `allow-popups` (+ escape-sandbox) lets a clicked link open the real site in a fresh,
// un-sandboxed tab. `allow-scripts` lets exactly one trusted, CSP-nonce'd shim run — the
// auto-resize script injected by html_email.build_display_document — so the frame can report
// its rendered height and be sized to fit. Critically there is NO `allow-same-origin`: the
// frame runs in an opaque origin, so even that shim cannot touch the app DOM, cookies, or
// storage. The body is sanitized + CSP-wrapped server-side (the email's own scripts are
// stripped and `script-src` is a per-render nonce), and external links are rewritten to
// `target="_blank" rel="noopener noreferrer"`. Never add `allow-same-origin` here.
export const EMAIL_BODY_SANDBOX = "allow-scripts allow-popups allow-popups-to-escape-sandbox";

// Natural-height message posted by the in-frame resize shim.
interface EmailFrameHeightMessage {
  source: "automailic-email-frame";
  height: number;
}

function isHeightMessage(data: unknown): data is EmailFrameHeightMessage {
  return (
    typeof data === "object" &&
    data !== null &&
    (data as { source?: unknown }).source === "automailic-email-frame" &&
    typeof (data as { height?: unknown }).height === "number"
  );
}

// Listen for the rendered content height the in-frame shim (build_display_document) posts out,
// for this specific iframe. Returns the height in the iframe's own CSS px, or null before the
// first measurement. Messages are validated against the iframe's own contentWindow, so other
// postMessage traffic (or another email frame on the page) cannot feed it.
export function useEmailFrameHeight(ref: RefObject<HTMLIFrameElement | null>): number | null {
  const [height, setHeight] = useState<number | null>(null);
  useEffect(() => {
    function onMessage(event: MessageEvent) {
      const el = ref.current;
      if (!el || event.source !== el.contentWindow) return;
      if (isHeightMessage(event.data)) {
        setHeight(event.data.height > 0 ? event.data.height : null);
      }
    }
    window.addEventListener("message", onMessage);
    return () => window.removeEventListener("message", onMessage);
  }, [ref]);
  return height;
}

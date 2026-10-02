/**
 * WidgetSlot — host side of the widget-plugin contract (T03.W1).
 *
 * Renders a widget plugin inside a sandboxed iframe and brokers the postMessage
 * channel. Security posture:
 *   - sandbox="allow-scripts" only — NO allow-same-origin, so the widget runs in
 *     an opaque origin and cannot read host cookies/storage/DOM.
 *   - Inbound messages are accepted ONLY from this iframe's contentWindow. For
 *     remote (entryUrl) widgets we additionally pin event.origin to the entry's
 *     origin; srcDoc widgets post from origin "null", validated by source window.
 *   - `widget:call` is honored ONLY for capabilities in the manifest grant set;
 *     anything else is rejected with an error response. The host's call handler
 *     is where those calls hit the real (gated) backend.
 */
import { useEffect, useRef, useState } from "react";

import {
  type HostToWidgetMessage,
  type WidgetCallHandler,
  type WidgetDescriptor,
  isWidgetToHostMessage,
} from "./contract";

export interface WidgetSlotProps {
  descriptor: WidgetDescriptor;
  theme?: "light" | "dark";
  /** Context pushed to the widget; re-sent whenever it changes. */
  context?: Record<string, unknown>;
  /** Handles capability-scoped calls from the widget (defaults to reject-all). */
  onCall?: WidgetCallHandler;
  className?: string;
}

const rejectAll: WidgetCallHandler = async (capability) => {
  throw new Error(`capability not granted: ${capability}`);
};

export function WidgetSlot({
  descriptor,
  theme = "light",
  context,
  onCall = rejectAll,
  className,
}: WidgetSlotProps) {
  const iframeRef = useRef<HTMLIFrameElement | null>(null);
  const { manifest, props } = descriptor;
  const [height, setHeight] = useState(manifest.initialHeight ?? 120);

  // Pin the expected origin for remote widgets; srcDoc widgets post from "null".
  const expectedOrigin = manifest.entryUrl ? new URL(manifest.entryUrl).origin : null;

  useEffect(() => {
    function post(message: HostToWidgetMessage) {
      iframeRef.current?.contentWindow?.postMessage(message, "*");
    }

    async function handle(event: MessageEvent) {
      if (event.source !== iframeRef.current?.contentWindow) return; // not our widget
      if (expectedOrigin !== null && event.origin !== expectedOrigin) return;
      const message = event.data;
      if (!isWidgetToHostMessage(message)) return;

      switch (message.type) {
        case "widget:ready":
          post({
            type: "widget:init",
            widgetId: manifest.id,
            props: props ?? {},
            capabilities: manifest.capabilities,
            theme,
          });
          if (context) post({ type: "widget:context", context });
          break;
        case "widget:resize":
          // Clamp so a hostile widget can't grow without bound.
          setHeight(Math.max(40, Math.min(2000, message.height)));
          break;
        case "widget:call": {
          if (!manifest.capabilities.includes(message.capability)) {
            post({
              type: "widget:response",
              requestId: message.requestId,
              ok: false,
              error: `capability not granted: ${message.capability}`,
            });
            return;
          }
          try {
            const data = await onCall(message.capability, message.method, message.params ?? {});
            post({ type: "widget:response", requestId: message.requestId, ok: true, data });
          } catch (err) {
            post({
              type: "widget:response",
              requestId: message.requestId,
              ok: false,
              error: err instanceof Error ? err.message : String(err),
            });
          }
          break;
        }
        case "widget:event":
          // Fire-and-forget; surfaced for host telemetry. No-op in the PoC.
          break;
      }
    }

    window.addEventListener("message", handle);
    return () => window.removeEventListener("message", handle);
  }, [manifest, props, theme, context, onCall, expectedOrigin]);

  // Re-push context to an already-initialized widget when it changes.
  useEffect(() => {
    if (context) {
      iframeRef.current?.contentWindow?.postMessage(
        { type: "widget:context", context } satisfies HostToWidgetMessage,
        "*",
      );
    }
  }, [context]);

  return (
    <iframe
      ref={iframeRef}
      title={manifest.name}
      sandbox="allow-scripts"
      src={manifest.entryUrl}
      srcDoc={manifest.entryUrl ? undefined : manifest.srcDoc}
      className={className}
      style={{ width: "100%", height, border: "0", display: "block" }}
    />
  );
}

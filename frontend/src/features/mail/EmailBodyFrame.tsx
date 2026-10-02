import { useLayoutEffect, useRef, useState } from "react";
import type { CSSProperties } from "react";

import { EMAIL_BODY_SANDBOX, useEmailFrameHeight } from "@/lib/email";

// Emails are authored to a fixed design canvas; we scale wide messages down to fit the
// container rather than scroll horizontally, and never upscale.
const CANONICAL_EMAIL_WIDTH = 640;

// The single surface for rendering an inbound email body. Used by the card preview, the
// full-message modal, and the search-result reveal so they share one security posture and one
// sizing behavior. The body (already sanitized + CSP-wrapped server-side) renders in a
// locked-down iframe; its in-frame shim reports the rendered height so the frame is sized to
// fit — short messages shrink instead of sitting in a fixed box.
//
// The iframe itself NEVER scrolls (no nested scrollbar). Sizing follows the content:
//   - With `maxHeight` + `expandable` (the inline widget): a tall message is cut off at the
//     clamp with a fade and a "Show full message" toggle that expands it to full height in
//     place — the surrounding page scrolls, never the frame.
//   - With no `maxHeight` (the modal): the frame grows to the whole message and the modal body
//     scrolls. One scroller, no nested one.
export function EmailBodyFrame({
  html,
  maxHeight,
  fallbackHeight = 240,
  fade = false,
  expandable = false,
  className = "",
}: {
  html: string;
  maxHeight?: number;
  fallbackHeight?: number;
  fade?: boolean;
  expandable?: boolean;
  className?: string;
}) {
  const containerRef = useRef<HTMLDivElement>(null);
  const iframeRef = useRef<HTMLIFrameElement>(null);
  const [width, setWidth] = useState(0);
  const [expanded, setExpanded] = useState(false);
  const naturalHeight = useEmailFrameHeight(iframeRef);

  useLayoutEffect(() => {
    const el = containerRef.current;
    if (!el) return;
    const update = () => setWidth(el.clientWidth);
    update();
    const observer = new ResizeObserver(update);
    observer.observe(el);
    return () => observer.disconnect();
  }, []);

  const scale = width > 0 ? Math.min(1, width / CANONICAL_EMAIL_WIDTH) : 1;
  // Displayed height = the content's natural height scaled to our width; until the shim
  // reports it, fall back to a sensible placeholder to avoid a collapsed-frame flash.
  const displayed = naturalHeight != null ? naturalHeight * scale : fallbackHeight;
  // The message is taller than the clamp — so it's cut off when collapsed, and worth a toggle.
  const exceeds = maxHeight != null && naturalHeight != null && displayed > maxHeight;
  const effectiveMax = expanded ? undefined : maxHeight;
  const clamped = effectiveMax != null && displayed > effectiveMax;
  const boxHeight = clamped ? effectiveMax : displayed;

  // The iframe lays out at width/scale (so a downscaled frame still fills the container) and
  // is sized to the content's own height; the transform scales the whole thing to fit.
  const iframeStyle: CSSProperties = {
    width: width > 0 ? width / scale : "100%",
    height: naturalHeight ?? boxHeight / scale,
    transform: `scale(${scale})`,
  };

  return (
    <div>
      <div
        ref={containerRef}
        className={`relative overflow-hidden bg-white transition-[height] duration-150 ${className}`}
        style={{ height: boxHeight }}
      >
        <iframe
          ref={iframeRef}
          title="Message body"
          sandbox={EMAIL_BODY_SANDBOX}
          scrolling="no"
          className="origin-top-left bg-white"
          style={iframeStyle}
          srcDoc={html}
        />
        {/* When the message is cut off, fade the clipped edge. pointer-events-none so a link
            under it still clicks. */}
        {fade && clamped ? (
          <div className="pointer-events-none absolute inset-x-0 bottom-0 h-12 bg-gradient-to-t from-white to-transparent" />
        ) : null}
      </div>
      {/* Inline expand/collapse — grows the frame to full height in place (the page scrolls,
          never the frame), so there is no nested scrollbar. */}
      {expandable && (exceeds || expanded) ? (
        <button
          type="button"
          onClick={() => setExpanded((v) => !v)}
          className="mt-1.5 text-xs font-medium text-[var(--ac-accent)] hover:underline"
        >
          {expanded ? "Show less ▲" : "Show more ▼"}
        </button>
      ) : null}
    </div>
  );
}

import { useEffect, type ReactNode } from "react";

import { useHistoryBackClose } from "@/lib/useHistoryBackClose";


// The full-screen mobile drafting surface (T07.F3): a reply/forward editor pushed over
// the conversation with a Back affordance, so composing isn't cramped inline. Desktop
// keeps the inline editor; this is only mounted on mobile. The body of the hosted
// DraftEditor (variant="surface") is the surface's single scroller — Back returns to the
// conversation without discarding (the draft persists via autosave).
export function DraftSurface({
  title,
  onClose,
  children,
}: {
  title: string;
  onClose: () => void;
  children: ReactNode;
}) {
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [onClose]);
  // Device Back returns to the conversation rather than leaving the app.
  useHistoryBackClose(true, onClose);

  return (
    <div className="ac-overlay-enter ac-draft-card fixed inset-0 z-50 flex flex-col bg-white">
      <div className="flex items-center gap-2 border-b border-stone-200 px-3 py-2.5">
        <button
          type="button"
          onClick={onClose}
          aria-label="Back to conversation"
          className="-ml-1 flex shrink-0 items-center gap-1 rounded-md px-2 py-1 text-sm font-medium text-[var(--ac-accent)] hover:bg-[var(--ac-accent-soft)]"
        >
          ‹ Back
        </button>
        <p className="min-w-0 flex-1 truncate text-sm font-semibold text-stone-900">{title}</p>
      </div>
      <div className="flex min-h-0 flex-1 flex-col">{children}</div>
    </div>
  );
}

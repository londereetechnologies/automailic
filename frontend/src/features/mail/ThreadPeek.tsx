export type PeekDirection = "prev" | "next";


// A collapsed neighbor-thread sliver pinned to a pane edge in the thread-takeover view.
// It is a *navigation affordance, not a scroll context*: tapping it returns to the
// message list (the thread zone collapses and the top/bottom peeks converge — the inverse
// of a row expanding to fill the pane). It does NOT open the named neighbor; that happens
// only by clicking a row once back in the list. At the ends of the list it reads "Back to
// list" instead of naming a neighbor. See docs/mail-ui.md (thread view-model) + T07.F1.
export function ThreadPeek({
  direction,
  sender,
  subject,
  onReturn,
}: {
  direction: PeekDirection;
  sender?: string | null;
  subject?: string | null;
  onReturn: () => void;
}) {
  const atEnd = !sender && !subject;
  const label = atEnd ? "Back to list" : [sender, subject].filter(Boolean).join(" — ");
  return (
    <button
      type="button"
      onClick={onReturn}
      aria-label={atEnd ? "Back to list" : `Back to list (${direction === "prev" ? "previous" : "next"}: ${label})`}
      className={`peek flex min-h-11 w-full shrink-0 items-center gap-2 px-4 py-2 text-left transition hover:bg-stone-50 md:min-h-0 ${
        direction === "prev" ? "border-b border-stone-100" : "border-t border-stone-100"
      }`}
    >
      <span className="text-stone-400" aria-hidden="true">
        {direction === "prev" ? "↑" : "↓"}
      </span>
      <span className="min-w-0 flex-1 truncate text-xs text-stone-500">{label}</span>
      <span className="shrink-0 text-[10px] text-stone-300">back to list</span>
    </button>
  );
}

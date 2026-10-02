// The send / stop affordance shared by the chat, thread, and search composers. When
// the agent is working and an `onStop` handler is supplied, the square becomes a live
// cancel button (T07.A2); without one it stays a non-interactive busy indicator.
export function ComposerButton({
  working,
  canSend,
  onSend,
  onStop,
}: {
  working: boolean;
  canSend: boolean;
  onSend: () => void;
  onStop?: () => void;
}) {
  // Stop (or the busy indicator) shows only while the agent works AND nothing is typed.
  // The moment the user types, the send arrow takes over — the parent queues that
  // message to post the instant the current turn finishes (type-ahead).
  if (working && !canSend) {
    if (onStop) {
      return (
        <button
          type="button"
          onClick={onStop}
          aria-label="Stop the agent"
          title="Stop the agent"
          className="flex h-9 w-9 items-center justify-center rounded-full bg-stone-200 text-stone-600 transition hover:bg-red-100 hover:text-red-600"
        >
          <svg width="14" height="14" viewBox="0 0 14 14" aria-hidden="true">
            <rect x="3" y="3" width="8" height="8" rx="1.5" fill="currentColor" />
          </svg>
        </button>
      );
    }
    return (
      <div
        className="flex h-9 w-9 items-center justify-center rounded-full bg-stone-200 text-stone-500"
        title="Agent is working…"
        aria-label="Agent is working"
      >
        <svg width="14" height="14" viewBox="0 0 14 14" aria-hidden="true">
          <rect x="3" y="3" width="8" height="8" rx="1.5" fill="currentColor" />
        </svg>
      </div>
    );
  }
  return (
    <button
      type="button"
      onClick={onSend}
      disabled={!canSend}
      aria-label="Send message"
      className="flex h-9 w-9 items-center justify-center rounded-full transition disabled:cursor-default disabled:bg-stone-100 disabled:text-stone-300"
      style={canSend ? { background: "var(--ac-accent)", color: "var(--ac-accent-contrast)" } : undefined}
    >
      <svg width="16" height="16" viewBox="0 0 16 16" aria-hidden="true">
        <path
          d="M8 13V3M8 3l-4 4M8 3l4 4"
          fill="none"
          stroke="currentColor"
          strokeWidth="1.8"
          strokeLinecap="round"
          strokeLinejoin="round"
        />
      </svg>
    </button>
  );
}

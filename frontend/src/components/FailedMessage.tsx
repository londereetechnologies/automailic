// A chat message whose send failed (Vitals). Mirrors the user bubble but with a red
// edge and recovery actions — the message is never silently dropped; the user can
// retry (reuses the idempotency key) or dismiss it.
export function FailedMessage({
  text,
  onRetry,
  onDismiss,
}: {
  text: string;
  onRetry: () => void;
  onDismiss: () => void;
}) {
  return (
    <div className="flex flex-col items-end gap-1">
      <div
        className="max-w-[85%] rounded-2xl border border-red-300 px-4 py-2.5 text-sm"
        style={{ background: "var(--ac-user-bubble)", color: "var(--ac-user-bubble-text)" }}
      >
        <p className="whitespace-pre-wrap">{text}</p>
      </div>
      <div className="flex items-center gap-2 px-1 text-[11px] text-red-600">
        <span>Couldn’t send.</span>
        <button type="button" onClick={onRetry} className="font-semibold underline-offset-2 hover:underline">
          Retry
        </button>
        <button type="button" onClick={onDismiss} className="text-stone-400 underline-offset-2 hover:underline">
          Dismiss
        </button>
      </div>
    </div>
  );
}

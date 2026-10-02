// Fallback Microsoft sign-in prompt. Sign-in auto-launches for a delegated mailbox;
// this only appears if that attempt didn't connect (e.g. the user cancelled), giving
// them a manual retry. The parent decides when to render it.
export function SsoRetryBanner({ error, onRetry }: { error?: string | null; onRetry: () => void }) {
  return (
    <div className="pointer-events-auto flex w-full max-w-[75ch] items-center justify-between gap-3 rounded-2xl border border-stone-300 bg-white p-3 shadow-md">
      <div>
        <p className="text-sm font-semibold text-stone-800">Microsoft sign-in needed</p>
        <p className="mt-0.5 text-xs text-stone-500">
          We couldn't complete the Microsoft sign-in for this mailbox.
          {error ? ` ${error}` : ""}
        </p>
      </div>
      <button
        type="button"
        onClick={onRetry}
        className="shrink-0 rounded-lg px-3 py-2 text-sm font-semibold"
        style={{ background: "var(--ac-accent)", color: "var(--ac-accent-contrast)" }}
      >
        Retry sign-in
      </button>
    </div>
  );
}

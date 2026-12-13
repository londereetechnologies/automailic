import { cn } from "@/lib/cn";
import type { Toast } from "@/lib/useToasts";

// Toasts — the viewport for transient notices (Vitals). Bottom-right, stacked, each
// auto-dismissing; rises in via the shared overlay-enter animation.
export function Toasts({ toasts, onDismiss }: { toasts: Toast[]; onDismiss: (id: number) => void }) {
  if (!toasts.length) return null;
  return (
    <div
      className="pointer-events-none fixed bottom-4 right-4 z-50 flex flex-col items-end gap-2"
      aria-live="polite"
    >
      {toasts.map((t) => (
        <div
          key={t.id}
          className={cn(
            "ac-overlay-enter pointer-events-auto flex items-center gap-2 rounded-lg border px-3 py-2 text-xs shadow-lg",
            t.tone === "error"
              ? "border-red-200 bg-red-50 text-red-700"
              : "border-stone-200 bg-white text-stone-700",
          )}
        >
          <span>{t.message}</span>
          {t.action ? (
            <button
              type="button"
              onClick={() => {
                onDismiss(t.id);
                t.action?.onClick();
              }}
              className="rounded px-1.5 py-0.5 font-semibold text-[var(--ac-accent)] hover:bg-[var(--ac-accent-soft)]"
            >
              {t.action.label}
            </button>
          ) : null}
          <button
            type="button"
            onClick={() => onDismiss(t.id)}
            aria-label="Dismiss"
            className="ml-1 text-stone-400 hover:text-stone-600"
          >
            ×
          </button>
        </div>
      ))}
    </div>
  );
}

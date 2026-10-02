import { StatusBeacon } from "@/components/StatusBeacon";
import type { StreamHealth } from "@/lib/vitals";

// StreamHealthBanner — the browser's stream-health surface (Vitals). Slim strip that
// renders ONLY when the live event stream is degraded; the healthy path shows nothing.
// `reconnecting` is a calm amber auto-recovery; `offline` is a louder red with a manual
// retry. Mirrors what the plugin's connection dot conveys, reading the same StreamHealth.
export function StreamHealthBanner({
  health,
  onRetry,
}: {
  health: StreamHealth;
  onRetry: () => void;
}) {
  if (health === "live" || health === "connecting") return null;

  const offline = health === "offline";

  return (
    <div
      role="status"
      aria-live="polite"
      className={
        "flex items-center gap-2 px-4 py-1.5 text-[11px] " +
        (offline ? "bg-red-50 text-red-700" : "bg-amber-50 text-amber-800")
      }
    >
      <StatusBeacon
        state="offline"
        label={offline ? "Live updates disconnected. Retrying…" : "Reconnecting to live updates…"}
      />
      {offline ? (
        <button
          type="button"
          onClick={onRetry}
          className="ml-auto rounded px-2 py-0.5 font-semibold text-red-700 underline-offset-2 hover:underline"
        >
          Retry now
        </button>
      ) : null}
    </div>
  );
}

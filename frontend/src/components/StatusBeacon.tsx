import { cn } from "@/lib/cn";
import { stateColorVar, type ActivityKind, type ActivityState } from "@/lib/vitals";

// StatusBeacon — the one ambient feedback primitive (see Vitals design language). A
// small state glyph + optional label, used in the conversation header, the plugin
// state strip, and (compact) anywhere a single status needs to read at a glance.
//
// Motion is a vital sign: `active`/`loading` breathe, `stalled` breathes slow + amber,
// `stuck` freezes into an actionable triangle, `failed`/`offline` go static. Every
// state pairs its motion with color + an aria-label so it survives reduced-motion and
// screen readers.

const DEFAULT_LABELS: Record<ActivityState, string> = {
  idle: "Idle",
  loading: "Loading…",
  active: "Working",
  stalled: "Still working…",
  stuck: "Not responding",
  failed: "Failed",
  offline: "Reconnecting…",
  done: "Done",
};

export function StatusBeacon({
  state,
  kind = "agent",
  label,
  showLabel = true,
  onStop,
  className = "",
}: {
  state: ActivityState;
  kind?: ActivityKind;
  // Override the default per-state label. Pass "" with showLabel to render glyph-only.
  label?: string;
  showLabel?: boolean;
  // When `stuck`, renders a Stop affordance beside the glyph (cancels the run).
  onStop?: () => void;
  className?: string;
}) {
  const text = label ?? DEFAULT_LABELS[state];
  const color = stateColorVar(state, kind);

  return (
    <span
      className={cn("inline-flex items-center gap-1.5 text-[11px] font-medium", className)}
      role="status"
      aria-label={text}
    >
      <Glyph state={state} color={color} />
      {showLabel && text ? (
        <span style={state === "stalled" || state === "stuck" ? { color } : undefined}>{text}</span>
      ) : null}
      {state === "stuck" && onStop ? (
        <button
          type="button"
          onClick={onStop}
          className="ml-1 rounded px-1.5 py-0.5 text-[10px] font-semibold text-stone-600 underline-offset-2 hover:underline"
        >
          Stop
        </button>
      ) : null}
    </span>
  );
}

function Glyph({ state, color }: { state: ActivityState; color: string }) {
  const box = "relative inline-flex h-2.5 w-2.5 shrink-0 items-center justify-center";

  // active / stalled — a breathing disc; stalled adds the degrade class (slow + amber).
  if (state === "active" || state === "stalled") {
    return (
      <span className={box} aria-hidden="true">
        <span
          className={cn("ac-dot-pulse block h-2.5 w-2.5 rounded-full", state === "stalled" && "ac-stalled")}
          style={{ backgroundColor: color }}
        />
      </span>
    );
  }

  // loading — a small determinate-feeling spinner ring (data work).
  if (state === "loading") {
    return (
      <span className={box} aria-hidden="true">
        <span
          className="h-2.5 w-2.5 animate-spin rounded-full border-2 border-stone-300"
          style={{ borderTopColor: color }}
        />
      </span>
    );
  }

  // offline — slate disc with a slow fade-pulse (a faint heartbeat while reconnecting).
  if (state === "offline") {
    return (
      <span className={box} aria-hidden="true">
        <span className="ac-fade-pulse block h-2.5 w-2.5 rounded-full" style={{ backgroundColor: color }} />
      </span>
    );
  }

  // stuck — a static up-triangle (a flag, not a disclosure chevron).
  if (state === "stuck") {
    return (
      <span className={box} aria-hidden="true">
        <span
          className="block h-0 w-0"
          style={{
            borderLeft: "5px solid transparent",
            borderRight: "5px solid transparent",
            borderBottom: `8px solid ${color}`,
          }}
        />
      </span>
    );
  }

  // failed — static ✕.
  if (state === "failed") {
    return (
      <svg className={box} width="10" height="10" viewBox="0 0 10 10" aria-hidden="true" style={{ color }}>
        <path d="M2 2l6 6M8 2l-6 6" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" />
      </svg>
    );
  }

  // done — static ✓.
  if (state === "done") {
    return (
      <svg className={box} width="10" height="10" viewBox="0 0 12 12" aria-hidden="true" style={{ color }}>
        <path d="M2.5 6.5l2.5 2.5 4.5-5.5" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" />
      </svg>
    );
  }

  // idle — hollow slate ring, still.
  return (
    <span className={box} aria-hidden="true">
      <span
        className="block h-2.5 w-2.5 rounded-full border-[1.5px] bg-transparent"
        style={{ borderColor: color, opacity: 0.55 }}
      />
    </span>
  );
}

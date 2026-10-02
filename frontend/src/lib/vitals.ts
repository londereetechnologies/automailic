// Vitals — the canonical feedback state model. Every loading/working surface (agent
// *or* API) maps to exactly one of these states; only the timing thresholds differ
// between the two regimes (see VITALS_TIMING). The principle: motion is a vital sign —
// `active` breathes, `stalled` cools, `stuck`/`failed`/`offline` go static.
export type ActivityState =
  | "idle" // nothing happening
  | "loading" // API request in flight (determinate-ish, short)
  | "active" // agent run streaming (indeterminate, long)
  | "stalled" // active but silent past the soft threshold — motion cools to amber
  | "stuck" // silent past the hard threshold — motion stops, actionable
  | "failed" // terminal error
  | "offline" // transport down (stream/socket) — overrides "stalled" messaging
  | "done"; // success, fades out

// Which "breathing" color an active surface uses: agent work is brick, data work blue.
export type ActivityKind = "agent" | "api";

// The transport-level health of an event stream (SSE in the browser, WS in the plugin).
// Distinct from ActivityState: a healthy stream can still carry a stalled agent, and a
// dead stream must not be blamed on the agent.
export type StreamHealth = "connecting" | "live" | "reconnecting" | "offline";

// Timing tokens (ms). API work is short and determinate; agent work is long and
// heartbeat-driven, so its stall windows are far wider.
export const VITALS_TIMING = {
  api: {
    showActiveAfter: 250, // delay before showing a spinner — avoids flash on fast loads
    softStall: 8_000, // "taking longer than usual…"
    hardStall: 30_000, // timeout → failed
  },
  agent: {
    showActiveAfter: 0,
    softStall: 20_000, // "still working…"
    hardStall: 45_000, // "the agent has gone quiet" + actions
  },
} as const;

// CSS custom-property name for each state's semantic color. `active` resolves by kind.
export function stateColorVar(state: ActivityState, kind: ActivityKind = "agent"): string {
  switch (state) {
    case "active":
    case "loading":
      return kind === "api" ? "var(--ac-state-active-api)" : "var(--ac-state-active)";
    case "stalled":
      return "var(--ac-state-stalled)";
    case "stuck":
      return "var(--ac-state-stuck)";
    case "failed":
      return "var(--ac-state-failed)";
    case "offline":
      return "var(--ac-state-offline)";
    case "done":
      return "var(--ac-state-done)";
    case "idle":
    default:
      return "var(--ac-state-offline)";
  }
}

// Map a stream's transport health to the orthogonal ActivityState it implies when the
// stream itself is the subject (e.g. the browser stream-health banner).
export function streamHealthToState(health: StreamHealth): ActivityState {
  switch (health) {
    case "live":
      return "done";
    case "connecting":
    case "reconnecting":
      return "offline"; // rendered with the slow fade-pulse + "reconnecting" copy
    case "offline":
      return "failed";
  }
}

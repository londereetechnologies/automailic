import { useEffect, useRef, useState } from "react";

import { VITALS_TIMING, type StreamHealth } from "@/lib/vitals";

// The escalating liveness of an in-progress agent run (Vitals). `active` while events
// flow; `stalled` once the agent has been silent past the soft threshold; `stuck` past
// the hard threshold. Only meaningful while the agent is working.
export type AgentPhase = "active" | "stalled" | "stuck";

// useAgentLiveness — turns "agentWorking" from a boolean into a heartbeat. It measures
// wall-clock silence since the last *agent-progress* event (NOT stream keep-alives:
// those bump the stream's lastEventAt but never grow the event list, so keying off
// `eventSignal` cleanly ignores them). Crucially it yields to transport health — if the
// stream is reconnecting/offline, the silence is the pipe, not the agent, so we stay
// `active` and let the stream-health surface own that messaging.
export function useAgentLiveness({
  agentWorking,
  eventSignal,
  streamHealth,
  blocked = false,
}: {
  agentWorking: boolean;
  // A value that changes whenever a new agent event arrives (e.g. events.length). Its
  // change — not its magnitude — is what resets the silence clock.
  eventSignal: number;
  streamHealth: StreamHealth;
  // True while the run is parked on an outstanding tool call — a pending HITL approval or
  // other human/external input. That silence is EXPECTED (the agent is waiting on a person,
  // not stuck), so we never escalate to stalled/stuck and never nag "the agent has gone
  // quiet" — the approval card already owns that surface.
  blocked?: boolean;
}): { phase: AgentPhase; keepWaiting: () => void } {
  // Wall-clock time of the last progress signal (event arrival / run (re)start / an
  // explicit "keep waiting"). The silence window is measured from here.
  const lastProgressRef = useRef<number>(Date.now());
  // Bumped by the 1s tick and by keepWaiting to force re-evaluation against the clock.
  const [, force] = useState(0);

  // Reset the clock when a new event lands, the run (re)starts, or an approval gate
  // resolves (so the silence window starts fresh from when the agent resumes — it isn't
  // retroactively "stale" for the time the human spent deciding).
  useEffect(() => {
    lastProgressRef.current = Date.now();
  }, [eventSignal, agentWorking, blocked]);

  // Re-evaluate once a second while working; idle when nothing is running.
  useEffect(() => {
    if (!agentWorking) return;
    const id = setInterval(() => force((n) => n + 1), 1000);
    return () => clearInterval(id);
  }, [agentWorking]);

  const keepWaiting = () => {
    lastProgressRef.current = Date.now();
    force((n) => n + 1);
  };

  let phase: AgentPhase = "active";
  if (agentWorking && streamHealth === "live" && !blocked) {
    const silent = Date.now() - lastProgressRef.current;
    if (silent >= VITALS_TIMING.agent.hardStall) phase = "stuck";
    else if (silent >= VITALS_TIMING.agent.softStall) phase = "stalled";
  }

  return { phase, keepWaiting };
}

import { useCallback } from "react";
import { flushSync } from "react-dom";

import { useReducedMotion } from "@/lib/useReducedMotion";


type Direction = "forward" | "back";

// startViewTransition isn't in the DOM lib types yet — shim the bit we use.
type StartViewTransition = (callback: () => void) => { finished: Promise<void> };

function getStarter(): StartViewTransition | null {
  if (typeof document === "undefined") return null;
  const fn = (document as unknown as { startViewTransition?: StartViewTransition }).startViewTransition;
  return typeof fn === "function" ? fn.bind(document) : null;
}


export interface ViewTransitionApi {
  // True when the browser supports View Transitions AND motion is allowed. Callers use
  // this to decide whether a CSS-based fallback animation is still needed (T07.G1).
  enabled: boolean;
  // Run a navigation state change wrapped in a View Transition so the pane morphs. Falls
  // back to running `apply` immediately when not enabled. `direction` slides the pane
  // (forward/back) so Back mirrors Forward; omit it for sibling swaps (tab switch) to get
  // the default crossfade.
  navigate: (apply: () => void, opts?: { direction?: Direction }) => void;
}


// T07.G2 — wraps a navigation state change in `document.startViewTransition`, with the DOM
// mutation forced synchronous via `flushSync` so the browser captures the new state.
export function useViewTransition(): ViewTransitionApi {
  const reduced = useReducedMotion();
  const enabled = !reduced && getStarter() !== null;

  const navigate = useCallback(
    (apply: () => void, opts?: { direction?: Direction }) => {
      const start = getStarter();
      if (reduced || !start) {
        apply();
        return;
      }
      const root = document.documentElement;
      if (opts?.direction) root.dataset.nav = opts.direction;
      const transition = start(() => flushSync(apply));
      const clear = () => {
        if (opts?.direction) delete root.dataset.nav;
      };
      transition.finished.then(clear, clear);
    },
    [reduced],
  );

  return { enabled, navigate };
}

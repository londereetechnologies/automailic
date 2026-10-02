import { useCallback, useEffect, useRef, useState } from "react";
import type { DependencyList } from "react";

import { VITALS_TIMING } from "@/lib/vitals";

// useAsync — the canonical data-loading state machine (Vitals API regime). Runs an
// async fn keyed on `deps` and reports a single status, collapsing the hand-rolled
// loading/error boolean pairs scattered across the app. Timing follows VITALS_TIMING.api:
//   • status stays `idle` for the first 250ms so fast/cached loads never flash a spinner
//   • `loading` after 250ms, `slow` after 8s ("taking longer than usual")
//   • aborts at 30s → `error` (a timeout, distinct from a benign deps-change/unmount abort)
// The fn receives an AbortSignal; passing it to fetch makes cancellation real.
export type AsyncStatus = "idle" | "loading" | "slow" | "success" | "error";

export function useAsync<T>(
  fn: (signal: AbortSignal) => Promise<T>,
  deps: DependencyList,
  opts: { enabled?: boolean } = {},
): { status: AsyncStatus; data: T | null; error: string | null; reload: () => void } {
  const { enabled = true } = opts;
  const [status, setStatus] = useState<AsyncStatus>("idle");
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [nonce, setNonce] = useState(0);
  const reload = useCallback(() => setNonce((n) => n + 1), []);

  // Hold the latest fn in a ref so an inline closure doesn't retrigger the effect; the
  // caller's `deps` are the intended trigger.
  const fnRef = useRef(fn);
  fnRef.current = fn;

  useEffect(() => {
    if (!enabled) {
      setStatus("idle");
      return;
    }
    const ac = new AbortController();
    const T = VITALS_TIMING.api;
    let settled = false;
    let timedOut = false;

    setError(null);
    // Anti-flash: only reveal loading after a beat; if the fn resolves first, jump
    // straight to success and the spinner/skeleton never shows.
    const showTimer = setTimeout(() => {
      if (!settled) setStatus("loading");
    }, T.showActiveAfter);
    const slowTimer = setTimeout(() => {
      if (!settled) setStatus("slow");
    }, T.softStall);
    const timeoutTimer = setTimeout(() => {
      timedOut = true;
      ac.abort();
    }, T.hardStall);

    void (async () => {
      try {
        const result = await fnRef.current(ac.signal);
        if (ac.signal.aborted) return;
        settled = true;
        setData(result);
        setStatus("success");
      } catch (err) {
        // A benign abort (deps changed / unmounted) isn't an error — only a timeout is.
        if (ac.signal.aborted && !timedOut) return;
        settled = true;
        setStatus("error");
        setError(
          timedOut
            ? "This is taking too long. Try again."
            : err instanceof Error
              ? err.message
              : "Something went wrong.",
        );
      } finally {
        clearTimeout(showTimer);
        clearTimeout(slowTimer);
        clearTimeout(timeoutTimer);
      }
    })();

    return () => {
      settled = true;
      ac.abort();
      clearTimeout(showTimer);
      clearTimeout(slowTimer);
      clearTimeout(timeoutTimer);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [enabled, nonce, ...deps]);

  return { status, data, error, reload };
}

// useSlowAfter — for loaders that already own their `loading` boolean (and aren't worth
// converting to useAsync): returns true once `active` has held for `ms`, driving the
// "taking longer than usual…" caption with the same threshold useAsync uses.
export function useSlowAfter(active: boolean, ms: number = VITALS_TIMING.api.softStall): boolean {
  const [slow, setSlow] = useState(false);
  useEffect(() => {
    if (!active) {
      setSlow(false);
      return;
    }
    const id = setTimeout(() => setSlow(true), ms);
    return () => clearTimeout(id);
  }, [active, ms]);
  return slow;
}

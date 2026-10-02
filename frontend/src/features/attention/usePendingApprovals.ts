import { useCallback, useEffect, useRef, useState } from "react";

import { listPendingApprovals } from "@/features/attention/api";
import type { PendingApprovalRow } from "@/features/attention/types";

export interface PendingApprovalsState {
  // Review data for each approval alert, keyed by its approval.requested event id
  // (an approval alert's `source.event_id`).
  rows: Record<string, PendingApprovalRow>;
  loading: boolean;
  error: string | null;
  refresh: () => Promise<void>;
}

// The preview data behind the approval alerts. The alert stream says WHICH approvals are
// waiting; this fetches what each one would do (and whether this viewer can decide it), again
// whenever an approval appears that it hasn't looked up yet. Decided ones simply drop out of the
// alert list, so no refetch is needed for them.
export function usePendingApprovals(tenantId: string, eventIds: string[]): PendingApprovalsState {
  const [rows, setRows] = useState<Record<string, PendingApprovalRow>>({});
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // Ids already looked up: one that still has no row (decided in the meantime, or not visible)
  // must not refetch in a loop.
  const attempted = useRef<Set<string>>(new Set());
  const inflight = useRef<Promise<void> | null>(null);
  // Asked again while a fetch was running: that fetch may predate the new approval, so run
  // once more when it lands.
  const again = useRef(false);

  const refresh = useCallback(async () => {
    if (inflight.current) {
      again.current = true;
      return inflight.current;
    }
    const run = (async () => {
      setLoading(true);
      try {
        do {
          again.current = false;
          try {
            const list = await listPendingApprovals(tenantId);
            const next: Record<string, PendingApprovalRow> = {};
            for (const row of list) next[row.event.id] = row;
            setRows(next);
            setError(null);
          } catch (err) {
            setError(err instanceof Error ? err.message : "Couldn't load the approvals");
          }
        } while (again.current);
      } finally {
        setLoading(false);
        inflight.current = null;
      }
    })();
    inflight.current = run;
    return run;
  }, [tenantId]);

  const key = [...eventIds].sort().join(",");
  useEffect(() => {
    const missing = eventIds.filter((id) => !rows[id] && !attempted.current.has(id));
    if (!missing.length) return;
    // A short debounce folds a burst of new approvals (a stream reconnect) into one fetch.
    const timer = window.setTimeout(() => {
      for (const id of missing) attempted.current.add(id);
      void refresh();
    }, 120);
    return () => window.clearTimeout(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key, rows, refresh]);

  return { rows, loading, error, refresh };
}

import { useEffect, useRef, useState } from "react";

import { apiRequest } from "@/lib/api";
import type { ConversationSummary } from "@/lib/types";

// Mail-watch: once a mailbox connection is verified, diff-poll the backend's delta
// endpoint for newly-arrived mail conversations so the Inbox tab can surface a
// new-mail badge even while the user is on another tab. The `since` cursor is seeded
// on the first run (no badge for the initial backlog); later deltas bump the count.
// Opening the Inbox (`inboxActive`) clears the badge — the signal has been seen.
export function useMailWatch({
  tenantId,
  enabled,
  inboxActive,
}: {
  tenantId: string;
  enabled: boolean;
  inboxActive: boolean;
}): { newMailCount: number } {
  const [newMailCount, setNewMailCount] = useState(0);
  const sinceRef = useRef<string | null>(null);

  useEffect(() => {
    if (!enabled) return;
    const poll = async () => {
      const since = sinceRef.current;
      const query = since ? `&since=${encodeURIComponent(since)}` : "";
      try {
        const payload = await apiRequest<{
          conversations: ConversationSummary[];
          next_cursor: string | null;
          since: string;
        }>(`/api/conversations?kind=mail${query}`, { tenantId });
        // Seed the cursor on the first run (no badge for the initial backlog); only
        // count deltas observed after we have a baseline.
        const isFirstRun = since === null;
        sinceRef.current = payload.since;
        if (isFirstRun) return;
        const delta = payload.conversations || [];
        if (delta.length) setNewMailCount((prev) => prev + delta.length);
      } catch {
        /* ignore transient poll errors */
      }
    };
    void poll();
    const id = setInterval(() => void poll(), 5000);
    return () => clearInterval(id);
  }, [enabled, tenantId]);

  // Opening the Inbox clears the new-mail badge — the signal has been seen.
  useEffect(() => {
    if (inboxActive) setNewMailCount((prev) => (prev ? 0 : prev));
  }, [inboxActive]);

  return { newMailCount };
}

import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import { apiRequest } from "@/lib/api";
import { browserConversationActions } from "@/lib/conversationActions";
import type { EventRecord } from "@/lib/types";
import { buildTimeline, conversationFileHref, ConversationTimeline, isAgentWorking } from "@/timeline";

// A queued conversation the operator opened to work it (Domain 12, T12.3). Reuses the
// SAME ConversationTimeline fold + approval widgets as the thread/search panels, scoped
// to this conversation, so the operator can read the thread AND act on its pending tool
// (e.g. approve `place_order`) without leaving the queue. Closing it (`onBack`) is the
// navigate-away boundary that re-evaluates queue membership (US-OTQ-05).
export function QueuedConversationView({
  conversationId,
  subject,
  pendingTool,
  tenantId,
  userRoles,
  onBack,
}: {
  conversationId: string;
  subject: string;
  pendingTool: string | null;
  tenantId: string;
  userRoles: string[];
  onBack: () => void;
}) {
  const [events, setEvents] = useState<EventRecord[]>([]);
  const pollRef = useRef<ReturnType<typeof setInterval> | null>(null);

  const refresh = useCallback(async () => {
    try {
      const payload = await apiRequest<{ events: EventRecord[] }>(
        `/api/conversations/${encodeURIComponent(conversationId)}/events`,
        { tenantId },
      );
      setEvents(payload.events || []);
    } catch {
      /* transient; the next poll retries */
    }
  }, [conversationId, tenantId]);

  // Poll this conversation's events while it is open (parity with the search stream's
  // polling fallback). Re-evaluation of the queue itself stays navigation-triggered.
  useEffect(() => {
    void refresh();
    pollRef.current = setInterval(() => void refresh(), 2000);
    return () => {
      if (pollRef.current) clearInterval(pollRef.current);
      pollRef.current = null;
    };
  }, [refresh]);

  const timeline = useMemo(() => buildTimeline(events), [events]);
  const agentWorking = useMemo(() => isAgentWorking(events), [events]);

  // Approve/deny this conversation's pending tool through the standard conversation
  // approval gate ([[approval-authorization]]); a refresh follows so the timeline (and
  // the operator's sense of "done") updates immediately.
  // Uses the shared conversation action verb, so the body matches the route contract
  // (`/approve {request_id}` / `/deny {request_id, reason}`) — the bespoke
  // `{approval_request_id, decision}` body this used to post was rejected with a 422.
  const actions = useMemo(() => browserConversationActions(tenantId), [tenantId]);
  const resolveApproval = useCallback(
    async (requestId: string, action: "approve" | "deny") => {
      try {
        await actions.resolveApproval(conversationId, requestId, action);
      } finally {
        await refresh();
      }
    },
    [actions, conversationId, refresh],
  );
  const downloadHref = useMemo(() => conversationFileHref(conversationId, tenantId), [conversationId, tenantId]);

  return (
    <div className="flex min-h-0 min-w-0 flex-1 flex-col">
      <button
        type="button"
        onClick={onBack}
        className="group flex w-full items-center gap-2 border-b border-stone-200 bg-white px-6 py-3 text-left transition hover:bg-stone-50"
      >
        <span className="text-stone-400 group-hover:text-stone-600">←</span>
        <span className="min-w-0 flex-1">
          <span className="block truncate text-sm font-semibold text-stone-900">
            {subject || "(no subject)"}
          </span>
          <span className="text-[11px] text-stone-400 group-hover:text-stone-500">
            Back to queue{pendingTool ? ` · awaiting ${pendingTool.replace(/_/g, ".")}` : ""}
          </span>
        </span>
      </button>
      <div className="min-h-0 min-w-0 flex-1 overflow-y-auto px-6 py-4">
        <div className="mx-auto flex w-full max-w-[75ch] min-w-0 flex-col gap-4">
          <ConversationTimeline
            items={timeline}
            surface="browser-wide"
            agentWorking={agentWorking}
            userRoles={userRoles}
            onResolveApproval={(rid, action) => void resolveApproval(rid, action)}
            downloadHref={downloadHref}
            tenantId={tenantId}
          />
          {!timeline.length && !agentWorking ? (
            <p className="py-6 text-center text-sm text-stone-400">No agent activity yet.</p>
          ) : null}
        </div>
      </div>
    </div>
  );
}

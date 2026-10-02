import { apiRequest } from "@/lib/api";
import type { EventRecord } from "@/lib/types";
import type {
  Alert,
  AlertAction,
  AlertListResponse,
  ApprovalDecision,
  PendingApprovalRow,
} from "@/features/attention/types";

export async function listAlerts(
  tenantId: string,
  opts: { needsYou?: boolean; includeResolved?: boolean } = {},
): Promise<AlertListResponse> {
  const params = new URLSearchParams();
  if (opts.needsYou) params.set("needs_you", "true");
  if (opts.includeResolved) params.set("include_resolved", "true");
  const qs = params.toString();
  return apiRequest<AlertListResponse>(`/api/alerts${qs ? `?${qs}` : ""}`, { tenantId });
}

export async function alertBadge(tenantId: string): Promise<number> {
  const res = await apiRequest<{ count: number }>("/api/alerts/badge", { tenantId });
  return res.count;
}

export async function transitionAlert(
  tenantId: string,
  alertId: string,
  action: AlertAction,
  body: Record<string, unknown> = {},
): Promise<Alert> {
  const res = await apiRequest<{ alert: Alert }>(`/api/alerts/${encodeURIComponent(alertId)}/${action}`, {
    method: "POST",
    tenantId,
    body,
  });
  return res.alert;
}

// --- Approving from the queue (Wave 2) ---------------------------------------------------

/** The approvals this caller may see, each with what the queue needs to review and decide it. */
export async function listPendingApprovals(tenantId: string): Promise<PendingApprovalRow[]> {
  const res = await apiRequest<{ pending_approvals: PendingApprovalRow[] }>("/api/conversations/pending-approvals", {
    tenantId,
  });
  return res.pending_approvals ?? [];
}

/** Approve or deny through the same routes the thread's card uses. Returns the decision event
 *  (its `sequence` marks where to look for what the resumed agent did next). */
export async function decideApproval(
  tenantId: string,
  conversationId: string,
  requestId: string,
  decision: ApprovalDecision,
  reason?: string,
): Promise<{ id?: string; sequence?: number | null }> {
  const body: Record<string, unknown> = { request_id: requestId };
  if (decision === "deny") body.reason = reason?.trim() || "Denied by operator";
  const res = await apiRequest<{ event: { id?: string; sequence?: number | null } }>(
    `/api/conversations/${encodeURIComponent(conversationId)}/${decision}`,
    { method: "POST", tenantId, body },
  );
  return res.event ?? {};
}

/** A conversation's events after `sinceSequence`, limited to `types` (e.g. email.sent). */
export async function conversationEventsSince(
  tenantId: string,
  conversationId: string,
  sinceSequence: number,
  types: string[],
): Promise<EventRecord[]> {
  const params = new URLSearchParams({ since_sequence: String(sinceSequence) });
  for (const type of types) params.append("type_filter", type);
  const res = await apiRequest<{ events: EventRecord[] }>(
    `/api/conversations/${encodeURIComponent(conversationId)}/events?${params.toString()}`,
    { tenantId },
  );
  return res.events ?? [];
}

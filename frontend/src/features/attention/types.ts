import type { ApprovalPreview, ConversationSummary } from "@/lib/types";

// Mirror of the backend AlertRecord (src/automailic/alerts/models.py). An alert is the
// cross-conversation projection of the event stream; content is projected from the source
// event, so these fields are the thin coordination state plus the projected title/reason.

export type AlertSeverity = "info" | "notice" | "warning" | "critical";
export type AlertState = "raised" | "seen" | "claimed" | "resolved" | "expired";

export interface AudienceSpec {
  kind: "user" | "role" | "group";
  ref: string;
}

export interface AlertSource {
  kind: string; // approval | rule_notify | rule_escalate | agent | aggregate | watch | system
  conversation_id?: string | null;
  event_id?: string | null;
  rule_id?: string | null;
  queue_filter?: Record<string, unknown> | null;
}

export interface Alert {
  id: string;
  tenant_id: string;
  audience: AudienceSpec;
  severity: AlertSeverity;
  category: string;
  dedup_key: string;
  source: AlertSource;
  title: string;
  reason: string;
  evidence_ref?: string | null;
  state: AlertState;
  claimed_by?: string | null;
  count: number;
  first_seen: string;
  last_seen: string;
  snoozed_until?: string | null;
  expires_at?: string | null;
  resolved_at?: string | null;
}

export interface AlertListResponse {
  alerts: Alert[];
  badge: number;
}

export type AlertAction = "ack" | "claim" | "snooze" | "resolve";

// --- Approving from the queue (Wave 2): one row of GET /api/conversations/pending-approvals.
// The approval request's own event plus what the queue needs to decide in place; `can_decide`
// / `why_not` are computed server-side with the approve route's checks, so the buttons agree
// with what the route would do (docs/alerts-and-visibility.md §18).

export interface ApprovalRequestPayload {
  request_id: string;
  action_type?: string;
  description?: string;
  urgency?: string;
  required_permission?: string | null;
  target_call_id?: string | null;
  target_draft_id?: string | null;
  preview?: ApprovalPreview | null;
}

export interface PendingApprovalRow {
  conversation: ConversationSummary;
  event: {
    id: string;
    conversation_id?: string;
    type: string;
    timestamp?: string;
    sequence?: number | null;
    payload: ApprovalRequestPayload;
  };
  request_id: string;
  can_decide: boolean;
  why_not: string | null;
  tool_name: string | null;
  // The mail account the action comes from (null for a chat), and whose it is.
  mailbox: { id: string; address: string; owner_user_id: string | null; owner_name: string | null } | null;
}

export type ApprovalDecision = "approve" | "deny";

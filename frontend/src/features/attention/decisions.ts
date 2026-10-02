import { useSyncExternalStore } from "react";

import { ApiError } from "@/lib/api";
import type { EmailApprovalPreview } from "@/lib/types";
import { conversationEventsSince, decideApproval, listPendingApprovals } from "@/features/attention/api";
import type { Alert, ApprovalDecision, PendingApprovalRow } from "@/features/attention/types";

// Approving from the queue (docs/alerts-and-visibility.md §18): decisions are optimistic. The
// decided alert is hidden at once — from the queue, the needs-you count and the bell badge
// (useAlertStream filters `hidden`) — while the approve/deny call runs, which can take the
// resumed agent turn's full length. A receipt says what happened ("Sent to …", "Denied");
// a failed call puts the item back with its error. This lives outside React components so a
// decision in flight survives leaving the Attention view.

export type ReceiptTone = "working" | "ok" | "neutral" | "failed";

export interface Receipt {
  key: string;
  alert: Alert;
  tone: ReceiptTone;
  text: string;
  context?: string;
  reviewable?: boolean; // the item is back in the queue: offer to reopen it there
}

interface DecisionState {
  hidden: ReadonlySet<string>; // alert ids decided here, not yet resolved on the stream
  receipts: readonly Receipt[];
  errors: Readonly<Record<string, string>>; // alert id -> why the last decision failed
  review: { alertId: string; nonce: number } | null; // a receipt asked the queue to reopen an item
}

let state: DecisionState = { hidden: new Set(), receipts: [], errors: {}, review: null };
const listeners = new Set<() => void>();
const timers = new Map<string, number>();
let sequence = 0;

function setState(next: Partial<DecisionState>) {
  state = { ...state, ...next };
  for (const listener of listeners) listener();
}

function subscribe(listener: () => void) {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

export function useDecisionState(): DecisionState {
  return useSyncExternalStore(subscribe, () => state);
}

function hide(alertId: string) {
  if (state.hidden.has(alertId)) return;
  setState({ hidden: new Set([...state.hidden, alertId]) });
}

function unhide(alertId: string) {
  if (!state.hidden.has(alertId)) return;
  const hidden = new Set(state.hidden);
  hidden.delete(alertId);
  setState({ hidden });
}

/** The stream resolved (or expired) this alert: nothing left to hide. */
export function releaseAlert(alertId: string) {
  unhide(alertId);
}

/** The item the operator had open was decided somewhere else (thread, another user, bridge). */
export function noteDecidedElsewhere(alert: Alert, title: string) {
  const key = pushReceipt({ alert, tone: "neutral", text: "Decided elsewhere", context: title });
  updateReceipt(key, {}, 6000);
}

/** Ask the queue to select and open this item again (a failed decision's "Review"). */
export function requestReview(alertId: string) {
  setState({ review: { alertId, nonce: ++sequence } });
}

export function clearDecisionError(alertId: string) {
  if (!(alertId in state.errors)) return;
  const errors = { ...state.errors };
  delete errors[alertId];
  setState({ errors });
}

function pushReceipt(receipt: Omit<Receipt, "key">): string {
  const key = `r${++sequence}`;
  setState({ receipts: [{ ...receipt, key }, ...state.receipts].slice(0, 4) });
  return key;
}

function updateReceipt(key: string, patch: Partial<Omit<Receipt, "key">>, dismissAfterMs?: number) {
  setState({ receipts: state.receipts.map((r) => (r.key === key ? { ...r, ...patch } : r)) });
  if (dismissAfterMs) {
    window.clearTimeout(timers.get(key));
    timers.set(key, window.setTimeout(() => dismissReceipt(key), dismissAfterMs));
  }
}

export function dismissReceipt(key: string) {
  window.clearTimeout(timers.get(key));
  timers.delete(key);
  setState({ receipts: state.receipts.filter((r) => r.key !== key) });
}

// "Jane Smith" from "Jane Smith <jane@example.com>", else the address; "+N" for more.
export function recipientLabel(preview: EmailApprovalPreview): string {
  const all = [...(preview.to ?? []), ...(preview.cc ?? [])];
  if (!all.length) return "the recipients";
  const first = all[0];
  const named = /^\s*"?([^"<]+?)"?\s*<[^>]+>\s*$/.exec(first);
  const label = named ? named[1] : first.trim();
  return all.length > 1 ? `${label} +${all.length - 1}` : label;
}

function errorText(err: unknown): string {
  if (err instanceof ApiError) {
    const payload = err.payload as { detail?: unknown } | undefined;
    if (payload && typeof payload.detail === "string") return payload.detail;
  }
  return err instanceof Error && err.message ? err.message : "the request failed";
}

async function stillPending(tenantId: string, row: PendingApprovalRow): Promise<boolean> {
  try {
    const rows = await listPendingApprovals(tenantId);
    return rows.some((r) => r.event.id === row.event.id);
  } catch {
    return true; // can't tell — assume nothing changed and let the operator retry
  }
}

const EMAIL_OUTCOMES = ["email.sent", "email.send_failed", "email.draft_created"];

// What the resumed run did with an approved email. The approve call returns once that run has
// finished its turn, so the outcome is usually already recorded after the decision event.
async function emailOutcome(
  tenantId: string,
  conversationId: string,
  afterSequence: number | null | undefined,
): Promise<"sent" | "failed" | "draft" | null> {
  if (!afterSequence) return null;
  try {
    const events = await conversationEventsSince(tenantId, conversationId, afterSequence, EMAIL_OUTCOMES);
    const first = events[0];
    if (!first) return null;
    if (first.type === "email.sent") return "sent";
    if (first.type === "email.send_failed") return "failed";
    return "draft";
  } catch {
    return null;
  }
}

export interface DecideInput {
  tenantId: string;
  alert: Alert;
  row: PendingApprovalRow;
  decision: ApprovalDecision;
  reason?: string;
}

/** Decide one approval optimistically (see the module note). Resolves once settled. */
export async function decide({ tenantId, alert, row, decision, reason }: DecideInput): Promise<void> {
  const preview = row.event.payload.preview;
  const email = preview?.kind === "email" ? preview : null;
  const who = email ? recipientLabel(email) : "";
  const context = row.conversation.subject || row.event.payload.description || undefined;
  const conversationId = row.conversation.conversation_id;

  clearDecisionError(alert.id);
  hide(alert.id);
  const key = pushReceipt({
    alert,
    tone: "working",
    context,
    text:
      decision === "deny"
        ? "Denying…"
        : email
          ? email.mode === "draft"
            ? `Saving the draft to ${who}…`
            : `Sending to ${who}…`
          : "Approving…",
  });

  try {
    const event = await decideApproval(tenantId, conversationId, row.request_id, decision, reason);
    if (decision === "deny") {
      updateReceipt(key, { tone: "neutral", text: reason?.trim() ? `Denied — “${reason.trim()}”` : "Denied" }, 6000);
      return;
    }
    if (!email) {
      updateReceipt(key, { tone: "ok", text: "Approved" }, 6000);
      return;
    }
    const outcome = await emailOutcome(tenantId, conversationId, event.sequence);
    if (outcome === "sent") updateReceipt(key, { tone: "ok", text: `Sent to ${who}` }, 6000);
    else if (outcome === "draft") updateReceipt(key, { tone: "ok", text: `Draft saved for ${who}` }, 6000);
    else if (outcome === "failed")
      updateReceipt(key, { tone: "failed", text: `Approved, but sending to ${who} failed — open the thread` }, 15000);
    else updateReceipt(key, { tone: "ok", text: `Approved — sending to ${who}` }, 6000);
  } catch (err) {
    if (!(await stillPending(tenantId, row))) {
      // The decision was recorded (or someone else decided first): the item stays gone.
      updateReceipt(key, { tone: "neutral", text: "Already decided — open the thread for what happened" }, 8000);
      return;
    }
    const message = errorText(err);
    unhide(alert.id);
    setState({ errors: { ...state.errors, [alert.id]: message } });
    updateReceipt(
      key,
      { tone: "failed", reviewable: true, text: `Couldn't ${decision === "approve" ? "approve" : "deny"} — it's back in the queue` },
      12000,
    );
  }
}

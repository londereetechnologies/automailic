import { useMemo } from "react";
import { CheckIcon } from "@/components/icons";

import { AlertCard } from "@/features/attention/AlertCard";
import { ApprovalQueue, QueueKeyHint } from "@/features/attention/ApprovalQueue";
import { bandFor, RESOLVED_COLOR, type AttentionBand } from "@/features/attention/alertTokens";
import { DecisionReceipts } from "@/features/attention/DecisionReceipts";
import type { Alert } from "@/features/attention/types";

export interface AttentionViewProps {
  alerts: Alert[];
  // The workspace's tenant for the approval queue's calls; defaults to the alerts' own tenant.
  tenantId?: string;
  onOpen?: (alert: Alert) => void;
  onAck?: (alert: Alert) => void;
  onResolve?: (alert: Alert) => void;
  onClaim?: (alert: Alert) => void;
}

const BAND_TITLES: Record<AttentionBand, string> = {
  "needs-you": "Needs you",
  watching: "Watching",
  fyi: "FYI",
};

const BAND_ORDER: AttentionBand[] = ["needs-you", "watching", "fyi"];

// A pending approval (the tool-approval gate) — reviewed and decided in place by the queue.
function isApproval(alert: Alert): boolean {
  return alert.source.kind === "approval" && Boolean(alert.source.event_id);
}

// The first-class Attention surface: three bands over the live alert stream. Empty is a
// confident "all clear", not a sad-empty — it earns the user's trust to stop watching
// individual threads (docs/alerts-and-visibility.md §12). Approvals in "Needs you" are a
// reviewable queue: approve or deny straight from here (§18).
export function AttentionView({ alerts, tenantId, onOpen, onAck, onResolve, onClaim }: AttentionViewProps) {
  const bands = useMemo(() => {
    const grouped: Record<AttentionBand, Alert[]> = { "needs-you": [], watching: [], fyi: [] };
    for (const alert of alerts) grouped[bandFor(alert)].push(alert);
    return grouped;
  }, [alerts]);
  const approvals = useMemo(() => bands["needs-you"].filter(isApproval), [bands]);
  const tenant = tenantId ?? alerts[0]?.tenant_id ?? "";

  return (
    <div className="flex flex-col gap-4">
      <DecisionReceipts onOpen={onOpen} />
      {alerts.length === 0 ? (
        <div className="flex flex-col items-center gap-2 rounded-lg border border-stone-200 bg-stone-50 px-6 py-12 text-center">
          <CheckIcon width={22} height={22} style={{ color: RESOLVED_COLOR }} />
          <p className="font-display text-xl text-ink">You're all clear</p>
          <p className="text-sm text-muted">Nothing needs you right now.</p>
        </div>
      ) : (
        BAND_ORDER.map((band) => {
          const items = bands[band];
          if (items.length === 0) return null;
          const cards = band === "needs-you" ? items.filter((alert) => !isApproval(alert)) : items;
          return (
            <section key={band} className="flex flex-col gap-2">
              <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-1">
                <h3 className="ac-section-title flex items-center gap-2">
                  {BAND_TITLES[band]}
                  <span className="text-muted">· {items.length}</span>
                </h3>
                {band === "needs-you" && approvals.length ? <QueueKeyHint /> : null}
              </div>
              {band === "needs-you" && approvals.length ? (
                <ApprovalQueue alerts={approvals} tenantId={tenant} onOpen={onOpen} />
              ) : null}
              {cards.map((alert) => (
                <AlertCard
                  key={alert.id}
                  alert={alert}
                  onOpen={onOpen}
                  onAck={onAck}
                  onResolve={onResolve}
                  onClaim={onClaim}
                />
              ))}
            </section>
          );
        })
      )}
    </div>
  );
}

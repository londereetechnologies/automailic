import { useEffect, useState } from "react";
import { BellIcon } from "@/components/icons";

import { SEVERITY_TOKENS } from "@/features/attention/alertTokens";
import { AlertCard } from "@/features/attention/AlertCard";
import type { Alert } from "@/features/attention/types";
import { useOnOpenConnections } from "@/features/connections/navigation";
import { setAppBadge } from "@/lib/install";

export interface AttentionBellProps {
  alerts: Alert[];
  badge: number;
  onOpenAttention?: () => void;
  onOpenAlert?: (alert: Alert) => void;
}

// The ambient glance: a bell with a needs-you badge and a popover of the top few alerts.
// The badge counts what needs YOU (not raw volume); the bell tints to the highest live
// severity (docs/alerts-and-visibility.md §12).
export function AttentionBell({ alerts, badge, onOpenAttention, onOpenAlert }: AttentionBellProps) {
  const [open, setOpen] = useState(false);
  // An alert's "Open Connections" switches the main view: get out of its way.
  useOnOpenConnections(() => setOpen(false));
  // The same count on the installed app's icon.
  useEffect(() => setAppBadge(badge), [badge]);
  const top = alerts.slice(0, 3);
  const tint = alerts.length > 0 ? SEVERITY_TOKENS[alerts[0].severity].colorVar : "var(--ac-muted)";

  return (
    <div className="relative">
      <button
        type="button"
        className="relative inline-flex h-9 w-9 items-center justify-center rounded-full hover:bg-stone-100 text-stone-600"
        style={{ color: tint }}
        onClick={() => setOpen((v) => !v)}
        aria-label={`Attention — ${badge} need you`}
        title={`${badge} need you`}
      >
        <BellIcon width={18} height={18} />
        {badge > 0 ? (
          <span
            className="absolute -right-0.5 -top-0.5 inline-flex min-w-[18px] items-center justify-center rounded-full px-1 text-[10px] font-bold text-on-accent"
            style={{ backgroundColor: "var(--ac-state-failed)" }}
          >
            {badge > 99 ? "99+" : badge}
          </span>
        ) : null}
      </button>

      {open ? (
        <>
          <div className="fixed inset-0 z-10" onClick={() => setOpen(false)} aria-hidden />
          <div className="absolute right-0 z-20 mt-2 w-80 rounded-lg border border-stone-200 bg-stone-50 p-2 shadow-lg">
            {top.length === 0 ? (
              <p className="px-2 py-6 text-center text-sm text-muted">You're all clear</p>
            ) : (
              <div className="flex flex-col gap-2">
                {top.map((alert) => (
                  <AlertCard
                    key={alert.id}
                    alert={alert}
                    onOpen={(a) => {
                      setOpen(false);
                      onOpenAlert?.(a);
                    }}
                  />
                ))}
              </div>
            )}
            <button
              type="button"
              className="mt-2 w-full rounded-full px-3 py-2 text-sm font-medium text-accent"
              style={{ backgroundColor: "var(--ac-accent-soft)" }}
              onClick={() => {
                setOpen(false);
                onOpenAttention?.();
              }}
            >
              Open Attention
            </button>
          </div>
        </>
      ) : null}
    </div>
  );
}

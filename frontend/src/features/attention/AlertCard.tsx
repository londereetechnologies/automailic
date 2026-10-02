import type { SVGProps } from "react";

import { BellIcon, BoltIcon, EyeIcon, InboxIcon, PlugIcon, RulesIcon, SparkleIcon } from "@/components/icons";
import { formatAge, SEVERITY_TOKENS } from "@/features/attention/alertTokens";
import type { Alert } from "@/features/attention/types";
import { mcpSignInActionOf } from "@/features/connections/alertAction";
import { McpSignInAlertAction } from "@/features/connections/McpSignInAlertAction";

// Where the alert came from, as a stroke icon in the severity colour (docs §11's source glyphs).
const SOURCE_ICONS: Record<string, (props: SVGProps<SVGSVGElement>) => JSX.Element> = {
  approval: BoltIcon,
  watch: EyeIcon,
  rule_notify: RulesIcon,
  rule_escalate: RulesIcon,
  agent: SparkleIcon,
  aggregate: InboxIcon,
  system: PlugIcon,
};

function SourceIcon({ kind, ...props }: { kind: string } & SVGProps<SVGSVGElement>) {
  const Icon = SOURCE_ICONS[kind] ?? BellIcon;
  return <Icon {...props} />;
}

// Approval alerts are titled "<action type>: <description>"; the action type is plumbing.
function displayTitle(alert: Alert): string {
  return alert.source.kind === "approval" ? alert.title.replace(/^tool_call:\s*/, "") : alert.title;
}

function audienceLabel(alert: Alert): string {
  if (alert.audience.kind === "user") return "→ you";
  if (alert.claimed_by) return `→ ${alert.audience.ref} · ${alert.claimed_by} has this`;
  return `→ ${alert.audience.ref}`;
}

export interface AlertCardProps {
  alert: Alert;
  onOpen?: (alert: Alert) => void;
  onAck?: (alert: Alert) => void;
  onResolve?: (alert: Alert) => void;
  onClaim?: (alert: Alert) => void;
}

// One alert as a card: severity stripe (token color) + source glyph, title, reason,
// count pill, age, audience, and a primary action. See docs/alerts-and-visibility.md §11.
export function AlertCard({ alert, onOpen, onAck, onResolve, onClaim }: AlertCardProps) {
  const token = SEVERITY_TOKENS[alert.severity];
  const isPool = alert.audience.kind !== "user";
  // An expired hosted-tool sign-in: "Sign in again" becomes the card's one primary action.
  const signIn = mcpSignInActionOf(alert);

  return (
    <div
      className="flex gap-3 rounded-2xl border border-slate-800/10 bg-white/85 px-3 py-2.5 text-sm shadow-sm"
      style={{ borderLeft: `3px solid ${token.colorVar}` }}
    >
      <span
        className="mt-0.5 shrink-0 select-none leading-none"
        style={{ color: token.colorVar }}
        title={`${token.label} · ${alert.source.kind}`}
        role="img"
        aria-label={token.label}
      >
        <SourceIcon kind={alert.source.kind} width={15} height={15} aria-hidden />
      </span>

      <div className="min-w-0 flex-1">
        <div className="flex items-baseline justify-between gap-2">
          <button
            type="button"
            className="truncate text-left font-semibold text-ink hover:underline"
            onClick={() => onOpen?.(alert)}
          >
            {displayTitle(alert)}
          </button>
          <span className="shrink-0 whitespace-nowrap text-xs text-muted">
            {formatAge(alert.last_seen)}
            {alert.count > 1 ? ` · ${alert.count}×` : ""}
          </span>
        </div>

        {alert.reason && alert.reason !== displayTitle(alert) ? (
          <p className="mt-0.5 truncate text-xs text-muted">{alert.reason}</p>
        ) : null}

        {signIn ? (
          <McpSignInAlertAction
            serverId={signIn.serverId}
            serverName={signIn.serverName}
            tenantId={alert.tenant_id}
            className="mt-2"
          />
        ) : null}

        <div className="mt-1.5 flex items-center justify-between gap-2">
          <span className="text-xs text-muted">{audienceLabel(alert)}</span>
          <div className="flex shrink-0 gap-1.5">
            {isPool && onClaim ? (
              <button
                type="button"
                className="rounded-full px-2.5 py-1 text-xs font-medium text-accent"
                style={{ backgroundColor: "var(--ac-accent-soft)" }}
                onClick={() => onClaim(alert)}
              >
                I've got this
              </button>
            ) : null}
            {onAck && alert.state === "raised" ? (
              <button
                type="button"
                className="rounded-full px-2.5 py-1 text-xs text-muted hover:text-ink"
                onClick={() => onAck(alert)}
              >
                Seen
              </button>
            ) : null}
            {onResolve ? (
              <button
                type="button"
                className="rounded-full px-2.5 py-1 text-xs text-muted hover:text-ink"
                onClick={() => onResolve(alert)}
              >
                Dismiss
              </button>
            ) : null}
            {onOpen ? (
              <button
                type="button"
                className={
                  signIn
                    ? "rounded-full px-2.5 py-1 text-xs text-muted hover:text-ink"
                    : "rounded-full bg-accent px-2.5 py-1 text-xs font-semibold text-on-accent"
                }
                onClick={() => onOpen(alert)}
              >
                Open
              </button>
            ) : null}
          </div>
        </div>
      </div>
    </div>
  );
}

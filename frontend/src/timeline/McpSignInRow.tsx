import { PlugIcon } from "@/components/icons";
import { McpSignInControls, type McpSignInView } from "@/features/connections/McpSignInControls";
import { connectedCopy, failureCopy, providerCopy, requiredReasonCopy } from "@/features/connections/copy";
import { useMcpSignIn } from "@/features/connections/useMcpSignIn";
import { ownSignInLock, useViewerId } from "@/features/connections/viewer";
import { cn } from "@/lib/cn";

import type { TimelineItem } from "./types";

type McpOAuthItem = Extract<TimelineItem, { kind: "mcp_oauth" }>;

// A hosted MCP server the agent needs the user to sign in to, as one updating card:
// "Sign in to <display name>", why, and where they'll approve access, with a cyan primary →
// "Finish signing in in the window that opened…" → green "Connected as … · N tools
// available" or red with the reason and "Try again". The folded mcp.oauth_* events are
// authoritative; the popup's message only gets there first.
export function McpSignInRow({
  item,
  tenantId,
  compact = false,
}: {
  item: McpOAuthItem;
  tenantId?: string;
  compact?: boolean;
}) {
  const name = item.serverName || item.serverId;
  // A per-user card is its person's own sign-in: anyone else sees the button off, and why.
  const viewerId = useViewerId(tenantId);
  const lockedReason = ownSignInLock(item, viewerId);
  const { state, signIn } = useMcpSignIn({
    serverId: item.serverId,
    serverName: name,
    conversationId: item.conversationId,
    tenantId,
    authoritative: { revision: item.revision, pending: item.status === "required" },
    locked: Boolean(lockedReason),
  });
  const view: McpSignInView = state.phase === "idle" ? item.status : state.phase;
  // A popup "connected" can land before the event that carries the account + tool count.
  const connectedText = item.status === "connected" ? connectedCopy(item.account, item.toolCount) : connectedCopy();
  const error =
    state.phase === "failed" ? state.error : failureCopy(item.error, item.errorDescription);
  const pending = view === "starting" || view === "waiting" || view === "redirecting";
  const dot =
    view === "connected" ? "bg-emerald-500" : view === "failed" ? "bg-red-500" : pending ? "bg-amber-400" : "bg-amber-500";
  const reasonLine =
    view === "connected" || view === "failed" ? null : requiredReasonCopy(item.reason, name, item.scopes);
  const providerLine = view === "connected" ? null : providerCopy(item.providerHost);

  return (
    <div className="flex justify-start">
      <div
        className={cn(
          "flex w-full items-start gap-2 rounded-xl border border-stone-200 bg-stone-50/80",
          compact ? "px-2.5 py-2" : "max-w-[85%] px-3 py-2.5",
        )}
        data-mcp-server={item.serverId}
      >
        <span className={cn("mt-[7px] h-2 w-2 shrink-0 rounded-full", dot, pending ? "animate-pulse" : "")} />
        <PlugIcon width={14} height={14} className="mt-[3px] shrink-0 text-stone-500" />
        <div className="min-w-0 flex-1">
          <p className="text-sm font-medium text-stone-800">{view === "connected" ? name : `Sign in to ${name}`}</p>
          {reasonLine ? (
            <p className="mt-0.5 text-xs text-stone-500" title={item.scopes.length ? item.scopes.join("\n") : undefined}>
              {reasonLine}
            </p>
          ) : null}
          {providerLine ? <p className="mt-0.5 text-[11px] text-stone-500">{providerLine}</p> : null}
          <McpSignInControls
            view={view}
            serverName={name}
            actionLabel={`Sign in to ${name}`}
            onSignIn={signIn}
            error={error}
            connectedText={connectedText}
            className={view === "connected" || view === "failed" ? "mt-1" : "mt-2"}
            lockedReason={lockedReason}
          />
        </div>
      </div>
    </div>
  );
}

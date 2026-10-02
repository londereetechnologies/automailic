import { useCallback, useEffect, useState } from "react";

import { PlugIcon } from "@/components/icons";
import {
  McpSignInButton,
  McpSignInLockedNote,
  McpSignInStatus,
  type McpSignInView,
} from "@/features/connections/McpSignInControls";
import {
  connectedCopy,
  failureCopy,
  groupProgressCopy,
  providerCopy,
  rowReasonCopy,
} from "@/features/connections/copy";
import { useMcpSignIn } from "@/features/connections/useMcpSignIn";
import { ownSignInLock, useViewerId } from "@/features/connections/viewer";
import { cn } from "@/lib/cn";

import { McpSignInRow } from "./McpSignInRow";
import type { McpOAuthServerState, TimelineItem } from "./types";

type McpOAuthGroupItem = Extract<TimelineItem, { kind: "mcp_oauth_group" }>;

const dotFor = (view: McpSignInView) =>
  view === "connected"
    ? "bg-emerald-500"
    : view === "failed"
      ? "bg-red-500"
      : view === "required"
        ? "bg-amber-500"
        : "bg-amber-400 animate-pulse";

// Servers the agent asked for together (one sign-in call, one group_id) as a single
// "Connect your tools" card: a header with the progress ("1 of 3 connected") and no button,
// then a row per server with its display name, why, where access is approved, and its own
// Sign in — one cyan primary per row. Each row runs its own sign-in; starting one takes the
// shared sign-in window over from any other, so only one popup flow runs at a time.
// A group of one is just that server's card.
export function McpSignInGroupCard({
  item,
  tenantId,
  compact = false,
}: {
  item: McpOAuthGroupItem;
  tenantId?: string;
  compact?: boolean;
}) {
  if (item.peak <= 1 && item.servers.length === 1) {
    const only = item.servers[0];
    return (
      <McpSignInRow
        item={{ kind: "mcp_oauth", key: item.key, ts: item.ts, conversationId: item.conversationId, ...only }}
        tenantId={tenantId}
        compact={compact}
      />
    );
  }
  return <GroupCard item={item} tenantId={tenantId} compact={compact} />;
}

function GroupCard({ item, tenantId, compact }: { item: McpOAuthGroupItem; tenantId?: string; compact: boolean }) {
  // A row's popup can report "connected" before the event does; count those in the header.
  const [connectedHere, setConnectedHere] = useState<ReadonlySet<string>>(() => new Set());
  const reportConnected = useCallback((serverId: string, connected: boolean) => {
    setConnectedHere((prev) => {
      if (prev.has(serverId) === connected) return prev;
      const next = new Set(prev);
      if (connected) next.add(serverId);
      else next.delete(serverId);
      return next;
    });
  }, []);
  const total = item.servers.length;
  const done = item.servers.filter((s) => s.status === "connected" || connectedHere.has(s.serverId)).length;
  const allDone = total > 0 && done === total;
  const pad = compact ? "px-2.5 py-2" : "px-3 py-2.5";

  return (
    <div className="flex justify-start">
      <div
        className={cn("w-full rounded-xl border border-stone-200 bg-stone-50/80", compact ? "" : "max-w-[85%]")}
        data-mcp-group={item.groupId}
      >
        <div className={cn("flex items-center gap-2", pad)}>
          <span className={cn("h-2 w-2 shrink-0 rounded-full", allDone ? "bg-emerald-500" : "bg-amber-500")} />
          <PlugIcon width={14} height={14} className="shrink-0 text-stone-500" />
          <p className="min-w-0 flex-1 truncate text-sm font-medium text-stone-800">Connect your tools</p>
          <span className={cn("shrink-0 text-xs", allDone ? "text-emerald-600" : "text-stone-500")} role="status">
            {groupProgressCopy(done, total)}
          </span>
        </div>
        {item.servers.map((server) => (
          <GroupRow
            key={server.serverId}
            server={server}
            conversationId={item.conversationId}
            tenantId={tenantId}
            pad={pad}
            reportConnected={reportConnected}
          />
        ))}
      </div>
    </div>
  );
}

function GroupRow({
  server,
  conversationId,
  tenantId,
  pad,
  reportConnected,
}: {
  server: McpOAuthServerState;
  conversationId?: string;
  tenantId?: string;
  pad: string;
  reportConnected: (serverId: string, connected: boolean) => void;
}) {
  const name = server.serverName || server.serverId;
  // A per-user row is its person's own sign-in: anyone else sees the button off, and why.
  const viewerId = useViewerId(tenantId);
  const lockedReason = ownSignInLock(server, viewerId);
  const { state, signIn } = useMcpSignIn({
    serverId: server.serverId,
    serverName: name,
    conversationId,
    tenantId,
    authoritative: { revision: server.revision, pending: server.status === "required" },
    locked: Boolean(lockedReason),
  });
  const view: McpSignInView = state.phase === "idle" ? server.status : state.phase;

  const connectedByPopup = state.phase === "connected";
  useEffect(() => {
    reportConnected(server.serverId, connectedByPopup);
  }, [server.serverId, connectedByPopup, reportConnected]);
  useEffect(() => () => reportConnected(server.serverId, false), [server.serverId, reportConnected]);

  // A popup "connected" can land before the event that carries the account + tool count.
  const connectedText =
    server.status === "connected" ? connectedCopy(server.account, server.toolCount) : connectedCopy();
  const error = state.phase === "failed" ? state.error : failureCopy(server.error, server.errorDescription);
  const reason = view === "required" || view === "starting" ? rowReasonCopy(server.reason, server.scopes) : null;
  const provider = view === "connected" ? null : providerCopy(server.providerHost);

  return (
    <div className={cn("flex items-start gap-2 border-t border-stone-200", pad)} data-mcp-server={server.serverId}>
      <span className={cn("mt-[7px] h-2 w-2 shrink-0 rounded-full", dotFor(view))} />
      {/* under the header's plug icon, so names line up with "Connect your tools" */}
      <span className="w-[14px] shrink-0" aria-hidden="true" />
      <div className="min-w-0 flex-1">
        <p className="text-sm text-stone-800">{name}</p>
        {reason ? (
          <p className="mt-0.5 text-xs text-stone-500" title={server.scopes.length ? server.scopes.join("\n") : undefined}>
            {reason}
          </p>
        ) : null}
        <McpSignInStatus
          view={view}
          serverName={name}
          onSignIn={signIn}
          error={error}
          connectedText={connectedText}
          className="mt-0.5"
        />
        {provider ? <p className="mt-0.5 text-[11px] text-stone-500">{provider}</p> : null}
        {lockedReason && (view === "required" || view === "failed") ? (
          <McpSignInLockedNote reason={lockedReason} className="mt-1" />
        ) : null}
      </div>
      <McpSignInButton view={view} label="Sign in" onSignIn={signIn} lockedReason={lockedReason} className="shrink-0" />
    </div>
  );
}

import { useCallback, useEffect, useRef, useState } from "react";

import { MCP_OAUTH_MESSAGE_TYPE } from "@/lib/types";
import { VITALS_TIMING } from "@/lib/vitals";

import { listConnections } from "./api";
import type { ConnectionsResponse, MailboxConnectionRow, ToolConnectionRow } from "./types";
import { isMcpOAuthMessage } from "./useMcpSignIn";

// The Connections screen's data (Vitals API regime): the first load shows a skeleton only
// after 250 ms and says "taking longer than usual" after 8 s; later refreshes are quiet (the
// rows stay, a failure keeps them and says so). Rows refresh when a sign-in finishes anywhere
// (the callback page's message / BroadcastChannel), when `refreshKey` changes (the workspace
// passes its connection alerts), when the window regains focus, and after every action.

export type ConnectionsPhase = "idle" | "loading" | "slow" | "ready" | "error";

export interface UseConnections {
  data: ConnectionsResponse | null;
  phase: ConnectionsPhase;
  // The last load's failure (with data still shown when a quiet refresh failed).
  error: string | null;
  reload: () => void;
  // Put a fresh row from an action's response in place (no round trip).
  putTool: (row: ToolConnectionRow) => void;
  putMailbox: (row: MailboxConnectionRow) => void;
  dropApp: (appId: string) => void;
}

function message(err: unknown): string {
  return err instanceof Error && err.message ? err.message : "Something went wrong.";
}

export function useConnections(tenantId: string, { refreshKey }: { refreshKey?: string } = {}): UseConnections {
  const [data, setData] = useState<ConnectionsResponse | null>(null);
  const [phase, setPhase] = useState<ConnectionsPhase>("idle");
  const [error, setError] = useState<string | null>(null);
  const [nonce, setNonce] = useState(0);
  const reload = useCallback(() => setNonce((n) => n + 1), []);
  const hasData = useRef(false);
  hasData.current = data !== null;

  useEffect(() => {
    const controller = new AbortController();
    const timing = VITALS_TIMING.api;
    let settled = false;
    let timedOut = false;
    const quiet = hasData.current;
    const timers = quiet
      ? []
      : [
          setTimeout(() => !settled && setPhase("loading"), timing.showActiveAfter),
          setTimeout(() => !settled && setPhase("slow"), timing.softStall),
        ];
    const timeout = setTimeout(() => {
      timedOut = true;
      controller.abort();
    }, timing.hardStall);
    void (async () => {
      try {
        const next = await listConnections(tenantId || undefined, controller.signal);
        if (controller.signal.aborted) return;
        settled = true;
        setData(next);
        setError(null);
        setPhase("ready");
      } catch (err) {
        if (controller.signal.aborted && !timedOut) return; // superseded or unmounted
        settled = true;
        setError(timedOut ? "This is taking too long. Try again." : message(err));
        setPhase(quiet ? "ready" : "error");
      } finally {
        timers.forEach(clearTimeout);
        clearTimeout(timeout);
      }
    })();
    return () => {
      settled = true;
      controller.abort();
      timers.forEach(clearTimeout);
      clearTimeout(timeout);
    };
  }, [tenantId, nonce, refreshKey]);

  // A sign-in finished somewhere (this screen, an alert, a chat card): the callback page
  // posts to its opener and on a same-origin BroadcastChannel.
  useEffect(() => {
    const onMessage = (event: MessageEvent) => {
      if (event.origin === window.location.origin && isMcpOAuthMessage(event.data)) reload();
    };
    window.addEventListener("message", onMessage);
    let channel: BroadcastChannel | null = null;
    try {
      channel = "BroadcastChannel" in window ? new BroadcastChannel(MCP_OAUTH_MESSAGE_TYPE) : null;
      if (channel) channel.onmessage = (event) => isMcpOAuthMessage(event.data) && reload();
    } catch {
      channel = null;
    }
    return () => {
      window.removeEventListener("message", onMessage);
      channel?.close();
    };
  }, [reload]);

  // Back from another window (the sign-in popup, the provider's page): read the rows again.
  useEffect(() => {
    const onFocus = () => {
      if (!document.hidden) reload();
    };
    window.addEventListener("focus", onFocus);
    document.addEventListener("visibilitychange", onFocus);
    return () => {
      window.removeEventListener("focus", onFocus);
      document.removeEventListener("visibilitychange", onFocus);
    };
  }, [reload]);

  const putTool = useCallback((row: ToolConnectionRow) => {
    setData((current) =>
      current ? { ...current, tools: current.tools.map((item) => (item.id === row.id ? row : item)) } : current,
    );
  }, []);
  const putMailbox = useCallback((row: MailboxConnectionRow) => {
    setData((current) =>
      current ? { ...current, mailboxes: current.mailboxes.map((item) => (item.id === row.id ? row : item)) } : current,
    );
  }, []);
  const dropApp = useCallback((appId: string) => {
    setData((current) => (current ? { ...current, apps: current.apps.filter((item) => item.id !== appId) } : current));
  }, []);

  return { data, phase, error, reload, putTool, putMailbox, dropApp };
}

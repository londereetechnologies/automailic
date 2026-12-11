import { useEffect, useMemo, useRef, useState } from "react";

import type { StreamHealth } from "@/lib/vitals";
import { SEVERITY_RANK, SEVERITY_TOKENS } from "@/features/attention/alertTokens";
import { releaseAlert, useDecisionState } from "@/features/attention/decisions";
import type { Alert } from "@/features/attention/types";
import { isNotifiable, isNotifyEnabled, notify } from "@/lib/notify";

// Live cross-conversation alert stream. Mirrors lib/realtime.ts (fetch + ReadableStream so
// we can send X-Tenant-Id and read every `event: alert` frame), but the alert stream is a
// flat upsert: the endpoint cold-loads current alerts then live-tails. We key by id and drop
// terminal (resolved/expired) alerts from the active list, so the list trends to zero on its
// own — "empty = nothing needs me" (docs/alerts-and-visibility.md §8). Approvals decided from
// the queue are hidden optimistically until the stream resolves them (decisions.ts, §18), so the
// badge drops the moment an item is decided.

const TERMINAL = new Set(["resolved", "expired"]);

export interface AlertStreamState {
  alerts: Alert[]; // active, sorted by severity then recency
  badge: number; // needs-you count
  streamHealth: StreamHealth;
  // Apply an alert we already hold (e.g. the response to ack/resolve) without waiting for
  // the stream to echo it — the list otherwise looks stale until the next frame or reload.
  upsert: (alert: Alert) => void;
}

export function useAlertStream(tenantId: string): AlertStreamState {
  const [byId, setById] = useState<Record<string, Alert>>({});
  const [streamHealth, setStreamHealth] = useState<StreamHealth>("connecting");
  const healthRef = useRef<StreamHealth>("connecting");
  const setHealth = (h: StreamHealth) => {
    if (healthRef.current === h) return;
    healthRef.current = h;
    setStreamHealth(h);
  };

  const upsert = (alert: Alert) => {
    setById((prev) => {
      const next = { ...prev };
      if (TERMINAL.has(alert.state)) {
        delete next[alert.id];
      } else {
        next[alert.id] = alert;
      }
      return next;
    });
    if (TERMINAL.has(alert.state)) releaseAlert(alert.id);
  };

  useEffect(() => {
    // No tenant id on the client (the UI opened without ?tenantId=, e.g. through the Vite dev
    // server) is fine: like every other request, the server then resolves the workspace's
    // default tenant (or the session's pinned one).
    let stopped = false;
    let aborter: AbortController | null = null;
    let backoff = 1000;
    // Device notifications (lib/notify.ts): the last count seen per alert, so a cold load or a
    // replay after reconnecting never notifies twice for the same occurrence.
    const pageStartedAt = Date.now();
    const seenCounts = new Map<string, number>();

    const maybeNotify = (alert: Alert) => {
      const previous = seenCounts.get(alert.id);
      seenCounts.set(alert.id, Math.max(previous ?? 0, alert.count));
      // Only when the person isn't looking at this window: a visible, focused workspace
      // already shows the alert in the bell and the Attention view.
      if (document.hasFocus() || !isNotifyEnabled()) return;
      const needsYou = SEVERITY_TOKENS[alert.severity]?.needsYou ?? false;
      if (isNotifiable(alert, needsYou, previous, pageStartedAt)) void notify(alert);
    };

    const upsertLive = (alert: Alert) => {
      setById((prev) => {
        const next = { ...prev };
        if (TERMINAL.has(alert.state)) {
          delete next[alert.id];
        } else {
          next[alert.id] = alert;
        }
        return next;
      });
      if (TERMINAL.has(alert.state)) releaseAlert(alert.id);
    };

    const connect = async () => {
      if (stopped || document.hidden) return;
      aborter = new AbortController();
      try {
        const resp = await fetch("/api/alerts/stream", {
          headers: { Accept: "text/event-stream", ...(tenantId ? { "X-Tenant-Id": tenantId } : {}) },
          signal: aborter.signal,
        });
        if (!resp.ok || !resp.body) throw new Error(`alert stream ${resp.status}`);
        backoff = 1000;
        setHealth("live");
        const reader = resp.body.getReader();
        const decoder = new TextDecoder();
        let buf = "";
        while (!stopped) {
          const { value, done } = await reader.read();
          if (done) break;
          buf += decoder.decode(value, { stream: true });
          let idx: number;
          while ((idx = buf.indexOf("\n\n")) !== -1) {
            const frame = buf.slice(0, idx);
            buf = buf.slice(idx + 2);
            const alert = parseAlertFrame(frame);
            if (alert) {
              maybeNotify(alert);
              upsertLive(alert);
            }
          }
        }
      } catch (err) {
        if (stopped || (err instanceof DOMException && err.name === "AbortError")) return;
      } finally {
        aborter = null;
      }
      if (!stopped && !document.hidden) {
        const delay = backoff;
        backoff = Math.min(backoff * 2, 15000);
        setHealth(delay >= 15000 ? "offline" : "reconnecting");
        setTimeout(() => void connect(), delay);
      }
    };

    const onVisibility = () => {
      if (document.hidden) aborter?.abort();
      else if (!stopped) void connect();
    };

    // Load the current alerts once even while the page is hidden (a background tab — and the
    // desktop browser pane reports a freshly loaded page as hidden), so the bell and the
    // Attention view are right the moment they're looked at; live updates stream only while
    // the page is visible.
    const loadSnapshot = async () => {
      try {
        const resp = await fetch("/api/alerts", {
          headers: tenantId ? { "X-Tenant-Id": tenantId } : {},
        });
        if (!resp.ok) return;
        const body = (await resp.json()) as { alerts?: Alert[] };
        if (!stopped) {
          for (const alert of body.alerts ?? []) {
            seenCounts.set(alert.id, Math.max(seenCounts.get(alert.id) ?? 0, alert.count));
            upsertLive(alert);
          }
        }
      } catch {
        // The stream's own retry covers transient failures once the page is visible.
      }
    };

    document.addEventListener("visibilitychange", onVisibility);
    void loadSnapshot();
    void connect();
    return () => {
      stopped = true;
      document.removeEventListener("visibilitychange", onVisibility);
      aborter?.abort();
    };
  }, [tenantId]);

  const { hidden } = useDecisionState();
  const alerts = useMemo(() => {
    return Object.values(byId)
      .filter((alert) => !hidden.has(alert.id))
      .sort((a, b) => {
        const rank = SEVERITY_RANK[b.severity] - SEVERITY_RANK[a.severity];
        if (rank !== 0) return rank;
        return b.last_seen.localeCompare(a.last_seen);
      });
  }, [byId, hidden]);

  const badge = useMemo(
    () => alerts.filter((a) => SEVERITY_TOKENS[a.severity].needsYou).length,
    [alerts],
  );

  return { alerts, badge, streamHealth, upsert };
}

function parseAlertFrame(frame: string): Alert | null {
  const dataLines: string[] = [];
  for (const line of frame.split("\n")) {
    if (line.startsWith(":")) continue;
    if (line.startsWith("data:")) dataLines.push(line.slice(5).replace(/^ /, ""));
  }
  if (!dataLines.length) return null;
  try {
    return JSON.parse(dataLines.join("\n")) as Alert;
  } catch {
    return null;
  }
}

import { useEffect, useRef, useState } from "react";

import type { EventRecord } from "@/lib/types";
import type { StreamHealth } from "@/lib/vitals";


interface UseEventStreamArgs {
  conversationId: string | null;
  tenantId: string;
  // Cleared when a fresh stream opens for a (new) conversation — the consumer
  // resets its per-conversation transient state (e.g. a queued message) here.
  onReset: () => void;
  // Called once per event as it arrives (cold-load backfill, then live tail).
  onEvent: (event: EventRecord) => void;
  // Resume cursor to seed the very first request with — when the consumer already
  // holds cached events for this conversation, the backfill only sends events newer
  // than this sequence. Null/undefined = cold load from the start.
  initialCursor?: number | null;
}

// Transport health + liveness exposed to the UI (Vitals). `streamHealth` drives the
// stream-health banner; `lastEventAt` (bumped on every frame *and* keep-alive comment)
// is the heartbeat the agent-liveness watchdog reads to tell "working" from "stalled".
export interface StreamStatus {
  streamHealth: StreamHealth;
  lastEventAt: number | null;
  // Force an immediate reconnect (the offline banner's "Retry now"); the stream also
  // recovers on its own via capped backoff, this just skips the wait.
  retry: () => void;
}


// T07.A1 — stream a conversation's events over Server-Sent Events, replacing the
// old fixed-interval polling. Implemented with fetch + ReadableStream rather than
// the native EventSource so we can (a) send the X-Tenant-Id header and (b) capture
// every event regardless of its `event:` name (the backend tags each frame with the
// EventType, which EventSource.onmessage would silently drop). Replays missed events
// on reconnect via `after_sequence`, pauses while the tab is hidden, and reconnects
// with capped backoff.
export function useEventStream({ conversationId, tenantId, onReset, onEvent, initialCursor }: UseEventStreamArgs): StreamStatus {
  // Hold the latest callbacks/cursor in refs so changing them doesn't tear down the
  // stream. initialCursor is read once at effect start (the switch), capturing the
  // cached high-water mark for the conversation being opened.
  const onResetRef = useRef(onReset);
  const onEventRef = useRef(onEvent);
  const initialCursorRef = useRef(initialCursor);
  onResetRef.current = onReset;
  onEventRef.current = onEvent;
  initialCursorRef.current = initialCursor;

  // Transport health surfaced to the UI. No open conversation = nothing to connect to,
  // so we report "live" (idle-healthy) rather than a false "offline".
  const [streamHealth, setStreamHealth] = useState<StreamHealth>("connecting");
  const [lastEventAt, setLastEventAt] = useState<number | null>(null);
  // Mirror health in a ref so the connect loop can read/avoid redundant setState.
  const healthRef = useRef<StreamHealth>("connecting");
  const setHealth = (h: StreamHealth) => {
    if (healthRef.current === h) return;
    healthRef.current = h;
    setStreamHealth(h);
  };
  // Bump the heartbeat on every frame and keep-alive — the watchdog's liveness signal.
  const beat = () => setLastEventAt(Date.now());

  // Bumping this nonce re-runs the effect: a forced teardown + reconnect.
  const [retryNonce, setRetryNonce] = useState(0);
  const retry = () => setRetryNonce((n) => n + 1);

  useEffect(() => {
    if (!conversationId) {
      setHealth("live");
      return;
    }

    let stopped = false;
    let aborter: AbortController | null = null;
    // Highest event sequence folded in — the resume cursor across reconnects. Seeded
    // from the cache so the first backfill only pulls events newer than we hold.
    let cursor: number | null = initialCursorRef.current ?? null;
    let backoff = 1000;

    onResetRef.current();
    setHealth("connecting");

    // A hidden page holds no live stream (it reopens from the cursor when shown again) —
    // but a conversation opened while hidden (a background reload, or the return from a
    // same-tab sign-in in an embedded browser, which starts out hidden) still loads what it
    // has: it connects, takes the backfill burst, and pauses once the stream goes quiet.
    let pauseTimer: ReturnType<typeof setTimeout> | null = null;
    // Close the open stream now; the slot frees immediately so a quick hide→show reconnects.
    const pause = () => {
      const open = aborter;
      aborter = null;
      open?.abort();
    };
    const pauseWhenQuiet = () => {
      if (pauseTimer) clearTimeout(pauseTimer);
      pauseTimer = document.hidden ? setTimeout(pause, 1500) : null;
    };

    const connect = async () => {
      if (stopped || aborter) return; // one stream at a time
      const mine = new AbortController();
      aborter = mine;
      const params = new URLSearchParams();
      if (cursor != null) params.set("after_sequence", String(cursor));
      const qs = params.toString();
      const url = `/api/conversations/${encodeURIComponent(conversationId)}/events/stream${qs ? `?${qs}` : ""}`;
      try {
        const resp = await fetch(url, {
          headers: { Accept: "text/event-stream", ...(tenantId ? { "X-Tenant-Id": tenantId } : {}) },
          signal: mine.signal,
        });
        if (!resp.ok || !resp.body) throw new Error(`stream ${resp.status}`);
        backoff = 1000; // connected — reset backoff
        setHealth("live");
        beat();
        pauseWhenQuiet();
        const reader = resp.body.getReader();
        const decoder = new TextDecoder();
        let buf = "";
        while (!stopped) {
          const { value, done } = await reader.read();
          if (done) break;
          buf += decoder.decode(value, { stream: true });
          // SSE frames are separated by a blank line.
          let idx: number;
          while ((idx = buf.indexOf("\n\n")) !== -1) {
            const frame = buf.slice(0, idx);
            buf = buf.slice(idx + 2);
            beat(); // any frame — event or keep-alive comment — proves the stream is alive
            pauseWhenQuiet();
            const parsed = parseFrame(frame);
            if (!parsed) continue;
            // A chunk read just before teardown can carry several frames; once this
            // effect is stopped they belong to a conversation the user has left. Also
            // refuse any frame stamped with a different conversation — the callback ref
            // may already point at the newly opened chat's handler.
            if (stopped) break;
            const owner = (parsed.event as { conversation_id?: string | null }).conversation_id;
            if (owner && owner !== conversationId) continue;
            if (parsed.id != null) cursor = parsed.id;
            onEventRef.current(parsed.event);
          }
        }
      } catch (err) {
        if (stopped || (err instanceof DOMException && err.name === "AbortError")) return;
      } finally {
        if (aborter === mine) aborter = null;
      }
      // Stream ended or errored — reconnect with backoff unless paused/torn down. Once
      // backoff saturates the cap we've retried enough to call it offline; until then
      // it's a transient reconnect.
      if (!stopped && !document.hidden) {
        const delay = backoff;
        backoff = Math.min(backoff * 2, 15000);
        setHealth(delay >= 15000 ? "offline" : "reconnecting");
        setTimeout(() => void connect(), delay);
      }
    };

    const onVisibility = () => {
      if (document.hidden) {
        pause();
      } else if (!stopped) {
        pauseWhenQuiet(); // shown again: cancel a pending pause, keep the open stream
        void connect();
      }
    };

    document.addEventListener("visibilitychange", onVisibility);
    void connect();

    return () => {
      stopped = true;
      if (pauseTimer) clearTimeout(pauseTimer);
      document.removeEventListener("visibilitychange", onVisibility);
      aborter?.abort();
    };
    // retryNonce: a manual retry forces a fresh teardown + reconnect.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [conversationId, tenantId, retryNonce]);

  return { streamHealth, lastEventAt, retry };
}


// Parse one SSE frame into its `id` (sequence) and decoded event payload. Comment
// lines (`: keep-alive`) and frames without a data line yield null.
function parseFrame(frame: string): { id: number | null; event: EventRecord } | null {
  let id: number | null = null;
  const dataLines: string[] = [];
  for (const line of frame.split("\n")) {
    if (line.startsWith(":")) continue;
    if (line.startsWith("id:")) {
      const n = parseInt(line.slice(3).trim(), 10);
      if (!Number.isNaN(n)) id = n;
    } else if (line.startsWith("data:")) {
      dataLines.push(line.slice(5).replace(/^ /, ""));
    }
  }
  if (!dataLines.length) return null;
  try {
    return { id, event: JSON.parse(dataLines.join("\n")) as EventRecord };
  } catch {
    return null;
  }
}

/**
 * PluginPanel — the shared vertical companion panel.
 *
 * Renders as a single narrow column (~360px) with three zones:
 *   1. State strip (agent status · automation mode · pending count · connection dot)
 *   2. ConversationTimeline (surface="plugin-vertical")
 *   3. Fixed chat input
 *
 * Drives off a HostAdapter: onMessageChange → resolve context → load events.
 * API calls follow /api/plugin/* endpoints.
 */
import { useEffect, useMemo, useRef, useState } from "react";
import type { ReactElement } from "react";

import { apiRequest } from "@/lib/api";
import { pluginConversationActions } from "@/lib/conversationActions";
import type { ConversationSummary, EventRecord } from "@/lib/types";
import { cn } from "@/lib/cn";
import { StatusBeacon } from "@/components/StatusBeacon";
import { streamHealthToState, type StreamHealth } from "@/lib/vitals";
import { useAgentLiveness, type AgentPhase } from "@/lib/useAgentLiveness";
import { ConversationTimeline } from "@/timeline/ConversationTimeline";
import { buildTimeline, isAgentWorking } from "@/timeline/buildTimeline";
import { isInlinePreviewable, type FileChipData } from "@/timeline/files";
import type { TimelineItem } from "@/timeline/types";

import type { HostAdapter, MessageRef, PluginPanelProps } from "./contract";

// ---------------------------------------------------------------------------
// Types for /api/plugin/* responses
// ---------------------------------------------------------------------------

interface PluginInfoResponse {
  capabilities?: string[];
  badge_endpoint?: string;
}

interface PluginContextResponse {
  conversation?: ConversationSummary | null;
  message_id?: string | null;
}

interface PluginEventsResponse {
  events: EventRecord[];
}

interface PluginBadgeResponse {
  count?: number;
}

// Plugin transport health uses the shared Vitals StreamHealth shape so the connection
// dot here and the browser's stream-health banner speak the same vocabulary.
type AgentStatus = "idle" | "working" | "blocked";

// ---------------------------------------------------------------------------
// Helper: open a WebSocket for the plugin event stream
// ---------------------------------------------------------------------------

function openPluginStream(
  backendBaseUrl: string,
  conversationId: string,
  sessionToken: string,
): WebSocket {
  const base = backendBaseUrl.replace(/^http/, "ws").replace(/\/$/, "");
  const url = `${base}/api/plugin/conversations/${encodeURIComponent(conversationId)}/stream?session=${encodeURIComponent(sessionToken)}`;
  return new WebSocket(url);
}

// ---------------------------------------------------------------------------
// Main component
// ---------------------------------------------------------------------------

export function PluginPanel({ adapter, backendBaseUrl }: PluginPanelProps): ReactElement {
  // ── State ───────────────────────────────────────────────────────────────
  const [sessionToken, setSessionToken] = useState<string | null>(null);
  const [connectionStatus, setConnectionStatus] = useState<StreamHealth>("connecting");
  const [conversation, setConversation] = useState<ConversationSummary | null>(null);
  const [events, setEvents] = useState<EventRecord[]>([]);
  const [pendingCount, setPendingCount] = useState(0);
  const [automationMode, setAutomationMode] = useState<string | null>(null);
  const [chatInput, setChatInput] = useState("");
  const [sending, setSending] = useState(false);
  const [currentMessageRef, setCurrentMessageRef] = useState<MessageRef | null>(
    adapter.currentMessage(),
  );
  // The ID we resolved for the currently-viewed message (used for anchoring).
  const [anchorMessageId, setAnchorMessageId] = useState<string | null>(null);
  const [sessionError, setSessionError] = useState<string | null>(null);

  const endRef = useRef<HTMLDivElement>(null);
  const pollRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const streamRef = useRef<WebSocket | null>(null);
  const lastSeqRef = useRef<number | null>(null);
  const inFlightRef = useRef(false);

  const theme = adapter.hostTheme();

  // The cross-surface conversation action verbs (chat / approve / mode), shared with
  // the browser workspace via the same ConversationActions shape. Null until the
  // backend session is acquired.
  const actions = useMemo(
    () => (sessionToken ? pluginConversationActions(backendBaseUrl, sessionToken) : null),
    [backendBaseUrl, sessionToken],
  );

  // ── Session acquisition ──────────────────────────────────────────────────
  useEffect(() => {
    let cancelled = false;
    void (async () => {
      try {
        setConnectionStatus("connecting");
        const st = await adapter.acquireBackendSession();
        if (cancelled) return;
        setSessionToken(st.token);

        // Ping /api/plugin/info to verify the session and get capabilities.
        await apiRequest<PluginInfoResponse>(`${backendBaseUrl}/api/plugin/info`, {
          plugin: true,
          pluginSessionToken: st.token,
          tenant: false,
        });
        if (!cancelled) setConnectionStatus("live");
      } catch (err) {
        if (!cancelled) {
          setConnectionStatus("offline");
          setSessionError(err instanceof Error ? err.message : "Failed to connect.");
        }
      }
    })();
    return () => { cancelled = true; };
  }, [adapter, backendBaseUrl]);

  // ── Message-change subscription ──────────────────────────────────────────
  useEffect(() => {
    const unsub = adapter.onMessageChange((ref) => {
      setCurrentMessageRef(ref);
    });
    return unsub;
  }, [adapter]);

  // ── Context resolution on message change ─────────────────────────────────
  useEffect(() => {
    if (!sessionToken || !currentMessageRef) return;
    let cancelled = false;
    void (async () => {
      try {
        const params = new URLSearchParams({
          provider: adapter.provider(),
        });
        if (currentMessageRef.messageId) params.set("messageId", currentMessageRef.messageId);
        if (currentMessageRef.internetMessageId) params.set("internetMessageId", currentMessageRef.internetMessageId);
        if (currentMessageRef.threadId) params.set("threadId", currentMessageRef.threadId);
        if (currentMessageRef.mailboxId) params.set("mailboxId", currentMessageRef.mailboxId);

        const ctx = await apiRequest<PluginContextResponse>(
          `${backendBaseUrl}/api/plugin/context?${params.toString()}`,
          { plugin: true, pluginSessionToken: sessionToken, tenant: false },
        );
        if (cancelled) return;
        setConversation(ctx.conversation ?? null);
        setAutomationMode(ctx.conversation?.automation_mode ?? null);
        setPendingCount(ctx.conversation?.pending_approvals ?? 0);
        setAnchorMessageId(ctx.message_id ?? null);
        if (ctx.conversation) {
          // Load events for this conversation fresh.
          lastSeqRef.current = null;
          setEvents([]);
          await loadEvents(ctx.conversation.conversation_id, sessionToken, true);
        } else {
          setEvents([]);
        }
      } catch {
        // Transient context resolution failure — keep previous state.
      }
    })();
    return () => { cancelled = true; };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sessionToken, currentMessageRef]);

  // ── Event polling + WS stream ────────────────────────────────────────────
  async function loadEvents(
    conversationId: string,
    token: string,
    reset = false,
  ) {
    const sinceSeq = reset ? null : lastSeqRef.current;
    if (reset) lastSeqRef.current = null;
    const query = sinceSeq != null ? `?since_sequence=${sinceSeq}` : "";
    try {
      const payload = await apiRequest<PluginEventsResponse>(
        `${backendBaseUrl}/api/plugin/conversations/${encodeURIComponent(conversationId)}/events${query}`,
        { plugin: true, pluginSessionToken: token, tenant: false },
      );
      const incoming = payload.events || [];
      for (const ev of incoming) {
        const seq = (ev as { sequence?: number | null }).sequence;
        if (typeof seq === "number" && (lastSeqRef.current == null || seq > lastSeqRef.current)) {
          lastSeqRef.current = seq;
        }
      }
      if (reset) {
        setEvents(incoming);
      } else if (incoming.length) {
        setEvents((prev) => [...prev, ...incoming]);
      }
    } catch {
      // Transient; retry on next interval.
    }
  }

  useEffect(() => {
    if (!sessionToken || !conversation) return;
    const convId = conversation.conversation_id;
    const token = sessionToken;

    // Poll on an interval.
    pollRef.current = setInterval(() => {
      void loadEvents(convId, token);
      // Also refresh badge count.
      void apiRequest<PluginBadgeResponse>(`${backendBaseUrl}/api/plugin/badge`, {
        plugin: true,
        pluginSessionToken: token,
        tenant: false,
      }).then((r) => setPendingCount(r.count ?? 0)).catch(() => undefined);
    }, 3000);

    // Open WS stream.
    try {
      const ws = openPluginStream(backendBaseUrl, convId, token);
      ws.onmessage = () => void loadEvents(convId, token);
      ws.onerror = () => { /* fall back to polling */ };
      ws.onclose = () => { streamRef.current = null; };
      streamRef.current = ws;
    } catch {
      streamRef.current = null;
    }

    return () => {
      if (pollRef.current) clearInterval(pollRef.current);
      if (streamRef.current) {
        streamRef.current.close();
        streamRef.current = null;
      }
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sessionToken, conversation?.conversation_id]);

  // ── Scroll to bottom on new events ───────────────────────────────────────
  useEffect(() => {
    endRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [events.length]);

  // ── Timeline derivations ─────────────────────────────────────────────────
  const timelineItems: TimelineItem[] = useMemo(() => {
    const items = buildTimeline(events);
    return items;
  }, [events]);

  const agentWorking = useMemo(() => isAgentWorking(events), [events]);
  // Stall escalation, keyed off event arrivals and gated on the plugin's transport
  // health (connectionStatus) so a dead socket isn't mistaken for a stuck agent.
  const { phase: agentPhase, keepWaiting } = useAgentLiveness({
    agentWorking,
    eventSignal: events.length,
    streamHealth: connectionStatus,
  });

  const agentStatus: AgentStatus = agentWorking
    ? "working"
    : (conversation?.pending_approvals ?? pendingCount) > 0
      ? "blocked"
      : "idle";

  // ── Chat send ────────────────────────────────────────────────────────────
  async function sendMessage() {
    const text = chatInput.trim();
    if (!text || !conversation || !sessionToken || !actions || inFlightRef.current) return;
    inFlightRef.current = true;
    setSending(true);
    setChatInput("");
    try {
      await actions.chat(conversation.conversation_id, text);
      await loadEvents(conversation.conversation_id, sessionToken);
    } catch {
      setChatInput(text);
    } finally {
      inFlightRef.current = false;
      setSending(false);
    }
  }

  // ── Approval resolution ───────────────────────────────────────────────────
  async function resolveApproval(requestId: string, action: "approve" | "deny") {
    if (!conversation || !sessionToken || !actions || !requestId) return;
    try {
      await actions.resolveApproval(conversation.conversation_id, requestId, action);
      await loadEvents(conversation.conversation_id, sessionToken);
    } catch {
      // Transient.
    }
  }

  // ── File chips (Preview / Download) ──────────────────────────────────────
  // The plugin authenticates with a session HEADER, which a plain link can't carry — so
  // fetch the exact bytes (pinned version) and open them as a blob. The session token never
  // appears in a URL. Only PDFs / raster images open as themselves; anything else is handed
  // over as an opaque download so nothing can render as a document in the panel's origin.
  function openFile(file: FileChipData, { inline }: { inline: boolean }) {
    if (!conversation || !sessionToken || !file.fileRef) return;
    // Open the preview tab inside the click so popup blockers allow it; fill it when ready.
    const tab = inline ? window.open("", "_blank") : null;
    if (tab) tab.opener = null;
    const params = new URLSearchParams({ ref: file.fileRef });
    if (file.version != null) params.set("version", String(file.version));
    if (inline) params.set("disposition", "inline");
    const url = `${backendBaseUrl}/api/plugin/conversations/${encodeURIComponent(conversation.conversation_id)}/files/content?${params.toString()}`;
    void (async () => {
      try {
        const res = await fetch(url, { headers: { "X-Plugin-Session": sessionToken } });
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const blob = await res.blob();
        const previewable = inline && isInlinePreviewable(blob.type);
        const objectUrl = URL.createObjectURL(new Blob([blob], { type: previewable ? blob.type : "application/octet-stream" }));
        if (tab && previewable) {
          tab.location.href = objectUrl;
        } else {
          tab?.close();
          const anchor = document.createElement("a");
          anchor.href = objectUrl;
          anchor.download = file.filename;
          anchor.click();
        }
        window.setTimeout(() => URL.revokeObjectURL(objectUrl), 60_000);
      } catch {
        tab?.close();
      }
    })();
  }

  // ── Mode toggle ───────────────────────────────────────────────────────────
  async function toggleMode() {
    if (!conversation || !actions) return;
    const next = automationMode === "automated" ? "assisted" : "automated";
    try {
      await actions.setMode(conversation.conversation_id, next);
      setAutomationMode(next);
    } catch {
      // Transient.
    }
  }

  const canSend = chatInput.trim().length > 0 && !agentWorking && !sending && !!conversation;

  // ── Reveal handler ────────────────────────────────────────────────────────
  function handleReveal(messageId: string) {
    if (adapter.revealMessage) {
      adapter.revealMessage({ messageId });
    }
  }

  // ── Start agent ───────────────────────────────────────────────────────────
  async function startAgent() {
    if (!sessionToken || !currentMessageRef) return;
    try {
      // POST /api/plugin/session creates or resuming a conversation for this message.
      const params = new URLSearchParams({ provider: adapter.provider() });
      if (currentMessageRef.messageId) params.set("messageId", currentMessageRef.messageId);
      const ctx = await apiRequest<PluginContextResponse>(
        `${backendBaseUrl}/api/plugin/context?${params.toString()}&create=true`,
        { plugin: true, pluginSessionToken: sessionToken, tenant: false },
      );
      setConversation(ctx.conversation ?? null);
      setAnchorMessageId(ctx.message_id ?? null);
      if (ctx.conversation) {
        lastSeqRef.current = null;
        setEvents([]);
        await loadEvents(ctx.conversation.conversation_id, sessionToken, true);
      }
    } catch {
      // Transient.
    }
  }

  // ── Render ───────────────────────────────────────────────────────────────
  const isDark = theme === "dark";

  if (connectionStatus === "connecting") {
    return (
      <div className={cn("flex h-full w-full flex-col items-center justify-center gap-2", isDark ? "bg-stone-900 text-stone-300" : "bg-white text-stone-500")}>
        <div className="h-4 w-4 animate-spin rounded-full border-2 border-[var(--ac-accent)] border-t-transparent" />
        <span className="text-xs">Connecting…</span>
      </div>
    );
  }

  if (connectionStatus === "offline") {
    return (
      <div className={cn("flex h-full w-full flex-col items-center justify-center gap-2 p-4", isDark ? "bg-stone-900 text-stone-300" : "bg-white text-stone-500")}>
        <p className="text-sm text-red-600">Connection failed</p>
        {sessionError ? <p className="text-center text-xs text-stone-400">{sessionError}</p> : null}
      </div>
    );
  }

  return (
    <div
      className={cn(
        "flex h-full w-full flex-col overflow-hidden",
        isDark ? "bg-stone-900 text-stone-100" : "bg-white text-stone-900",
      )}
    >
      {/* ── State strip ─────────────────────────────────────────────────── */}
      <StateStrip
        agentStatus={agentStatus}
        agentPhase={agentPhase}
        automationMode={automationMode}
        pendingCount={pendingCount}
        connectionStatus={connectionStatus}
        onToggleMode={() => void toggleMode()}
        isDark={isDark}
      />

      {/* ── Timeline ────────────────────────────────────────────────────── */}
      <div className="min-h-0 flex-1 overflow-y-auto px-2 py-2">
        {!conversation ? (
          <EmptyState
            hasMessage={!!currentMessageRef}
            onStartAgent={() => void startAgent()}
            isDark={isDark}
          />
        ) : timelineItems.length === 0 && !agentWorking ? (
          <p className={cn("py-6 text-center text-xs", isDark ? "text-stone-500" : "text-stone-400")}>
            No activity yet on this thread.
          </p>
        ) : (
          <ConversationTimeline
            items={timelineItems}
            surface="plugin-vertical"
            agentWorking={agentWorking}
            agentPhase={agentPhase}
            onKeepWaiting={keepWaiting}
            userRoles={[]}
            onResolveApproval={resolveApproval}
            onOpenFile={openFile}
            currentMessageId={anchorMessageId}
            onRevealMessage={adapter.revealMessage ? handleReveal : undefined}
          />
        )}
        <div ref={endRef} />
      </div>

      {/* ── Chat input ──────────────────────────────────────────────────── */}
      <div
        className={cn(
          "shrink-0 border-t px-2 py-2",
          isDark ? "border-stone-700 bg-stone-900" : "border-stone-200 bg-white",
        )}
      >
        <div
          className={cn(
            "flex items-end gap-1.5 rounded-xl border px-3 py-2",
            isDark ? "border-stone-600 bg-stone-800" : "border-stone-200 bg-stone-50",
          )}
        >
          <textarea
            className={cn(
              "min-h-[36px] max-h-28 flex-1 resize-none bg-transparent text-xs outline-none placeholder:text-stone-400",
              isDark ? "text-stone-100" : "text-stone-800",
            )}
            rows={1}
            value={chatInput}
            onChange={(e) => setChatInput(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && !e.shiftKey) {
                e.preventDefault();
                if (canSend) void sendMessage();
              }
            }}
            placeholder={conversation ? "Message agent…" : "Start agent to chat…"}
            disabled={!conversation}
          />
          <button
            type="button"
            onClick={() => void sendMessage()}
            disabled={!canSend}
            aria-label="Send"
            className="flex h-7 w-7 shrink-0 items-center justify-center rounded-lg transition disabled:cursor-default disabled:opacity-40"
            style={canSend ? { background: "var(--ac-accent)", color: "#fff" } : undefined}
          >
            <svg width="12" height="12" viewBox="0 0 16 16" aria-hidden="true">
              <path
                d="M8 13V3M8 3l-4 4M8 3l4 4"
                fill="none"
                stroke="currentColor"
                strokeWidth="2"
                strokeLinecap="round"
                strokeLinejoin="round"
              />
            </svg>
          </button>
        </div>
      </div>
    </div>
  );
}


// ---------------------------------------------------------------------------
// Sub-components
// ---------------------------------------------------------------------------

function StateStrip({
  agentStatus,
  agentPhase,
  automationMode,
  pendingCount,
  connectionStatus,
  onToggleMode,
  isDark,
}: {
  agentStatus: AgentStatus;
  agentPhase: AgentPhase;
  automationMode: string | null;
  pendingCount: number;
  connectionStatus: StreamHealth;
  onToggleMode: () => void;
  isDark: boolean;
}) {
  // While working, the dot/label escalate with the stall watchdog (active → stalled →
  // stuck); otherwise they reflect blocked / idle.
  const stalledOrStuck = agentStatus === "working" && agentPhase !== "active";
  const statusColor =
    agentStatus === "working"
      ? agentPhase === "stuck"
        ? "bg-amber-600"
        : agentPhase === "stalled"
          ? "bg-amber-500"
          : "bg-amber-400"
      : agentStatus === "blocked"
        ? "bg-orange-500"
        : "bg-emerald-500";

  const statusLabel =
    agentStatus === "working"
      ? agentPhase === "stuck"
        ? "Not responding"
        : agentPhase === "stalled"
          ? "Still working…"
          : "Working"
      : agentStatus === "blocked"
        ? "Blocked"
        : "Idle";

  return (
    <div
      className={cn(
        "flex shrink-0 items-center gap-2 border-b px-3 py-1.5 text-[11px]",
        isDark ? "border-stone-700 bg-stone-800 text-stone-300" : "border-stone-200 bg-stone-50 text-stone-600",
      )}
    >
      {/* Agent status dot + label — pulses while actively working, settles on stall. */}
      <span
        className={cn(
          "h-1.5 w-1.5 shrink-0 rounded-full",
          statusColor,
          agentStatus === "working" && !stalledOrStuck ? "animate-pulse" : "",
        )}
      />
      <span className="shrink-0">{statusLabel}</span>

      {/* Pending count badge */}
      {pendingCount > 0 ? (
        <span className="rounded-full bg-orange-500 px-1.5 py-0.5 text-[10px] font-semibold text-on-accent">
          {pendingCount}
        </span>
      ) : null}

      {/* Spacer */}
      <span className="flex-1" />

      {/* Mode toggle */}
      {automationMode ? (
        <button
          type="button"
          onClick={onToggleMode}
          className={cn(
            "rounded-full px-2 py-0.5 text-[10px] font-medium transition",
            isDark ? "bg-stone-700 hover:bg-stone-600" : "bg-stone-200 hover:bg-stone-300",
          )}
          title="Toggle automation mode"
        >
          {automationMode}
        </button>
      ) : null}

      {/* Connection dot — shared Vitals beacon (glyph only). */}
      <span title={`Connection: ${connectionStatus}`}>
        <StatusBeacon state={streamHealthToState(connectionStatus)} showLabel={false} />
      </span>
    </div>
  );
}

function EmptyState({
  hasMessage,
  onStartAgent,
  isDark,
}: {
  hasMessage: boolean;
  onStartAgent: () => void;
  isDark: boolean;
}) {
  return (
    <div className="flex h-full flex-col items-center justify-center gap-3 px-4 py-10 text-center">
      <p className={cn("text-xs", isDark ? "text-stone-400" : "text-stone-500")}>
        {hasMessage
          ? "No automation on this thread."
          : "Open an email to see automation activity."}
      </p>
      {hasMessage ? (
        <div className="flex flex-col gap-1.5">
          <button
            type="button"
            onClick={onStartAgent}
            className="rounded-lg px-4 py-2 text-xs font-semibold text-on-accent"
            style={{ background: "var(--ac-accent)" }}
          >
            Start agent
          </button>
          <button
            type="button"
            onClick={onStartAgent}
            className={cn(
              "rounded-lg border px-4 py-2 text-xs font-medium",
              isDark
                ? "border-stone-600 text-stone-300 hover:bg-stone-700"
                : "border-stone-300 text-stone-600 hover:bg-stone-50",
            )}
          >
            Watch this thread
          </button>
        </div>
      ) : null}
    </div>
  );
}

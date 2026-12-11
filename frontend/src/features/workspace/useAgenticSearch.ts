import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import {
  createSearch,
  dismissSearch,
  requerySearch,
  searchApprove,
  searchChat,
  searchEvents,
  searchStream,
} from "@/lib/api";
import type {
  EventRecord,
  SearchFilter,
  SearchResult,
  SearchSession,
  SearchState,
} from "@/lib/types";
import { buildTimeline, isAgentWorking } from "@/timeline";

// Search tool names — must match search_tools.py registrations (WS-A).
const SEARCH_QUERY_TOOL = "search.query";
const SEARCH_REVEAL_TOOL = "search.reveal";
// A reveal is signaled either by a dedicated domain event or by a completed
// `search.reveal` tool call; both carry `agent_message_id`.
const SEARCH_REVEAL_EVENT = "search.reveal";
const TOOL_COMPLETED = "tool.call_completed";

// Map a raw `search.query` result entry (snake_case) to our camelCased SearchResult.
function toSearchResult(raw: Record<string, unknown>): SearchResult | null {
  const agentMessageId = raw.agent_message_id ? String(raw.agent_message_id) : "";
  if (!agentMessageId) return null;
  const tags = Array.isArray(raw.tags) ? (raw.tags as unknown[]).map(String) : [];
  return {
    agentMessageId,
    conversationId: String(raw.conversation_id ?? ""),
    mailboxId: String(raw.mailbox_id ?? ""),
    subject: String(raw.subject ?? ""),
    snippet: String(raw.snippet ?? ""),
    summary: raw.summary != null ? String(raw.summary) : null,
    brief: raw.brief != null ? String(raw.brief) : null,
    from: String(raw.from ?? ""),
    fromName: raw.from_name != null ? String(raw.from_name) : null,
    date: String(raw.date ?? ""),
    tags,
    pendingTool: raw.pending_tool != null ? String(raw.pending_tool) : null,
    score: typeof raw.score === "number" ? raw.score : 0,
  };
}

// Map a raw `{ results: [...] }` payload to mapped SearchResult rows.
function mapRows(rows: unknown): SearchResult[] {
  if (!Array.isArray(rows)) return [];
  return rows
    .map((r) => (r && typeof r === "object" ? toSearchResult(r as Record<string, unknown>) : null))
    .filter((r): r is SearchResult => r !== null);
}

// Pull the latest `search.query` result out of the event stream: its mapped rows AND
// the resolved `filter` echo the backend now returns (US-OTQ-F05). The most recent
// query wins, so an agent refinement replaces earlier results — and re-seeds the live
// queue with a fresh membership baseline + replay filter.
function extractAgentQuery(events: EventRecord[]): { results: SearchResult[]; filter: SearchFilter | null } | null {
  for (let i = events.length - 1; i >= 0; i--) {
    const ev = events[i];
    if (ev.type !== TOOL_COMPLETED) continue;
    const payload = (ev.payload || {}) as Record<string, unknown>;
    if (String(payload.tool_name ?? "") !== SEARCH_QUERY_TOOL) continue;
    const result = payload.result;
    if (!result || typeof result !== "object") continue;
    const obj = result as Record<string, unknown>;
    const filter = obj.filter && typeof obj.filter === "object" ? (obj.filter as SearchFilter) : null;
    return { results: mapRows(obj.results), filter };
  }
  return null;
}

// Detect an approved reveal: the newest `search.reveal` domain event, or a completed
// `search.reveal` tool call (post-approval), returning its target `agent_message_id`.
function extractRevealTarget(events: EventRecord[]): string | null {
  for (let i = events.length - 1; i >= 0; i--) {
    const ev = events[i];
    const payload = (ev.payload || {}) as Record<string, unknown>;
    if (ev.type === SEARCH_REVEAL_EVENT && payload.agent_message_id) {
      return String(payload.agent_message_id);
    }
    if (ev.type === TOOL_COMPLETED && String(payload.tool_name ?? "") === SEARCH_REVEAL_TOOL) {
      const result = payload.result;
      const fromResult =
        result && typeof result === "object"
          ? (result as Record<string, unknown>).agent_message_id
          : undefined;
      const target = fromResult ?? payload.agent_message_id;
      if (target) return String(target);
    }
  }
  return null;
}

// The folder/mailbox/chat the user is viewing when a search starts — seeded as the
// search's origin and restored when the search is dismissed.
interface SearchOrigin {
  folder: { id: string; name: string } | null;
  mailboxId: string | null;
  conversationId: string | null;
}

// Agentic inbox search (WS-C, docs/agentic-search.md §4.3). Owns the four-state
// machine, the ephemeral search conversation + its event stream (WS with a polling
// fallback), the result list / agent timeline derived from that stream, and the
// reveal target. Kept self-contained so an active search never disturbs the main
// thread/chat view it overlays.
export function useAgenticSearch({
  tenantId,
  origin,
  onRestoreOrigin,
}: {
  tenantId: string;
  // Read at submit time to seed the search's origin (captured per render).
  origin: SearchOrigin;
  // Restore the pre-search folder/chat selection when the search is dismissed.
  onRestoreOrigin: (mailboxId: string, folder: { id: string; name: string }) => void;
}) {
  const [searchState, setSearchState] = useState<SearchState>("idle");
  const [searchDraft, setSearchDraft] = useState("");
  const [searchSession, setSearchSession] = useState<SearchSession | null>(null);
  const [searchEventList, setSearchEventList] = useState<EventRecord[]>([]);
  const [searchChatInput, setSearchChatInput] = useState("");
  const [searchSending, setSearchSending] = useState(false);
  const [revealedId, setRevealedId] = useState<string | null>(null);
  // The live operator task queue (Domain 12): seeded from the agent's results, then
  // maintained by navigation-triggered re-evaluation (requery + diff). Distinct from the
  // agent-derived results so a re-query result isn't clobbered by a stream refresh.
  const [queueResults, setQueueResults] = useState<SearchResult[]>([]);
  // The queued conversation the operator currently has OPEN. Pinned: it is never evicted
  // while open (US-OTQ-F06) — re-evaluation runs only when they navigate off it.
  const [openQueueConversationId, setOpenQueueConversationId] = useState<string | null>(null);
  const [requerying, setRequerying] = useState(false);
  const searchSocketRef = useRef<WebSocket | null>(null);
  const searchPollRef = useRef<ReturnType<typeof setInterval> | null>(null);
  // Signature of the last agent result set we seeded the queue from, so a NEW agent
  // query (operator refined it) replaces the queue, but a stream refresh of the same
  // query — or a manual re-query — does not.
  const agentSeedSigRef = useRef<string | null>(null);
  // Latest captured replay filter, read by requery without re-rendering closures.
  const filterRef = useRef<SearchFilter | null>(null);
  // Mirror of the session for stable access inside requery (avoids stale closures).
  const sessionRef = useRef<SearchSession | null>(null);
  sessionRef.current = searchSession;

  function teardownSearchStream() {
    if (searchSocketRef.current) {
      searchSocketRef.current.close();
      searchSocketRef.current = null;
    }
    if (searchPollRef.current) {
      clearInterval(searchPollRef.current);
      searchPollRef.current = null;
    }
  }

  // Subscribe to the search conversation's live stream, with a polling fallback so
  // results/timeline still update if the WS isn't available. Both refresh the same
  // `searchEventList`.
  function subscribeSearch(conversationId: string) {
    teardownSearchStream();
    const refresh = async () => {
      try {
        const payload = await searchEvents(conversationId, tenantId);
        setSearchEventList(payload.events || []);
      } catch {
        /* transient; the next tick retries */
      }
    };
    void refresh();
    try {
      const socket = searchStream(conversationId, tenantId);
      socket.onmessage = () => void refresh();
      socket.onerror = () => {
        /* fall back to polling below */
      };
      searchSocketRef.current = socket;
    } catch {
      searchSocketRef.current = null;
    }
    searchPollRef.current = setInterval(() => void refresh(), 2000);
  }

  // Enter in the search bar: create the ephemeral search conversation seeded with the
  // current folder/mailbox/chat as origin, go RUNNING, and subscribe to its stream.
  // The folder/chat selection is remembered (in the session) but visually deselected.
  async function submitSearch() {
    const text = searchDraft.trim();
    if (!text) return;
    try {
      const { conversation } = await createSearch(
        {
          text,
          origin_folder: origin.folder?.id ?? null,
          origin_mailbox_id: origin.mailboxId,
          origin_conversation_id: origin.conversationId,
        },
        tenantId,
      );
      setSearchSession({
        conversationId: conversation.conversation_id,
        query: text,
        originFolder: origin.folder,
        originMailboxId: origin.mailboxId,
        filter: null,
      });
      setSearchEventList([]);
      setRevealedId(null);
      setQueueResults([]);
      setOpenQueueConversationId(null);
      agentSeedSigRef.current = null;
      filterRef.current = null;
      setSearchState("running");
      subscribeSearch(conversation.conversation_id);
    } catch {
      // Leave the draft intact so the user can retry; stay in IDLE.
    }
  }

  // Follow-up message to the search agent in the EXPANDED panel.
  async function sendSearchChat() {
    const text = searchChatInput.trim();
    if (!text || !searchSession || searchSending) return;
    setSearchSending(true);
    setSearchChatInput("");
    try {
      await searchChat(searchSession.conversationId, text, tenantId);
      const payload = await searchEvents(searchSession.conversationId, tenantId);
      setSearchEventList(payload.events || []);
    } catch {
      setSearchChatInput(text);
    } finally {
      setSearchSending(false);
    }
  }

  // Approve/deny a reveal (or any gated search tool) from the expanded timeline.
  async function resolveSearchApproval(requestId: string, action: "approve" | "deny") {
    if (!searchSession || !requestId) return;
    await searchApprove(searchSession.conversationId, requestId, action, tenantId);
    const payload = await searchEvents(searchSession.conversationId, tenantId);
    setSearchEventList(payload.events || []);
  }

  // `x`: tear down the ephemeral search conversation and restore the remembered
  // folder/chat selection, returning to IDLE.
  async function dismissActiveSearch() {
    const session = searchSession;
    teardownSearchStream();
    setSearchState("idle");
    setSearchSession(null);
    setSearchEventList([]);
    setSearchDraft("");
    setRevealedId(null);
    setQueueResults([]);
    setOpenQueueConversationId(null);
    agentSeedSigRef.current = null;
    filterRef.current = null;
    if (session) {
      // Restore the folder/chat the user was viewing before searching.
      if (session.originFolder && session.originMailboxId) {
        onRestoreOrigin(session.originMailboxId, session.originFolder);
      }
      try {
        await dismissSearch(session.conversationId, tenantId);
      } catch {
        /* best-effort cleanup; the backend reaps ephemeral search conversations */
      }
    }
  }

  function toggleSearchExpand() {
    setSearchState((prev) => (prev === "expanded" ? "collapsed" : "expanded"));
  }

  // Reset the search CONVERSATION: tear down the current ephemeral agent + all derived
  // state and return to a clean, ready-to-type bar — distinct from dismiss (which also
  // restores the pre-search folder). A reset starts a fresh agent on the next query, so
  // the prior conversation's context doesn't bleed into a new line of questioning.
  async function resetSearch() {
    const session = searchSession;
    teardownSearchStream();
    setSearchSession(null);
    setSearchEventList([]);
    setSearchDraft("");
    setSearchChatInput("");
    setRevealedId(null);
    setQueueResults([]);
    setOpenQueueConversationId(null);
    agentSeedSigRef.current = null;
    filterRef.current = null;
    setSearchState("idle");
    if (session) {
      try {
        await dismissSearch(session.conversationId, tenantId);
      } catch {
        /* best-effort; the backend reaps ephemeral search conversations */
      }
    }
  }

  // Search-conversation derivations: the agent's latest query (rows + replay filter),
  // the agent timeline (reuses the same fold as the thread panel), whether the search
  // agent is mid-run, and the reveal target broadcast by an approved `search.reveal`.
  const agentQuery = useMemo(() => extractAgentQuery(searchEventList), [searchEventList]);
  const searchTimeline = useMemo(() => buildTimeline(searchEventList), [searchEventList]);
  const searchAgentWorking = useMemo(() => isAgentWorking(searchEventList), [searchEventList]);
  const searchActive = searchState !== "idle";
  const searchRevealTarget = useMemo(() => extractRevealTarget(searchEventList), [searchEventList]);

  // Seed / re-seed the live queue from the agent. A NEW agent query (the operator
  // refined the search) replaces the queue with a fresh membership baseline and captures
  // its replay filter; a stream refresh of the SAME query — or a manual re-query — is
  // left alone (signature unchanged). Never reseed while a row is open (US-OTQ-F06).
  useEffect(() => {
    if (!agentQuery) return;
    const sig = `${JSON.stringify(agentQuery.filter)}|${agentQuery.results.map((r) => r.agentMessageId).join(",")}`;
    if (sig === agentSeedSigRef.current) return;
    if (openQueueConversationId) return;
    agentSeedSigRef.current = sig;
    filterRef.current = agentQuery.filter;
    setQueueResults(agentQuery.results);
    if (agentQuery.filter) {
      setSearchSession((prev) => (prev ? { ...prev, filter: agentQuery.filter } : prev));
    }
  }, [agentQuery, openQueueConversationId]);

  // Re-evaluate queue membership by replaying the captured filter — agent-less
  // (US-OTQ-F01). Full diff: the fresh result set IS the new queue (so newly-matching
  // conversations appear too — the story's insertion default), except a still-open row
  // is preserved until the operator navigates off it (US-OTQ-F02).
  const requeryQueue = useCallback(
    async (opts?: { keepOpenRow?: boolean }) => {
      const session = sessionRef.current;
      const filter = filterRef.current;
      if (!session || !filter) return;
      setRequerying(true);
      try {
        const fresh = await requerySearch(session.conversationId, filter, tenantId);
        const rows = mapRows(fresh.results);
        const pinnedId = opts?.keepOpenRow ? openQueueConversationId : null;
        setQueueResults((prev) => {
          if (!pinnedId) return rows;
          if (rows.some((r) => r.conversationId === pinnedId)) return rows;
          const pinned = prev.find((r) => r.conversationId === pinnedId);
          return pinned ? [...rows, pinned] : rows;
        });
      } catch {
        /* transient; membership re-evaluates again on the next navigation */
      } finally {
        setRequerying(false);
      }
    },
    [tenantId, openQueueConversationId],
  );

  // Operator opens a queued conversation to work it. Pin it so re-evaluation can't evict
  // it while open; the actual thread view is owned by WorkspacePage (T12.3).
  const openQueueConversation = useCallback((conversationId: string) => {
    setOpenQueueConversationId(conversationId);
  }, []);

  // Operator navigates off the open conversation (back to the queue / to another row):
  // THIS is the eviction boundary (US-OTQ-05). Clear the pin, then re-evaluate — a row
  // that stopped matching (e.g. its place_order was just approved) drops out now.
  const leaveQueueConversation = useCallback(async () => {
    setOpenQueueConversationId(null);
    await requeryQueue();
  }, [requeryQueue]);

  // When the agent approves a reveal, collapse the panel and pin the target row open;
  // <SearchResults> scrolls it into view. Reveal never silently navigates (D4) — it
  // always arrives via an approved tool call surfaced in the stream.
  useEffect(() => {
    if (!searchActive || !searchRevealTarget) return;
    setRevealedId(searchRevealTarget);
    setSearchState((prev) => (prev === "expanded" ? "collapsed" : prev));
  }, [searchActive, searchRevealTarget]);

  // Once a search is RUNNING and its first results land, settle into COLLAPSED so the
  // bar reads as a compact summary over the result list (docs §3: RUNNING → COLLAPSED).
  useEffect(() => {
    if (searchState === "running" && (queueResults.length || !searchAgentWorking)) {
      setSearchState("collapsed");
    }
  }, [searchState, queueResults.length, searchAgentWorking]);

  // Close the stream on unmount.
  useEffect(() => () => teardownSearchStream(), []);

  return {
    searchState,
    searchDraft,
    setSearchDraft,
    searchSession,
    searchChatInput,
    setSearchChatInput,
    searchSending,
    revealedId,
    // The live operator task queue (Domain 12). Kept under `searchResults` for the
    // existing call sites; it is now the re-evaluated queue, not a frozen snapshot.
    searchResults: queueResults,
    searchTimeline,
    searchAgentWorking,
    searchActive,
    submitSearch,
    sendSearchChat,
    resolveSearchApproval,
    dismissActiveSearch,
    toggleSearchExpand,
    resetSearch,
    // Operator task-queue controls (T12.3 wiring in WorkspacePage).
    openQueueConversationId,
    openQueueConversation,
    leaveQueueConversation,
    requeryQueue,
    requerying,
  };
}

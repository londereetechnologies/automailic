import { useCallback, useReducer, useRef } from "react";

import type { EventRecord } from "@/lib/types";


// Stable empty reference so a cache miss (or no open conversation) never churns
// the memos that read `events`.
const EMPTY: EventRecord[] = [];
// LRU cap — how many conversations' event lists we keep hot for instant switching.
const MAX_CACHED_CONVERSATIONS = 16;


interface CacheEntry {
  events: EventRecord[];
  // Highest sequence folded in — the resume cursor handed to the SSE stream so a
  // re-open backfills only events newer than what we already hold.
  cursor: number | null;
}

function seqOf(event: EventRecord): number | null {
  const seq = (event as { sequence?: number | null }).sequence;
  return seq != null ? seq : null;
}

// Append unless the event's sequence is already present — guards the overlap
// between the SSE backfill and the live tail (the server also de-dupes).
function mergeEvent(prev: EventRecord[], event: EventRecord): EventRecord[] {
  const seq = seqOf(event);
  if (seq != null && prev.some((e) => seqOf(e) === seq)) return prev;
  return [...prev, event];
}


export interface ConversationEventsApi {
  // The current conversation's events. Identity is stable until they actually
  // change, so timeline/drafts memos don't recompute on unrelated re-renders.
  events: EventRecord[];
  // Fold a streamed event into the current conversation's cache.
  appendEvent: (event: EventRecord) => void;
  // Drop a conversation's cached events (e.g. a freshly created chat reusing state).
  clearConversation: (conversationId: string) => void;
  // The cached resume cursor for a conversation. Seeds the SSE backfill so a
  // re-open fetches only newer-than-cached events; null = cold load from the start.
  cursorFor: (conversationId: string | null) => number | null;
}


// Per-conversation event cache (caching plan #1). Switching conversations renders
// the cached events synchronously — no empty flash, no full re-backfill — and the
// stream resumes from the cached cursor so only new events come down the wire.
export function useConversationEvents(conversationId: string | null): ConversationEventsApi {
  const cacheRef = useRef<Map<string, CacheEntry>>(new Map());
  const [, bump] = useReducer((n: number) => n + 1, 0);

  // Re-insert a key at the most-recent end and evict the oldest once over the cap
  // (Map preserves insertion order), so the cache can't grow without bound.
  const touch = (id: string, entry: CacheEntry) => {
    const cache = cacheRef.current;
    cache.delete(id);
    cache.set(id, entry);
    while (cache.size > MAX_CACHED_CONVERSATIONS) {
      const oldest = cache.keys().next().value as string | undefined;
      if (oldest === undefined || oldest === id) break;
      cache.delete(oldest);
    }
  };

  const appendEvent = useCallback(
    (event: EventRecord) => {
      // File the event under the conversation it BELONGS to, never merely the one that is
      // open. A stream torn down on switch can still deliver a few parsed events after the
      // selection moved; keying on the selection blended chat A's tail into chat B (fixed
      // only by a refresh). Events without an id fall back to the open conversation.
      const owner = (event as { conversation_id?: string | null }).conversation_id;
      const id = owner || conversationId;
      if (!id) return;
      const entry = cacheRef.current.get(id) ?? { events: EMPTY, cursor: null };
      const nextEvents = mergeEvent(entry.events, event);
      if (nextEvents === entry.events) return; // duplicate — no state change
      const seq = seqOf(event);
      touch(id, {
        events: nextEvents,
        cursor: seq != null ? Math.max(entry.cursor ?? 0, seq) : entry.cursor,
      });
      bump();
    },
    [conversationId],
  );

  const clearConversation = useCallback((id: string) => {
    if (cacheRef.current.delete(id)) bump();
  }, []);

  const cursorFor = useCallback(
    (id: string | null) => (id ? cacheRef.current.get(id)?.cursor ?? null : null),
    [],
  );

  // Derived during render → the new conversation's cached events appear in the same
  // commit that switches conversationId (instant), with no post-render reset flash.
  const events = conversationId ? cacheRef.current.get(conversationId)?.events ?? EMPTY : EMPTY;

  return { events, appendEvent, clearConversation, cursorFor };
}

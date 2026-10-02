import { useCallback, useReducer, useRef } from "react";

import type { ConversationSummary, ThreadMessage } from "@/lib/types";


// Stable empty reference so a cache miss never churns the ExpandedThread memo.
const EMPTY_MESSAGES: ThreadMessage[] = [];
// LRU cap per cache — how many threads we keep hot for instant re-open.
const MAX_CACHED_THREADS = 16;


// Re-insert a key at the most-recent end and evict the oldest once over the cap
// (Map preserves insertion order), bounding the cache.
function touch<V>(cache: Map<string, V>, key: string, value: V): void {
  cache.delete(key);
  cache.set(key, value);
  while (cache.size > MAX_CACHED_THREADS) {
    const oldest = cache.keys().next().value as string | undefined;
    if (oldest === undefined || oldest === key) break;
    cache.delete(oldest);
  }
}


export interface ThreadCacheApi {
  // The current conversation's cached emails (stable identity until they change),
  // derived during render so a re-open paints instantly.
  threadMessages: ThreadMessage[];
  // Store a conversation's freshly-loaded emails (cold load and revalidation).
  cacheThreadMessages: (conversationId: string, messages: ThreadMessage[]) => void;
  // Whether a conversation's emails are already cached (drives the loading screen).
  hasThreadMessages: (conversationId: string | null) => boolean;
  // Caching plan #3 — the thread-completion summary cached by thread grouping key,
  // so re-opening a recently-seen thread skips the mail-server round-trip.
  completionFor: (threadKey: string) => ConversationSummary | undefined;
  cacheCompletion: (threadKey: string, summary: ConversationSummary) => void;
}


// Thread caches (caching plan #2 + #3): stored emails keyed by conversation id, and
// thread-completion summaries keyed by thread grouping key. Stale-while-revalidate —
// the caller renders cached content immediately then refreshes in the background.
export function useThreadCache(conversationId: string | null): ThreadCacheApi {
  const messagesRef = useRef<Map<string, ThreadMessage[]>>(new Map());
  const completionRef = useRef<Map<string, ConversationSummary>>(new Map());
  // Only the messages cache feeds render (threadMessages), so only it needs a bump.
  const [, bump] = useReducer((n: number) => n + 1, 0);

  const cacheThreadMessages = useCallback((id: string, messages: ThreadMessage[]) => {
    touch(messagesRef.current, id, messages);
    bump();
  }, []);

  const hasThreadMessages = useCallback(
    (id: string | null) => (id ? messagesRef.current.has(id) : false),
    [],
  );

  const cacheCompletion = useCallback((threadKey: string, summary: ConversationSummary) => {
    touch(completionRef.current, threadKey, summary);
  }, []);

  const completionFor = useCallback(
    (threadKey: string) => completionRef.current.get(threadKey),
    [],
  );

  const threadMessages = conversationId
    ? messagesRef.current.get(conversationId) ?? EMPTY_MESSAGES
    : EMPTY_MESSAGES;

  return {
    threadMessages,
    cacheThreadMessages,
    hasThreadMessages,
    completionFor,
    cacheCompletion,
  };
}

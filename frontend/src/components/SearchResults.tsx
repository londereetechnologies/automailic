import { useEffect, useRef } from "react";

import { SenderAvatar } from "@/features/mail/StatusDot";
import { SkeletonList } from "@/components/Skeleton";
import { EmailBodyFrame } from "@/features/mail/EmailBodyFrame";
import { apiRequest } from "@/lib/api";
import { useAsync } from "@/lib/useAsync";
import { formatListDate, senderAvatar, senderDisplay } from "@/lib/format";
import { previewText } from "@/lib/preview";
import type { MessageDetailPayload, SearchResult, ThreadMessage } from "@/lib/types";

// The search results list — rendered in the conversation-list area in place of the
// folder's messages while a search is active (docs/agentic-search.md §4.3). Each row
// shows subject / sender / date / snippet / tags and, when the row is an open task,
// a `pendingTool` badge (the task-queue affordance). The `revealedId` row expands
// inline to show the full body and is scrolled into view — driven by an approved
// `search.reveal` event, never by a click.
export function SearchResults({
  results,
  loading,
  revealedId,
  tenantId,
  onOpen,
  emptyHint,
}: {
  results: SearchResult[];
  loading: boolean;
  revealedId: string | null;
  tenantId: string;
  // Operator opens a row to work it (Domain 12, T12.3). When provided, rows are
  // clickable and the inline read-only reveal is suppressed in favor of the full view.
  onOpen?: (result: SearchResult) => void;
  // Message shown when the queue is empty (e.g. "Queue clear ✓" once it drains).
  emptyHint?: string;
}) {
  if (!results.length) {
    // While the search agent works with nothing to show yet, shimmer placeholder rows
    // rather than a bare line of text.
    if (loading) return <SkeletonList variant="list" rows={4} />;
    return (
      <p className="px-5 py-3 text-xs text-stone-400">
        {emptyHint ?? "No matches yet. Refine your query or ask a follow-up."}
      </p>
    );
  }
  return (
    <div>
      {loading ? (
        <p className="px-5 py-2 text-[11px] text-stone-400">Refining results…</p>
      ) : null}
      {results.map((r) => (
        <SearchResultRow
          key={r.agentMessageId}
          result={r}
          revealed={r.agentMessageId === revealedId}
          tenantId={tenantId}
          onOpen={onOpen}
        />
      ))}
    </div>
  );
}


function SearchResultRow({
  result,
  revealed,
  tenantId,
  onOpen,
}: {
  result: SearchResult;
  revealed: boolean;
  tenantId: string;
  onOpen?: (result: SearchResult) => void;
}) {
  const rowRef = useRef<HTMLDivElement>(null);

  // On reveal: scroll the row into view (D4 — approved reveal navigates to the row).
  useEffect(() => {
    if (revealed) {
      rowRef.current?.scrollIntoView({ behavior: "smooth", block: "center" });
    }
  }, [revealed]);

  const display = senderDisplay(result.fromName, result.from);
  const avatar = senderAvatar(result.fromName, result.from);
  // An operator queue makes the whole row a button that opens the conversation to work
  // it (T12.3); without `onOpen` the row keeps its passive reveal-only behavior.
  const clickable = Boolean(onOpen);
  return (
    <div ref={rowRef} className={`border-b border-stone-100 ${revealed ? "bg-amber-50/40" : ""}`}>
      <div
        className={`flex items-start gap-3 px-5 py-3 ${clickable ? "cursor-pointer transition hover:bg-stone-50" : ""}`}
        onClick={onOpen ? () => onOpen(result) : undefined}
        role={clickable ? "button" : undefined}
        tabIndex={clickable ? 0 : undefined}
        onKeyDown={
          onOpen
            ? (e) => {
                if (e.key === "Enter" || e.key === " ") {
                  e.preventDefault();
                  onOpen(result);
                }
              }
            : undefined
        }
      >
        <SenderAvatar initial={avatar.initial} bg={avatar.bg} fg={avatar.fg} className="mt-0.5" />
        <div className="min-w-0 flex-1">
          <div className="flex items-baseline justify-between gap-2">
            <span className="truncate text-sm font-medium text-stone-700">{display}</span>
            <span className="shrink-0 text-[11px] text-stone-400">{formatListDate(result.date)}</span>
          </div>
          <div className="truncate text-sm text-stone-900">{result.subject || "(no subject)"}</div>
          {previewText(result, "search") ? (
            <div className="truncate text-xs text-stone-400">{previewText(result, "search")}</div>
          ) : null}
          {result.tags.length || result.pendingTool ? (
            <div className="mt-1.5 flex flex-wrap items-center gap-1">
              {result.pendingTool ? (
                <span className="rounded-full bg-amber-100 px-2 py-0.5 text-[10px] font-semibold text-amber-700">
                  ⏳ {result.pendingTool.replace(/_/g, ".")}
                </span>
              ) : null}
              {result.tags.map((tag) => (
                <span
                  key={tag}
                  className="rounded-full bg-stone-100 px-2 py-0.5 text-[10px] font-medium text-stone-500"
                >
                  {tag}
                </span>
              ))}
            </div>
          ) : null}
        </div>
      </div>
      {revealed ? <RevealedBody result={result} tenantId={tenantId} /> : null}
    </div>
  );
}


// The full body of a revealed message. Resolves the stored record for the row's
// `agent_message_id` from its conversation, then fetches the full body via the
// record's provider id (locked-down iframe for untrusted HTML, parity with the
// thread EmailCard), falling back to the stored `unique_body`.
function RevealedBody({ result, tenantId }: { result: SearchResult; tenantId: string }) {
  // Two-step resolve: find the stored record by agent_message_id, then fetch its full
  // body via the provider id. useAsync owns the loading/slow/error/timeout state.
  const { status, data, error } = useAsync<{ record: ThreadMessage | null; detail: MessageDetailPayload | null }>(
    async (signal) => {
      const payload = await apiRequest<{ messages: ThreadMessage[] }>(
        `/api/conversations/${encodeURIComponent(result.conversationId)}/messages`,
        { tenantId, signal },
      );
      const record =
        payload.messages.find((m) => m.agent_message_id === result.agentMessageId) ?? null;
      let detail: MessageDetailPayload | null = null;
      const providerId = record?.provider_message_id;
      if (providerId) {
        detail = await apiRequest<MessageDetailPayload>(
          `/api/mail/${encodeURIComponent(result.mailboxId)}/messages/${encodeURIComponent(providerId)}`,
          { tenantId, signal },
        );
      }
      return { record, detail };
    },
    [result.conversationId, result.agentMessageId, result.mailboxId, tenantId],
  );

  const record = data?.record ?? null;
  const body = data?.detail?.message;
  return (
    <div className="border-t border-amber-200/60 bg-white px-5 py-3">
      {status === "error" ? (
        <p className="text-xs text-red-500">{error}</p>
      ) : status === "success" ? (
        body?.html_body ? (
          <EmailBodyFrame
            html={body.html_body}
            maxHeight={Math.round((typeof window !== "undefined" ? window.innerHeight : 800) * 0.5)}
            fade
            expandable
            className="rounded-lg border border-stone-200"
          />
        ) : (
          <pre className="whitespace-pre-wrap font-sans text-sm text-stone-700">
            {body?.text_body || record?.unique_body || result.snippet || "No body."}
          </pre>
        )
      ) : (
        <SkeletonList variant="card" slow={status === "slow"} />
      )}
    </div>
  );
}

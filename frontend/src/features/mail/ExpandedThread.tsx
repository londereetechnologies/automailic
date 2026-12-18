import React, { useEffect, useMemo } from "react";

import { ComposerButton } from "@/components/ComposerButton";
import { StatusBeacon } from "@/components/StatusBeacon";
import { useOnScreen } from "@/lib/useOnScreen";
import { QueuedMessage } from "@/components/QueuedMessage";
import { FailedMessage } from "@/components/FailedMessage";
import { EmailCard, type ReplyDraftHandlers } from "@/features/mail/EmailCard";
import type { DraftHandlers } from "@/features/compose/DraftCard";
import type { AiEdit, DraftSubmit } from "@/features/compose/DraftEditor";
import type { ThreadMessage } from "@/lib/types";
import type { AgentPhase } from "@/lib/useAgentLiveness";
import {
  ConversationTimeline,
  LivePresence,
  type ApprovalHandler,
  type DraftState,
  type FileHref,
  type TimelineItem,
} from "@/timeline";


// Normalize a Message-ID for de-dup comparison (strip angle brackets, lowercase).
export function normalizeMessageId(id: string | null | undefined): string {
  return (id || "").trim().replace(/^<|>$/g, "").toLowerCase();
}


// The open thread: real emails (from stored records, with full body + reply) merged
// chronologically with the agentic overlay (chat/tool/draft/sent events), plus a
// composer pinned to the bottom that talks to the agent.
export function ExpandedThread({
  subject,
  messages,
  mailboxId,
  tenantId,
  timeline,
  agentWorking,
  agentPhase,
  onKeepWaiting,
  loading,
  onCollapse,
  onReply,
  onForward,
  onAiEdit,
  onResolveApproval,
  userRoles,
  downloadHref,
  replyDrafts,
  emailDraftHandlers,
  draftHandlers,
  chatInput,
  onChatInputChange,
  canSend,
  onSend,
  onStop,
  controls,
  actions,
  queuedMessage,
  failedMessage,
  onRetryFailed,
  onDismissFailed,
  onViewed,
}: {
  subject: string;
  messages: ThreadMessage[];
  mailboxId: string;
  tenantId: string;
  timeline: TimelineItem[];
  agentWorking: boolean;
  // Liveness phase for the working indicator (Vitals stall escalation). Optional so the
  // thread keeps prior behavior if a caller doesn't run the watchdog.
  agentPhase?: AgentPhase;
  onKeepWaiting?: () => void;
  // True while the thread's emails + agentic events are still loading (the
  // thread-completion round-trip). Renders a loading screen in place of the
  // body so the pane never shows a half-loaded / stale thread.
  loading?: boolean;
  onCollapse: () => void;
  onReply: (providerMessageId: string, draft: DraftSubmit) => Promise<void>;
  onForward: (providerMessageId: string, draft: DraftSubmit) => Promise<void>;
  onAiEdit?: AiEdit;
  onResolveApproval: ApprovalHandler;
  userRoles: string[];
  // Conversation file URLs (exact versions + inline previews) for chips in the overlay.
  downloadHref?: FileHref;
  // Reply/forward drafts grouped by the original's provider message id.
  replyDrafts?: Map<string, DraftState[]>;
  // Persistence wiring for reply/forward drafts (EmailCard) and standalone drafts
  // surfaced in the thread timeline (DraftCard).
  emailDraftHandlers?: ReplyDraftHandlers;
  draftHandlers?: DraftHandlers;
  chatInput: string;
  onChatInputChange: (value: string) => void;
  canSend: boolean;
  onSend: () => void;
  onStop?: () => void;
  // Conversation controls (automation mode / pause / complete) rendered beside the
  // subject in the header — kept outside the collapse button so they stay clickable.
  controls?: React.ReactNode;
  // Mail actions on the thread (archive, trash, read, star, move) — ThreadActions.
  actions?: React.ReactNode;
  // A type-ahead message queued while the agent is working (pending bubble).
  queuedMessage?: string | null;
  // A message whose send failed — rendered as a retryable failed bubble (Vitals).
  failedMessage?: string | null;
  onRetryFailed?: () => void;
  onDismissFailed?: () => void;
  // Fired when the bottom of the conversation is on-screen — i.e. the user has seen the
  // latest content (newest email + most recent agent turn). Drives mark-as-read via the
  // conversation /view endpoint (T07.F6).
  onViewed?: () => void;
}) {
  // Emails come from our stored records (the canonical source). The agent overlay
  // (chat/tool/draft/sent) comes from the event timeline, merged by timestamp. An
  // `email.sent` event whose Message-ID already exists as a record is dropped, so a
  // just-sent reply shows immediately yet never doubles once it's ingested.
  const rows = useMemo(() => {
    type Row = { ts: number; seq: number; node: React.ReactNode; key: string };
    const recordIds = new Set(messages.map((m) => normalizeMessageId(m.message_id)));
    const out: Row[] = [];
    messages.forEach((m, i) => {
      const ts = m.date ? Date.parse(m.date) : NaN;
      out.push({
        ts: Number.isNaN(ts) ? 0 : ts,
        seq: i,
        key: `email-${m.message_id}`,
        node: (
          <EmailCard
            key={`email-${m.message_id}`}
            mailboxId={mailboxId}
            tenantId={tenantId}
            message={m}
            defaultOpen={i === messages.length - 1}
            onReply={onReply}
            onForward={onForward}
            onAiEdit={onAiEdit}
            replyDrafts={m.provider_message_id ? replyDrafts?.get(m.provider_message_id) : undefined}
            draftHandlers={emailDraftHandlers}
          />
        ),
      });
    });
    timeline.forEach((item, i) => {
      // Emails are rendered from stored records (EmailCard) in the workspace; the
      // email.received / email.sent event cards are the plugin-UI representation, so
      // they're dropped here to avoid showing each inbound message twice.
      if (item.kind === "email_received") return;
      if (item.kind === "email_sent" && recordIds.has(normalizeMessageId(item.messageId))) return;
      const ts = item.ts ? Date.parse(item.ts) : NaN;
      out.push({
        ts: Number.isNaN(ts) ? 0 : ts,
        seq: 10000 + i,
        key: item.key,
        // Render via ConversationTimeline (single item, no agentWorking indicator here).
        node: (
          <ConversationTimeline
            key={item.key}
            items={[item]}
            surface="browser-wide"
            userRoles={userRoles}
            onResolveApproval={onResolveApproval}
            downloadHref={downloadHref}
            draftHandlers={draftHandlers}
            tenantId={tenantId}
          />
        ),
      });
    });
    out.sort((a, b) => a.ts - b.ts || a.seq - b.seq);
    return out;
  }, [
    messages,
    mailboxId,
    tenantId,
    timeline,
    onReply,
    onForward,
    onAiEdit,
    onResolveApproval,
    userRoles,
    downloadHref,
    replyDrafts,
    emailDraftHandlers,
    draftHandlers,
  ]);

  // Mark-as-read (T07.F6): when the end-of-conversation sentinel is on-screen the user has
  // seen the latest content; fire onViewed. Re-evaluates as the thread grows (rows.length),
  // so a new agent turn the user is looking at gets marked viewed too.
  const [endRef, endOnScreen] = useOnScreen<HTMLDivElement>();
  useEffect(() => {
    if (endOnScreen) onViewed?.();
  }, [endOnScreen, rows.length, onViewed]);

  return (
    // Thread-takeover: fills the pane (no fixed height). The scroller below is the pane's
    // ONLY scroller — emails grow in flow, nothing nests inside it (T07.F1).
    <div className="flex h-full min-h-0 min-w-0 flex-col bg-white">
      <div className="ac-thread-card flex flex-wrap items-center justify-between gap-x-3 gap-y-1 border-b border-stone-200 px-4 py-2.5 md:flex-nowrap md:px-6">
        <div className="flex min-w-0 flex-1 basis-full items-center gap-2 md:basis-auto">
          <button
            type="button"
            onClick={onCollapse}
            className="shrink-0 rounded-md px-2 py-1 text-xs font-medium text-[var(--ac-accent)] transition hover:bg-[var(--ac-accent-soft)]"
          >
            ‹ All messages
          </button>
          <p className="truncate text-sm font-semibold text-stone-900">{subject}</p>
          {/* Ambient agent status — keeps working/stalled/stuck visible when the inline
              indicator is scrolled off-screen. Shown only while the agent is active. */}
          {agentWorking ? (
            <StatusBeacon
              state={agentPhase === "stuck" ? "stuck" : agentPhase === "stalled" ? "stalled" : "active"}
              onStop={agentPhase === "stuck" ? onStop : undefined}
              className="shrink-0"
            />
          ) : null}
        </div>
        {actions || controls ? (
          // On a phone the actions take their own row under the subject.
          <div className="flex shrink-0 items-center gap-2">
            {actions}
            {controls}
          </div>
        ) : null}
      </div>
      <div className="min-h-0 min-w-0 flex-1 overflow-y-auto overscroll-y-contain px-4 py-4 md:px-6">
        {loading ? (
          <div className="flex h-full items-center justify-center gap-2 text-sm text-stone-400">
            <span className="h-3.5 w-3.5 animate-spin rounded-full border-2 border-stone-300 border-t-[var(--ac-accent)]" />
            Loading conversation…
          </div>
        ) : (
          <div className="mx-auto flex w-full max-w-[1100px] min-w-0 flex-col gap-4">
            {rows.map((row) => (
              <div key={row.key}>{row.node}</div>
            ))}
            {agentWorking ? (
              <LivePresence
                phase={agentPhase}
                surface="browser-wide"
                onStop={onStop}
                onKeepWaiting={onKeepWaiting}
              />
            ) : null}
            {queuedMessage ? <QueuedMessage text={queuedMessage} /> : null}
            {failedMessage && onRetryFailed && onDismissFailed ? (
              <FailedMessage text={failedMessage} onRetry={onRetryFailed} onDismiss={onDismissFailed} />
            ) : null}
            <div ref={endRef} className="h-px w-full" aria-hidden="true" />
          </div>
        )}
      </div>
      {/* Composer pinned to the bottom of the thread — talks to the agent. HITL
          approvals (admin entry and any gated tool) render inline in the timeline as
          blocked-tool widgets. */}
      <div className="border-t border-stone-200 px-4 pb-[max(0.75rem,env(safe-area-inset-bottom))] pt-3 md:px-6">
        <div className="relative mx-auto w-full max-w-[1100px] rounded-xl border border-stone-200 bg-white shadow-sm">
          <textarea
            className="max-h-40 min-h-[52px] w-full resize-none rounded-xl bg-transparent py-3.5 pl-5 pr-14 text-sm text-stone-800 outline-none placeholder:text-stone-400"
            rows={1}
            value={chatInput}
            onChange={(e) => onChatInputChange(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && !e.shiftKey) {
                e.preventDefault();
                if (canSend) onSend();
              }
            }}
            placeholder="Message the agent about this thread…"
          />
          <div className="absolute bottom-2 right-2.5">
            <ComposerButton working={agentWorking} canSend={canSend} onSend={onSend} onStop={onStop} />
          </div>
        </div>
      </div>
    </div>
  );
}

/**
 * ConversationTimeline — shared, surface-aware timeline component.
 *
 * surface="browser-wide"   → full-size email cards (original WorkspacePage rendering).
 * surface="plugin-vertical" → emails collapse to compact one-line rows (plugin-panel §5.2).
 *
 * All other widgets (tool/draft/approval/secure-input/chat) are identical across
 * surfaces — only the email event renderer branches.
 */
import { useMemo, useState } from "react";
import { ArrowDownIcon, ArrowUpIcon, ChevronDownIcon, ExternalLinkIcon, PaperclipIcon } from "@/components/icons";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";

import { cn } from "@/lib/cn";
import { formatDateTime } from "@/lib/format";
import { previewText } from "@/lib/preview";
import type { AgentPhase } from "@/lib/useAgentLiveness";
import { useSlowAfter } from "@/lib/useAsync";
import { PaperPlaneIcon, PencilIcon, TerminalIcon } from "@/components/icons";
import { FileDropWidget } from "@/components/FileDropWidget";
import { DraftCard, type DraftHandlers } from "@/features/compose/DraftCard";
import type { Surface } from "@/plugin/contract";
import { EmailApprovalCard, SummaryApprovalCard } from "./ApprovalCards";
import { FileChipList } from "./FileChips";
import { filesOfResult, type FileHref, type FileLinks, type OpenFile } from "./files";
import { McpSignInGroupCard } from "./McpSignInGroupCard";
import { McpSignInRow } from "./McpSignInRow";
import type { TimelineItem } from "./types";

export type ApprovalHandler = (requestId: string, action: "approve" | "deny") => void;

export interface ConversationTimelineProps {
  items: TimelineItem[];
  surface: Surface;
  agentWorking?: boolean;
  /** Liveness of the in-progress run (Vitals). Drives the presence escalation:
   *  active → bouncing dots; stalled → "still working…"; stuck → the gone-quiet card.
   *  Defaults to "active" so a host that doesn't run the watchdog keeps prior behavior. */
  agentPhase?: AgentPhase;
  /** Stop the active run (shown on the stuck card). */
  onStopRun?: () => void;
  /** Reset the stall watchdog for another window (the stuck card's "Keep waiting"). */
  onKeepWaiting?: () => void;
  userRoles?: string[];
  onResolveApproval?: ApprovalHandler;
  /** Plugin-vertical: messageId of the email the user is currently viewing in the host. */
  currentMessageId?: string | null;
  /** Plugin-vertical: called when user clicks "reveal" on an email line. */
  onRevealMessage?: (messageId: string) => void;
  /**
   * Build a URL for a VFS file_ref (e.g. "/workspace/quote.pdf"), optionally an exact
   * version and/or an inline preview. When provided, files carried by tool results, approval
   * previews, drafts and sent mail render as chips with Preview / Download. Supplied by the
   * host so the URL can carry the conversation id + tenant.
   */
  downloadHref?: FileHref;
  /** Hosts that authenticate with headers (the plugin) open files by fetching them instead. */
  onOpenFile?: OpenFile;
  /**
   * Draft editing wiring. When supplied, standalone draft items render as an editable
   * DraftCard (autosave + send + discard); otherwise they fall back to a read-only
   * preview (e.g. the plugin surface, which can't edit drafts).
   */
  draftHandlers?: DraftHandlers;
  tenantId?: string;
  className?: string;
}

export function ConversationTimeline({
  items,
  surface,
  agentWorking = false,
  agentPhase = "active",
  onStopRun,
  onKeepWaiting,
  userRoles = [],
  onResolveApproval,
  currentMessageId,
  onRevealMessage,
  downloadHref,
  onOpenFile,
  draftHandlers,
  tenantId,
  className,
}: ConversationTimelineProps) {
  const isPlugin = surface === "plugin-vertical";
  // How this surface reaches file bytes: URLs for cookie/tenant hosts, a fetch-and-open
  // callback for header-authenticated ones (the plugin). Draft attachment URLs need the tenant.
  const links = useMemo<FileLinks | undefined>(
    () =>
      downloadHref || onOpenFile || tenantId !== undefined
        ? { href: downloadHref, openFile: onOpenFile, tenantId }
        : undefined,
    [downloadHref, onOpenFile, tenantId],
  );

  return (
    <div className={cn("flex flex-col", isPlugin ? "gap-0.5" : "gap-4", className)}>
      {items.map((item) => (
        <TimelineRow
          key={item.key}
          item={item}
          surface={surface}
          onResolveApproval={onResolveApproval ?? (() => undefined)}
          userRoles={userRoles}
          currentMessageId={currentMessageId}
          onRevealMessage={onRevealMessage}
          links={links}
          draftHandlers={draftHandlers}
          tenantId={tenantId}
        />
      ))}
      {agentWorking ? (
        <LivePresence
          phase={agentPhase}
          surface={surface}
          onStop={onStopRun}
          onKeepWaiting={onKeepWaiting}
        />
      ) : null}
    </div>
  );
}


// ---------------------------------------------------------------------------
// Per-surface email renderers
// ---------------------------------------------------------------------------

/**
 * Plugin-vertical email line (§5.2): one compact row.
 * direction glyph · sender/recipient · subject · timestamp · chips
 */
function EmailLineSent({
  item,
  isCurrent,
  onReveal,
}: {
  item: Extract<TimelineItem, { kind: "email_sent" }>;
  isCurrent: boolean;
  onReveal?: () => void;
}) {
  const recipient = item.to?.join(", ") || "—";
  const attachmentCount = item.attachments?.length ?? 0;
  return (
    <div
      className={cn(
        "flex items-center gap-1.5 rounded-md px-2 py-1 text-xs",
        isCurrent
          ? "bg-[var(--ac-accent-soft)] ring-1 ring-[var(--ac-accent)] ring-inset"
          : "hover:bg-stone-100",
      )}
    >
      {/* Direction glyph */}
      <ArrowUpIcon width={12} height={12} className="shrink-0 text-emerald-600" />
      {/* Recipient */}
      <span className="w-[5rem] shrink-0 truncate text-stone-600" title={recipient}>
        {recipient}
      </span>
      {/* Subject */}
      <span className="min-w-0 flex-1 truncate text-stone-800">{item.subject || "(no subject)"}</span>
      {/* Timestamp */}
      <span className="shrink-0 text-stone-400">{formatDateTime(item.ts)}</span>
      {/* Chips */}
      {attachmentCount ? (
        <span
          className="inline-flex shrink-0 items-center gap-0.5 rounded-full bg-stone-100 px-1.5 py-0.5 text-[10px] text-stone-500"
          title={item.attachments!.map((a) => a.filename).join(", ")}
        >
          <PaperclipIcon width={10} height={10} />{attachmentCount}
        </span>
      ) : null}
      <span className="shrink-0 rounded-full bg-emerald-100 px-1.5 py-0.5 text-[10px] font-medium text-emerald-700">sent</span>
      {onReveal ? (
        <button
          type="button"
          onClick={onReveal}
          title="Reveal in host"
          className="shrink-0 rounded px-1 py-0.5 text-[10px] text-stone-400 hover:bg-stone-200 hover:text-stone-600"
        >
          <ExternalLinkIcon width={11} height={11} />
        </button>
      ) : null}
      {isCurrent ? (
        <span className="shrink-0 rounded-full bg-[var(--ac-accent)] px-1.5 py-0.5 text-[10px] font-semibold text-on-accent">
          viewing
        </span>
      ) : null}
    </div>
  );
}

function EmailLineReceived({
  item,
  isCurrent,
  onReveal,
}: {
  item: Extract<TimelineItem, { kind: "email_received" }>;
  isCurrent: boolean;
  onReveal?: () => void;
}) {
  const sender = item.fromName || item.fromAddress || "—";
  const hasAttachments = (item.attachments?.length ?? 0) > 0;
  const isUnread = item.flags?.read === false;
  return (
    <div
      className={cn(
        "flex items-center gap-1.5 rounded-md px-2 py-1 text-xs",
        isCurrent
          ? "bg-[var(--ac-accent-soft)] ring-1 ring-[var(--ac-accent)] ring-inset"
          : "hover:bg-stone-100",
      )}
    >
      {/* Direction glyph */}
      <ArrowDownIcon width={12} height={12} className="shrink-0 text-sky-600" />
      {/* Unread dot */}
      {isUnread ? <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-[var(--ac-accent)]" /> : null}
      {/* Sender */}
      <span className="w-[5rem] shrink-0 truncate text-stone-600" title={sender}>
        {sender}
      </span>
      {/* Subject */}
      <span className="min-w-0 flex-1 truncate text-stone-800">{item.subject || "(no subject)"}</span>
      {/* Timestamp */}
      <span className="shrink-0 text-stone-400">{formatDateTime(item.ts)}</span>
      {/* Attachment chip */}
      {hasAttachments ? (
        <span className="shrink-0 rounded-full bg-stone-100 px-1.5 py-0.5 text-[10px] text-stone-500" title="Has attachments">
          <PaperclipIcon width={10} height={10} />{item.attachments!.length}
        </span>
      ) : null}
      {onReveal ? (
        <button
          type="button"
          onClick={onReveal}
          title="Reveal in host"
          className="shrink-0 rounded px-1 py-0.5 text-[10px] text-stone-400 hover:bg-stone-200 hover:text-stone-600"
        >
          <ExternalLinkIcon width={11} height={11} />
        </button>
      ) : null}
      {isCurrent ? (
        <span className="shrink-0 rounded-full bg-[var(--ac-accent)] px-1.5 py-0.5 text-[10px] font-semibold text-on-accent">
          viewing
        </span>
      ) : null}
    </div>
  );
}

/**
 * Browser-wide email_sent card (original WorkspacePage rendering).
 */
function EmailSentCard({
  item,
  links,
}: {
  item: Extract<TimelineItem, { kind: "email_sent" }>;
  links?: FileLinks;
}) {
  return (
    <div className="flex justify-end">
      <div className="w-full max-w-[85%] rounded-2xl rounded-br-md border border-emerald-200 bg-emerald-50 px-4 py-3">
        <div className="flex items-center gap-1.5 text-[11px] font-semibold uppercase tracking-wide text-emerald-700">
          <PaperPlaneIcon /> Sent{item.to?.length ? ` · to ${item.to.join(", ")}` : ""}
        </div>
        {item.subject ? <p className="mt-1 text-sm font-medium text-stone-800">{item.subject}</p> : null}
        {item.bodyPreview ? <p className="mt-0.5 whitespace-pre-wrap text-sm text-stone-600">{item.bodyPreview}</p> : null}
        {item.attachments?.length ? (
          <FileChipList files={item.attachments} links={links} className="mt-2" />
        ) : null}
        {item.ts ? <p className="mt-1 text-right text-[10px] text-stone-400">{formatDateTime(item.ts)}</p> : null}
      </div>
    </div>
  );
}

function EmailReceivedCard({ item }: { item: Extract<TimelineItem, { kind: "email_received" }> }) {
  const sender = item.fromName || item.fromAddress || "Unknown sender";
  const isUnread = item.flags?.read === false;
  const hasAttachments = (item.attachments?.length ?? 0) > 0;
  return (
    <div className="flex justify-start">
      <div className="w-full max-w-[85%] rounded-2xl rounded-bl-md border border-sky-200 bg-sky-50 px-4 py-3">
        <div className="flex items-center gap-1.5 text-[11px] font-semibold uppercase tracking-wide text-sky-700">
          <ArrowDownIcon width={12} height={12} /> Received from {sender}
          {isUnread ? <span className="ml-1 h-2 w-2 rounded-full bg-[var(--ac-accent)]" /> : null}
          {hasAttachments ? <PaperclipIcon width={11} height={11} className="ml-1" /> : null}
        </div>
        {item.subject ? <p className="mt-1 text-sm font-medium text-stone-800">{item.subject}</p> : null}
        {previewText(item, "turn") ? <p className="mt-0.5 text-sm text-stone-600">{previewText(item, "turn")}</p> : null}
        {item.ts ? <p className="mt-1 text-[10px] text-stone-400">{formatDateTime(item.ts)}</p> : null}
      </div>
    </div>
  );
}


// ---------------------------------------------------------------------------
// Per-item dispatcher
// ---------------------------------------------------------------------------

function TimelineRow({
  item,
  surface,
  onResolveApproval,
  userRoles,
  currentMessageId,
  onRevealMessage,
  links,
  draftHandlers,
  tenantId,
}: {
  item: TimelineItem;
  surface: Surface;
  onResolveApproval: ApprovalHandler;
  userRoles: string[];
  currentMessageId?: string | null;
  onRevealMessage?: (messageId: string) => void;
  links?: FileLinks;
  draftHandlers?: DraftHandlers;
  tenantId?: string;
}) {
  const isPlugin = surface === "plugin-vertical";

  // ── email_sent ────────────────────────────────────────────────────────────
  if (item.kind === "email_sent") {
    const isCurrent = !!item.messageId && item.messageId === currentMessageId;
    if (isPlugin) {
      return (
        <EmailLineSent
          item={item}
          isCurrent={isCurrent}
          onReveal={
            item.messageId && onRevealMessage
              ? () => onRevealMessage!(item.messageId!)
              : undefined
          }
        />
      );
    }
    return <EmailSentCard item={item} links={links} />;
  }

  // ── email_received ────────────────────────────────────────────────────────
  if (item.kind === "email_received") {
    const isCurrent = !!item.messageId && item.messageId === currentMessageId;
    if (isPlugin) {
      return (
        <EmailLineReceived
          item={item}
          isCurrent={isCurrent}
          onReveal={
            item.messageId && onRevealMessage
              ? () => onRevealMessage!(item.messageId!)
              : undefined
          }
        />
      );
    }
    return <EmailReceivedCard item={item} />;
  }

  // ── user chat ─────────────────────────────────────────────────────────────
  if (item.kind === "user") {
    return (
      <div className="flex justify-end">
        <div
          className="max-w-[85%] rounded-2xl rounded-br-md px-4 py-2.5 shadow-sm"
          style={{ background: "var(--ac-user-bubble)", color: "var(--ac-user-bubble-text)" }}
        >
          <p className="whitespace-pre-wrap text-sm leading-relaxed">{item.text}</p>
          {item.ts ? <p className="mt-1 text-right text-[10px] opacity-60">{formatDateTime(item.ts)}</p> : null}
        </div>
      </div>
    );
  }

  // ── agent response ────────────────────────────────────────────────────────
  if (item.kind === "agent") {
    return (
      <div className="flex justify-start">
        <div className="max-w-[85%]">
          <div className="ac-markdown">
            <ReactMarkdown remarkPlugins={[remarkGfm]}>{item.text}</ReactMarkdown>
          </div>
          {item.ts ? <p className="mt-1 text-[10px] text-stone-400">{formatDateTime(item.ts)}</p> : null}
        </div>
      </div>
    );
  }

  // ── error ─────────────────────────────────────────────────────────────────
  if (item.kind === "error") {
    return (
      <div className="flex justify-start">
        <div className="max-w-[85%] rounded-xl border border-red-200 bg-red-50 px-4 py-2.5">
          <p className="text-sm text-red-700">{item.text}</p>
        </div>
      </div>
    );
  }

  // ── notice (neutral system marker, e.g. "Stopped") ────────────────────────
  if (item.kind === "notice") {
    return (
      <div className="flex justify-center">
        <span className="rounded-full bg-stone-100 px-3 py-1 text-[11px] font-medium text-stone-500">
          {item.text}
        </span>
      </div>
    );
  }

  // ── draft ─────────────────────────────────────────────────────────────────
  if (item.kind === "file_drop") {
    return (
      <div className="flex justify-start">
        <div className="w-full max-w-[85%]">
          <FileDropWidget
            tenantId={tenantId}
            requestId={item.requestId}
            prompt={item.prompt}
            accept={item.accept}
            status={item.status}
            filename={item.filename}
            summary={item.summary}
          />
        </div>
      </div>
    );
  }

  if (item.kind === "draft") {
    // Editable when the host wires draft handlers (the workspace); otherwise a
    // read-only preview (the plugin surface can't edit drafts).
    if (draftHandlers && tenantId) {
      return <DraftCard draft={item} tenantId={tenantId} handlers={draftHandlers} />;
    }
    return (
      <div className="flex justify-start">
        <div className="w-full max-w-[85%] rounded-2xl border border-amber-200 bg-amber-50/70 px-4 py-3">
          <div className="flex items-center gap-1.5 text-[11px] font-semibold uppercase tracking-wide text-amber-700">
            <PencilIcon /> Draft proposed{item.to.length ? ` · to ${item.to.join(", ")}` : ""}
          </div>
          {item.subject ? <p className="mt-1 text-sm font-medium text-stone-800">{item.subject}</p> : null}
          {item.body ? <p className="mt-0.5 whitespace-pre-wrap text-sm text-stone-700">{item.body}</p> : null}
          {item.attachmentDetails.length ? (
            <FileChipList files={item.attachmentDetails} links={links} className="mt-2" />
          ) : null}
          {item.ts ? <p className="mt-1 text-[10px] text-stone-400">{formatDateTime(item.ts)}</p> : null}
        </div>
      </div>
    );
  }

  // ── delegated Claude Code task ───────────────────────────────────────────
  if (item.kind === "claude_task") {
    return <ClaudeTaskRow item={item} links={links} compact={isPlugin} />;
  }

  // ── hosted MCP sign-in (mcp.oauth_* folded by server) ─────────────────────
  if (item.kind === "mcp_oauth") {
    return <McpSignInRow item={item} tenantId={tenantId} compact={isPlugin} />;
  }
  // …and servers requested together (one group_id): "Connect your tools".
  if (item.kind === "mcp_oauth_group") {
    return <McpSignInGroupCard item={item} tenantId={tenantId} compact={isPlugin} />;
  }

  // ── tool ──────────────────────────────────────────────────────────────────
  return (
    <ToolRow
      item={item}
      onResolveApproval={onResolveApproval}
      userRoles={userRoles}
      links={links}
      compact={isPlugin}
    />
  );
}


// ---------------------------------------------------------------------------
// Shared sub-widgets (identical across surfaces per design §5.3)
// ---------------------------------------------------------------------------

// LivePresence — the agent "working" indicator with stall escalation (Vitals). One
// element, three phases: active (bouncing dots), stalled (slowed + amber dots +
// "still working…"), stuck (the gone-quiet card with Keep waiting / Stop the run).
export function LivePresence({
  phase = "active",
  surface,
  onStop,
  onKeepWaiting,
}: {
  phase?: AgentPhase;
  surface?: Surface;
  onStop?: () => void;
  onKeepWaiting?: () => void;
}) {
  if (phase === "stuck") {
    return <StuckPresence surface={surface} onStop={onStop} onKeepWaiting={onKeepWaiting} />;
  }
  return <TypingIndicator surface={surface} stalled={phase === "stalled"} />;
}

export function TypingIndicator({ surface, stalled = false }: { surface?: Surface; stalled?: boolean }) {
  const isPlugin = surface === "plugin-vertical";
  return (
    <div className="flex flex-col items-start gap-1">
      <div
        className={cn(
          "flex gap-1 rounded-2xl rounded-bl-md border bg-white shadow-sm",
          stalled ? "border-amber-200" : "border-stone-200",
          isPlugin ? "px-3 py-2" : "px-4 py-3",
        )}
      >
        {[0, 150, 300].map((delay) => (
          <span
            key={delay}
            className={cn(
              "animate-bounce rounded-full",
              isPlugin ? "h-1.5 w-1.5" : "h-2 w-2",
              stalled ? "bg-amber-400" : "bg-stone-300",
            )}
            // Stalled: the heartbeat slows (1s → 1.8s) — motion decaying is the cue.
            style={{ animationDelay: `${delay}ms`, animationDuration: stalled ? "1.8s" : undefined }}
          />
        ))}
      </div>
      {stalled ? (
        <span className="px-1 text-[11px] font-medium text-amber-700">still working…</span>
      ) : null}
    </div>
  );
}

// The hard-stall card: motion stops, an amber notice, and the two recoveries — keep
// waiting (reset the watchdog for another window) or stop the run.
function StuckPresence({
  surface,
  onStop,
  onKeepWaiting,
}: {
  surface?: Surface;
  onStop?: () => void;
  onKeepWaiting?: () => void;
}) {
  const isPlugin = surface === "plugin-vertical";
  return (
    <div className="flex justify-start" role="status" aria-live="polite">
      <div
        className={cn(
          "w-full max-w-[85%] rounded-2xl border border-amber-300 bg-amber-50",
          isPlugin ? "px-3 py-2.5" : "px-4 py-3",
        )}
      >
        <p className="text-sm font-medium text-amber-900">The agent has gone quiet</p>
        <p className="mt-0.5 text-xs text-amber-700">
          No activity for a while. It may still be working in the background.
        </p>
        <div className="mt-2 flex gap-2">
          {onKeepWaiting ? (
            <button
              type="button"
              onClick={onKeepWaiting}
              className="rounded-md border border-amber-300 bg-white px-2.5 py-1 text-xs font-medium text-amber-800 hover:bg-amber-100"
            >
              Keep waiting
            </button>
          ) : null}
          {onStop ? (
            <button
              type="button"
              onClick={onStop}
              className="rounded-md px-2.5 py-1 text-xs font-medium text-stone-500 hover:text-red-600"
            >
              Stop the run
            </button>
          ) : null}
        </div>
      </div>
    </div>
  );
}

// The one-line outcome shown on an approval that was resolved without (yet) running.
function resolvedHeadline(item: Extract<TimelineItem, { kind: "tool" }>): string {
  const email = item.preview?.kind === "email" ? item.preview : null;
  if (item.status === "denied") return email ? "Not sent — denied" : "Denied";
  if (item.status === "expired") return "No longer pending";
  if (email) return email.mode === "draft" ? "Approved — saving the draft" : "Approved — sending";
  return "Approved";
}

const STATUS_TEXT: Record<string, string> = {
  done: "done",
  blocked: "needs approval",
  awaiting_secret: "awaiting secure input",
  approved: "approved · resuming",
  denied: "denied",
  expired: "expired",
  failed: "failed",
  interrupted: "interrupted",
};

function ToolRow({
  item,
  onResolveApproval,
  userRoles,
  links,
  compact = false,
}: {
  item: Extract<TimelineItem, { kind: "tool" }>;
  onResolveApproval: ApprovalHandler;
  userRoles: string[];
  links?: FileLinks;
  compact?: boolean;
}) {
  const [open, setOpen] = useState(false);
  // Internal names are dotted ("email.send_draft"); only a provider-safe alias ("email_reply")
  // needs its underscores turned back into dots.
  const label = item.name.includes(".") ? item.name : item.name.replace(/_/g, ".");
  // Files the call produced: the MCP `files: [...]` list and/or a legacy `file_ref`.
  const files = useMemo(() => (item.status === "done" ? filesOfResult(item.result) : []), [item.status, item.result]);
  const running = item.status === "running";
  // A tool that's been running past the API soft-stall threshold (Vitals): cool the dot
  // to a deeper amber and say so, so a long call reads as "slow" rather than just spinning.
  const slow = useSlowAfter(running);
  const dot = running
    ? slow
      ? "bg-amber-500"
      : "bg-amber-400"
    : item.status === "done" || item.status === "approved"
      ? "bg-emerald-500"
      : item.status === "blocked" || item.status === "awaiting_secret"
        ? "bg-amber-500"
        : item.status === "denied" || item.status === "expired" || item.status === "interrupted"
          ? "bg-stone-400"
          : "bg-red-500";
  const statusText = running ? (slow ? "running · taking a while" : "running") : STATUS_TEXT[item.status] ?? item.status;
  const hasDetails = Boolean(item.reason || item.args !== undefined || item.result !== undefined || item.error);
  // Mirror the backend rule (authz.permission_granted): org_admin is the config superuser
  // and satisfies every standing permission, including admin-mode entry.
  const canApprove =
    !item.requiredPermission || userRoles.includes(item.requiredPermission) || userRoles.includes("org_admin");
  const blocked = item.status === "blocked" && !!item.requestId;
  const preview = item.preview;
  const actions = {
    canApprove,
    requiredPermission: item.requiredPermission,
    onApprove: () => onResolveApproval(item.requestId!, "approve"),
    onDeny: () => onResolveApproval(item.requestId!, "deny"),
  };
  // Resolved approvals keep a one-line account of what was (or wasn't) done.
  const resolvedLine =
    (item.status === "denied" || item.status === "expired" || item.status === "approved") && preview
      ? preview.kind === "email"
        ? [
            preview.to?.length ? `to ${preview.to.join(", ")}` : null,
            preview.subject ? `“${preview.subject}”` : null,
            preview.attachments?.length
              ? `${preview.attachments.length} attachment${preview.attachments.length === 1 ? "" : "s"}`
              : null,
          ]
            .filter(Boolean)
            .join(" · ")
        : preview.title ?? item.approvalDescription
      : null;

  return (
    <div className="flex justify-start">
      <div className={cn("w-full rounded-xl border border-stone-200 bg-stone-50/80", compact ? "" : "max-w-[85%]")}>
        <button
          type="button"
          onClick={() => hasDetails && setOpen((v) => !v)}
          aria-expanded={hasDetails ? open : undefined}
          className="flex w-full items-center gap-2 px-3 py-2 text-left"
        >
          <span className={cn("h-2 w-2 shrink-0 rounded-full", dot, running ? "animate-pulse" : "")} />
          <span className="font-mono text-xs text-stone-600">{label}</span>
          <span className="shrink-0 whitespace-nowrap text-[11px] text-stone-400">· {statusText}</span>
          {item.reason ? <span className="min-w-0 truncate text-[11px] text-stone-400">— {item.reason}</span> : null}
          {hasDetails ? (
            <span className="ml-auto flex items-center gap-1 text-[11px] text-stone-400">
              {blocked && preview ? "Input" : null}
              <ChevronDownIcon width={12} height={12} className={cn("transition-transform", open ? "rotate-180" : "")} />
            </span>
          ) : null}
        </button>
        {files.length ? (
          <div className="border-t border-stone-200 px-3 py-2">
            <FileChipList files={files} links={links} />
          </div>
        ) : null}
        {blocked && preview?.kind === "email" ? (
          <div className="border-t border-stone-200 p-2">
            <EmailApprovalCard preview={preview} description={item.approvalDescription} links={links} {...actions} />
          </div>
        ) : blocked && preview?.kind === "summary" ? (
          <div className="border-t border-stone-200 p-2">
            <SummaryApprovalCard
              preview={preview}
              description={item.approvalDescription}
              toolLabel={label}
              links={links}
              {...actions}
            />
          </div>
        ) : blocked ? (
          <div className="flex items-center justify-between gap-2 border-t border-stone-200 px-3 py-2">
            {canApprove ? (
              <span className="truncate text-[11px] text-stone-500">{item.approvalDescription ?? ""}</span>
            ) : (
              <span className="truncate text-[11px] text-stone-400">
                Requires the "{item.requiredPermission}" permission to approve
              </span>
            )}
            <div className="flex shrink-0 items-center gap-2">
              <button
                type="button"
                disabled={!canApprove}
                onClick={actions.onDeny}
                className="rounded-lg border border-stone-300 bg-white px-3 py-1.5 text-xs font-medium text-stone-600 hover:bg-stone-50 disabled:cursor-not-allowed disabled:opacity-50"
              >
                Deny
              </button>
              <button
                type="button"
                disabled={!canApprove}
                onClick={actions.onApprove}
                className="rounded-lg px-3 py-1.5 text-xs font-semibold disabled:cursor-not-allowed disabled:opacity-50"
                style={{ background: "var(--ac-accent)", color: "var(--ac-accent-contrast)" }}
              >
                Approve
              </button>
            </div>
          </div>
        ) : null}
        {resolvedLine || item.resolutionNote ? (
          <div className="border-t border-stone-200 px-3 py-1.5 text-[11px] text-stone-500">
            {resolvedHeadline(item)}
            {resolvedLine ? ` · ${resolvedLine}` : ""}
            {item.resolutionNote ? ` — ${item.resolutionNote}` : ""}
          </div>
        ) : null}
        {open && hasDetails ? (
          <div className="space-y-2 border-t border-stone-200 px-3 py-2 text-xs">
            {item.error ? (
              <p className={item.status === "interrupted" ? "text-stone-500" : "text-red-600"}>{item.error}</p>
            ) : null}
            {item.args !== undefined ? <ToolDetail title="Input" value={item.args} /> : null}
            {item.result !== undefined ? <ToolDetail title="Result" value={item.result} /> : null}
          </div>
        ) : null}
      </div>
    </div>
  );
}

// Duration "45s" / "2m 14s" for a spawned worker's run.
function formatDuration(ms: number): string {
  const seconds = Math.max(0, Math.round(ms / 1000));
  if (seconds < 60) return `${seconds}s`;
  const minutes = Math.floor(seconds / 60);
  return `${minutes}m ${String(seconds % 60).padStart(2, "0")}s`;
}

const TASK_STATUS_TEXT: Record<Extract<TimelineItem, { kind: "claude_task" }>["status"], string> = {
  requested: "waiting for Claude Code",
  claimed: "in progress",
  completed: "done",
  failed: "failed",
  cancelled: "cancelled",
};

// A task the agent delegated to a local Claude Code: one compact row that advances
// handed off → claimed → done / failed / cancelled. Completion shows the summary and the
// output file chips (/workspace/claude-code/<task>/…); failure shows the reason. The
// instructions, input files and expected outputs sit behind the disclosure.
function ClaudeTaskRow({
  item,
  links,
  compact = false,
}: {
  item: Extract<TimelineItem, { kind: "claude_task" }>;
  links?: FileLinks;
  compact?: boolean;
}) {
  const [open, setOpen] = useState(false);
  const [summaryOpen, setSummaryOpen] = useState(false);
  const pending = item.status === "requested" || item.status === "claimed";
  const dot = pending
    ? "bg-amber-400"
    : item.status === "completed"
      ? "bg-emerald-500"
      : item.status === "failed"
        ? "bg-red-500"
        : "bg-stone-400";
  let statusText = TASK_STATUS_TEXT[item.status];
  if (item.status === "requested" && item.mode === "spawn") statusText = "starting a Claude Code worker";
  if (item.status === "claimed" && item.claimedBy) statusText = `in progress · ${item.claimedBy}`;
  const runBits = item.run
    ? [
        item.run.durationMs != null ? formatDuration(item.run.durationMs) : null,
        item.run.turns != null ? `${item.run.turns} turn${item.run.turns === 1 ? "" : "s"}` : null,
        item.run.costUsd != null ? `$${item.run.costUsd.toFixed(2)}` : null,
      ].filter(Boolean)
    : [];
  const hasDetails = Boolean(item.instructions || item.inputs.length || item.expectedOutputs.length);
  const longSummary = (item.summary?.length ?? 0) > 320;

  return (
    <div className="flex justify-start">
      <div className={cn("w-full rounded-xl border border-stone-200 bg-stone-50/80", compact ? "" : "max-w-[85%]")}>
        <button
          type="button"
          onClick={() => hasDetails && setOpen((v) => !v)}
          aria-expanded={hasDetails ? open : undefined}
          className="flex w-full items-center gap-2 px-3 py-2 text-left"
        >
          <span className={cn("h-2 w-2 shrink-0 rounded-full", dot, pending ? "animate-pulse" : "")} />
          <TerminalIcon width={13} height={13} className="shrink-0 text-stone-500" />
          <span className="min-w-0 truncate text-xs text-stone-700">
            Handed to Claude Code: <span className="font-medium text-stone-800">{item.title || "a task"}</span>
          </span>
          <span className="shrink-0 whitespace-nowrap text-[11px] text-stone-400">· {statusText}</span>
          {hasDetails ? (
            <ChevronDownIcon
              width={12}
              height={12}
              className={cn("ml-auto shrink-0 text-stone-400 transition-transform", open ? "rotate-180" : "")}
            />
          ) : null}
        </button>
        {item.status === "completed" && (item.summary || item.outputs.length || runBits.length) ? (
          <div className="space-y-2 border-t border-stone-200 px-3 py-2">
            {item.summary ? (
              <div>
                <div
                  className={cn(
                    "ac-markdown text-sm text-stone-700",
                    longSummary && !summaryOpen ? "max-h-24 overflow-hidden" : "",
                  )}
                >
                  <ReactMarkdown remarkPlugins={[remarkGfm]}>{item.summary}</ReactMarkdown>
                </div>
                {longSummary ? (
                  <button
                    type="button"
                    onClick={() => setSummaryOpen((v) => !v)}
                    className="mt-1 text-xs font-medium text-[var(--ac-accent)] hover:underline"
                  >
                    {summaryOpen ? "Show less" : "Show more"}
                  </button>
                ) : null}
              </div>
            ) : null}
            {item.outputs.length ? <FileChipList files={item.outputs} links={links} /> : null}
            {runBits.length ? <p className="text-[10px] text-stone-400">{runBits.join(" · ")}</p> : null}
          </div>
        ) : null}
        {item.status === "failed" ? (
          <div className="border-t border-stone-200 px-3 py-2">
            <p className="whitespace-pre-wrap text-xs text-red-600">{item.reason || "Claude Code reported a failure."}</p>
            {runBits.length ? <p className="mt-1 text-[10px] text-stone-400">{runBits.join(" · ")}</p> : null}
          </div>
        ) : null}
        {item.status === "cancelled" && item.reason ? (
          <div className="border-t border-stone-200 px-3 py-1.5 text-[11px] text-stone-500">{item.reason}</div>
        ) : null}
        {open && hasDetails ? (
          <div className="space-y-2 border-t border-stone-200 px-3 py-2 text-xs">
            {item.instructions ? <ToolDetail title="Instructions" value={item.instructions} /> : null}
            {item.inputs.length ? (
              <div>
                <p className="mb-1 text-[10px] uppercase tracking-wide text-stone-400">Input files</p>
                <FileChipList files={item.inputs} links={links} />
              </div>
            ) : null}
            {item.expectedOutputs.length ? (
              <div>
                <p className="mb-1 text-[10px] uppercase tracking-wide text-stone-400">Expected outputs</p>
                <p className="text-stone-600">{item.expectedOutputs.join(", ")}</p>
              </div>
            ) : null}
          </div>
        ) : null}
      </div>
    </div>
  );
}

function ToolDetail({ title, value }: { title: string; value: unknown }) {
  const text = typeof value === "string" ? value : JSON.stringify(value, null, 2);
  return (
    <div>
      <p className="mb-1 text-[10px] uppercase tracking-wide text-stone-400">{title}</p>
      <pre className="overflow-x-auto whitespace-pre-wrap rounded-md bg-white p-2 font-mono text-[11px] text-stone-700">
        {text}
      </pre>
    </div>
  );
}


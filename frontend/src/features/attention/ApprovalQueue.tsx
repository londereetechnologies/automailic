import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";

import {
  BoltIcon,
  ChevronDownIcon,
  CloseIcon,
  DownloadIcon,
  ExternalLinkIcon,
  PaperPlaneIcon,
} from "@/components/icons";
import { cn } from "@/lib/cn";
import { formatAge } from "@/features/attention/alertTokens";
import { clearDecisionError, decide, noteDecidedElsewhere, useDecisionState } from "@/features/attention/decisions";
import { usePendingApprovals } from "@/features/attention/usePendingApprovals";
import type { Alert, PendingApprovalRow } from "@/features/attention/types";
import { EmailPreviewBody, SummaryPreviewBody, emailApproveLabel, emailPinsFiles } from "@/timeline/ApprovalCards";
import { conversationFileHref, fileChipHref, isPdf, type FileChipData, type FileLinks } from "@/timeline/files";

// Approving from the queue (docs/alerts-and-visibility.md §18). Each approval alert becomes a
// reviewable item: what the agent wants to do, for which conversation, and — expanded, one at
// a time — the exact email (recipients, subject, body, pinned attachments with an in-place
// PDF / image preview) with Approve, Deny (optional reason) and Open thread. Edits stay in the
// thread's own card. Decisions are optimistic (decisions.ts); focus moves to the next item.
// Keyboard (outside text fields): j/k or arrows move, Enter opens, a approves the open item
// (on a closed one it opens it first — review before sending), d denies (reason field), o opens
// the thread, Esc closes.

export interface ApprovalQueueProps {
  alerts: Alert[]; // the approval alerts, optimistic decisions already removed
  tenantId: string;
  onOpen?: (alert: Alert) => void;
}

function isTypingTarget(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  return target.isContentEditable || ["INPUT", "TEXTAREA", "SELECT"].includes(target.tagName);
}

function isNativeActivator(target: EventTarget | null): boolean {
  return target instanceof HTMLElement && Boolean(target.closest("button, a[href], summary, [role='button']"));
}

// Shortcuts apply to keys aimed at the queue itself or at nothing in particular (the page body)
// — never to a key pressed in a dialog, the compose overlay or another widget.
function inQueueScope(target: EventTarget | null, queue: HTMLElement | null): boolean {
  if (target === document.body || target === document.documentElement) return true;
  return target instanceof Node && Boolean(queue?.contains(target));
}

// "tool_call: Send reply to …" → "Send reply to …" (the action type is plumbing, not copy).
export function approvalTitle(alert: Alert, row?: PendingApprovalRow): string {
  const description = row?.event.payload.description?.trim();
  if (description) return description;
  if (alert.reason?.trim()) return alert.reason.trim();
  return alert.title.replace(/^tool_call:\s*/, "");
}

export function ApprovalQueue({ alerts, tenantId, onOpen }: ApprovalQueueProps) {
  const eventIds = useMemo(
    () => alerts.map((a) => a.source.event_id).filter((id): id is string => Boolean(id)),
    [alerts],
  );
  const { rows, error: loadError } = usePendingApprovals(tenantId, eventIds);
  const { errors, review } = useDecisionState();

  // Oldest request first: the customer who has waited longest is at the top, and new arrivals
  // join the end instead of shifting the item under the cursor.
  const items = useMemo(() => {
    const at = (alert: Alert) => rows[alert.source.event_id ?? ""]?.event.timestamp ?? alert.first_seen;
    return [...alerts].sort((a, b) => at(a).localeCompare(at(b)));
  }, [alerts, rows]);

  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [expandedId, setExpandedId] = useState<string | null>(null);
  const [denyingId, setDenyingId] = useState<string | null>(null);
  const [reason, setReason] = useState("");
  const [viewer, setViewer] = useState<{ alertId: string; file: FileChipData } | null>(null);

  const listRef = useRef<HTMLDivElement>(null);
  const headers = useRef(new Map<string, HTMLButtonElement>());
  const pendingFocus = useRef<{ id: string; block: ScrollLogicalPosition } | null>(null);

  const focusItem = useCallback((id: string | null, block: ScrollLogicalPosition = "nearest") => {
    pendingFocus.current = id ? { id, block } : null;
  }, []);

  // Apply a requested focus once the target row is rendered (after a move, expand or decision).
  useEffect(() => {
    const want = pendingFocus.current;
    if (!want) return;
    const el = headers.current.get(want.id);
    if (!el) return;
    pendingFocus.current = null;
    el.focus({ preventScroll: true });
    el.scrollIntoView({ block: want.block, behavior: "smooth" });
  });

  // A failed decision's receipt asked to reopen its item (now back in the queue).
  const handledReview = useRef(0);
  useEffect(() => {
    if (!review || review.nonce === handledReview.current) return;
    if (!items.some((a) => a.id === review.alertId)) return;
    handledReview.current = review.nonce;
    setSelectedId(review.alertId);
    setExpandedId(review.alertId);
    setViewer(null);
    setDenyingId(null);
    pendingFocus.current = { id: review.alertId, block: "start" };
  }, [review, items]);

  // Keep the selection on something that is still in the queue. Our own decisions move the
  // cursor before the item leaves (runDecision), so an open item vanishing here was decided
  // elsewhere — the thread, another user, the bridge: say so, and keep the cursor in place.
  const previousItems = useRef<Alert[]>(items);
  useEffect(() => {
    const before = previousItems.current;
    previousItems.current = items;
    const present = (id: string | null) => Boolean(id && items.some((a) => a.id === id));
    if (expandedId && !present(expandedId)) {
      const gone = before.find((a) => a.id === expandedId);
      if (gone) noteDecidedElsewhere(gone, approvalTitle(gone, rows[gone.source.event_id ?? ""]));
      setExpandedId(null);
      setViewer(null);
    }
    if (denyingId && !present(denyingId)) {
      setDenyingId(null);
      setReason("");
    }
    if (selectedId && !present(selectedId)) {
      const index = before.findIndex((a) => a.id === selectedId);
      const neighbour = items[Math.min(Math.max(index, 0), items.length - 1)] ?? null;
      setSelectedId(neighbour?.id ?? null);
    }
  }, [items, rows, selectedId, expandedId, denyingId]);

  const expand = useCallback(
    (id: string | null) => {
      setExpandedId(id);
      setViewer(null);
      if (id !== denyingId) {
        setDenyingId(null);
        setReason("");
      }
    },
    [denyingId],
  );

  const select = useCallback(
    (id: string, opts: { open?: boolean } = {}) => {
      setSelectedId(id);
      if (opts.open) expand(id);
      focusItem(id, opts.open ? "start" : "nearest");
    },
    [expand, focusItem],
  );

  const toggle = useCallback(
    (id: string) => {
      setSelectedId(id);
      expand(expandedId === id ? null : id);
      if (expandedId !== id) focusItem(id, "start");
    },
    [expand, expandedId, focusItem],
  );

  const rowFor = useCallback((alert: Alert) => rows[alert.source.event_id ?? ""], [rows]);

  const runDecision = useCallback(
    (alert: Alert, decision: "approve" | "deny", denyReason?: string) => {
      const row = rowFor(alert);
      if (!row || !row.can_decide) return;
      // Move on first: the next item (or the previous one at the end) takes the selection, and
      // stays open if this one was — so reviewing continues without a keystroke.
      const index = items.findIndex((a) => a.id === alert.id);
      const next = items[index + 1] ?? items[index - 1] ?? null;
      const wasOpen = expandedId === alert.id;
      setDenyingId(null);
      setReason("");
      setViewer(null);
      setSelectedId(next?.id ?? null);
      setExpandedId(wasOpen && next ? next.id : null);
      focusItem(next?.id ?? null, wasOpen ? "start" : "nearest");
      void decide({ tenantId, alert, row, decision, reason: denyReason });
    },
    [expandedId, focusItem, items, rowFor, tenantId],
  );

  const startDeny = useCallback(
    (alert: Alert) => {
      const row = rowFor(alert);
      if (!row || !row.can_decide) {
        if (expandedId !== alert.id) select(alert.id, { open: true }); // shows why not
        return;
      }
      setSelectedId(alert.id);
      if (expandedId !== alert.id) {
        setExpandedId(alert.id);
        setViewer(null);
      }
      setReason("");
      setDenyingId(alert.id);
    },
    [expandedId, rowFor, select],
  );

  const cancelDeny = useCallback(() => {
    const id = denyingId;
    setDenyingId(null);
    setReason("");
    if (id) focusItem(id);
  }, [denyingId, focusItem]);

  // Global shortcuts while the queue is on screen — never while typing in a field.
  const onKey = useRef<(event: KeyboardEvent) => void>(() => undefined);
  onKey.current = (event: KeyboardEvent) => {
    if (event.defaultPrevented || event.metaKey || event.ctrlKey || event.altKey) return;
    if (isTypingTarget(event.target) || !inQueueScope(event.target, listRef.current) || !items.length) return;
    const index = items.findIndex((a) => a.id === selectedId);
    const current = index >= 0 ? items[index] : null;
    const move = (delta: number) => {
      const target = current ? items[Math.min(items.length - 1, Math.max(0, index + delta))] : items[0];
      // With an item open, the preview follows the selection (flip through the queue).
      select(target.id, { open: expandedId !== null });
    };
    switch (event.key) {
      case "j":
      case "ArrowDown":
        event.preventDefault();
        move(1);
        return;
      case "k":
      case "ArrowUp":
        event.preventDefault();
        move(-1);
        return;
      case "Enter":
        if (isNativeActivator(event.target)) return; // a focused button handles its own Enter
        event.preventDefault();
        toggle((current ?? items[0]).id);
        return;
      case "Escape":
        if (denyingId) cancelDeny();
        else if (expandedId) {
          const id = expandedId;
          expand(null);
          focusItem(id);
        } else return;
        event.preventDefault();
        return;
      case "a":
        if (!current) return;
        event.preventDefault();
        if (expandedId !== current.id) select(current.id, { open: true });
        else runDecision(current, "approve");
        return;
      case "d":
        if (!current) return;
        event.preventDefault();
        startDeny(current);
        return;
      case "o":
        if (!current || !onOpen) return;
        event.preventDefault();
        onOpen(current);
        return;
    }
  };
  useEffect(() => {
    const handler = (event: KeyboardEvent) => onKey.current(event);
    window.addEventListener("keydown", handler);
    return () => window.removeEventListener("keydown", handler);
  }, []);

  return (
    <div ref={listRef} className="flex flex-col gap-2" role="list" aria-label="Approvals waiting for you">
      {loadError && !Object.keys(rows).length ? (
        <p className="text-xs text-red-600">Couldn't load the approvals: {loadError}</p>
      ) : null}
      {items.map((alert) => (
        <QueueItem
          key={alert.id}
          alert={alert}
          row={rowFor(alert)}
          tenantId={tenantId}
          selected={selectedId === alert.id}
          expanded={expandedId === alert.id}
          denying={denyingId === alert.id}
          reason={denyingId === alert.id ? reason : ""}
          error={errors[alert.id]}
          viewerFile={viewer?.alertId === alert.id ? viewer.file : null}
          registerHeader={(el) => {
            if (el) headers.current.set(alert.id, el);
            else headers.current.delete(alert.id);
          }}
          onToggle={() => toggle(alert.id)}
          onApprove={() => runDecision(alert, "approve")}
          onDenyStart={() => startDeny(alert)}
          onDenyConfirm={() => runDecision(alert, "deny", reason)}
          onDenyCancel={cancelDeny}
          onReasonChange={setReason}
          onOpenThread={onOpen ? () => onOpen(alert) : undefined}
          onPreviewFile={(file) => setViewer({ alertId: alert.id, file })}
          onCloseViewer={() => setViewer(null)}
          onDismissError={() => clearDecisionError(alert.id)}
        />
      ))}
    </div>
  );
}

interface QueueItemProps {
  alert: Alert;
  row?: PendingApprovalRow;
  tenantId: string;
  selected: boolean;
  expanded: boolean;
  denying: boolean;
  reason: string;
  error?: string;
  viewerFile: FileChipData | null;
  registerHeader: (el: HTMLButtonElement | null) => void;
  onToggle: () => void;
  onApprove: () => void;
  onDenyStart: () => void;
  onDenyConfirm: () => void;
  onDenyCancel: () => void;
  onReasonChange: (value: string) => void;
  onOpenThread?: () => void;
  onPreviewFile: (file: FileChipData) => void;
  onCloseViewer: () => void;
  onDismissError: () => void;
}

function QueueItem({
  alert,
  row,
  tenantId,
  selected,
  expanded,
  denying,
  reason,
  error,
  viewerFile,
  registerHeader,
  onToggle,
  onApprove,
  onDenyStart,
  onDenyConfirm,
  onDenyCancel,
  onReasonChange,
  onOpenThread,
  onPreviewFile,
  onCloseViewer,
  onDismissError,
}: QueueItemProps) {
  const preview = row?.event.payload.preview ?? null;
  const email = preview?.kind === "email" ? preview : null;
  const summary = preview?.kind === "summary" ? preview : null;
  const conversation = row?.conversation;
  const panelId = `approval-${alert.id}`;
  const links = useMemo<FileLinks>(
    () => ({ href: conversationFileHref(conversation?.conversation_id ?? alert.source.conversation_id, tenantId), tenantId }),
    [conversation?.conversation_id, alert.source.conversation_id, tenantId],
  );
  const pinned = useMemo(() => (email ? emailPinsFiles(email) : false), [email]);
  const canDecide = Boolean(row?.can_decide);
  const meta = [conversation?.subject, row?.mailbox?.address ?? (conversation && !conversation.is_mail ? "Chat" : null)]
    .filter(Boolean)
    .join(" · ");
  // Their latest message, out of context: its summary, else its opening words (quoted).
  const theirSummary = conversation?.is_mail ? conversation.summary?.trim() : null;
  const snippet = conversation?.is_mail && !theirSummary ? conversation.snippet?.trim() : null;
  const customer = conversation?.primary_participant;

  return (
    <div
      role="listitem"
      className={cn(
        "overflow-hidden rounded-md border bg-stone-50 transition-colors",
        selected ? "border-[color:var(--ac-accent)]" : "border-stone-200",
      )}
    >
      <button
        ref={registerHeader}
        type="button"
        onClick={onToggle}
        aria-expanded={expanded}
        aria-controls={panelId}
        className="flex w-full scroll-mt-3 items-center gap-3 px-3 py-2.5 text-left outline-none hover:bg-stone-100 focus-visible:bg-stone-100"
      >
        <span className="flex h-7 w-7 shrink-0 items-center justify-center rounded-md bg-amber-50 text-amber-600" aria-hidden>
          {email ? <PaperPlaneIcon width={14} height={14} /> : <BoltIcon width={14} height={14} />}
        </span>
        <span className="min-w-0 flex-1">
          <span className="block truncate text-sm font-medium text-ink">{approvalTitle(alert, row)}</span>
          {meta ? <span className="block truncate text-xs text-muted">{meta}</span> : null}
        </span>
        {error ? (
          <span className="shrink-0 rounded-[3px] border border-red-200 bg-red-50 px-1.5 py-0.5 text-[10px] text-red-700">
            Didn't go through
          </span>
        ) : row && !row.can_decide ? (
          <span className="hidden shrink-0 rounded-[3px] border border-stone-200 px-1.5 py-0.5 text-[10px] text-stone-500 sm:inline">
            View only
          </span>
        ) : null}
        <span className="shrink-0 font-mono text-[11px] text-muted" title={row?.event.timestamp ?? alert.first_seen}>
          {formatAge(row?.event.timestamp ?? alert.first_seen)}
        </span>
        <ChevronDownIcon
          width={14}
          height={14}
          className={cn("shrink-0 text-stone-400 transition-transform", expanded ? "rotate-180" : "")}
        />
      </button>

      {expanded ? (
        <div id={panelId} className="border-t border-stone-200 bg-white">
          <div className="flex flex-wrap items-baseline gap-x-2 gap-y-0.5 px-3 pt-2 text-[11px]">
            <span className="font-semibold uppercase tracking-wide text-amber-700">
              {email ? (email.mode === "draft" ? "Draft waiting for your approval" : "Email waiting for your approval") : "Waiting for your approval"}
            </span>
            {row?.tool_name ? <span className="font-mono text-stone-400">{row.tool_name}</span> : null}
          </div>
          {theirSummary ? (
            <p className="px-3 pt-1 text-xs text-stone-500">
              <span className="text-stone-400">{customer ? `${customer}'s message` : "Their message"}:</span> {theirSummary}
            </p>
          ) : snippet ? (
            <p className="px-3 pt-1 text-xs text-stone-500">
              <span className="text-stone-400">{customer ? `${customer} wrote` : "Their message"}:</span> “{snippet}”
            </p>
          ) : null}

          {!row ? (
            <p className="px-3 py-3 text-xs text-stone-400">Loading what the agent wants to do…</p>
          ) : email ? (
            <EmailPreviewBody preview={email} links={links} onPreviewFile={onPreviewFile} />
          ) : summary ? (
            <>
              {summary.title ? <p className="px-3 pt-2 text-sm font-medium text-stone-800">{summary.title}</p> : null}
              <SummaryPreviewBody preview={summary} links={links} onPreviewFile={onPreviewFile} />
            </>
          ) : (
            <p className="px-3 py-2 text-xs text-stone-500">
              No preview for this action. Open the thread to see the full request.
            </p>
          )}

          {viewerFile ? <FileViewer file={viewerFile} links={links} onClose={onCloseViewer} /> : null}

          {error ? (
            <div className="mx-3 mb-2 flex items-start gap-2 rounded-md border border-red-200 bg-red-50 px-2.5 py-1.5 text-xs text-red-700">
              <span className="min-w-0 flex-1">That didn't go through: {error}</span>
              <button type="button" onClick={onDismissError} aria-label="Dismiss" className="shrink-0 text-red-600 hover:text-red-800">
                <CloseIcon width={12} height={12} />
              </button>
            </div>
          ) : null}

          {denying ? (
            <form
              className="flex flex-wrap items-center gap-2 border-t border-stone-200 px-3 py-2"
              onSubmit={(event) => {
                event.preventDefault();
                onDenyConfirm();
              }}
            >
              <input
                autoFocus
                value={reason}
                onChange={(event) => onReasonChange(event.target.value)}
                onKeyDown={(event) => {
                  if (event.key === "Escape") {
                    event.preventDefault();
                    event.stopPropagation();
                    onDenyCancel();
                  }
                }}
                placeholder="Reason (optional) — the agent sees this"
                aria-label="Reason for denying"
                className="ac-input h-8 min-w-[12rem] flex-1 py-1 text-xs"
              />
              <button type="button" onClick={onDenyCancel} className={quietButton}>
                Cancel
              </button>
              <button type="submit" className={outlineButton}>
                Deny
              </button>
            </form>
          ) : (
            <div className="flex flex-wrap items-center justify-end gap-2 border-t border-stone-200 px-3 py-2">
              <span className="mr-auto min-w-0 text-[11px] text-stone-400">
                {row && !row.can_decide ? row.why_not : pinned ? "Exactly these file versions will be sent." : null}
              </span>
              {onOpenThread ? (
                <button type="button" onClick={onOpenThread} className={quietButton} aria-keyshortcuts="o">
                  <ExternalLinkIcon width={12} height={12} /> Open thread
                </button>
              ) : null}
              <button type="button" onClick={onDenyStart} disabled={!canDecide} className={outlineButton} aria-keyshortcuts="d">
                Deny
              </button>
              <button
                type="button"
                onClick={onApprove}
                disabled={!canDecide}
                aria-keyshortcuts="a"
                className="rounded-md px-3 py-1.5 text-xs font-semibold disabled:cursor-not-allowed disabled:opacity-50"
                style={{ background: "var(--ac-accent)", color: "var(--ac-accent-contrast)" }}
              >
                {email ? emailApproveLabel(email) : "Approve"}
              </button>
            </div>
          )}
        </div>
      ) : null}
    </div>
  );
}

const quietButton =
  "inline-flex items-center gap-1 rounded-md px-2.5 py-1.5 text-xs font-medium text-stone-600 hover:bg-stone-100 hover:text-stone-800";
const outlineButton =
  "rounded-md border border-stone-300 bg-white px-3 py-1.5 text-xs font-medium text-stone-600 hover:bg-stone-50 disabled:cursor-not-allowed disabled:opacity-50";

// A pinned attachment shown in place: the exact version the approval will send.
function FileViewer({ file, links, onClose }: { file: FileChipData; links: FileLinks; onClose: () => void }) {
  const src = fileChipHref(file, links, true);
  const download = fileChipHref(file, links, false);
  if (!src) return null;
  return (
    <div className="mx-3 mb-2.5 overflow-hidden rounded-md border border-stone-200">
      <div className="flex items-center gap-1 border-b border-stone-200 bg-stone-100 py-1 pl-2.5 pr-1">
        <span className="min-w-0 flex-1 truncate text-xs font-medium text-stone-700" title={file.filename}>
          {file.filename}
        </span>
        {file.version != null ? (
          <span className="shrink-0 font-mono text-[10px] text-stone-400" title="The version this approval sends">
            v{file.version}
          </span>
        ) : null}
        <ViewerAction href={src} label="Open in a new tab" newTab>
          <ExternalLinkIcon width={13} height={13} />
        </ViewerAction>
        {download ? (
          <ViewerAction href={download} label={`Download ${file.filename}`} download={file.filename}>
            <DownloadIcon width={13} height={13} />
          </ViewerAction>
        ) : null}
        <button
          type="button"
          onClick={onClose}
          aria-label="Close the preview"
          title="Close the preview"
          className="inline-flex h-7 w-7 items-center justify-center rounded-md text-stone-500 hover:bg-stone-200 hover:text-stone-800"
        >
          <CloseIcon width={13} height={13} />
        </button>
      </div>
      {isPdf(file.mimeType, file.filename) ? (
        // The file response carries its own CSP sandbox; a sandbox attribute here would stop the
        // browser's PDF viewer from rendering it at all.
        <iframe src={src} title={`Preview of ${file.filename}`} className="block h-[min(70vh,640px)] w-full bg-white" />
      ) : (
        <img src={src} alt={`Preview of ${file.filename}`} className="mx-auto block max-h-[70vh] max-w-full bg-white" />
      )}
    </div>
  );
}

function ViewerAction({
  href,
  label,
  newTab,
  download,
  children,
}: {
  href: string;
  label: string;
  newTab?: boolean;
  download?: string;
  children: ReactNode;
}) {
  return (
    <a
      href={href}
      aria-label={label}
      title={label}
      {...(newTab ? { target: "_blank", rel: "noopener noreferrer" } : {})}
      {...(download ? { download } : {})}
      className="inline-flex h-7 w-7 items-center justify-center rounded-md text-stone-500 hover:bg-stone-200 hover:text-stone-800"
    >
      {children}
    </a>
  );
}

function Key({ children }: { children: ReactNode }) {
  return (
    <kbd className="rounded-[3px] border border-stone-200 bg-stone-50 px-1 font-mono text-[10px] leading-4 text-stone-500">
      {children}
    </kbd>
  );
}

const SHORTCUTS: { keys: string[]; label: string }[] = [
  { keys: ["j", "k"], label: "move" },
  { keys: ["Enter"], label: "open" },
  { keys: ["a"], label: "approve" },
  { keys: ["d"], label: "deny" },
  { keys: ["o"], label: "open thread" },
];

// The quiet shortcut hint beside the "Needs you" heading (keyboards only: hidden on phones).
export function QueueKeyHint() {
  return (
    <p className="hidden flex-wrap items-center gap-x-3 gap-y-1 text-[11px] text-muted md:flex" aria-hidden>
      {SHORTCUTS.map(({ keys, label }) => (
        <span key={label} className="inline-flex items-center gap-1">
          {keys.map((key) => (
            <Key key={key}>{key}</Key>
          ))}
          <span>{label}</span>
        </span>
      ))}
    </p>
  );
}

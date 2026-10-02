/**
 * Approval cards for blocked tool calls that carry a structured preview:
 *  - EmailApprovalCard: the exact outbound message (recipients, subject, sanitized body in the
 *    shared sandboxed EmailBodyFrame, pinned attachment chips) + Approve & send / Deny.
 *  - SummaryApprovalCard: any tool's plain-language summary (title, bullets, label/value rows,
 *    chips) + Approve / Deny.
 * Amber marks the agent's request; cyan is the operator's primary action.
 * EmailPreviewBody / SummaryPreviewBody are the cards' bodies alone (no header, no actions),
 * reused by the Attention approval queue (features/attention/ApprovalQueue.tsx).
 */
import { useEffect, useMemo, useState, type ReactNode } from "react";

import { BoltIcon, PaperPlaneIcon } from "@/components/icons";
import { EmailBodyFrame } from "@/features/mail/EmailBodyFrame";
import type { EmailApprovalPreview, SummaryApprovalPreview } from "@/lib/types";
import { buildPreviewDocument } from "./emailPreview";
import { FileChipList } from "./FileChips";
import { chipsFromMeta, type FileChipData, type FileLinks } from "./files";

export interface ApprovalActionProps {
  canApprove: boolean;
  requiredPermission?: string;
  onApprove: () => void;
  onDeny: () => void;
}

function ApprovalActions({
  canApprove,
  requiredPermission,
  onApprove,
  onDeny,
  approveLabel,
  note,
}: ApprovalActionProps & { approveLabel: string; note?: ReactNode }) {
  // Lock the buttons once clicked so a slow round-trip can't double-resolve; the row
  // re-renders as approved/denied when the event lands (re-enabled if it never does).
  const [busy, setBusy] = useState<"approve" | "deny" | null>(null);
  useEffect(() => {
    if (!busy) return;
    const timer = window.setTimeout(() => setBusy(null), 8000);
    return () => window.clearTimeout(timer);
  }, [busy]);
  const disabled = !canApprove || busy !== null;
  return (
    <div className="flex flex-wrap items-center justify-end gap-2 border-t border-stone-200 px-3 py-2">
      <span className="mr-auto min-w-0 text-[11px] text-stone-400">
        {canApprove ? note : `Requires the "${requiredPermission}" permission to approve`}
      </span>
      <button
        type="button"
        disabled={disabled}
        onClick={() => {
          setBusy("deny");
          onDeny();
        }}
        className="rounded-md border border-stone-300 bg-white px-3 py-1.5 text-xs font-medium text-stone-600 hover:bg-stone-50 disabled:cursor-not-allowed disabled:opacity-50"
      >
        {busy === "deny" ? "Denying…" : "Deny"}
      </button>
      <button
        type="button"
        disabled={disabled}
        onClick={() => {
          setBusy("approve");
          onApprove();
        }}
        className="rounded-md px-3 py-1.5 text-xs font-semibold disabled:cursor-not-allowed disabled:opacity-50"
        style={{ background: "var(--ac-accent)", color: "var(--ac-accent-contrast)" }}
      >
        {busy === "approve" ? "Approving…" : approveLabel}
      </button>
    </div>
  );
}

function CardHeader({ icon, label, title }: { icon: ReactNode; label: string; title?: string }) {
  return (
    <div className="border-b border-amber-200 bg-amber-50 px-3 py-2">
      <div className="flex items-center gap-1.5 text-[11px] font-semibold uppercase tracking-wide text-amber-700">
        {icon}
        {label}
      </div>
      {title ? <p className="mt-0.5 text-sm font-medium text-stone-800">{title}</p> : null}
    </div>
  );
}

function RecipientRow({ label, values }: { label: string; values?: string[] }) {
  if (!values?.length) return null;
  return (
    <div className="flex gap-3 text-xs">
      <span className="w-14 shrink-0 text-stone-400">{label}</span>
      <span className="min-w-0 break-words text-stone-700">{values.join(", ")}</span>
    </div>
  );
}

const EMAIL_LABELS: Record<string, string> = {
  reply: "Approve reply",
  compose: "Approve new email",
  forward: "Approve forward",
  send_draft: "Approve sending draft",
};

export function emailApproveLabel(preview: EmailApprovalPreview): string {
  if (preview.mode === "draft") return "Approve";
  if (preview.action === "forward" || preview.draft_kind === "forward") return "Approve & forward";
  return "Approve & send";
}

/** The card's header label for an email approval ("Approve reply", "Approve forward", …). */
export function emailActionLabel(preview: EmailApprovalPreview): string {
  return EMAIL_LABELS[preview.action ?? "compose"] ?? "Approve email";
}

/** Whether the approval pinned its attachments to exact versions (what will be sent). */
export function emailPinsFiles(preview: EmailApprovalPreview): boolean {
  return chipsFromMeta(preview.attachments).some((f) => f.version != null || f.sha256);
}

/**
 * The reviewable body of an email approval — recipients, subject, the sanitized message in the
 * shared sandboxed frame, and the pinned attachment chips — without header or actions. Shared by
 * the thread's EmailApprovalCard and the Attention approval queue. `onPreviewFile` lets a host
 * show a previewable file in place instead of opening a new tab.
 */
export function EmailPreviewBody({
  preview,
  links,
  onPreviewFile,
}: {
  preview: EmailApprovalPreview;
  links?: FileLinks;
  onPreviewFile?: (file: FileChipData) => void;
}) {
  const files = useMemo(() => chipsFromMeta(preview.attachments), [preview.attachments]);
  const doc = useMemo(
    () => (preview.body_html ? buildPreviewDocument(preview.body_html) : null),
    [preview.body_html],
  );
  return (
    <>
      <div className="space-y-1 px-3 py-2">
        <RecipientRow label="To" values={preview.to} />
        <RecipientRow label="Cc" values={preview.cc} />
        <RecipientRow label="Bcc" values={preview.bcc} />
        <div className="flex gap-3 text-xs">
          <span className="w-14 shrink-0 text-stone-400">Subject</span>
          <span className="min-w-0 break-words font-medium text-stone-800">{preview.subject || "(no subject)"}</span>
        </div>
      </div>
      <div className="px-3 pb-2">
        {doc ? (
          <EmailBodyFrame html={doc} maxHeight={320} fallbackHeight={160} fade expandable className="rounded-md border border-stone-200" />
        ) : preview.body_text ? (
          <pre className="max-h-80 overflow-y-auto whitespace-pre-wrap rounded-md border border-stone-200 bg-white p-3 font-sans text-sm text-stone-700">
            {preview.body_text}
          </pre>
        ) : (
          <p className="text-xs text-stone-400">No message body.</p>
        )}
        {preview.quote_omitted ? (
          <p className="mt-1 text-[11px] text-stone-400">The quoted original is sent below this reply but not shown here.</p>
        ) : null}
        {preview.body_truncated ? (
          <p className="mt-1 text-[11px] text-stone-400">Long message — the preview is shortened; the full text is sent.</p>
        ) : null}
      </div>
      {files.length ? (
        <div className="px-3 pb-2.5">
          <p className="mb-1.5 text-[10px] font-semibold uppercase tracking-wide text-stone-400">
            {files.length} attachment{files.length === 1 ? "" : "s"}
          </p>
          <FileChipList files={files} links={links} onPreview={onPreviewFile} />
        </div>
      ) : null}
    </>
  );
}

export function EmailApprovalCard({
  preview,
  description,
  links,
  ...actions
}: ApprovalActionProps & {
  preview: EmailApprovalPreview;
  description?: string;
  links?: FileLinks;
}) {
  const pinned = useMemo(() => emailPinsFiles(preview), [preview]);
  return (
    <div className="overflow-hidden rounded-md border border-amber-200 bg-white">
      <CardHeader icon={<PaperPlaneIcon />} label={emailActionLabel(preview)} title={description} />
      <EmailPreviewBody preview={preview} links={links} />
      <ApprovalActions
        {...actions}
        approveLabel={emailApproveLabel(preview)}
        note={pinned ? "Exactly these file versions will be sent." : undefined}
      />
    </div>
  );
}

/**
 * The plain-language body of a summary approval (bullets, label/value rows, file chips) without
 * header or actions — shared by SummaryApprovalCard and the Attention approval queue.
 */
export function SummaryPreviewBody({
  preview,
  links,
  onPreviewFile,
}: {
  preview: SummaryApprovalPreview;
  links?: FileLinks;
  onPreviewFile?: (file: FileChipData) => void;
}) {
  const files = useMemo(() => chipsFromMeta(preview.attachments), [preview.attachments]);
  const bullets = (preview.summary ?? []).filter((line) => typeof line === "string" && line.trim());
  const details = (preview.details ?? []).filter((row) => row && typeof row.label === "string");
  if (!bullets.length && !details.length && !files.length) return null;
  return (
    <div className="space-y-2 px-3 py-2.5">
      {bullets.length ? (
        <ul className="list-disc space-y-0.5 pl-4 text-sm text-stone-700">
          {bullets.map((line, i) => (
            <li key={i}>{line}</li>
          ))}
        </ul>
      ) : null}
      {details.length ? (
        <dl className="grid grid-cols-[minmax(0,auto)_minmax(0,1fr)] gap-x-3 gap-y-1 text-xs">
          {details.map((row, i) => (
            <div key={i} className="contents">
              <dt className="text-stone-400">{row.label}</dt>
              <dd className="min-w-0 break-words text-stone-700">{String(row.value ?? "")}</dd>
            </div>
          ))}
        </dl>
      ) : null}
      {files.length ? <FileChipList files={files} links={links} onPreview={onPreviewFile} /> : null}
    </div>
  );
}

export function SummaryApprovalCard({
  preview,
  description,
  toolLabel,
  links,
  ...actions
}: ApprovalActionProps & {
  preview: SummaryApprovalPreview;
  description?: string;
  toolLabel: string;
  links?: FileLinks;
}) {
  return (
    <div className="overflow-hidden rounded-md border border-amber-200 bg-white">
      <CardHeader icon={<BoltIcon width={12} height={12} />} label={`Approval needed · ${toolLabel}`} title={preview.title || description} />
      <SummaryPreviewBody preview={preview} links={links} />
      <ApprovalActions {...actions} approveLabel="Approve" />
    </div>
  );
}

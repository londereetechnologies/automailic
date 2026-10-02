import { CheckIcon, CloseIcon } from "@/components/icons";
import { cn } from "@/lib/cn";
import { dismissReceipt, requestReview, useDecisionState, type ReceiptTone } from "@/features/attention/decisions";
import type { Alert } from "@/features/attention/types";

function ToneIcon({ tone }: { tone: ReceiptTone }) {
  if (tone === "working") {
    // The vitals "working" idiom: a breathing amber dot while the resumed agent turn runs.
    return (
      <span className="flex h-[13px] w-[13px] shrink-0 items-center justify-center" aria-hidden>
        <span className="ac-dot-pulse h-2 w-2 rounded-full bg-amber-400" />
      </span>
    );
  }
  if (tone === "ok") return <CheckIcon width={13} height={13} className="shrink-0 text-emerald-500" aria-hidden />;
  return (
    <CloseIcon
      width={13}
      height={13}
      className={cn("shrink-0", tone === "failed" ? "text-red-500" : "text-stone-400")}
      aria-hidden
    />
  );
}

// The brief confirmations for decisions made from the approval queue ("Sent to …", "Denied",
// or what went wrong), newest first. Each fades on its own once settled (decisions.ts).
export function DecisionReceipts({ onOpen }: { onOpen?: (alert: Alert) => void }) {
  const { receipts } = useDecisionState();
  return (
    <div role="status" aria-live="polite" className={cn("flex flex-col gap-1", receipts.length ? "" : "hidden")}>
      {receipts.map((receipt) => (
        <div
          key={receipt.key}
          className={cn(
            "flex items-center gap-2 rounded-md border px-3 py-1.5 text-xs",
            receipt.tone === "failed" ? "border-red-200 bg-red-50" : "border-stone-200 bg-stone-50",
          )}
        >
          <ToneIcon tone={receipt.tone} />
          <span className={cn("shrink-0 font-medium", receipt.tone === "failed" ? "text-red-700" : "text-ink")}>
            {receipt.text}
          </span>
          <span className="min-w-0 flex-1 truncate text-muted">{receipt.context ?? ""}</span>
          {receipt.tone === "failed" && receipt.reviewable ? (
            <button
              type="button"
              onClick={() => {
                requestReview(receipt.alert.id);
                dismissReceipt(receipt.key);
              }}
              className="shrink-0 rounded-md px-2 py-0.5 text-[11px] font-medium text-stone-600 hover:bg-stone-100 hover:text-stone-800"
            >
              Review
            </button>
          ) : receipt.tone !== "working" && onOpen ? (
            <button
              type="button"
              onClick={() => onOpen(receipt.alert)}
              className="shrink-0 rounded-md px-2 py-0.5 text-[11px] font-medium text-stone-600 hover:bg-stone-100 hover:text-stone-800"
            >
              Open thread
            </button>
          ) : null}
          <button
            type="button"
            onClick={() => dismissReceipt(receipt.key)}
            aria-label="Dismiss"
            className="inline-flex h-6 w-6 shrink-0 items-center justify-center rounded-md text-stone-400 hover:bg-stone-100 hover:text-stone-700"
          >
            <CloseIcon width={12} height={12} />
          </button>
        </div>
      ))}
    </div>
  );
}

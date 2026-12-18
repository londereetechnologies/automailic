import { useEffect, useState } from "react";

import { CheckIcon, CloseIcon } from "@/components/icons";
import { apiRequest } from "@/lib/api";
import { useHistoryBackClose } from "@/lib/useHistoryBackClose";


// Copy text to the clipboard; falls back to a hidden textarea where the async Clipboard
// API is unavailable (plain-http LAN origins aren't a secure context).
async function copyText(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    /* fall through to the legacy path */
  }
  const area = document.createElement("textarea");
  area.value = text;
  area.setAttribute("readonly", "");
  area.style.position = "fixed";
  area.style.opacity = "0";
  document.body.appendChild(area);
  area.select();
  let ok = false;
  try {
    ok = document.execCommand("copy");
  } catch {
    ok = false;
  }
  area.remove();
  return ok;
}


// "View headers": the message's header block (as the provider reports it) in a modal,
// with a Copy button — for diagnosing delivery, authentication (SPF/DKIM/DMARC) and
// threading problems. Reads GET /api/mail/{mailbox}/messages/{id}/headers on open.
export function HeadersModal({
  mailboxId,
  tenantId,
  providerMessageId,
  subject,
  onClose,
}: {
  mailboxId: string;
  tenantId: string;
  providerMessageId: string;
  subject?: string;
  onClose: () => void;
}) {
  const [headers, setHeaders] = useState<Record<string, string> | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [copied, setCopied] = useState<"ok" | "failed" | null>(null);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [onClose]);
  useHistoryBackClose(true, onClose);

  useEffect(() => {
    let cancelled = false;
    void (async () => {
      try {
        const payload = await apiRequest<{ headers: Record<string, string> }>(
          `/api/mail/${encodeURIComponent(mailboxId)}/messages/${encodeURIComponent(providerMessageId)}/headers`,
          { tenantId },
        );
        if (!cancelled) setHeaders(payload.headers ?? {});
      } catch (err) {
        if (!cancelled) setError(err instanceof Error ? err.message : "Couldn't load the headers.");
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [mailboxId, providerMessageId, tenantId]);

  const raw = headers
    ? Object.entries(headers)
        .map(([name, value]) => `${name}: ${value}`)
        .join("\n")
    : "";

  async function handleCopy() {
    const ok = await copyText(raw);
    setCopied(ok ? "ok" : "failed");
    window.setTimeout(() => setCopied(null), 1800);
  }

  return (
    <div
      className="fixed inset-0 z-50 flex md:items-center md:justify-center md:bg-black/40 md:p-4"
      role="dialog"
      aria-modal="true"
      aria-label="Message headers"
      onMouseDown={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div className="ac-overlay-enter flex h-full w-full flex-col overflow-hidden border-stone-200 bg-white shadow-xl md:h-auto md:max-h-[85dvh] md:w-[min(56rem,80vw)] md:rounded-2xl md:border">
        <div className="flex items-center gap-2 border-b border-stone-200 px-3 py-2.5 md:px-5 md:py-3">
          <button
            type="button"
            onClick={onClose}
            aria-label="Back to conversation"
            className="-ml-1 flex shrink-0 items-center gap-1 rounded-md px-2 py-1 text-sm font-medium text-[var(--ac-accent)] hover:bg-[var(--ac-accent-soft)] md:hidden"
          >
            ‹ Back
          </button>
          <div className="min-w-0 flex-1">
            <p className="truncate text-base font-semibold text-stone-900">Message headers</p>
            {subject ? <p className="truncate text-xs text-stone-400">{subject}</p> : null}
          </div>
          <button
            type="button"
            onClick={() => void handleCopy()}
            disabled={!headers || !raw}
            className="inline-flex shrink-0 items-center gap-1.5 rounded-lg border border-stone-300 bg-white px-3 py-1.5 text-xs font-medium text-stone-600 hover:bg-stone-50 disabled:opacity-50"
          >
            {copied === "ok" ? <CheckIcon width={12} height={12} /> : null}
            {copied === "ok" ? "Copied" : copied === "failed" ? "Copy failed" : "Copy"}
          </button>
          <button
            type="button"
            onClick={onClose}
            aria-label="Close"
            className="hidden shrink-0 rounded-md px-2 py-1 text-stone-400 transition hover:bg-stone-100 hover:text-stone-700 md:block"
          >
            <CloseIcon width={16} height={16} />
          </button>
        </div>
        <div className="min-h-0 flex-1 overflow-auto overscroll-contain px-5 py-4">
          {error ? (
            <p className="text-xs text-red-500">{error}</p>
          ) : headers === null ? (
            <p className="text-xs text-stone-400">Loading headers…</p>
          ) : raw ? (
            <pre className="whitespace-pre-wrap break-all font-mono text-xs leading-relaxed text-stone-700">{raw}</pre>
          ) : (
            <p className="text-xs text-stone-400">This message has no headers to show.</p>
          )}
        </div>
      </div>
    </div>
  );
}

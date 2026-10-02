import { useEffect } from "react";
import { CloseIcon, PaperclipIcon } from "@/components/icons";

import { EmailBodyFrame } from "@/features/mail/EmailBodyFrame";
import { useHistoryBackClose } from "@/lib/useHistoryBackClose";
import { formatBytes, formatDateTime, senderDisplay } from "@/lib/format";
import type { ThreadMessage } from "@/lib/types";


export interface ModalAttachment {
  id: string;
  filename: string;
  mime_type: string;
  size_bytes: number;
  inline: boolean;
}


// The full-message modal (T07.F2): the whole email — metadata, body, and attachments —
// in a focused view. The body renders via the shared EmailBodyFrame (locked-down sandbox,
// server-sanitized + CSP-wrapped) sized to its content, so a short message is short and a tall
// one is scrolled by the modal body — exactly one scroller, and the untrusted HTML is never
// nested in the app DOM. 80% of the viewport wide, 90% tall.
export function MessageModal({
  message,
  bodyHtml,
  bodyText,
  attachments,
  attachmentHref,
  onClose,
}: {
  message: ThreadMessage;
  bodyHtml?: string | null;
  bodyText?: string | null;
  attachments: ModalAttachment[];
  attachmentHref: (attId: string, download: boolean) => string;
  onClose: () => void;
}) {
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [onClose]);
  // Device Back returns to the conversation rather than leaving the app.
  useHistoryBackClose(true, onClose);

  const from = senderDisplay(message.from_name, message.from_address);
  const to = (message.to ?? []).join(", ");
  const cc = (message.cc ?? []).join(", ");
  const shown = attachments.filter((a) => !a.inline);

  return (
    <div
      className="fixed inset-0 z-50 flex md:items-center md:justify-center md:bg-black/40 md:p-4"
      role="dialog"
      aria-modal="true"
      aria-label={message.subject || "Message"}
      onMouseDown={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      {/* Full-screen viewer on mobile (Back returns to the conversation); centered card on md+. */}
      <div className="ac-overlay-enter flex h-full w-full flex-col overflow-hidden border-stone-200 bg-white shadow-xl md:h-[90dvh] md:w-[80vw] md:rounded-2xl md:border">
        <div className="flex items-center gap-2 border-b border-stone-200 px-3 py-2.5 md:px-5 md:py-3">
          <button
            type="button"
            onClick={onClose}
            aria-label="Back to conversation"
            className="-ml-1 flex shrink-0 items-center gap-1 rounded-md px-2 py-1 text-sm font-medium text-[var(--ac-accent)] hover:bg-[var(--ac-accent-soft)] md:hidden"
          >
            ‹ Back
          </button>
          <p className="min-w-0 flex-1 truncate text-base font-semibold text-stone-900">{message.subject || "(no subject)"}</p>
          <button
            type="button"
            onClick={onClose}
            aria-label="Close"
            className="hidden shrink-0 rounded-md px-2 py-1 text-stone-400 transition hover:bg-stone-100 hover:text-stone-700 md:block"
          >
            <CloseIcon width={16} height={16} />
          </button>
        </div>

        {/* Metadata */}
        <div className="grid shrink-0 gap-0.5 border-b border-stone-100 px-5 py-3 text-xs text-stone-500">
          <div className="flex gap-2">
            <span className="w-12 shrink-0 text-stone-400">From</span>
            <span className="min-w-0 flex-1 truncate text-stone-700">
              <span className="font-medium text-stone-800">{from}</span>
              {message.from_name && message.from_address ? (
                <span className="text-stone-400"> · {message.from_address}</span>
              ) : null}
            </span>
            <span className="shrink-0 text-stone-400">{formatDateTime(message.date)}</span>
          </div>
          {to ? (
            <div className="flex gap-2">
              <span className="w-12 shrink-0 text-stone-400">To</span>
              <span className="min-w-0 flex-1 truncate text-stone-600">{to}</span>
            </div>
          ) : null}
          {cc ? (
            <div className="flex gap-2">
              <span className="w-12 shrink-0 text-stone-400">Cc</span>
              <span className="min-w-0 flex-1 truncate text-stone-600">{cc}</span>
            </div>
          ) : null}
        </div>

        {/* Body — the modal's single scroller. EmailBodyFrame is sized to the message's own
            height (links open in a new tab, sandbox stays locked), so short messages shrink and
            tall ones scroll here rather than in a nested iframe. */}
        <div className="min-h-0 flex-1 overflow-y-auto overscroll-y-contain">
          {bodyHtml ? (
            <EmailBodyFrame html={bodyHtml} fallbackHeight={480} />
          ) : (
            <div className="px-5 py-4">
              <pre className="whitespace-pre-wrap font-sans text-sm text-stone-700">{bodyText || "No body."}</pre>
            </div>
          )}
        </div>

        {/* Attachments */}
        {shown.length ? (
          <div className="flex shrink-0 flex-wrap gap-2 border-t border-stone-200 px-5 py-3">
            {shown.map((a) => {
              const isImage = a.mime_type.startsWith("image/");
              const previewHref = attachmentHref(a.id, false);
              return (
                <span
                  key={a.id}
                  className="inline-flex items-center gap-2 rounded-lg border border-stone-200 bg-white px-2.5 py-1.5 text-xs text-stone-600"
                >
                  {isImage ? (
                    <a href={previewHref} target="_blank" rel="noreferrer" title="Preview">
                      <img src={previewHref} alt={a.filename} className="h-8 w-8 rounded object-cover" />
                    </a>
                  ) : (
                    <PaperclipIcon width={12} height={12} className="text-stone-400" />
                  )}
                  <span className="flex flex-col">
                    <span className="max-w-[180px] truncate font-medium text-stone-700">{a.filename}</span>
                    <span className="text-[10px] text-stone-400">{formatBytes(a.size_bytes)}</span>
                  </span>
                  <a
                    href={attachmentHref(a.id, true)}
                    download={a.filename}
                    className="ml-1 rounded-md border border-stone-200 px-2 py-1 text-[11px] font-medium text-stone-600 hover:bg-stone-50"
                  >
                    Download
                  </a>
                </span>
              );
            })}
          </div>
        ) : null}
      </div>
    </div>
  );
}

import { useRef, useState } from "react";

import { PaperclipIcon, StarIcon } from "@/components/icons";
import { startMailDrag } from "@/features/mail/dragMail";
import { SenderAvatar, StatusDot, deriveThreadStatus } from "@/features/mail/StatusDot";
import type { MailThread } from "@/features/mail/threads";
import { formatListDate, senderAvatar, senderDisplay } from "@/lib/format";
import { threadRowPreview } from "@/lib/preview";

// A collapsed thread preview row in the list: a status dot + sender avatar anchor
// the row, with sender / subject / snippet stacked beside them and an attachment
// clip + thread count + relative date on the right. When a thread is open elsewhere,
// the other rows dim and act as "back to list".
export function ThreadPreviewRow({
  thread,
  dimmed,
  onClick,
  morph,
  draggable = false,
}: {
  thread: MailThread;
  dimmed: boolean;
  onClick: () => void;
  // When true, this row carries the shared morph name so a closing thread header morphs
  // back into it (T07.G4, reverse of the open morph).
  morph?: boolean;
  // Drag the row onto a sidebar folder to move the thread there (see dragMail.ts).
  draggable?: boolean;
}) {
  const m = thread.latest;
  const status = deriveThreadStatus(thread.unread, m.conversation);
  const display = senderDisplay(m.from_name, m.from_address);
  const avatar = senderAvatar(m.from_name, m.from_address);
  const hasAttachment = thread.messages.some((msg) => msg.has_attachments);
  const starred = thread.messages.some((msg) => msg.flags?.starred);
  // The stored conversation may hold more turns than this folder shows (e.g. sent replies).
  const turns = Math.max(thread.messages.length, m.conversation?.message_count ?? 0);
  const preview = threadRowPreview(m, turns);
  // The accent edge ties the row to its dot: blue for unread mail, brick for
  // agent attention (unread reply / working / awaiting approval). Read rows: none.
  const edge =
    status.kind === "unread-mail"
      ? "#2563eb"
      : status.kind === "unread-agent" || status.kind === "working" || status.kind === "hitl"
        ? "#c0432b"
        : "transparent";

  const rowRef = useRef<HTMLButtonElement>(null);
  // G4: tag this row with the shared morph name just before opening, so the open's View
  // Transition snapshots it and morphs its box into the thread header. Cleared shortly
  // after in case the open is aborted (on a successful open the list unmounts and the node
  // is gone). Inert where View Transitions aren't supported.
  function handleOpen() {
    const el = rowRef.current;
    if (el) {
      el.style.viewTransitionName = "ac-thread-card";
      window.setTimeout(() => {
        if (el) el.style.viewTransitionName = "";
      }, 500);
    }
    onClick();
  }

  const [dragging, setDragging] = useState(false);

  return (
    <button
      ref={rowRef}
      type="button"
      onClick={handleOpen}
      draggable={draggable}
      onDragStart={(e) => {
        const count = thread.messages.length;
        startMailDrag(
          e,
          { ids: thread.messages.map((msg) => msg.provider_message_id) },
          count > 1 ? `${m.subject || "(no subject)"} · ${count} messages` : m.subject || "(no subject)",
        );
        setDragging(true);
      }}
      onDragEnd={() => setDragging(false)}
      style={{ boxShadow: `inset 2px 0 0 0 ${edge}`, viewTransitionName: morph ? "ac-thread-card" : undefined }}
      className={`flex w-full items-start gap-3 border-b border-stone-100 px-4 py-3 text-left transition hover:bg-stone-50 ${
        dimmed || dragging ? "opacity-60" : ""
      }`}
    >
      <StatusDot status={status} className="mt-2.5" />
      <SenderAvatar initial={avatar.initial} bg={avatar.bg} fg={avatar.fg} className="mt-0.5" />
      <span className="min-w-0 flex-1">
        <span className="flex items-baseline justify-between gap-2">
          <span
            className={`truncate text-sm ${thread.unread ? "font-semibold text-stone-900" : "font-medium text-stone-700"}`}
          >
            {display}
          </span>
          <span className="flex shrink-0 items-center gap-1.5 text-[11px] text-stone-400">
            {starred ? (
              <StarIcon
                width={12}
                height={12}
                fill="currentColor"
                aria-hidden={false}
                aria-label="Starred"
                role="img"
                className="text-amber-500"
              />
            ) : null}
            {hasAttachment ? (
              <PaperclipIcon width={12} height={12} aria-hidden={false} aria-label="Has attachment" className="text-stone-400" />
            ) : null}
            {thread.messages.length > 1 ? (
              <span className="rounded-full bg-stone-100 px-1.5 py-0.5 text-[10px] font-medium leading-none text-stone-500">
                {thread.messages.length}
              </span>
            ) : null}
            {formatListDate(m.received_at || m.date || m.created_at)}
          </span>
        </span>
        <span className={`block truncate text-sm ${thread.unread ? "text-stone-900" : "text-stone-600"}`}>
          {m.subject || "(no subject)"}
        </span>
        {preview ? <span className="block truncate text-xs text-stone-400">{preview}</span> : null}
      </span>
    </button>
  );
}

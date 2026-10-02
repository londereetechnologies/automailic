import { useRef, useState } from "react";
import { ImageIcon, PaperclipIcon } from "@/components/icons";

import { ComposerButton } from "@/components/ComposerButton";
import type { UploadedFile } from "@/lib/conversationActions";

// The floating chat composer that hovers over the bottom of the conversation: a
// growing textarea plus the send/stop button. Submits on Enter (Shift+Enter for a
// newline). Files can be dragged in, pasted, or browsed for (T03.E5 slice 3) — they
// upload immediately and ride the next message as attachments. Presentational: the
// parent owns the input value, attachments, and the send/stop/attach actions.
export function ChatComposer({
  value,
  onChange,
  onKeyDown,
  onSend,
  onStop,
  canSend,
  working,
  placeholder = "Message Automailic…",
  attachments = [],
  onAttachFiles,
  onRemoveAttachment,
  uploading = false,
  warn = false,
  warnReason,
}: {
  value: string;
  onChange: (value: string) => void;
  onKeyDown?: (e: React.KeyboardEvent<HTMLTextAreaElement>) => void;
  onSend: () => void;
  onStop: () => void;
  canSend: boolean;
  working: boolean;
  placeholder?: string;
  attachments?: UploadedFile[];
  onAttachFiles?: (files: FileList | File[]) => void;
  onRemoveAttachment?: (ref: string) => void;
  uploading?: boolean;
  // Domain 13 — when the open conversation is contained (jailbreak/prompt-injection freeze),
  // a send is intercepted by a one-step "this thread may be poisoned" confirmation. The user
  // must acknowledge before each turn actually posts.
  warn?: boolean;
  warnReason?: string | null;
}) {
  const fileInputRef = useRef<HTMLInputElement>(null);
  const [dragOver, setDragOver] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const canAttach = Boolean(onAttachFiles);

  // Gate the actual send behind an acknowledgement when the thread is frozen. Re-arms after
  // each turn so every new submission into a poisoned thread is a conscious choice.
  function requestSend() {
    if (warn) {
      setConfirming(true);
      return;
    }
    onSend();
  }

  function confirmSend() {
    setConfirming(false);
    onSend();
  }

  return (
    <div className="pointer-events-auto w-full max-w-[75ch]">
      <div
        className="relative rounded-xl border bg-white shadow-lg"
        style={{ borderColor: dragOver ? "var(--ac-accent, #0f766e)" : "rgb(231 229 228)" }}
        onDragOver={
          canAttach
            ? (e) => {
                e.preventDefault();
                setDragOver(true);
              }
            : undefined
        }
        onDragLeave={canAttach ? () => setDragOver(false) : undefined}
        onDrop={
          canAttach
            ? (e) => {
                e.preventDefault();
                setDragOver(false);
                if (e.dataTransfer.files?.length) onAttachFiles?.(e.dataTransfer.files);
              }
            : undefined
        }
      >
        {attachments.length > 0 || uploading ? (
          <div className="flex flex-wrap items-center gap-1.5 px-4 pt-3">
            {attachments.map((file) => (
              <span
                key={file.file_ref}
                className="inline-flex items-center gap-1 rounded-full bg-stone-100 px-2 py-0.5 text-[11px] text-stone-600"
              >
                {file.is_image ? <ImageIcon width={12} height={12} /> : <PaperclipIcon width={12} height={12} />} {file.filename}
                {onRemoveAttachment ? (
                  <button
                    type="button"
                    onClick={() => onRemoveAttachment(file.file_ref)}
                    className="text-stone-400 hover:text-stone-600"
                    aria-label={`Remove ${file.filename}`}
                  >
                    ×
                  </button>
                ) : null}
              </span>
            ))}
            {uploading ? <span className="text-[11px] text-stone-400">Uploading…</span> : null}
          </div>
        ) : null}

        <textarea
          className="max-h-44 min-h-[56px] w-full resize-none rounded-xl bg-transparent py-4 pl-5 pr-20 text-sm text-stone-800 outline-none placeholder:text-stone-400"
          rows={1}
          value={value}
          onChange={(e) => onChange(e.target.value)}
          onPaste={
            canAttach
              ? (e) => {
                  if (e.clipboardData.files?.length) onAttachFiles?.(e.clipboardData.files);
                }
              : undefined
          }
          onKeyDown={
            onKeyDown ??
            ((e) => {
              if (e.key === "Enter" && !e.shiftKey) {
                e.preventDefault();
                if (canSend) requestSend();
              }
            })
          }
          placeholder={placeholder}
        />

        <div className="absolute bottom-2.5 right-2.5 flex items-center gap-1">
          {canAttach ? (
            <>
              <input
                ref={fileInputRef}
                type="file"
                multiple
                className="hidden"
                onChange={(e) => {
                  if (e.target.files?.length) onAttachFiles?.(e.target.files);
                  e.target.value = "";
                }}
              />
              <button
                type="button"
                onClick={() => fileInputRef.current?.click()}
                className="flex h-9 w-9 items-center justify-center rounded-full text-stone-400 hover:bg-stone-100 hover:text-stone-600"
                aria-label="Attach a file"
                title="Attach a file"
              >
                <PaperclipIcon width={16} height={16} />
              </button>
            </>
          ) : null}
          <ComposerButton working={working} canSend={canSend} onSend={requestSend} onStop={onStop} />
        </div>
      </div>

      {warn ? (
        <div
          className="mt-2 rounded-2xl border px-4 py-2.5 text-[12px]"
          style={{
            borderColor: "var(--ac-state-stuck, #b45309)",
            background: "color-mix(in srgb, var(--ac-state-stuck, #b45309) 8%, white)",
            color: "var(--ac-state-stuck, #b45309)",
          }}
          role="status"
        >
          <span className="font-semibold">▲ This thread is frozen.</span>{" "}
          {warnReason ||
            "It was flagged for a possible jailbreak / prompt-injection attempt, so automation is paused."}{" "}
          {confirming ? (
            <span className="mt-1 flex items-center gap-2">
              <span>Messages you send still go to the agent on this thread — continue?</span>
              <button
                type="button"
                onClick={confirmSend}
                className="rounded-full px-2.5 py-1 text-[11px] font-semibold text-on-accent"
                style={{ background: "var(--ac-state-stuck, #b45309)" }}
              >
                Send anyway
              </button>
              <button
                type="button"
                onClick={() => setConfirming(false)}
                className="rounded-full px-2.5 py-1 text-[11px] font-medium"
                style={{ color: "var(--ac-state-stuck, #b45309)" }}
              >
                Cancel
              </button>
            </span>
          ) : (
            <span>You'll be asked to confirm before each message is sent.</span>
          )}
        </div>
      ) : null}
    </div>
  );
}

import { useCallback, useEffect, useRef, useState, type ClipboardEvent } from "react";

import { LinkIcon, PaperclipIcon, SparkleIcon } from "@/components/icons";
import { RecipientField } from "@/features/compose/RecipientField";
import { useDraftHistory } from "@/features/compose/useDraftHistory";
// Direct module imports (not "@/timeline") — the timeline index pulls in DraftCard → here.
import { FileChip } from "@/timeline/FileChips";
import type { FileChipData } from "@/timeline/files";


export interface DraftInitial {
  to?: string[];
  cc?: string[];
  bcc?: string[];
  subject?: string;
  bodyHtml?: string;
  // Files the draft already stores (e.g. the agent's generated quote). Shown as chips with
  // Preview / Download and kept across autosave + send BY ID — their bytes are never
  // re-uploaded, and nothing is dropped unless the user removes the chip.
  attachments?: FileChipData[];
}

export interface DraftAttachment {
  id: string;
  filename: string;
  mimeType: string;
  size: number;
  // A file picked in this editor session: bytes uploaded with the next save.
  contentBase64?: string;
  // A file the draft already stores on the server (kept by its attachment id).
  stored?: FileChipData;
}

// One entry of the draft's FULL attachment set on save (PUT /api/drafts/{id}): keep a stored
// file by id, or add new bytes. A file not listed is removed from the draft.
export type DraftSubmitAttachment =
  | { id: string }
  | { filename: string; mime_type: string; content_base64: string };

export interface DraftSubmit {
  to: string[];
  cc: string[];
  bcc: string[];
  subject: string;
  bodyHtml: string;
  bodyText: string;
  attachments: DraftSubmitAttachment[];
}

// Applies an AI edit to the current draft. Returns the rewritten fields (any subset)
// or null if nothing changed. Wired to POST /api/drafts/edit by the host.
export type AiEdit = (
  instruction: string,
  draft: { subject: string; bodyHtml: string },
  options?: { selection?: boolean },
) => Promise<{ subject?: string; bodyHtml?: string } | null>;

const STYLE_PROMPT = "Please update this text's styling: ";


// The reusable draft editor (T07.E1). Hosts: the compose modal, the inline reply, and
// (later) an agent-draft card. Basic formatting is user-driven (hotkeys + style
// buttons); richer structure is the agent's job via the "edit with AI" strip (T07.E2).
// The body is an uncontrolled contenteditable so the cursor isn't reset by re-renders;
// its HTML is read on send and replaced when the AI edits it.
export function DraftEditor({
  initial,
  sendLabel = "Send",
  subjectEditable = true,
  mailboxId,
  tenantId,
  sending,
  error,
  onSend,
  onCancel,
  onAiEdit,
  onAutosave,
  onSaveDraft,
  saveState,
  cancelLabel = "Discard",
  variant = "popout",
}: {
  initial?: DraftInitial;
  sendLabel?: string;
  subjectEditable?: boolean;
  mailboxId?: string;
  tenantId: string;
  sending?: boolean;
  error?: string | null;
  onSend: (draft: DraftSubmit) => void;
  onCancel: () => void;
  onAiEdit?: AiEdit;
  // Debounced autosave: fires ~1.5s after the user changes any field (never on the
  // initial seeded content). The host persists it (PUT /api/drafts/{id}).
  onAutosave?: (draft: DraftSubmit) => void;
  // Explicit "Save draft" action (compose modal). Renders a button + status pill.
  onSaveDraft?: (draft: DraftSubmit) => void;
  saveState?: "idle" | "saving" | "saved" | "error";
  cancelLabel?: string;
  // "popout" (desktop inline / modal): body is capped + scrolls. "surface" (mobile
  // full-screen DraftSurface): the editor fills its parent and the body is the single
  // flex-1 scroller — no nested cap (T07.F3).
  variant?: "popout" | "surface";
}) {
  const [to, setTo] = useState<string[]>(initial?.to ?? []);
  const [cc, setCc] = useState<string[]>(initial?.cc ?? []);
  const [bcc, setBcc] = useState<string[]>(initial?.bcc ?? []);
  const [showCc, setShowCc] = useState((initial?.cc?.length ?? 0) > 0);
  const [showBcc, setShowBcc] = useState((initial?.bcc?.length ?? 0) > 0);
  const [subject, setSubject] = useState(initial?.subject ?? "");
  const bodyRef = useRef<HTMLDivElement>(null);
  // Autosave plumbing: a debounce timer + a mount latch so the initial seeded content
  // is never autosaved (the header-field effect skips its first, mount-time run).
  const autosaveTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const headerMountedRef = useRef(false);
  // The last selection/caret inside the body, saved across focus changes so the style
  // buttons and the AI strip can act on the user's selection even after focus moves to
  // a button or the agent input (which would otherwise clear the live selection).
  const savedRangeRef = useRef<Range | null>(null);
  // The highlight span wrapping the user's selection while the agent input is focused
  // (the "fake selection" that survives focus moving off the body). Cleared on blur or
  // once an edit is applied.
  const markRef = useRef<HTMLElement | null>(null);
  // Set while an AI edit is being applied, so the agent input's blur doesn't tear the
  // mark down before the edit runs.
  const applyingRef = useRef(false);

  const [aiInput, setAiInput] = useState("");
  const [aiBusy, setAiBusy] = useState(false);
  const [aiError, setAiError] = useState<string | null>(null);
  const aiInputRef = useRef<HTMLInputElement>(null);

  // Inline link entry (replaces the browser prompt, which dropped the selection).
  const [linkOpen, setLinkOpen] = useState(false);
  const [linkUrl, setLinkUrl] = useState("");

  const [attachments, setAttachments] = useState<DraftAttachment[]>(() =>
    (initial?.attachments ?? []).map((file) => ({
      id: file.attachmentId ?? crypto.randomUUID(),
      filename: file.filename,
      mimeType: file.mimeType ?? "application/octet-stream",
      size: file.sizeBytes ?? 0,
      stored: file,
    })),
  );
  const fileInputRef = useRef<HTMLInputElement>(null);

  // True for a beat after the AI strip applies an edit, so we can offer a one-tap
  // "Undo" right where the edit happened. Cleared on the next hand edit or undo/redo.
  const [justAiEdited, setJustAiEdited] = useState(false);

  // The body HTML with the transient AI highlight wrapper unwrapped, so history never
  // stores (and undo never restores) the "fake selection" span.
  function cleanBodyHtml(): string {
    const body = bodyRef.current;
    if (!body) return "";
    if (!body.querySelector("[data-ai-mark]")) return body.innerHTML;
    const clone = body.cloneNode(true) as HTMLElement;
    clone.querySelectorAll("[data-ai-mark]").forEach((span) => {
      const parent = span.parentNode;
      if (!parent) return;
      while (span.firstChild) parent.insertBefore(span.firstChild, span);
      parent.removeChild(span);
    });
    return clone.innerHTML;
  }

  // Undo/redo history for the editable draft fields (subject + body). The contenteditable
  // is uncontrolled and AI edits overwrite its innerHTML, so native undo can't cover them
  // — this stack can, and treats an AI rewrite (subject + body together) as one step.
  const captureSnapshot = useCallback(
    () => ({ subject, bodyHtml: cleanBodyHtml() }),
    // bodyRef/cleanBodyHtml read the live DOM; only `subject` is reactive.
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [subject],
  );
  const history = useDraftHistory(captureSnapshot);

  // Seed the contenteditable once on mount (uncontrolled thereafter) and prime history
  // with that initial state as the base entry.
  useEffect(() => {
    if (bodyRef.current && initial?.bodyHtml) bodyRef.current.innerHTML = initial.bodyHtml;
    history.reset({ subject: initial?.subject ?? "", bodyHtml: initial?.bodyHtml ?? "" });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Drop the caret at the end of the body — used after an undo/redo replaces its HTML.
  function placeCaretAtEnd(el: HTMLElement) {
    el.focus();
    const range = document.createRange();
    range.selectNodeContents(el);
    range.collapse(false);
    const sel = window.getSelection();
    sel?.removeAllRanges();
    sel?.addRange(range);
  }

  // Restore a snapshot handed back by undo()/redo() into the editor.
  function applySnapshot(snap: { subject: string; bodyHtml: string } | null) {
    if (!snap) return;
    // The highlight wrapper (and any saved range) is invalid once we replace the HTML.
    markRef.current = null;
    savedRangeRef.current = null;
    setSubject(snap.subject);
    const body = bodyRef.current;
    if (body) {
      body.innerHTML = snap.bodyHtml;
      placeCaretAtEnd(body);
    }
    setJustAiEdited(false);
    scheduleAutosave(); // persist the undone/redone state like any other edit
  }

  // Cmd/Ctrl+Z to undo, Cmd/Ctrl+Shift+Z or Cmd/Ctrl+Y to redo. Bound on the editor
  // container so it works from anywhere inside — including the AI input right after an
  // edit. Only swallows the keystroke when there's actually something to undo/redo, so
  // native field undo still works at the ends of the stack.
  function onEditorKeyDown(e: React.KeyboardEvent<HTMLDivElement>) {
    if (!(e.metaKey || e.ctrlKey)) return;
    const key = e.key.toLowerCase();
    if (key === "z" && !e.shiftKey) {
      const snap = history.undo();
      if (snap) {
        e.preventDefault();
        applySnapshot(snap);
      }
    } else if ((key === "z" && e.shiftKey) || key === "y") {
      const snap = history.redo();
      if (snap) {
        e.preventDefault();
        applySnapshot(snap);
      }
    }
  }

  // Remember the body's selection whenever it changes within the editor, so clicking a
  // toolbar button or the AI input — which moves focus and clears the live selection —
  // doesn't lose the user's selected text.
  useEffect(() => {
    const onSelectionChange = () => {
      const sel = window.getSelection();
      if (!sel || sel.rangeCount === 0) return;
      const range = sel.getRangeAt(0);
      const body = bodyRef.current;
      if (body && body.contains(range.commonAncestorContainer)) {
        savedRangeRef.current = range.cloneRange();
      }
    };
    document.addEventListener("selectionchange", onSelectionChange);
    return () => document.removeEventListener("selectionchange", onSelectionChange);
  }, []);

  function exec(command: string, value?: string) {
    bodyRef.current?.focus();
    history.flush(); // boundary before the format command
    document.execCommand(command, false, value);
    setJustAiEdited(false);
    history.record(false);
  }

  // Re-apply the saved range as the live selection (the body must hold the selection for
  // execCommand to act on it after focus has moved away — e.g. after the link input).
  function restoreSelection() {
    const range = savedRangeRef.current;
    const body = bodyRef.current;
    if (!range || !body) return;
    body.focus();
    const sel = window.getSelection();
    sel?.removeAllRanges();
    sel?.addRange(range);
  }

  function applyLink() {
    const url = linkUrl.trim();
    setLinkOpen(false);
    setLinkUrl("");
    if (!url) return;
    restoreSelection(); // execCommand needs the selection live in the body
    history.flush();
    document.execCommand("createLink", false, url);
    setJustAiEdited(false);
    history.record(false);
  }

  // Wrap the saved selection in a highlight span — the visible "fake selection" shown
  // while the user types in the agent input (the real selection is gone once focus
  // moves). No-op when there's nothing usefully selected.
  function markSelection() {
    if (markRef.current) return;
    const range = savedRangeRef.current;
    const body = bodyRef.current;
    if (!range || !body || range.collapsed || !body.contains(range.commonAncestorContainer)) return;
    try {
      const span = document.createElement("span");
      span.setAttribute("data-ai-mark", "true");
      span.appendChild(range.extractContents());
      range.insertNode(span);
      markRef.current = span;
      window.getSelection()?.removeAllRanges();
    } catch {
      // Odd ranges can't be wrapped — skip the highlight; the edit still scopes nothing.
    }
  }

  // Remove the highlight span, leaving its (possibly edited) contents in place.
  function unmark() {
    const span = markRef.current;
    markRef.current = null;
    if (!span || !span.parentNode) return;
    const parent = span.parentNode;
    while (span.firstChild) parent.insertBefore(span.firstChild, span);
    parent.removeChild(span);
    if (parent instanceof Element) parent.normalize();
  }

  function focusAgent(prefill?: string) {
    if (prefill) setAiInput((prev) => (prev ? prev : prefill));
    requestAnimationFrame(() => {
      aiInputRef.current?.focus();
      const el = aiInputRef.current;
      if (el) el.selectionStart = el.selectionEnd = el.value.length;
    });
  }

  async function runAiEdit() {
    if (!onAiEdit || !aiInput.trim() || aiBusy) return;
    const body = bodyRef.current;
    const mark = markRef.current;
    // Scope to the highlighted selection when one exists — send only its HTML and replace
    // just that span with the result. Otherwise edit the whole body.
    const useSelection = !!(mark && body && body.contains(mark));
    setAiBusy(true);
    setAiError(null);
    applyingRef.current = true;
    // Snapshot the pre-edit state so this rewrite is a single undo step.
    history.flush();
    try {
      let applied = false;
      let nextSubject = subject;
      if (useSelection && mark) {
        const res = await onAiEdit(aiInput.trim(), { subject, bodyHtml: mark.innerHTML }, { selection: true });
        if (res) {
          if (typeof res.subject === "string") { setSubject(res.subject); nextSubject = res.subject; }
          if (typeof res.bodyHtml === "string") mark.innerHTML = res.bodyHtml;
          setAiInput("");
          applied = true;
        }
        unmark();
      } else {
        const bodyHtml = body?.innerHTML ?? "";
        const res = await onAiEdit(aiInput.trim(), { subject, bodyHtml });
        if (res) {
          if (typeof res.subject === "string") { setSubject(res.subject); nextSubject = res.subject; }
          if (typeof res.bodyHtml === "string" && body) body.innerHTML = res.bodyHtml;
          setAiInput("");
          applied = true;
        }
      }
      if (applied) {
        // Record the post-edit state explicitly — setSubject hasn't committed yet, so
        // capture() would read a stale subject. Then surface the inline Undo affordance.
        history.commit({ subject: nextSubject, bodyHtml: cleanBodyHtml() });
        setJustAiEdited(true);
      }
    } catch (err) {
      setAiError(err instanceof Error ? err.message : "Couldn't apply the edit.");
    } finally {
      applyingRef.current = false;
      setAiBusy(false);
    }
  }

  // Read picked/dropped files into base64 draft attachments.
  function addFiles(files: FileList | null) {
    if (!files) return;
    Array.from(files).forEach((file) => {
      const reader = new FileReader();
      reader.onload = () => {
        const result = typeof reader.result === "string" ? reader.result : "";
        const base64 = result.includes(",") ? result.slice(result.indexOf(",") + 1) : "";
        if (!base64) return;
        setAttachments((prev) => [
          ...prev,
          {
            id: crypto.randomUUID(),
            filename: file.name || "attachment",
            mimeType: file.type || "application/octet-stream",
            size: file.size,
            contentBase64: base64,
          },
        ]);
      };
      reader.readAsDataURL(file);
    });
  }

  function removeAttachment(id: string) {
    setAttachments((prev) => prev.filter((a) => a.id !== id));
  }

  // Paste an image from the clipboard → inline it as a data-URL <img> at the cursor.
  function handlePaste(e: ClipboardEvent<HTMLDivElement>) {
    const item = Array.from(e.clipboardData?.items ?? []).find(
      (it) => it.kind === "file" && it.type.startsWith("image/"),
    );
    const file = item?.getAsFile();
    if (!file) return; // let normal text/html paste through
    e.preventDefault();
    const reader = new FileReader();
    reader.onload = () => {
      const dataUrl = typeof reader.result === "string" ? reader.result : "";
      if (!dataUrl) return;
      bodyRef.current?.focus();
      history.flush();
      document.execCommand(
        "insertHTML",
        false,
        `<img src="${dataUrl}" style="max-width:100%" alt="${(file.name || "pasted image").replace(/"/g, "")}">`,
      );
      setJustAiEdited(false);
      history.record(false);
    };
    reader.readAsDataURL(file);
  }

  // Snapshot the current editor state as a DraftSubmit (shared by send + autosave).
  function readDraft(): DraftSubmit {
    return {
      to,
      cc,
      bcc,
      subject,
      bodyHtml: bodyRef.current?.innerHTML ?? "",
      bodyText: bodyRef.current?.innerText ?? "",
      attachments: attachments.map((a): DraftSubmitAttachment =>
        a.stored?.attachmentId
          ? { id: a.stored.attachmentId }
          : { filename: a.filename, mime_type: a.mimeType, content_base64: a.contentBase64 ?? "" },
      ),
    };
  }

  // (Re)arm the debounced autosave. Called on every edit — body input, recipient/
  // subject changes, attachment add/remove.
  function scheduleAutosave() {
    if (!onAutosave) return;
    if (autosaveTimerRef.current) clearTimeout(autosaveTimerRef.current);
    autosaveTimerRef.current = setTimeout(() => {
      autosaveTimerRef.current = null;
      // Don't persist the transient highlight wrapper in the saved HTML.
      const hadMark = !!markRef.current;
      if (hadMark) unmark();
      onAutosave(readDraft());
      if (hadMark) markSelection();
    }, 1500);
  }

  // Autosave on header-field changes (recipients/subject/attachments). Body edits are
  // handled via the contenteditable's onInput. The first (mount-time) run is skipped
  // so the initial seeded content never triggers a save.
  useEffect(() => {
    if (!headerMountedRef.current) {
      headerMountedRef.current = true;
      return;
    }
    scheduleAutosave();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [to, cc, bcc, subject, attachments]);

  // Flush any pending autosave timer on unmount.
  useEffect(
    () => () => {
      if (autosaveTimerRef.current) clearTimeout(autosaveTimerRef.current);
    },
    [],
  );

  function submit() {
    if (sending) return;
    if (autosaveTimerRef.current) {
      clearTimeout(autosaveTimerRef.current);
      autosaveTimerRef.current = null;
    }
    unmark(); // never send the highlight wrapper
    onSend(readDraft());
  }

  const canSend = to.length > 0 && !sending;

  return (
    <div
      className={`flex min-h-0 flex-col ${variant === "surface" ? "flex-1" : ""}`}
      onKeyDown={onEditorKeyDown}
    >
      <RecipientField label="To" value={to} onChange={setTo} mailboxId={mailboxId} tenantId={tenantId} autoFocus />
      {showCc ? (
        <RecipientField label="Cc" value={cc} onChange={setCc} mailboxId={mailboxId} tenantId={tenantId} />
      ) : null}
      {showBcc ? (
        <RecipientField label="Bcc" value={bcc} onChange={setBcc} mailboxId={mailboxId} tenantId={tenantId} />
      ) : null}

      <div className="flex items-center gap-2 border-b border-stone-100 px-3 py-2">
        <span className="w-12 shrink-0 text-xs text-stone-500">Subject</span>
        <input
          className="min-w-0 flex-1 bg-transparent text-sm text-stone-800 outline-none placeholder:text-stone-400"
          value={subject}
          onChange={(e) => {
            setSubject(e.target.value);
            setJustAiEdited(false);
            history.record(true);
          }}
          readOnly={!subjectEditable}
          placeholder="Subject"
        />
        <div className="flex shrink-0 items-center gap-2 text-xs text-stone-400">
          {!showCc ? (
            <button type="button" onClick={() => setShowCc(true)} className="hover:text-stone-600">
              Cc
            </button>
          ) : null}
          {!showBcc ? (
            <button type="button" onClick={() => setShowBcc(true)} className="hover:text-stone-600">
              Bcc
            </button>
          ) : null}
        </div>
      </div>

      <div className="flex items-center gap-1 border-b border-stone-100 px-3 py-1.5 text-stone-500">
        <StyleButton label="Bold" onClick={() => exec("bold")}>
          <span className="font-semibold">B</span>
        </StyleButton>
        <StyleButton label="Italic" onClick={() => exec("italic")}>
          <span className="italic">I</span>
        </StyleButton>
        <StyleButton label="Underline" onClick={() => exec("underline")}>
          <span className="underline">U</span>
        </StyleButton>
        <StyleButton label="Bulleted list" onClick={() => exec("insertUnorderedList")}>
          •
        </StyleButton>
        <StyleButton label="Insert link" onClick={() => setLinkOpen((v) => !v)}>
          <LinkIcon />
        </StyleButton>
        <StyleButton label="Attach a file" onClick={() => fileInputRef.current?.click()}>
          <PaperclipIcon />
        </StyleButton>
        <input
          ref={fileInputRef}
          type="file"
          multiple
          className="hidden"
          onChange={(e) => {
            addFiles(e.target.files);
            e.target.value = ""; // allow re-picking the same file
          }}
        />
        {onAiEdit ? (
          <button
            type="button"
            // Don't steal the body selection on click — the AI edit will scope to it.
            onMouseDown={(e) => e.preventDefault()}
            onClick={() => focusAgent(STYLE_PROMPT)}
            className="ml-auto rounded-md px-2 py-1 text-[11px] font-medium text-stone-500 hover:bg-stone-100 hover:text-stone-700"
            title="Ask the agent to restyle the selected text (or the whole message)"
          >
            Style with AI
          </button>
        ) : null}
      </div>

      {linkOpen ? (
        <div className="flex items-center gap-2 border-b border-stone-100 px-3 py-2">
          <input
            autoFocus
            value={linkUrl}
            onChange={(e) => setLinkUrl(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter") {
                e.preventDefault();
                applyLink();
              } else if (e.key === "Escape") {
                e.preventDefault();
                setLinkOpen(false);
                setLinkUrl("");
              }
            }}
            placeholder="https://…"
            className="min-w-0 flex-1 rounded-md border border-stone-200 px-2 py-1 text-xs text-stone-800 outline-none focus:border-[var(--ac-accent)]"
          />
          <button
            type="button"
            onMouseDown={(e) => e.preventDefault()}
            onClick={applyLink}
            className="shrink-0 rounded-md px-2.5 py-1 text-xs font-semibold"
            style={{ background: "var(--ac-accent)", color: "var(--ac-accent-contrast)" }}
          >
            Add link
          </button>
          <button
            type="button"
            onClick={() => {
              setLinkOpen(false);
              setLinkUrl("");
            }}
            className="shrink-0 rounded-md px-2 py-1 text-xs text-stone-500 hover:text-stone-700"
          >
            Cancel
          </button>
        </div>
      ) : null}

      <div
        ref={bodyRef}
        contentEditable
        suppressContentEditableWarning
        role="textbox"
        aria-multiline="true"
        aria-label="Message body"
        onPaste={handlePaste}
        onInput={() => {
          setJustAiEdited(false);
          history.record(true);
          scheduleAutosave();
        }}
        className={`draft-body overflow-y-auto overscroll-y-contain px-3 py-3 text-sm leading-relaxed text-stone-800 outline-none ${
          variant === "surface" ? "min-h-0 flex-1" : "min-h-[150px] max-h-[42dvh]"
        }`}
      />

      {attachments.length ? (
        <div className="grid gap-1.5 border-t border-stone-100 px-3 py-2 [grid-template-columns:repeat(auto-fit,minmax(min(100%,16rem),1fr))]">
          {attachments.map((a) => (
            // Stored files preview/download the exact bytes Send will attach; files picked
            // in this session aren't on the server yet, so they only show name + size.
            <FileChip
              key={a.id}
              file={a.stored ?? { filename: a.filename, mimeType: a.mimeType, sizeBytes: a.size }}
              links={a.stored ? { tenantId } : undefined}
              onRemove={() => removeAttachment(a.id)}
            />
          ))}
        </div>
      ) : null}

      {error ? <p className="px-3 pt-2 text-xs text-red-600">{error}</p> : null}

      <div className="flex items-center justify-end gap-2 px-3 py-2.5">
        {onSaveDraft ? (
          <span className="mr-auto text-[11px] text-stone-400">
            {saveState === "saving"
              ? "Saving…"
              : saveState === "saved"
                ? "Draft saved"
                : saveState === "error"
                  ? <span className="text-red-500">Couldn’t save draft</span>
                  : null}
          </span>
        ) : null}
        <button
          type="button"
          onClick={onCancel}
          className="rounded-lg border border-stone-300 bg-white px-3 py-1.5 text-xs font-medium text-stone-600 hover:bg-stone-50"
        >
          {cancelLabel}
        </button>
        {onSaveDraft ? (
          <button
            type="button"
            onClick={() => onSaveDraft(readDraft())}
            disabled={saveState === "saving"}
            className="rounded-lg border border-stone-300 bg-white px-3 py-1.5 text-xs font-medium text-stone-700 hover:bg-stone-50 disabled:opacity-50"
          >
            Save draft
          </button>
        ) : null}
        <button
          type="button"
          onClick={submit}
          disabled={!canSend}
          className="rounded-lg px-3.5 py-1.5 text-xs font-semibold disabled:cursor-default disabled:opacity-50"
          style={{ background: "var(--ac-accent)", color: "var(--ac-accent-contrast)" }}
        >
          {sending ? "Sending…" : sendLabel}
        </button>
      </div>

      {onAiEdit ? (
        <div className="border-t border-stone-100 bg-stone-50/70 px-3 py-2.5">
          <div className="flex items-center gap-2">
            <span className="shrink-0 text-stone-400" aria-hidden="true">
              <SparkleIcon />
            </span>
            <input
              ref={aiInputRef}
              className="min-w-0 flex-1 rounded-full border border-stone-200 bg-white px-3 py-1.5 text-sm text-stone-800 outline-none placeholder:text-stone-400 focus:border-[var(--ac-accent)]"
              value={aiInput}
              onChange={(e) => setAiInput(e.target.value)}
              // Show the highlighted "fake selection" while editing here; tear it down
              // when focus leaves (unless an edit is mid-apply).
              onFocus={() => markSelection()}
              onBlur={() => {
                if (!applyingRef.current) unmark();
              }}
              onKeyDown={(e) => {
                if (e.key === "Enter" && !e.shiftKey) {
                  e.preventDefault();
                  void runAiEdit();
                }
              }}
              placeholder="Edit with AI — make it warmer, fix the closing, restyle…"
              disabled={aiBusy}
            />
            <button
              type="button"
              // Keep focus in the input so its blur doesn't unmark before the edit runs.
              onMouseDown={(e) => e.preventDefault()}
              onClick={() => void runAiEdit()}
              disabled={aiBusy || !aiInput.trim()}
              className="shrink-0 rounded-full px-3 py-1.5 text-xs font-semibold disabled:cursor-default disabled:opacity-50"
              style={{ background: "var(--ac-accent)", color: "var(--ac-accent-contrast)" }}
            >
              {aiBusy ? "Editing…" : "Edit"}
            </button>
          </div>
          <p className="mt-1 flex items-center gap-2 pl-6 text-[11px] text-stone-400">
            {aiError ? (
              <span className="text-red-500">{aiError}</span>
            ) : justAiEdited ? (
              <>
                <span className="text-stone-500">Edit applied.</span>
                <button
                  type="button"
                  onClick={() => applySnapshot(history.undo())}
                  className="font-medium text-[var(--ac-accent)] underline-offset-2 hover:underline"
                >
                  Undo
                </button>
                <span>— or ⌘Z. Nothing sends until you press Send.</span>
              </>
            ) : (
              "Edits the draft only — nothing sends until you press Send."
            )}
          </p>
        </div>
      ) : null}
    </div>
  );
}


function StyleButton({
  label,
  onClick,
  children,
}: {
  label: string;
  onClick: () => void;
  children: React.ReactNode;
}) {
  return (
    <button
      type="button"
      aria-label={label}
      title={label}
      // Keep the body's selection — without this the mousedown moves focus off the
      // contenteditable and collapses the selection before the command runs.
      onMouseDown={(e) => e.preventDefault()}
      onClick={onClick}
      className="flex h-7 w-7 items-center justify-center rounded-md text-sm text-stone-600 hover:bg-stone-100"
    >
      {children}
    </button>
  );
}



import { useState } from "react";

import { DraftEditor, type AiEdit, type DraftSubmit } from "@/features/compose/DraftEditor";


// T07.B1 — the new-message compose surface: a modal hosting the shared DraftEditor.
// Reply and forward reuse DraftEditor inline / as a card; only "compose from scratch"
// is a modal (per the honed design).
//
// "Save as draft" (drafts-design): the first save persists a standalone draft natively
// (POST /api/drafts) and the modal switches to draft mode — later edits autosave, Send
// dispatches that draft (no duplicate), and Discard deletes it. Closing keeps it saved.
export function ComposeModal({
  fromAddress,
  mailboxId,
  tenantId,
  sending,
  error,
  onSend,
  onClose,
  onAiEdit,
  canDraft = false,
  onCreateDraft,
  onUpdateDraft,
  onSendDraft,
  onDiscardDraft,
}: {
  fromAddress?: string;
  mailboxId?: string;
  tenantId: string;
  sending?: boolean;
  error?: string | null;
  onSend: (draft: DraftSubmit) => void;
  onClose: () => void;
  onAiEdit?: AiEdit;
  // Draft persistence wiring. When `canDraft`, a "Save draft" button appears.
  canDraft?: boolean;
  onCreateDraft?: (draft: DraftSubmit) => Promise<string>;
  onUpdateDraft?: (draftId: string, draft: DraftSubmit) => Promise<void>;
  onSendDraft?: (draftId: string, draft: DraftSubmit) => Promise<void>;
  onDiscardDraft?: (draftId: string) => Promise<void>;
}) {
  // Null until the first save persists the draft; thereafter edits update it in place.
  const [draftId, setDraftId] = useState<string | null>(null);
  const [saveState, setSaveState] = useState<"idle" | "saving" | "saved" | "error">("idle");
  const [sendingDraft, setSendingDraft] = useState(false);
  const draftEnabled = canDraft && !!onCreateDraft;

  // Persist the current content: create on the first save, update thereafter.
  async function persist(draft: DraftSubmit) {
    if (!draftEnabled) return;
    setSaveState("saving");
    try {
      if (draftId) {
        await onUpdateDraft?.(draftId, draft);
      } else {
        const id = await onCreateDraft!(draft);
        if (id) setDraftId(id);
      }
      setSaveState("saved");
    } catch {
      setSaveState("error");
    }
  }

  // Send: dispatch the persisted draft if there is one (no duplicate), else a fresh send.
  async function handleSend(draft: DraftSubmit) {
    if (draftId && onSendDraft) {
      setSendingDraft(true);
      try {
        await onSendDraft(draftId, draft);
        onClose();
      } catch {
        setSendingDraft(false);
      }
      return;
    }
    onSend(draft);
  }

  // Discard: delete the saved draft (if any) and close. Closing via X/backdrop keeps it.
  async function handleDiscard() {
    if (draftId && onDiscardDraft) {
      try {
        await onDiscardDraft(draftId);
      } catch {
        /* close anyway; the draft can still be discarded later */
      }
    }
    onClose();
  }

  return (
    <div
      className="fixed inset-0 z-50 flex items-stretch justify-center bg-black/40 md:items-start md:p-4 md:pt-[7dvh]"
      role="dialog"
      aria-modal="true"
      aria-label="New message"
      onMouseDown={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      {/* Full-screen sheet on mobile; centered card on md+ (T07.F4/F5). */}
      <div className="flex h-[100dvh] w-full flex-col overflow-hidden border border-stone-200 bg-white shadow-xl md:h-auto md:max-h-[86dvh] md:max-w-[640px] md:rounded-2xl">
        <div className="flex items-center justify-between border-b border-stone-100 px-4 py-2.5">
          <p className="text-sm font-semibold text-stone-800">
            {draftId ? "Draft" : "New message"}
          </p>
          {fromAddress ? <p className="truncate text-xs text-stone-400">from {fromAddress}</p> : null}
        </div>
        <DraftEditor
          mailboxId={mailboxId}
          tenantId={tenantId}
          sending={sending || sendingDraft}
          error={error}
          onSend={(draft) => void handleSend(draft)}
          onCancel={() => void handleDiscard()}
          onAiEdit={onAiEdit}
          // Once persisted, debounced edits keep the draft current. Before the first
          // explicit save, typing doesn't create a draft (opt-in via "Save draft").
          onAutosave={draftEnabled ? (draft) => { if (draftId) void persist(draft); } : undefined}
          onSaveDraft={draftEnabled ? (draft) => void persist(draft) : undefined}
          saveState={saveState}
        />
      </div>
    </div>
  );
}

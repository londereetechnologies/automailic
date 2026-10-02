import { PencilIcon } from "@/components/icons";
import { DraftEditor, type AiEdit, type DraftSubmit } from "@/features/compose/DraftEditor";
import type { DraftState } from "@/timeline";


export interface DraftHandlers {
  mailboxId?: string;
  /** Debounced autosave of a draft's content (PUT /api/drafts/{id}). */
  onAutosave: (draftId: string, draft: DraftSubmit) => void;
  /** Send the draft (POST /api/drafts/{id}/send). */
  onSend: (draftId: string, draft: DraftSubmit) => Promise<void> | void;
  /** Discard the draft (DELETE /api/drafts/{id}). */
  onDiscard: (draftId: string) => Promise<void> | void;
  onAiEdit?: AiEdit;
}


// A standalone draft surfaced in the conversation timeline as an editable widget
// (drafts-design). The draft persists server-side; edits autosave, Send dispatches
// it, Discard removes it. An agent-authored draft (origin="agent") stays local until
// sent — the label notes who proposed it.
export function DraftCard({
  draft,
  tenantId,
  handlers,
}: {
  draft: DraftState;
  tenantId: string;
  handlers: DraftHandlers;
}) {
  const byAgent = draft.origin === "agent";
  return (
    <div className="flex justify-start">
      <div className="w-full overflow-hidden rounded-2xl border border-amber-200 bg-amber-50/60">
        <div className="flex items-center gap-1.5 border-b border-amber-100 px-4 py-2 text-[11px] font-semibold uppercase tracking-wide text-amber-700">
          <PencilIcon />
          {byAgent ? "Draft proposed by the agent" : "Draft"}
          <span className="ml-auto font-normal normal-case text-amber-600/70">
            edits save automatically — nothing sends until you press Send
          </span>
        </div>
        <div className="bg-white">
          <DraftEditor
            // Re-seed if the draft identity changes; content edits stay uncontrolled.
            key={draft.draftId}
            initial={{
              to: draft.to,
              cc: draft.cc,
              bcc: draft.bcc,
              subject: draft.subject,
              bodyHtml: draft.bodyHtml ?? draft.body,
              attachments: draft.attachmentDetails,
            }}
            sendLabel="Send"
            cancelLabel="Discard"
            mailboxId={handlers.mailboxId}
            tenantId={tenantId}
            onSend={(d) => void handlers.onSend(draft.draftId, d)}
            onCancel={() => void handlers.onDiscard(draft.draftId)}
            onAutosave={(d) => handlers.onAutosave(draft.draftId, d)}
            onAiEdit={handlers.onAiEdit}
          />
        </div>
      </div>
    </div>
  );
}

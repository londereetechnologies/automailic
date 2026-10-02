import { useMemo } from "react";

import { apiRequest } from "@/lib/api";
import { type DraftHandlers } from "@/features/compose/DraftCard";
import { type DraftSubmit } from "@/features/compose/DraftEditor";
import { type ReplyDraftHandlers } from "@/features/mail/EmailCard";

// User-draft persistence (Domain 07). Drafts persist server-side: created natively
// (reply/forward/standalone), autosaved on a debounce, sent as-is. Edits/sends look
// the mailbox up from the draft artifact, so most calls only need the draft id; the
// created/updated/discarded events stream back over SSE and drive the UI
// (collectDrafts), so no optimistic local mirror is needed. Stateless — every call's
// inputs are injected, so this is a grouping of the draft API surface, not new state.
export function useConversationDrafts({
  tenantId,
  conversationId,
  replyMailboxId,
  standaloneMailboxId,
  onDraftSent,
}: {
  tenantId: string;
  conversationId: string | null;
  // The mailbox a reply/forward draft is created against (the open thread's account).
  replyMailboxId: string | null;
  // The mailbox a standalone compose-modal draft is created against (active account).
  standaloneMailboxId: string | undefined;
  // Refresh the open thread's stored emails after a draft is sent, so the sent
  // message appears inline.
  onDraftSent: () => void;
}) {
  function draftBody(draft: DraftSubmit): Record<string, unknown> {
    return {
      to: draft.to,
      cc: draft.cc,
      bcc: draft.bcc,
      subject: draft.subject,
      body: draft.bodyText,
      body_html: draft.bodyHtml,
      attachments: draft.attachments,
    };
  }

  // Create a native reply/forward draft against the open conversation; returns its id.
  async function createReplyDraft(
    providerMessageId: string,
    kind: "reply" | "forward",
    initial: DraftSubmit,
  ): Promise<string> {
    if (!replyMailboxId) return "";
    const res = await apiRequest<{ draft_id: string }>("/api/drafts", {
      method: "POST",
      tenantId,
      body: {
        mailbox_id: replyMailboxId,
        conversation_id: conversationId,
        kind,
        reply_to: providerMessageId,
        ...draftBody(initial),
      },
    });
    return res.draft_id;
  }

  // Persist a draft's latest content (PUT). Shared by explicit save, autosave, and send.
  async function updateDraft(draftId: string, draft: DraftSubmit) {
    await apiRequest(`/api/drafts/${encodeURIComponent(draftId)}`, {
      method: "PUT",
      tenantId,
      body: draftBody(draft),
    });
  }

  // Debounced autosave — best-effort; a transient failure just means the next save wins.
  function autosaveDraft(draftId: string, draft: DraftSubmit) {
    void updateDraft(draftId, draft).catch(() => {
      /* the next autosave (or send) re-persists the latest content */
    });
  }

  // Create a standalone user draft (compose modal "Save as draft"). No conversation_id
  // → the server opens a draft conversation and a native provider draft; returns its id.
  async function createStandaloneDraft(draft: DraftSubmit): Promise<string> {
    if (!standaloneMailboxId) return "";
    const res = await apiRequest<{ draft_id: string }>("/api/drafts", {
      method: "POST",
      tenantId,
      body: { mailbox_id: standaloneMailboxId, kind: "standalone", ...draftBody(draft) },
    });
    return res.draft_id;
  }

  // Persist the latest content, then dispatch the draft. Refresh stored emails so the
  // sent message appears inline in the thread.
  async function sendDraft(draftId: string, draft: DraftSubmit) {
    await updateDraft(draftId, draft);
    await apiRequest(`/api/drafts/${encodeURIComponent(draftId)}/send`, {
      method: "POST",
      tenantId,
    });
    onDraftSent();
  }

  async function discardDraft(draftId: string) {
    await apiRequest(`/api/drafts/${encodeURIComponent(draftId)}`, {
      method: "DELETE",
      tenantId,
    });
  }

  // The compose "edit with AI" strip (T07.E2): a one-shot draft rewrite. No conversation
  // is created and no timeline events are emitted — the draft is the only state.
  async function editDraftWithAi(
    instruction: string,
    draft: { subject: string; bodyHtml: string },
    options?: { selection?: boolean },
  ): Promise<{ subject?: string; bodyHtml?: string } | null> {
    const res = await apiRequest<{ subject: string; body_html: string }>("/api/drafts/edit", {
      method: "POST",
      tenantId,
      body: {
        instruction,
        subject: draft.subject,
        body_html: draft.bodyHtml,
        scope: options?.selection ? "selection" : "body",
      },
    });
    return { subject: res.subject, bodyHtml: res.body_html };
  }

  // Persistence wiring shared by both surfaces. Memoized on the state the handler
  // closures read, so prop identity is stable between unrelated re-renders.
  const emailDraftHandlers = useMemo<ReplyDraftHandlers>(
    () => ({
      onCreateDraft: createReplyDraft,
      onAutosaveDraft: autosaveDraft,
      onSendDraft: sendDraft,
      onDiscardDraft: discardDraft,
    }),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [conversationId, replyMailboxId, tenantId],
  );
  const standaloneDraftHandlers = useMemo<DraftHandlers>(
    () => ({
      mailboxId: standaloneMailboxId,
      onAutosave: autosaveDraft,
      onSend: sendDraft,
      onDiscard: discardDraft,
      onAiEdit: editDraftWithAi,
    }),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [standaloneMailboxId, conversationId, tenantId],
  );

  return {
    emailDraftHandlers,
    standaloneDraftHandlers,
    editDraftWithAi,
    createStandaloneDraft,
    updateDraft,
    sendDraft,
    discardDraft,
  };
}

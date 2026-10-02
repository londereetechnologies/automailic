/**
 * collectDrafts — fold the email.draft_* event stream into live draft state.
 *
 * Each draft_id accumulates its latest snapshot from email.draft_created +
 * email.draft_updated; email.draft_discarded drops it, and an email.sent that
 * carries the draft_id retires it (the draft became a real message). The result
 * is split by where the draft is surfaced:
 *   - standalone → an editable widget in the conversation timeline
 *   - reply/forward → prepopulated in the originating message's reply area,
 *     keyed by `replyTo` (the provider message id of the original), newest-first.
 */
import type { EventRecord } from "@/lib/types";
import { chipsFromMeta } from "./files";
import type { DraftState } from "./types";

const DRAFT_CREATED = "email.draft_created";
const DRAFT_UPDATED = "email.draft_updated";
const DRAFT_DISCARDED = "email.draft_discarded";
const EMAIL_SENT = "email.sent";

function asStrings(value: unknown): string[] {
  return Array.isArray(value) ? value.map(String) : [];
}

export interface CollectedDrafts {
  /** Standalone drafts (kind=standalone), in creation order. */
  standalone: DraftState[];
  /** Reply/forward drafts grouped by `replyTo`, each list newest-first. */
  byReplyTo: Map<string, DraftState[]>;
}

export function collectDrafts(events: EventRecord[]): CollectedDrafts {
  // draftId → folded state (insertion order preserved for standalone ordering).
  const drafts = new Map<string, DraftState>();
  const retired = new Set<string>();

  for (const event of events) {
    const payload = (event.payload || {}) as Record<string, unknown>;
    const ts = event.timestamp || event.created_at;

    if (event.type === DRAFT_CREATED) {
      const draftId = payload.draft_id ? String(payload.draft_id) : "";
      if (!draftId) continue;
      drafts.set(draftId, {
        draftId,
        origin: payload.origin ? String(payload.origin) : "agent",
        draftKind: payload.kind ? String(payload.kind) : "standalone",
        replyTo: payload.reply_to ? String(payload.reply_to) : undefined,
        providerDraftId: payload.provider_draft_id ? String(payload.provider_draft_id) : undefined,
        to: asStrings(payload.to),
        cc: asStrings(payload.cc),
        bcc: asStrings(payload.bcc),
        subject: payload.subject ? String(payload.subject) : "",
        body: payload.body ? String(payload.body) : "",
        bodyHtml: payload.body_html != null ? String(payload.body_html) : undefined,
        attachments: asStrings(payload.attachments),
        attachmentDetails: chipsFromMeta(payload.attachment_details).map((chip) => ({ ...chip, draftId })),
        version: typeof payload.version === "number" ? payload.version : 1,
        ts,
      });
    } else if (event.type === DRAFT_UPDATED) {
      const draftId = payload.draft_id ? String(payload.draft_id) : "";
      const existing = drafts.get(draftId);
      if (!existing) continue;
      // The update payload carries a full content snapshot; merge it in, leaving
      // identity fields (origin/kind/replyTo/providerDraftId) from creation intact.
      drafts.set(draftId, {
        ...existing,
        to: asStrings(payload.to),
        cc: asStrings(payload.cc),
        bcc: asStrings(payload.bcc),
        subject: payload.subject != null ? String(payload.subject) : existing.subject,
        body: payload.body != null ? String(payload.body) : existing.body,
        bodyHtml: payload.body_html != null ? String(payload.body_html) : existing.bodyHtml,
        attachments: asStrings(payload.attachments),
        attachmentDetails: chipsFromMeta(payload.attachment_details).map((chip) => ({ ...chip, draftId })),
        version: typeof payload.version === "number" ? payload.version : existing.version,
        ts,
      });
    } else if (event.type === DRAFT_DISCARDED) {
      if (payload.draft_id) retired.add(String(payload.draft_id));
    } else if (event.type === EMAIL_SENT) {
      // A sent draft becomes a real message — retire it so it stops showing.
      if (payload.draft_id) retired.add(String(payload.draft_id));
    }
  }

  const standalone: DraftState[] = [];
  const byReplyTo = new Map<string, DraftState[]>();
  for (const draft of drafts.values()) {
    if (retired.has(draft.draftId)) continue;
    if (draft.draftKind === "reply" || draft.draftKind === "forward") {
      if (!draft.replyTo) continue;
      const list = byReplyTo.get(draft.replyTo) ?? [];
      list.unshift(draft); // newest-first (events are oldest→newest)
      byReplyTo.set(draft.replyTo, list);
    } else {
      standalone.push(draft);
    }
  }
  return { standalone, byReplyTo };
}

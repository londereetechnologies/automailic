import { useEffect, useState } from "react";

import { DraftChip } from "@/features/compose/DraftChip";
import { DraftEditor, type AiEdit, type DraftInitial, type DraftSubmit } from "@/features/compose/DraftEditor";
import { DraftSurface } from "@/features/compose/DraftSurface";
import { useIsMobile } from "@/lib/useIsMobile";
import { useViewTransition } from "@/lib/useViewTransition";
import { HeadersModal } from "@/features/mail/HeadersModal";
import { MessageModal } from "@/features/mail/MessageModal";
import { SenderAvatar } from "@/features/mail/StatusDot";
import { SkeletonList } from "@/components/Skeleton";
import { apiRequest } from "@/lib/api";
import { EmailBodyFrame } from "@/features/mail/EmailBodyFrame";
import { useSlowAfter } from "@/lib/useAsync";
import { formatDateTime, senderAvatar, senderDisplay } from "@/lib/format";
import { previewText } from "@/lib/preview";
import type { MessageDetailPayload, ThreadMessage } from "@/lib/types";
import type { DraftState } from "@/timeline";


// Reply/forward draft persistence wiring (drafts-design). When supplied, the reply
// surface binds to a server-side draft: edits autosave, Send dispatches it. Absent
// (e.g. the plugin surface), Reply/Forward fall back to the immediate-send path.
export interface ReplyDraftHandlers {
  // Create a native reply/forward draft for this message; resolves to its draft_id.
  onCreateDraft: (
    providerMessageId: string,
    kind: "reply" | "forward",
    initial: DraftSubmit,
  ) => Promise<string>;
  onAutosaveDraft: (draftId: string, draft: DraftSubmit) => void;
  onSendDraft: (draftId: string, draft: DraftSubmit) => Promise<void>;
  onDiscardDraft: (draftId: string) => Promise<void>;
}


interface MessageAttachment {
  id: string;
  filename: string;
  mime_type: string;
  size_bytes: number;
  inline: boolean;
}

function attachmentUrl(
  mailboxId: string,
  providerId: string,
  attId: string,
  tenantId: string,
  download: boolean,
): string {
  const params = new URLSearchParams();
  if (tenantId) params.set("tenant", tenantId);
  if (download) params.set("download", "true");
  return `/api/mail/${encodeURIComponent(mailboxId)}/messages/${encodeURIComponent(providerId)}/attachments/${encodeURIComponent(attId)}?${params.toString()}`;
}

// Reply-all is worth offering only when the original went to more than one person. When
// the stored record doesn't carry its recipient lists, offer it and let the server decide.
function hasOtherRecipients(message: ThreadMessage): boolean {
  if (message.to === undefined && message.cc === undefined) return true;
  return (message.to?.length ?? 0) + (message.cc?.length ?? 0) > 1;
}

// Compact recipient + body summaries for the collapsed draft chip (T07.F3).
function draftRecipients(d: DraftState): string {
  if (!d.to.length) return "";
  return d.to.length > 1 ? `to ${d.to[0]} +${d.to.length - 1}` : `to ${d.to[0]}`;
}

function draftSnippet(d: DraftState): string {
  const text = (d.body || (d.bodyHtml ?? "").replace(/<[^>]+>/g, " ")).replace(/\s+/g, " ").trim();
  return text.length > 48 ? `${text.slice(0, 48)}…` : text;
}


// A single email in a thread (from a stored record): header always visible; full body
// lazily fetched on expand via the record's provider id (locked-down iframe for untrusted
// HTML), falling back to the stored `unique_body`. Reply / forward extend out the bottom
// of the card as the shared rich DraftEditor (with the "edit with AI" strip). A record
// without a provider id can't fetch a body or be replied to.
export function EmailCard({
  mailboxId,
  tenantId,
  message,
  defaultOpen,
  onReply,
  onForward,
  onAiEdit,
  replyDrafts,
  draftHandlers,
}: {
  mailboxId: string;
  tenantId: string;
  message: ThreadMessage;
  defaultOpen: boolean;
  onReply: (providerMessageId: string, draft: DraftSubmit) => Promise<void>;
  onForward: (providerMessageId: string, draft: DraftSubmit) => Promise<void>;
  onAiEdit?: AiEdit;
  // Reply/forward drafts targeting this message (newest-first), reconstructed from
  // the event stream. Prepopulate the reply surface; multiple → newest shown + toggle.
  replyDrafts?: DraftState[];
  draftHandlers?: ReplyDraftHandlers;
}) {
  const providerId = message.provider_message_id || null;
  const [open, setOpen] = useState(defaultOpen);
  const [detail, setDetail] = useState<MessageDetailPayload | null>(null);
  const [loading, setLoading] = useState(false);
  const bodySlow = useSlowAfter(loading);
  const [error, setError] = useState<string | null>(null);
  const [mode, setMode] = useState<"reply" | "reply-all" | "forward" | null>(null);
  // Reply-all prefill (To = Reply-To/From, Cc = the other recipients, never this user),
  // computed server-side by the same rule the agent's email.reply uses.
  const [replyAllInitial, setReplyAllInitial] = useState<DraftInitial | null>(null);
  const [showHeaders, setShowHeaders] = useState(false);
  const [sending, setSending] = useState(false);
  const [sendError, setSendError] = useState<string | null>(null);
  const [attachments, setAttachments] = useState<MessageAttachment[]>([]);
  // Full untrusted HTML opens in a modal (T07.F2) rather than an inline scrolling iframe,
  // so the conversation keeps exactly one scroller.
  const [showFullBody, setShowFullBody] = useState(false);
  // Draft mode (when draftHandlers are wired): which draft of replyDrafts is shown,
  // and whether a create is in flight. `activeDraftId` is kept valid by an effect.
  const useDrafts = !!draftHandlers;
  const drafts = replyDrafts ?? [];
  const [activeDraftId, setActiveDraftId] = useState<string | null>(null);
  const [creatingDraft, setCreatingDraft] = useState(false);
  // On mobile a draft collapses to a chip; tapping it opens the full-screen DraftSurface.
  // `editing` is the surface-open flag (mobile only); desktop always shows the editor
  // inline (T07.F3).
  const isMobile = useIsMobile();
  const [editing, setEditing] = useState(false);
  // T07.G4 — close the mobile DraftSurface with a back-direction View Transition, tagging
  // the destination chip so the surface morphs back into it (reverse of the open morph).
  const { navigate: viewTransition } = useViewTransition();
  const [morphDraftId, setMorphDraftId] = useState<string | null>(null);
  function closeSurface() {
    setMorphDraftId(activeDraftId);
    viewTransition(() => setEditing(false), { direction: "back" });
    window.setTimeout(() => setMorphDraftId(null), 450);
  }

  useEffect(() => {
    if (!open || detail || loading || !providerId) return;
    let cancelled = false;
    setLoading(true);
    setError(null);
    void (async () => {
      try {
        const payload = await apiRequest<MessageDetailPayload>(
          `/api/mail/${encodeURIComponent(mailboxId)}/messages/${encodeURIComponent(providerId)}`,
          { tenantId },
        );
        if (!cancelled) setDetail(payload);
      } catch (err) {
        if (!cancelled) setError(err instanceof Error ? err.message : "Failed to load this message.");
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, providerId]);

  // Load the message's attachment manifest on expand (T07.C2).
  useEffect(() => {
    if (!open || !providerId) return;
    let cancelled = false;
    void (async () => {
      try {
        const payload = await apiRequest<{ attachments: MessageAttachment[] }>(
          `/api/mail/${encodeURIComponent(mailboxId)}/messages/${encodeURIComponent(providerId)}/attachments`,
          { tenantId },
        );
        if (!cancelled) setAttachments(payload.attachments || []);
      } catch {
        if (!cancelled) setAttachments([]);
      }
    })();
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, providerId]);

  async function fetchReplyAllRecipients(): Promise<{ to: string[]; cc: string[] }> {
    return apiRequest<{ to: string[]; cc: string[] }>(
      `/api/mail/${encodeURIComponent(mailboxId)}/messages/${encodeURIComponent(providerId ?? "")}/reply-recipients?all=true`,
      { tenantId },
    );
  }

  // Immediate-send path (no draft persistence): resolve the reply-all recipients, then
  // open the inline editor prefilled with them.
  async function openReplyAll() {
    if (!providerId) return;
    setSendError(null);
    try {
      const { to, cc } = await fetchReplyAllRecipients();
      setReplyAllInitial({ ...replyInitial, to, cc });
      setMode("reply-all");
    } catch (err) {
      setSendError(err instanceof Error ? err.message : "Couldn't load the recipients.");
    }
  }

  async function handleSend(draft: DraftSubmit) {
    if (!providerId || sending) return;
    setSending(true);
    setSendError(null);
    try {
      if (mode === "forward") await onForward(providerId, draft);
      else await onReply(providerId, draft);
      setMode(null);
    } catch (err) {
      setSendError(err instanceof Error ? err.message : "Couldn't send. Try again.");
    } finally {
      setSending(false);
    }
  }

  // Keep the shown draft valid: default to the newest, and re-point if the active one
  // is sent/discarded out from under us (or the create we just kicked off arrives).
  // Any change to the draft list resolves a pending create.
  useEffect(() => {
    if (!useDrafts) return;
    setCreatingDraft(false);
    if (drafts.length === 0) {
      if (activeDraftId !== null) setActiveDraftId(null);
      setEditing(false); // no draft left → close the mobile surface
      return;
    }
    if (!activeDraftId || !drafts.some((d) => d.draftId === activeDraftId)) {
      setActiveDraftId(drafts[0].draftId);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [drafts.map((d) => d.draftId).join(","), useDrafts]);

  const activeDraft = useDrafts ? drafts.find((d) => d.draftId === activeDraftId) ?? null : null;

  // Start a new reply/forward draft (persisted natively). The created draft streams
  // back via events and the effect above makes it active.
  async function startDraft(kind: "reply" | "reply-all" | "forward") {
    if (!providerId || !draftHandlers || creatingDraft) return;
    setCreatingDraft(true);
    setSendError(null);
    let to: string[] = kind === "reply" && message.from_address ? [message.from_address] : [];
    let cc: string[] = [];
    if (kind === "reply-all") {
      try {
        ({ to, cc } = await fetchReplyAllRecipients());
      } catch (err) {
        setSendError(err instanceof Error ? err.message : "Couldn't load the recipients.");
        setCreatingDraft(false);
        return;
      }
    }
    const initial: DraftSubmit = {
      to,
      cc,
      bcc: [],
      subject: "", // server derives Re:/Fwd: from the original
      bodyHtml: "",
      bodyText: "",
      attachments: [],
    };
    try {
      // A reply-all is a reply draft (same threading) that starts with the wider To/Cc.
      const draftId = await draftHandlers.onCreateDraft(providerId, kind === "forward" ? "forward" : "reply", initial);
      if (draftId) {
        setActiveDraftId(draftId);
        setEditing(true); // open the editor (full-screen surface on mobile) right away
      }
    } catch (err) {
      setSendError(err instanceof Error ? err.message : "Couldn't start a draft.");
      setCreatingDraft(false);
    }
  }

  async function sendActiveDraft(draft: DraftSubmit) {
    if (!draftHandlers || !activeDraftId || sending) return;
    setSending(true);
    setSendError(null);
    try {
      await draftHandlers.onSendDraft(activeDraftId, draft);
      setEditing(false);
    } catch (err) {
      setSendError(err instanceof Error ? err.message : "Couldn't send. Try again.");
    } finally {
      setSending(false);
    }
  }

  async function discardActiveDraft() {
    if (!draftHandlers || !activeDraftId) return;
    const id = activeDraftId;
    setSendError(null);
    try {
      await draftHandlers.onDiscardDraft(id);
    } catch (err) {
      setSendError(err instanceof Error ? err.message : "Couldn't discard the draft.");
    }
  }

  const subject = message.subject ?? "";
  const display = senderDisplay(message.from_name, message.from_address);
  const avatar = senderAvatar(message.from_name, message.from_address);
  const replyInitial: DraftInitial = {
    to: message.from_address ? [message.from_address] : [],
    subject: subject ? (subject.toLowerCase().startsWith("re:") ? subject : `Re: ${subject}`) : "",
  };
  const replyAllOffered = hasOtherRecipients(message);
  const forwardInitial: DraftInitial = {
    subject: subject ? (subject.toLowerCase().startsWith("fwd:") ? subject : `Fwd: ${subject}`) : "",
  };

  // The toggle bar + editor, shared by the desktop inline container and the mobile
  // full-screen DraftSurface (variant switches the body from capped to fill).
  const draftEditorNode = activeDraft ? (
    <>
      <DraftToggleBar
        drafts={drafts}
        activeId={activeDraft.draftId}
        onSelect={setActiveDraftId}
        onNewReply={() => void startDraft("reply")}
        onNewReplyAll={replyAllOffered ? () => void startDraft("reply-all") : undefined}
        onNewForward={() => void startDraft("forward")}
      />
      <DraftEditor
        key={activeDraft.draftId}
        initial={{
          to: activeDraft.to,
          cc: activeDraft.cc,
          bcc: activeDraft.bcc,
          subject: activeDraft.subject,
          bodyHtml: activeDraft.bodyHtml ?? activeDraft.body,
          attachments: activeDraft.attachmentDetails,
        }}
        sendLabel={activeDraft.draftKind === "forward" ? "Forward" : "Send reply"}
        cancelLabel="Discard"
        mailboxId={mailboxId}
        tenantId={tenantId}
        sending={sending}
        error={sendError}
        onSend={(draft) => void sendActiveDraft(draft)}
        onCancel={() => void discardActiveDraft()}
        onAutosave={(draft) => draftHandlers!.onAutosaveDraft(activeDraft.draftId, draft)}
        onAiEdit={onAiEdit}
        variant={isMobile ? "surface" : "popout"}
      />
    </>
  ) : null;

  const body = detail?.message;
  return (
    <article className="overflow-hidden rounded-xl border border-stone-200 bg-white">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        className="flex w-full items-start gap-3 px-4 py-3 text-left hover:bg-stone-50"
      >
        <SenderAvatar initial={avatar.initial} bg={avatar.bg} fg={avatar.fg} className="mt-0.5" />
        <span className="min-w-0 flex-1">
          <span className="flex items-baseline justify-between gap-2">
            <span className="truncate text-sm font-medium text-stone-800">{display}</span>
            <span className="shrink-0 text-[11px] text-stone-400">{formatDateTime(message.date)}</span>
          </span>
          {message.from_name && message.from_address ? (
            <span className="block truncate text-xs text-stone-400">{message.from_address}</span>
          ) : null}
          {!open && previewText(message, "turn") ? (
            <span className="block truncate text-xs text-stone-400">{previewText(message, "turn")}</span>
          ) : null}
        </span>
      </button>
      {open ? (
        <div className="border-t border-stone-100 px-4 py-3">
          {loading ? (
            <SkeletonList variant="card" slow={bodySlow} />
          ) : error ? (
            <p className="text-xs text-red-500">{error}</p>
          ) : body ? (
            <>
              {/* Inline preview never scrolls (no nested scrollbar): a tall message is cut off
                  with a "Show more" toggle that expands it to full height in place, so the
                  conversation stays the only scroller. Formatted mail renders in a locked-down
                  iframe exactly as the sender designed it; plain-text mail falls back to a
                  clamped text block. "View full message" opens the focused, scrollable
                  MessageModal (metadata + attachments). */}
              {body.html_body ? (
                <InlineEmailPreview html={body.html_body} />
              ) : body.text_body || message.unique_body || message.snippet ? (
                <pre className="line-clamp-[12] whitespace-pre-wrap font-sans text-sm text-stone-700">
                  {body.text_body || message.unique_body || message.snippet}
                </pre>
              ) : (
                <pre className="whitespace-pre-wrap font-sans text-sm text-stone-700">No body.</pre>
              )}
              <button
                type="button"
                onClick={() => setShowFullBody(true)}
                className="mt-2 inline-flex items-center gap-1.5 rounded-lg border border-stone-300 bg-white px-3 py-1.5 text-xs font-medium text-stone-600 hover:bg-stone-50"
              >
                View full message
                {attachments.some((a) => !a.inline) ? (
                  <span className="text-stone-400">· {attachments.filter((a) => !a.inline).length} attached</span>
                ) : null}
                <span aria-hidden="true">⤢</span>
              </button>
              {providerId ? (
                <button
                  type="button"
                  onClick={() => setShowHeaders(true)}
                  className="ml-2 mt-2 inline-flex items-center rounded-lg px-2 py-1.5 text-xs font-medium text-stone-500 hover:bg-stone-50 hover:text-stone-700"
                >
                  View headers
                </button>
              ) : null}
            </>
          ) : (
            // No provider id to fetch the full body — show the stored representation.
            <pre className="whitespace-pre-wrap font-sans text-sm text-stone-700">{message.unique_body || message.snippet || "No body."}</pre>
          )}
          {!providerId ? null : useDrafts ? (
            activeDraft ? (
              isMobile && !editing ? (
                // Mobile collapsed: a chip per draft; tap to open the full-screen surface.
                <div className="mt-3 flex flex-col gap-2">
                  {drafts.map((d) => (
                    <DraftChip
                      key={d.draftId}
                      kind={d.draftKind === "forward" ? "forward" : d.origin === "agent" ? "agent" : "reply"}
                      recipients={draftRecipients(d)}
                      snippet={draftSnippet(d)}
                      status={d.origin === "agent" ? "ai" : "autosaved"}
                      morph={d.draftId === morphDraftId}
                      onOpen={() => {
                        setMorphDraftId(null);
                        setActiveDraftId(d.draftId);
                        setEditing(true);
                      }}
                    />
                  ))}
                </div>
              ) : isMobile ? (
                // Mobile editing: the editor takes over the screen.
                <DraftSurface
                  title={activeDraft.draftKind === "forward" ? "Forward" : "Reply"}
                  onClose={closeSurface}
                >
                  {draftEditorNode}
                </DraftSurface>
              ) : (
                // Desktop: inline editor under the message (unchanged).
                <div className="mt-3 overflow-hidden rounded-lg border border-stone-200 bg-stone-50/40">
                  {draftEditorNode}
                </div>
              )
            ) : creatingDraft ? (
              <p className="mt-3 text-xs text-stone-400">Preparing draft…</p>
            ) : (
              <div className="mt-3 flex items-center gap-2">
                <button
                  type="button"
                  onClick={() => void startDraft("reply")}
                  className="rounded-lg border border-stone-300 bg-white px-3 py-1.5 text-xs font-medium text-stone-600 hover:bg-stone-50"
                >
                  Reply
                </button>
                {replyAllOffered ? (
                  <button
                    type="button"
                    onClick={() => void startDraft("reply-all")}
                    className="rounded-lg border border-stone-300 bg-white px-3 py-1.5 text-xs font-medium text-stone-600 hover:bg-stone-50"
                  >
                    Reply all
                  </button>
                ) : null}
                <button
                  type="button"
                  onClick={() => void startDraft("forward")}
                  className="rounded-lg border border-stone-300 bg-white px-3 py-1.5 text-xs font-medium text-stone-600 hover:bg-stone-50"
                >
                  Forward
                </button>
                {sendError ? <span className="text-xs text-red-500">{sendError}</span> : null}
              </div>
            )
          ) : mode ? (
            <div className="mt-3 overflow-hidden rounded-lg border border-stone-200 bg-stone-50/40">
              <DraftEditor
                key={mode}
                initial={mode === "forward" ? forwardInitial : mode === "reply-all" && replyAllInitial ? replyAllInitial : replyInitial}
                sendLabel={mode === "forward" ? "Forward" : "Send reply"}
                mailboxId={mailboxId}
                tenantId={tenantId}
                sending={sending}
                error={sendError}
                onSend={(draft) => void handleSend(draft)}
                onCancel={() => setMode(null)}
                onAiEdit={onAiEdit}
              />
            </div>
          ) : (
            <div className="mt-3 flex items-center gap-2">
              <button
                type="button"
                onClick={() => setMode("reply")}
                className="rounded-lg border border-stone-300 bg-white px-3 py-1.5 text-xs font-medium text-stone-600 hover:bg-stone-50"
              >
                Reply
              </button>
              {replyAllOffered ? (
                <button
                  type="button"
                  onClick={() => void openReplyAll()}
                  className="rounded-lg border border-stone-300 bg-white px-3 py-1.5 text-xs font-medium text-stone-600 hover:bg-stone-50"
                >
                  Reply all
                </button>
              ) : null}
              <button
                type="button"
                onClick={() => setMode("forward")}
                className="rounded-lg border border-stone-300 bg-white px-3 py-1.5 text-xs font-medium text-stone-600 hover:bg-stone-50"
              >
                Forward
              </button>
              {sendError ? <span className="text-xs text-red-500">{sendError}</span> : null}
            </div>
          )}
          {showFullBody && body ? (
            <MessageModal
              message={message}
              bodyHtml={body.html_body}
              bodyText={body.text_body}
              attachments={attachments}
              attachmentHref={(id, download) =>
                providerId ? attachmentUrl(mailboxId, providerId, id, tenantId, download) : "#"
              }
              onClose={() => setShowFullBody(false)}
            />
          ) : null}
          {showHeaders && providerId ? (
            <HeadersModal
              mailboxId={mailboxId}
              tenantId={tenantId}
              providerMessageId={providerId}
              subject={message.subject}
              onClose={() => setShowHeaders(false)}
            />
          ) : null}
        </div>
      ) : null}
    </article>
  );
}


// A rendered preview of an HTML email, shown inline under the card header. It uses the shared
// EmailBodyFrame so it has the SAME security posture and behavior as the full-message modal —
// links work, styling is preserved. It shrinks to fit short messages; a tall one is cut off at
// the preview window (bottom fade) with an inline "Show more" toggle that expands it to full
// height in place — the conversation scrolls, the frame never does.
function InlineEmailPreview({ html }: { html: string }) {
  return (
    <EmailBodyFrame html={html} maxHeight={260} fade expandable className="rounded-lg border border-stone-100" />
  );
}


// The bar above a reply/forward draft editor: when more than one draft targets this
// message, a "Draft i/n" toggle cycles through them (newest first); always offers
// starting another reply or forward.
function DraftToggleBar({
  drafts,
  activeId,
  onSelect,
  onNewReply,
  onNewReplyAll,
  onNewForward,
}: {
  drafts: DraftState[];
  activeId: string;
  onSelect: (id: string) => void;
  onNewReply: () => void;
  onNewReplyAll?: () => void;
  onNewForward: () => void;
}) {
  const index = Math.max(0, drafts.findIndex((d) => d.draftId === activeId));
  const active = drafts[index];
  const many = drafts.length > 1;
  const step = (delta: number) => {
    const next = (index + delta + drafts.length) % drafts.length;
    onSelect(drafts[next].draftId);
  };
  return (
    <div className="flex items-center gap-2 border-b border-stone-200 bg-stone-50 px-3 py-1.5 text-[11px] text-stone-500">
      {many ? (
        <div className="flex items-center gap-1">
          <button
            type="button"
            onClick={() => step(-1)}
            aria-label="Previous draft"
            className="rounded px-1 text-stone-400 hover:bg-stone-200 hover:text-stone-600"
          >
            ‹
          </button>
          <span className="tabular-nums">
            Draft {index + 1}/{drafts.length}
          </span>
          <button
            type="button"
            onClick={() => step(1)}
            aria-label="Next draft"
            className="rounded px-1 text-stone-400 hover:bg-stone-200 hover:text-stone-600"
          >
            ›
          </button>
        </div>
      ) : (
        <span className="font-medium uppercase tracking-wide text-amber-700">
          {active?.draftKind === "forward" ? "Forward draft" : "Reply draft"}
        </span>
      )}
      {active?.origin === "agent" ? (
        <span className="rounded-full bg-amber-100 px-1.5 py-0.5 text-[10px] font-medium text-amber-700">
          from agent
        </span>
      ) : null}
      <span className="ml-auto flex items-center gap-2">
        <button type="button" onClick={onNewReply} className="hover:text-stone-700">
          + Reply
        </button>
        {onNewReplyAll ? (
          <button type="button" onClick={onNewReplyAll} className="hover:text-stone-700">
            + Reply all
          </button>
        ) : null}
        <button type="button" onClick={onNewForward} className="hover:text-stone-700">
          + Forward
        </button>
      </span>
    </div>
  );
}

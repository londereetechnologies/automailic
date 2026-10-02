import { useEffect, useRef, useState } from "react";

import type { ConversationActions, UploadedFile } from "@/lib/conversationActions";

// The chat composer's send/queue behavior, scoped to the open conversation. Owns the
// input text, the in-flight/sending latches, the idempotency key for the in-progress
// draft, and the type-ahead queue: a message typed while the agent is mid-run is held
// as a pending bubble and posted the instant the current run finishes. Posting only
// sends to the backend — the agent's reply arrives over the SSE stream, so this hook
// never touches the event cache.
export function useChatComposer({
  conversationId,
  agentWorking,
  actions,
}: {
  conversationId: string | null;
  agentWorking: boolean;
  actions: ConversationActions;
}) {
  const [chatInput, setChatInput] = useState("");
  // Conversations with a post in flight. Per conversation: a post still running in one
  // chat must not disable Send in the chat you switch to.
  const [sendingIds, setSendingIds] = useState<ReadonlySet<string>>(() => new Set());
  const sending = conversationId !== null && sendingIds.has(conversationId);
  // Files attached to the next message (T03.E5 slice 3): uploaded to the conversation VFS as they
  // are added (drag/drop, paste, browse) and sent as file_refs with the message.
  const [attachments, setAttachments] = useState<UploadedFile[]>([]);
  const [uploadingFor, setUploadingFor] = useState<string | null>(null);
  const uploading = conversationId !== null && uploadingFor === conversationId;
  // A message typed while the agent is working: shown as a pending bubble now, posted
  // the moment the current run finishes (type-ahead queue).
  const [queuedMessage, setQueuedMessage] = useState<string | null>(null);
  // A message whose send failed: surfaced as a failed bubble with retry (Vitals), in the
  // conversation it was sent to. Keeps its idempotency key so the retry dedupes against
  // the original on the backend.
  const [failed, setFailed] = useState<{ conversationId: string; text: string; clientMessageId: string } | null>(null);
  const failedMessage = failed && failed.conversationId === conversationId ? failed : null;
  // Idempotency key for the in-progress draft, minted on the first character typed.
  // Reused across retries/double-submits so the backend dedupes them; reset once a
  // send succeeds so the next message gets a fresh id.
  const draftIdRef = useRef<string | null>(null);
  // Synchronous send-in-flight latch, per conversation: `sendingIds` state lags a tick,
  // so two rapid Enter presses could both pass the state check; this closes that gap.
  const inFlightRef = useRef<Set<string>>(new Set());
  // The open conversation, for async work that finishes after the person switched chats.
  const openIdRef = useRef(conversationId);
  openIdRef.current = conversationId;

  // Mint the draft's idempotency key on the first character typed; drop it when the
  // field is cleared so a new draft starts fresh.
  function onChatInputChange(value: string) {
    if (value && !draftIdRef.current) draftIdRef.current = crypto.randomUUID();
    else if (!value) draftIdRef.current = null;
    setChatInput(value);
  }

  // Post a chat message to the agent. Extracted so immediate sends, queued sends
  // (flushed once a run finishes), and retries share one path. `clientMessageId` is
  // reused on retry so the backend dedupes a resend against the original.
  // Upload files into the conversation VFS and stage them as attachments for the next send.
  async function attachFiles(files: FileList | File[]) {
    const target = conversationId;
    if (!target) return;
    const list = Array.from(files);
    if (list.length === 0) return;
    setUploadingFor(target);
    try {
      const uploaded: UploadedFile[] = [];
      for (const file of list) uploaded.push(await actions.uploadFile(target, file));
      // Switched chats meanwhile: the files belong to the other conversation, not this composer.
      if (openIdRef.current === target) setAttachments((prev) => [...prev, ...uploaded]);
    } catch {
      /* a failed upload is dropped silently; the user can re-add the file */
    } finally {
      setUploadingFor((current) => (current === target ? null : current));
    }
  }

  function removeAttachment(ref: string) {
    setAttachments((prev) => prev.filter((a) => a.file_ref !== ref));
  }

  async function postChat(text: string, clientMessageId?: string, fileRefs?: string[]) {
    const target = conversationId;
    if (!target || inFlightRef.current.has(target)) return;
    inFlightRef.current.add(target);
    const cid = clientMessageId ?? draftIdRef.current ?? crypto.randomUUID();
    setSendingIds((prev) => new Set(prev).add(target));
    try {
      await actions.chat(target, text, cid, fileRefs);
      draftIdRef.current = null; // next draft gets a fresh idempotency key
      setFailed((prev) => (prev?.conversationId === target ? null : prev));
    } catch {
      // Surface the failure as a retryable bubble rather than silently dropping it.
      setFailed({ conversationId: target, text, clientMessageId: cid });
    } finally {
      inFlightRef.current.delete(target);
      setSendingIds((prev) => {
        const next = new Set(prev);
        next.delete(target);
        return next;
      });
    }
  }

  // Submit the composer. While the agent is mid-run (or a post is in flight) the
  // message is queued — it shows immediately as a pending bubble and is posted the
  // moment the current turn finishes (type-ahead). Otherwise it posts right away.
  async function sendMessage() {
    const text = chatInput.trim();
    const fileRefs = attachments.map((a) => a.file_ref);
    if ((!text && fileRefs.length === 0) || !conversationId) return;
    setChatInput("");
    draftIdRef.current = null;
    // A message with attachments always posts immediately (the type-ahead queue is text-only);
    // a plain message typed mid-run still queues as before.
    if (fileRefs.length === 0 && (agentWorking || sending || inFlightRef.current.has(conversationId))) {
      setQueuedMessage((prev) => (prev ? `${prev}\n${text}` : text));
      return;
    }
    setAttachments([]);
    await postChat(text, undefined, fileRefs.length ? fileRefs : undefined);
  }

  // Flush a queued (type-ahead) message the instant the agent's current run finishes.
  useEffect(() => {
    if (!conversationId || agentWorking || sending || inFlightRef.current.has(conversationId) || !queuedMessage) return;
    const text = queuedMessage;
    setQueuedMessage(null);
    void postChat(text);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [agentWorking, sending, queuedMessage, conversationId]);

  // Retry a failed send, reusing its idempotency key. Clears the failed bubble; if it
  // fails again, postChat re-sets it.
  function retryFailed() {
    if (!failedMessage || inFlightRef.current.has(failedMessage.conversationId)) return;
    const { text, clientMessageId } = failedMessage;
    setFailed(null);
    void postChat(text, clientMessageId);
  }

  // Not gated on `agentWorking`: typing while the agent works queues the message. Sendable with
  // text or at least one attachment; blocked while an upload is still resolving.
  const canSend = (chatInput.trim().length > 0 || attachments.length > 0) && !sending && !uploading;

  return {
    chatInput,
    onChatInputChange,
    sendMessage,
    canSend,
    queuedMessage,
    failedMessage: failedMessage?.text ?? null,
    retryFailed,
    dismissFailed: () => setFailed(null),
    attachments,
    attachFiles,
    removeAttachment,
    uploading,
    // Clear the per-conversation transients on conversation switch (stream's onReset).
    resetQueued: () => {
      setQueuedMessage(null);
      setFailed(null);
      setAttachments([]);
    },
  };
}

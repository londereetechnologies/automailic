import { useCallback, useEffect, useRef, useState } from "react";

import { apiRequest } from "@/lib/api";
import type { MailboxSummary, MailSyncResult, MailSyncStatus } from "@/lib/types";

// "Sync now" (docs/mail-push.md). The mail watch polls in the background; this is the
// user's "check now", plus the catch-up a mail client does when you come back to it: on
// window focus, sync if the mailbox last synced over a minute ago. The watch usually polls
// more often than that, so a refocus rarely costs a provider call — and the server shares
// concurrent syncs and answers repeats within a few seconds from the last one.
const REFOCUS_SYNC_AFTER_MS = 60_000;
// Focus and visibility events come in bursts: look at most this often (a cheap read).
const REFOCUS_CHECK_MIN_MS = 10_000;
// How often "Synced 2 min ago" re-reads when the watch last synced (the mailbox listing:
// the watch's saved state, no provider call).
const STATUS_REFRESH_MS = 60_000;
// A sync still running at the server's timeout (a first-time backfill): look again later.
const PENDING_RECHECK_MS = 15_000;

export type MailSyncOutcome = MailSyncStatus | "unreachable";

export interface MailSync {
  syncing: boolean;
  // The in-flight sync is the user's click (shown at once) rather than a refocus catch-up
  // (shown only once it takes a beat — the vitals anti-flash rule).
  manual: boolean;
  status: MailSyncOutcome | null;
  error: string | null;
  lastSyncedAt: string | null;
  sync: () => void;
}

function later(a: string | null, b: string | null | undefined): string | null {
  if (!b) return a;
  if (!a) return b;
  return new Date(b).getTime() > new Date(a).getTime() ? b : a;
}

export function useMailSync({
  tenantId,
  mailbox,
  enabled,
  onSynced,
}: {
  tenantId: string;
  mailbox: MailboxSummary | null;
  enabled: boolean;
  // After a sync that may have brought mail: refresh the open list (the usual way).
  onSynced: (result: MailSyncResult) => void;
}): MailSync {
  const mailboxId = mailbox?.mailbox_id ?? null;
  const [syncing, setSyncing] = useState(false);
  const [manual, setManual] = useState(false);
  const [status, setStatus] = useState<MailSyncOutcome | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [lastSyncedAt, setLastSyncedAt] = useState<string | null>(null);

  const inFlight = useRef(false);
  const lastCheckAt = useRef(0);
  const lastAutoSyncAt = useRef(0);
  const lastSyncedRef = useRef<string | null>(null);
  lastSyncedRef.current = lastSyncedAt;
  const mailboxRef = useRef(mailboxId);
  mailboxRef.current = mailboxId;
  const onSyncedRef = useRef(onSynced);
  onSyncedRef.current = onSynced;

  // Another account: start from what the mailbox listing said about it.
  useEffect(() => {
    const watchStatus = mailbox?.sync_status;
    setStatus(watchStatus === "needs_sign_in" || watchStatus === "error" ? watchStatus : null);
    setError(null);
    setLastSyncedAt(mailbox?.last_synced_at ?? null);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [mailboxId]);

  // Re-read when the watch last synced and whether it still can. Returns that time.
  const refreshStatus = useCallback(async (): Promise<string | null> => {
    const id = mailboxRef.current;
    if (!id) return null;
    try {
      const payload = await apiRequest<{ mailboxes: MailboxSummary[] }>("/api/mail/mailboxes", { tenantId });
      const row = (payload.mailboxes || []).find((m) => m.mailbox_id === id);
      if (!row || mailboxRef.current !== id) return lastSyncedRef.current;
      const synced = later(lastSyncedRef.current, row.last_synced_at);
      setLastSyncedAt(synced);
      if (!inFlight.current) {
        if (row.sync_status === "needs_sign_in" || row.sync_status === "error") {
          setStatus(row.sync_status);
        } else if (row.sync_status === "ok") {
          setStatus("ok");
          setError(null);
        }
      }
      return synced;
    } catch {
      return lastSyncedRef.current;
    }
  }, [tenantId]);

  const run = useCallback(
    async (isManual: boolean) => {
      const id = mailboxRef.current;
      if (!id || inFlight.current) return;
      inFlight.current = true;
      setManual(isManual);
      setSyncing(true);
      try {
        const result = await apiRequest<MailSyncResult>(`/api/mail/${encodeURIComponent(id)}/sync`, {
          method: "POST",
          tenantId,
        });
        if (mailboxRef.current !== id) return; // switched accounts meanwhile
        setStatus(result.status);
        setError(result.error ?? null);
        setLastSyncedAt((prev) => later(prev, result.synced_at));
        // A click always refreshes the list (mail the background watch already took in
        // shows too); a refocus catch-up only when it found something.
        if (result.status === "ok" && (isManual || result.new_messages > 0)) onSyncedRef.current(result);
        if (result.status === "pending") window.setTimeout(() => void refreshStatus(), PENDING_RECHECK_MS);
      } catch (err) {
        if (mailboxRef.current !== id) return;
        setStatus("unreachable");
        setError(err instanceof Error ? err.message : null);
      } finally {
        inFlight.current = false;
        setSyncing(false);
      }
    },
    [tenantId, refreshStatus],
  );

  const sync = useCallback(() => void run(true), [run]);

  // Refocus catch-up (a sync at most once a minute) and the periodic "last synced" re-read,
  // only while the inbox can sync at all.
  useEffect(() => {
    if (!enabled || !mailboxId) return;
    let cancelled = false;
    const catchUp = async () => {
      if (document.visibilityState === "hidden") return;
      const now = Date.now();
      if (now - lastCheckAt.current < REFOCUS_CHECK_MIN_MS) return;
      lastCheckAt.current = now;
      const synced = await refreshStatus();
      if (cancelled) return;
      const age = synced ? now - new Date(synced).getTime() : Number.POSITIVE_INFINITY;
      // Stale, and not already retried in the last minute (a failing sync never freshens it).
      if (age > REFOCUS_SYNC_AFTER_MS && now - lastAutoSyncAt.current > REFOCUS_SYNC_AFTER_MS) {
        lastAutoSyncAt.current = now;
        void run(false);
      }
    };
    const onFocus = () => void catchUp();
    const onVisibility = () => {
      if (document.visibilityState === "visible") void catchUp();
    };
    window.addEventListener("focus", onFocus);
    document.addEventListener("visibilitychange", onVisibility);
    const timer = window.setInterval(() => {
      if (document.visibilityState === "visible") void refreshStatus();
    }, STATUS_REFRESH_MS);
    return () => {
      cancelled = true;
      window.removeEventListener("focus", onFocus);
      document.removeEventListener("visibilitychange", onVisibility);
      window.clearInterval(timer);
    };
  }, [enabled, mailboxId, refreshStatus, run]);

  return { syncing, manual, status, error, lastSyncedAt, sync };
}

import { useEffect, useState } from "react";

import {
  fetchMailboxConnect,
  mailboxConnectOutcome,
  setMailboxAllowance,
  startMailboxConnect,
  type MailboxConnectStatus,
  type MailboxProvider,
} from "@/lib/mailboxConnect";

import { actionErrorCopy } from "./copy";

const BUTTON =
  "rounded-md border border-line px-2.5 py-1 text-xs font-medium text-stone-700 hover:bg-stone-100 disabled:cursor-default disabled:opacity-50";
const LABEL: Record<MailboxProvider, string> = { google: "Add Gmail", microsoft: "Add Outlook" };

// Under the mailbox list: add another by signing in to it, and (the host) how many are allowed.
export function AddMailbox({ tenantId }: { tenantId: string }) {
  const [status, setStatus] = useState<MailboxConnectStatus | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(() => mailboxConnectOutcome()?.error ?? null);

  useEffect(() => {
    let cancelled = false;
    fetchMailboxConnect(tenantId || undefined)
      .then((next) => !cancelled && setStatus(next))
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, [tenantId]);

  async function run(action: () => Promise<void>, fallback: string) {
    setBusy(true);
    setError(null);
    try {
      await action();
    } catch (err) {
      setError(actionErrorCopy(err, fallback));
    } finally {
      setBusy(false);
    }
  }

  function changeAllowance(next: number) {
    void run(async () => {
      const saved = await setMailboxAllowance(next, tenantId || undefined);
      setStatus((current) => (current ? { ...current, ...saved } : current));
    }, "Couldn't change it");
  }

  const full = status ? status.used >= status.allowance : true;
  return (
    <div className="flex flex-col gap-2">
      {error ? (
        <p className="text-xs text-red-600" role="alert">
          {error.charAt(0).toUpperCase() + error.slice(1)}
        </p>
      ) : null}
      {status ? (
        <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
          {status.providers.map((provider) => (
            <button
              key={provider}
              type="button"
              className={BUTTON}
              disabled={busy || full}
              onClick={() =>
                void run(() => startMailboxConnect(provider, { tenantId: tenantId || undefined }), "Couldn't start it")
              }
            >
              {LABEL[provider]}
            </button>
          ))}
          <span className="text-xs text-muted">
            {status.allowance === 0
              ? "The host hasn't allowed this account a mailbox yet"
              : `${status.used} of ${status.allowance} allowed ${status.allowance === 1 ? "mailbox" : "mailboxes"} used`}
          </span>
          {status.can_set_allowance ? (
            <span className="inline-flex items-center gap-1">
              <button
                type="button"
                className={BUTTON}
                aria-label="Allow one fewer mailbox"
                disabled={busy || status.allowance <= status.used}
                onClick={() => changeAllowance(status.allowance - 1)}
              >
                −
              </button>
              <button
                type="button"
                className={BUTTON}
                aria-label="Allow one more mailbox"
                disabled={busy || status.allowance >= 50}
                onClick={() => changeAllowance(status.allowance + 1)}
              >
                +
              </button>
            </span>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}

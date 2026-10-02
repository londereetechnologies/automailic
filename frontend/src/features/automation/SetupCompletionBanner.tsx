import { useEffect, useState } from "react";

import { getSetupCompletion, setSetupComplete, type SetupCompletion } from "@/features/automation/setup";

function shortDate(iso: string | null): string {
  if (!iso) return "";
  const date = new Date(iso);
  return Number.isNaN(date.getTime()) ? "" : date.toLocaleDateString(undefined, { dateStyle: "medium" });
}

// The workspace's "setup complete" switch, at the top of the Automation tab. While setup is open
// and the first-rule tutorial is behind the user, it recommends marking setup complete, every
// time, until they do. Once complete, a quiet line offers to reopen it.
export function SetupCompletionBanner({ tenantId }: { tenantId: string }) {
  const [state, setState] = useState<SetupCompletion | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let live = true;
    void getSetupCompletion(tenantId)
      .then((next) => {
        if (live) setState(next);
      })
      .catch(() => {
        if (live) setState(null);
      });
    return () => {
      live = false;
    };
  }, [tenantId]);

  async function flip(complete: boolean) {
    if (!complete && !window.confirm("Reopen setup? Connected apps such as Claude Code could change the configuration again without asking.")) {
      return;
    }
    setBusy(true);
    setError(null);
    try {
      setState(await setSetupComplete(tenantId, complete));
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not change the setup state.");
    } finally {
      setBusy(false);
    }
  }

  if (!state) return null;

  if (state.setup_complete) {
    return (
      <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-line bg-surface px-3 py-2 text-xs text-muted">
        <span>
          Setup complete{state.setup_completed_at ? ` since ${shortDate(state.setup_completed_at)}` : ""}. Configuration changes from
          connected apps need your approval.
        </span>
        <button type="button" disabled={busy} onClick={() => void flip(false)} className="underline hover:text-ink disabled:opacity-40">
          Reopen setup
        </button>
        {error ? <span className="w-full text-red-700">{error}</span> : null}
      </div>
    );
  }

  const recommended = state.recommend_setup_complete;
  return (
    <div
      role={recommended ? "status" : undefined}
      className={`flex flex-wrap items-center justify-between gap-2 rounded-lg border px-3 py-2 text-sm ${
        recommended ? "border-accent bg-surface text-ink" : "border-line bg-surface text-muted"
      }`}
    >
      <span className="min-w-0 flex-1">
        {recommended
          ? "Setup looks finished. Mark it complete: after that, configuration changes from connected apps such as Claude Code need your approval here."
          : "Setup is open. Mark it complete when you're done setting up: after that, configuration changes from connected apps such as Claude Code need your approval here."}
      </span>
      <button
        type="button"
        disabled={busy}
        onClick={() => void flip(true)}
        className={
          recommended
            ? "rounded-lg bg-accent px-3 py-1.5 text-sm font-medium text-on-accent disabled:opacity-40"
            : "rounded-lg border border-line bg-surface px-3 py-1.5 text-sm text-ink disabled:opacity-40"
        }
      >
        Mark setup complete
      </button>
      {error ? <span className="w-full text-xs text-red-700">{error}</span> : null}
    </div>
  );
}

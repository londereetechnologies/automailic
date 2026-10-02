import { useEffect, useState } from "react";

import { RefreshIcon } from "@/components/icons";
import { relativeTime } from "@/features/connections/copy";
import type { MailSync } from "@/features/mail/useMailSync";
import { cn } from "@/lib/cn";
import { useSlowAfter } from "@/lib/useAsync";
import { VITALS_TIMING } from "@/lib/vitals";

// Who to sign in to when the mailbox's watch stopped on a sign-in error.
function signInCopy(provider?: string): string {
  const p = (provider || "").toLowerCase();
  if (p.includes("graph") || p.includes("microsoft") || p.includes("outlook")) return "Sign in to Microsoft to sync";
  if (p.includes("gmail") || p.includes("google")) return "Sign in to Google to sync";
  return "Reconnect this mailbox to sync";
}

// The inbox header's quiet "check for new mail now" control (docs/mail-push.md): a refresh
// glyph that spins in the data-work cyan while a sync runs, then says when the mailbox last
// synced — or, plainly, why it can't. Reading/navigation chrome; the sync itself is
// useMailSync's.
export function MailSyncButton({ sync, provider }: { sync: MailSync; provider?: string }) {
  // Re-render twice a minute so "Synced 2 min ago" ages in place.
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const id = window.setInterval(() => setNow(Date.now()), 30_000);
    return () => window.clearInterval(id);
  }, []);
  // Anti-flash: a refocus catch-up shows only once it takes a beat; a click shows at once.
  const revealed = useSlowAfter(sync.syncing, VITALS_TIMING.api.showActiveAfter);
  const slow = useSlowAfter(sync.syncing, VITALS_TIMING.api.softStall);
  const spinning = sync.syncing && (sync.manual || revealed);

  const problem = sync.status === "needs_sign_in" || sync.status === "error" || sync.status === "unreachable";
  let label: string | null;
  let tone = "text-stone-400";
  if (spinning) {
    label = slow ? "Still syncing…" : "Syncing…";
  } else if (sync.status === "needs_sign_in") {
    label = signInCopy(provider);
    tone = "text-amber-600";
  } else if (sync.status === "error") {
    label = "Couldn't sync";
    tone = "text-red-600";
  } else if (sync.status === "unreachable") {
    label = "Couldn't reach the server";
    tone = "text-red-600";
  } else if (sync.status === "pending") {
    label = "Still syncing…";
  } else if (sync.status === "unsupported") {
    label = "This mailbox can't sync on demand";
  } else {
    const when = relativeTime(sync.lastSyncedAt, now);
    label = when ? `Synced ${when}` : null;
  }
  const detail = problem && sync.error ? sync.error : null;
  const title = spinning
    ? "Checking for new mail…"
    : problem
      ? `${label}${detail ? ` (${detail})` : ""}. Try again`
      : "Check for new mail";

  return (
    <span className="inline-flex min-w-0 items-center gap-1">
      <button
        type="button"
        onClick={sync.sync}
        disabled={sync.syncing}
        aria-label="Check for new mail"
        title={title}
        className="-my-1 shrink-0 rounded-md p-1 text-stone-400 hover:bg-stone-100 hover:text-stone-700 disabled:cursor-default disabled:hover:bg-transparent"
      >
        <RefreshIcon
          width={14}
          height={14}
          className={spinning ? "animate-spin" : undefined}
          style={spinning ? { color: "var(--ac-state-active-api)" } : undefined}
        />
      </button>
      {label ? (
        <span
          role="status"
          title={detail ?? undefined}
          className={cn("truncate text-xs", tone, problem ? null : "hidden sm:inline")}
        >
          {label}
        </span>
      ) : null}
    </span>
  );
}

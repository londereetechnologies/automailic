import { useEffect, useState } from "react";

import { getTlsStatus, trustThisComputer, type TlsStatus } from "@/features/setup/tlsTrust";

const DISMISS_KEY = "automailic.tls-banner-dismissed";

function dismissedThisSession(): boolean {
  try {
    return window.sessionStorage.getItem(DISMISS_KEY) === "1";
  } catch {
    return false;
  }
}

// "Your browser doesn't trust this automailic yet": shown until this computer trusts automailic's
// local certificate authority. One click hands over to the operating system, which asks the
// person to confirm. "Not now" hides it for this browser session only, so it comes back.
export function TrustComputerBanner() {
  const [status, setStatus] = useState<TlsStatus | null>(null);
  const [phase, setPhase] = useState<"idle" | "waiting" | "done" | "failed">("idle");
  const [message, setMessage] = useState<string | null>(null);
  const [hidden, setHidden] = useState(dismissedThisSession);

  useEffect(() => {
    let live = true;
    void getTlsStatus()
      .then((next) => {
        if (live) setStatus(next);
      })
      .catch(() => {
        if (live) setStatus(null);
      });
    return () => {
      live = false;
    };
  }, []);

  if (hidden || !status?.managed) return null;
  const manual = !status.can_trust_here;
  if (status.state === "trusted" && phase !== "done") return null;
  if (status.state === "unknown" && !manual && phase === "idle") return null;

  async function trust() {
    setPhase("waiting");
    setMessage(null);
    try {
      const result = await trustThisComputer();
      setPhase(result.done ? "done" : "failed");
      setMessage(result.done ? null : result.message);
    } catch (err) {
      setPhase("failed");
      setMessage(err instanceof Error ? err.message : "Could not ask this computer to trust automailic.");
    }
  }

  function notNow() {
    try {
      window.sessionStorage.setItem(DISMISS_KEY, "1");
    } catch {
      // Private mode or blocked storage: just hide it for now.
    }
    setHidden(true);
  }

  if (phase === "done") {
    return (
      <div role="status" className="flex flex-wrap items-center justify-between gap-2 border-b border-line bg-surface px-4 py-2 text-sm text-ink">
        <span>Done: this computer now trusts automailic. Reload the page to finish.</span>
        <button
          type="button"
          onClick={() => window.location.reload()}
          className="rounded-lg bg-accent px-3 py-1.5 text-sm font-medium text-on-accent"
        >
          Reload
        </button>
      </div>
    );
  }

  return (
    <div role="status" className="flex flex-wrap items-center gap-x-3 gap-y-2 border-b border-line bg-surface px-4 py-2 text-sm text-ink">
      <span className="min-w-0 flex-1">
        {manual
          ? "Your browser warns that this automailic isn't private because this computer doesn't trust its certificate yet."
          : "Your browser warns that this automailic isn't private. Trust it once and the warning is gone for good."}
        <span className="block text-xs text-muted">
          {phase === "waiting"
            ? status.asks ?? "Waiting for this computer to confirm…"
            : `The certificate can only vouch for ${(status.scope ?? ["localhost"]).join(", ")}, never for another website.`}
        </span>
        {manual || phase === "failed" ? (
          <span className="mt-1 block text-xs text-muted">{message ?? status.instructions}</span>
        ) : null}
      </span>
      {!manual ? (
        <button
          type="button"
          disabled={phase === "waiting"}
          onClick={() => void trust()}
          className="rounded-lg bg-accent px-3 py-1.5 text-sm font-medium text-on-accent disabled:opacity-40"
        >
          {phase === "waiting" ? "Waiting…" : "Trust automailic on this computer"}
        </button>
      ) : null}
      <button type="button" onClick={notNow} className="text-xs text-muted underline hover:text-ink">
        Not now
      </button>
    </div>
  );
}

import { CheckIcon, SecureLockIcon } from "@/components/icons";
import { cn } from "@/lib/cn";

import type { McpSignInPhase } from "./useMcpSignIn";

// What a sign-in surface shows: the server's authoritative state ("required") or the local,
// optimistic phase of a sign-in under way.
export type McpSignInView = "required" | Exclude<McpSignInPhase, "idle">;

const PRIMARY =
  "rounded-md bg-accent px-3 py-1.5 text-xs font-semibold text-on-accent hover:opacity-90 disabled:cursor-default disabled:opacity-60";
const LINK = "font-medium text-[var(--ac-accent)] hover:underline";

/** The one cyan primary: the sign-in action while it's needed, "Try again" after a failure.
 * `lockedReason`: someone else's sign-in (a per-user card) — shown disabled, saying why. */
export function McpSignInButton({
  view,
  label,
  onSignIn,
  className,
  lockedReason,
}: {
  view: McpSignInView;
  label: string;
  onSignIn: () => void;
  className?: string;
  lockedReason?: string | null;
}) {
  if (view !== "required" && view !== "starting" && view !== "failed") return null;
  const starting = view === "starting";
  return (
    <button
      type="button"
      onClick={lockedReason ? undefined : onSignIn}
      disabled={starting || Boolean(lockedReason)}
      aria-busy={starting}
      title={lockedReason ?? undefined}
      className={cn(PRIMARY, lockedReason ? "cursor-not-allowed" : null, className)}
    >
      {starting ? "Opening sign-in…" : view === "failed" && !lockedReason ? "Try again" : label}
    </button>
  );
}

/** Why the Sign in button is off: this sign-in belongs to someone else. */
export function McpSignInLockedNote({ reason, className }: { reason: string; className?: string }) {
  return (
    <p className={cn("flex items-start gap-1.5 text-xs text-stone-500", className)}>
      <SecureLockIcon width={12} height={12} className="mt-0.5 shrink-0" />
      {reason}
    </p>
  );
}

/**
 * The line saying where a sign-in stands, or null while it simply needs doing: "finish in
 * the window that opened" (with "Open again"), on the way to the provider, green connected,
 * or red failed.
 */
export function McpSignInStatus({
  view,
  serverName,
  onSignIn,
  error,
  connectedText,
  className,
}: {
  view: McpSignInView;
  serverName: string;
  onSignIn: () => void;
  error?: string;
  connectedText?: string;
  className?: string;
}) {
  if (view === "connected") {
    return (
      <p className={cn("flex items-start gap-1.5 text-xs font-medium text-emerald-600", className)} role="status">
        <CheckIcon width={13} height={13} className="mt-px shrink-0" />
        {connectedText || "Connected"}
      </p>
    );
  }
  if (view === "failed") {
    return (
      <p className={cn("text-xs text-red-600", className)} role="alert">
        {error || "Sign-in didn't finish."}
      </p>
    );
  }
  if (view === "waiting") {
    return (
      <p className={cn("text-xs text-stone-600", className)} role="status">
        Finish signing in in the window that opened…{" "}
        <button type="button" onClick={onSignIn} className={LINK}>
          Open again
        </button>
      </p>
    );
  }
  if (view === "redirecting") {
    return (
      <p className={cn("text-xs text-stone-600", className)} role="status">
        Taking you to {serverName} to sign in…
      </p>
    );
  }
  return null;
}

export interface McpSignInControlsProps {
  view: McpSignInView;
  serverName: string;
  // The primary action while sign-in is needed ("Sign in to Figma", "Sign in").
  actionLabel: string;
  onSignIn: () => void;
  // Failure copy for view "failed".
  error?: string;
  // "Connected as … · N tools available" for view "connected".
  connectedText?: string;
  className?: string;
  // Someone else's sign-in (a per-user card): the button is off and this says why.
  lockedReason?: string | null;
}

// The stacked action area of a hosted-MCP sign-in (single card, alert): the status line, then
// the one cyan primary under it when there's something to press.
export function McpSignInControls({
  view,
  serverName,
  actionLabel,
  onSignIn,
  error,
  connectedText,
  className,
  lockedReason,
}: McpSignInControlsProps) {
  const pressable = view === "required" || view === "starting" || view === "failed";
  return (
    <div className={className}>
      <McpSignInStatus
        view={view}
        serverName={serverName}
        onSignIn={onSignIn}
        error={error}
        connectedText={connectedText}
      />
      {pressable ? (
        <McpSignInButton
          view={view}
          label={actionLabel}
          onSignIn={onSignIn}
          lockedReason={lockedReason}
          className={view === "failed" ? "mt-2" : undefined}
        />
      ) : null}
      {pressable && lockedReason ? <McpSignInLockedNote reason={lockedReason} className="mt-1.5" /> : null}
    </div>
  );
}

import { useState } from "react";

import type { AuthDescriptor } from "@/lib/api";
import { startSignInRedirect } from "@/lib/msal";

// Shown only when the server requires a session (remote/enforced mode) and the caller
// isn't authenticated. "Login" inherits identity from the mail server: the user signs
// in with the same Microsoft account Automailic connects to, and the returned token is
// exchanged for our session cookie back in App.
export function SignInScreen({ descriptor }: { descriptor: AuthDescriptor | null }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const microsoft = descriptor?.providers.microsoft;

  async function signInMicrosoft() {
    if (!microsoft?.client_id) {
      return;
    }
    setBusy(true);
    setError(null);
    try {
      await startSignInRedirect({
        client_id: microsoft.client_id,
        authority: microsoft.authority,
        scopes: microsoft.scopes ?? [],
      });
      // The tab navigates to Microsoft; if we're still here, navigation failed to start.
      setBusy(false);
    } catch (err) {
      setBusy(false);
      setError(err instanceof Error ? err.message : "Sign-in failed to start.");
    }
  }

  return (
    <div className="flex min-h-screen items-center justify-center bg-stone-50 p-6">
      <div className="w-full max-w-sm rounded-2xl border border-stone-200 bg-white p-8 shadow-sm">
        <h1 className="text-lg font-semibold text-stone-800">Sign in to Automailic</h1>
        <p className="mt-1 text-sm text-stone-500">
          Use your mailbox account — the same one Automailic connects to.
        </p>
        <div className="mt-6 space-y-3">
          {microsoft?.client_id ? (
            <button
              type="button"
              onClick={signInMicrosoft}
              disabled={busy}
              className="inline-flex w-full items-center justify-center gap-2 rounded-lg px-4 py-2.5 text-sm font-semibold disabled:cursor-default disabled:opacity-50"
              style={{ background: "var(--ac-accent)", color: "var(--ac-accent-contrast)" }}
            >
              {busy ? "Redirecting…" : "Continue with Microsoft"}
            </button>
          ) : (
            <p className="rounded-lg bg-stone-100 px-3 py-2 text-sm text-stone-500">
              No sign-in provider is configured for this workspace yet.
            </p>
          )}
          {error ? <p className="text-sm text-red-600">{error}</p> : null}
        </div>
      </div>
    </div>
  );
}

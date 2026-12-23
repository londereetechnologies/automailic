import { useEffect, useState } from "react";

import { ApiError, fetchAuthDescriptor, fetchAuthMe, loginOauth, type AuthDescriptor } from "@/lib/api";
import { getQueryParam } from "@/lib/context";
import { completeGoogleSignIn, googleSignInPending } from "@/lib/googleSignIn";
import { connectFirstMailbox } from "@/lib/mailboxConnect";
import { completeSignInRedirect, signInPending } from "@/lib/msal";
import type { UiContext } from "@/lib/types";
import { SignInScreen } from "@/features/auth/SignInScreen";
import { WorkspacePage } from "@/pages/WorkspacePage";


interface AppProps {
  context: UiContext;
}


type GateState = "loading" | "authed" | "signin";


// Finishing a Google redirect consumes its one-time state, so it runs once per page load and
// every run of the gate effect (StrictMode runs it twice) shares the outcome: the error to
// show, or null.
// Likewise once per page load: the jump from a new account to connecting its first mailbox.
let firstMailbox: Promise<boolean> | null = null;

let googleRedirectOutcome: Promise<string | null> | null = null;

function finishGoogleRedirect(tenantId: string): Promise<string | null> {
  googleRedirectOutcome ??= (async () => {
    if (!googleSignInPending()) {
      return null;
    }
    try {
      const result = completeGoogleSignIn();
      if (result) {
        const returnTenant = new URLSearchParams(result.returnTo.split("?")[1] ?? "").get("tenantId");
        await loginOauth("google", result.idToken, returnTenant || tenantId || undefined);
      }
      return null;
    } catch (err) {
      // The server says why it refused (e.g. "no account in this workspace for …").
      const detail = err instanceof ApiError ? (err.payload as { detail?: unknown } | undefined)?.detail : undefined;
      if (typeof detail === "string" && detail) {
        return `Google sign-in was refused: ${detail}.`;
      }
      return err instanceof Error ? err.message : "Google sign-in failed.";
    }
  })();
  return googleRedirectOutcome;
}


export function App({ context }: AppProps) {
  // The workspace is the only surface, but in enforced (remote) mode it sits behind a
  // session gate. In trusted mode (localhost default) the gate is a no-op and the
  // workspace renders immediately, exactly as before.
  const tenantId = getQueryParam("tenantId") || context.default_tenant_id || "";
  const [state, setState] = useState<GateState>("loading");
  const [descriptor, setDescriptor] = useState<AuthDescriptor | null>(null);
  const [signInError, setSignInError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    void (async () => {
      const desc = await fetchAuthDescriptor(tenantId || undefined).catch(() => null);
      if (cancelled) {
        return;
      }
      setDescriptor(desc);

      // Returning from a Microsoft sign-in redirect → finish it and mint our session.
      const microsoft = desc?.providers.microsoft;
      if (signInPending() && microsoft?.client_id) {
        try {
          const token = await completeSignInRedirect({
            client_id: microsoft.client_id,
            authority: microsoft.authority,
            scopes: microsoft.scopes ?? [],
          });
          if (token) {
            await loginOauth("microsoft", token, tenantId || undefined);
          }
        } catch {
          // fall through to the auth check below — the user can retry sign-in
        }
      }

      // Returning from a Google sign-in redirect → check it is ours, then mint our session.
      if (desc?.providers.google?.client_id) {
        const googleError = await finishGoogleRedirect(tenantId);
        if (googleError && !cancelled) {
          setSignInError(googleError);
        }
      }

      // Trusted mode: no session required, render the workspace.
      if (!desc || !desc.require_session) {
        if (!cancelled) {
          setState("authed");
        }
        return;
      }
      // Enforced mode: render the workspace only with a valid session.
      try {
        await fetchAuthMe();
        firstMailbox ??= connectFirstMailbox(tenantId || undefined);
        if (await firstMailbox) {
          return; // on the way to Google or Microsoft
        }
        if (!cancelled) {
          setState("authed");
        }
      } catch {
        if (!cancelled) {
          setState("signin");
        }
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [tenantId]);

  if (state === "loading") {
    return (
      <div className="flex min-h-screen items-center justify-center text-sm text-stone-400">
        Loading…
      </div>
    );
  }
  if (state === "signin") {
    return <SignInScreen descriptor={descriptor} initialError={signInError} />;
  }
  return <WorkspacePage context={context} />;
}

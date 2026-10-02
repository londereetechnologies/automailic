import { useEffect, useState } from "react";

import { fetchAuthDescriptor, fetchAuthMe, loginOauth, type AuthDescriptor } from "@/lib/api";
import { getQueryParam } from "@/lib/context";
import { completeSignInRedirect, signInPending } from "@/lib/msal";
import type { UiContext } from "@/lib/types";
import { SignInScreen } from "@/features/auth/SignInScreen";
import { WorkspacePage } from "@/pages/WorkspacePage";


interface AppProps {
  context: UiContext;
}


type GateState = "loading" | "authed" | "signin";


export function App({ context }: AppProps) {
  // The workspace is the only surface, but in enforced (remote) mode it sits behind a
  // session gate. In trusted mode (localhost default) the gate is a no-op and the
  // workspace renders immediately, exactly as before.
  const tenantId = getQueryParam("tenantId") || context.default_tenant_id || "";
  const [state, setState] = useState<GateState>("loading");
  const [descriptor, setDescriptor] = useState<AuthDescriptor | null>(null);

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
    return <SignInScreen descriptor={descriptor} />;
  }
  return <WorkspacePage context={context} />;
}

import { cn } from "@/lib/cn";

import { McpSignInButton, McpSignInStatus } from "./McpSignInControls";
import { openConnections } from "./navigation";
import { useMcpSignIn } from "./useMcpSignIn";

export interface McpSignInAlertActionProps {
  serverId: string;
  serverName?: string;
  tenantId?: string;
  className?: string;
}

// The sign-in action on a hosted-tool alert (Attention bell / view): both "Reconnect <name>"
// (the sign-in expired) and "Finish connecting <name>" (it never completed) — so a plain
// "Sign in", since the title already names the service. No conversation: the outcome shows
// here from the callback's message, and the backend resolves the alert. "Open Connections"
// goes to that server's row on the Connections screen (a window event the workspace handles).
export function McpSignInAlertAction({ serverId, serverName, tenantId, className }: McpSignInAlertActionProps) {
  const { state, signIn } = useMcpSignIn({ serverId, serverName, tenantId });
  const view = state.phase === "idle" ? "required" : state.phase;
  return (
    <div className={className}>
      <McpSignInStatus view={view} serverName={serverName || "the service"} onSignIn={signIn} error={state.error} />
      <div className={cn("flex flex-wrap items-center gap-3", view === "failed" ? "mt-2" : view === "required" ? "" : "mt-1")}>
        <McpSignInButton view={view} label="Sign in" onSignIn={signIn} />
        <button
          type="button"
          onClick={() => openConnections({ serverId })}
          className="text-xs font-medium text-[var(--ac-accent)] hover:underline"
        >
          Open Connections
        </button>
      </div>
    </div>
  );
}

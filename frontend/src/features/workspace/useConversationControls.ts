import { useState } from "react";

import { apiRequest } from "@/lib/api";
import type { ConversationActions } from "@/lib/conversationActions";
import type { ConversationSummary } from "@/lib/types";

// The open conversation's header controls (T07.C1) plus tool-approval resolution and
// run cancellation — everything that acts on the current conversation's lifecycle.
// Owns the active conversation summary (which backs the control state) and a busy
// latch. The opener (openThread) sets the summary via the exposed setter; each
// control call refreshes it from the server and notifies `onChanged` so the chats
// list stays in sync. The cross-surface verbs (approve / mode) go through `actions`;
// pause/resume/complete/cancel are browser-only endpoints the plugin doesn't share.
export function useConversationControls({
  tenantId,
  conversationId,
  actions,
  onChanged,
  onError,
}: {
  tenantId: string;
  conversationId: string | null;
  actions: ConversationActions;
  onChanged: () => void;
  // Surface a failed control action to the user (a toast). Without it, failures are
  // silent and a no-op is indistinguishable from a successful one.
  onError?: (message: string) => void;
}) {
  // The open conversation's summary (automation_mode / state) backing the header
  // controls. Set when a thread is opened; refreshed by each control call.
  const [activeConversation, setActiveConversation] = useState<ConversationSummary | null>(null);
  const [controlBusy, setControlBusy] = useState(false);

  async function resolveToolApproval(requestId: string, action: "approve" | "deny") {
    if (!conversationId || !requestId) return;
    try {
      await actions.resolveApproval(conversationId, requestId, action);
    } catch {
      onError?.(`Couldn't ${action} that request. Try again.`);
    }
  }

  // Stop the active run (T07.A2). Cooperative cancel: the AGENT_RUN_CANCELLED event
  // streams back over SSE and clears the working state. Browser-only endpoint.
  async function cancelRun(targetConversationId: string | null) {
    if (!targetConversationId) return;
    try {
      await apiRequest(`/api/conversations/${encodeURIComponent(targetConversationId)}/cancel`, {
        method: "POST",
        tenantId,
      });
    } catch {
      // Best-effort; if the run already ended the next event settles state. Still let
      // the operator know the explicit stop didn't go through.
      onError?.("Couldn't stop the agent. Try again.");
    }
  }

  // Run a control that returns the updated summary: drives the header control state
  // and refreshes the chats list (onChanged) so it stays in sync.
  async function withSummary(run: () => Promise<ConversationSummary>) {
    if (!conversationId) return;
    setControlBusy(true);
    try {
      setActiveConversation(await run());
      onChanged();
    } catch {
      /* leave current state; the control simply didn't take */
    } finally {
      setControlBusy(false);
    }
  }

  // Browser-only lifecycle endpoints (pause/resume/complete); the plugin has no such
  // controls, so these stay outside the cross-surface ConversationActions.
  function controlEndpoint(path: string, body?: Record<string, unknown>): Promise<ConversationSummary> {
    return apiRequest<ConversationSummary>(
      `/api/conversations/${encodeURIComponent(conversationId!)}/${path}`,
      { method: "POST", tenantId, body },
    );
  }

  const setConversationMode = (mode: string) =>
    void withSummary(() => actions.setMode(conversationId!, mode));
  const pauseConversation = () =>
    void withSummary(() => controlEndpoint("pause", { reason: "Paused by operator" }));
  const resumeConversation = () => void withSummary(() => controlEndpoint("resume"));
  const completeConversation = () =>
    void withSummary(() => controlEndpoint("complete", { reason: "Completed by operator" }));

  return {
    activeConversation,
    setActiveConversation,
    controlBusy,
    resolveToolApproval,
    cancelRun,
    setConversationMode,
    pauseConversation,
    resumeConversation,
    completeConversation,
  };
}

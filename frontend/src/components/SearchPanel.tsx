import { ComposerButton } from "@/components/ComposerButton";
import { ConversationTimeline, type ApprovalHandler, type FileHref, type TimelineItem } from "@/timeline";

// The EXPANDED search panel — the live agentic search state. Reuses the SAME timeline
// fold + chat composer as the thread panel (docs D6), scoped to the search
// conversation. HITL reveals render inline as blocked-tool widgets in the timeline.
export function SearchPanel({
  query,
  timeline,
  agentWorking,
  onCollapse,
  onResolveApproval,
  userRoles,
  chatInput,
  onChatInputChange,
  canSend,
  onSend,
  fill,
  heightPx,
  onHideResults,
  resultsHidden,
  downloadHref,
  tenantId,
}: {
  query: string;
  timeline: TimelineItem[];
  agentWorking: boolean;
  onCollapse: () => void;
  onResolveApproval: ApprovalHandler;
  userRoles: string[];
  chatInput: string;
  onChatInputChange: (value: string) => void;
  canSend: boolean;
  onSend: () => void;
  // Fill the available height instead of capping at 55dvh — used by the mobile
  // full-screen search overlay so the expanded agent panel takes the whole screen.
  fill?: boolean;
  // Desktop: explicit height (the user drags the divider); replaces the fixed 55dvh cap.
  heightPx?: number;
  onHideResults?: () => void;
  resultsHidden?: boolean;
  // File chips in the search agent's timeline (tool outputs, approval previews).
  downloadHref?: FileHref;
  tenantId?: string;
}) {
  return (
    <div
      className={`flex min-w-0 flex-col border-b border-stone-200 bg-white ${
        fill || resultsHidden ? "min-h-0 flex-1" : "shrink-0"
      }`}
      style={!fill && !resultsHidden && heightPx ? { height: heightPx } : undefined}
    >
      <div className="flex items-center gap-2 border-b border-stone-100 px-4 py-2">
        <div className="min-w-0 flex-1">
          <p className="truncate text-sm font-semibold text-stone-900">Search · {query}</p>
          <p className="text-[11px] text-stone-400">Ask a follow-up below to refine</p>
        </div>
        {onHideResults ? (
          <button
            type="button"
            onClick={onHideResults}
            className="shrink-0 rounded-md border border-stone-200 px-2 py-1 text-[11px] font-medium text-stone-600 hover:bg-stone-100"
          >
            {resultsHidden ? "Show results" : "Hide results"}
          </button>
        ) : null}
        <button
          type="button"
          onClick={onCollapse}
          className="shrink-0 rounded-md border border-stone-200 px-2 py-1 text-[11px] font-medium text-stone-600 hover:bg-stone-100"
        >
          Collapse agent
        </button>
      </div>
      <div className="min-h-0 min-w-0 flex-1 overflow-y-auto px-6 py-4">
        <div className="mx-auto flex w-full max-w-[75ch] min-w-0 flex-col gap-4">
          <ConversationTimeline
            items={timeline}
            surface="browser-wide"
            agentWorking={agentWorking}
            userRoles={userRoles}
            onResolveApproval={onResolveApproval}
            downloadHref={downloadHref}
            tenantId={tenantId}
          />
          {!timeline.length && !agentWorking ? (
            <p className="py-6 text-center text-sm text-stone-400">No agent activity yet.</p>
          ) : null}
        </div>
      </div>
      <div className="border-t border-stone-200 px-6 py-3">
        <div className="relative mx-auto w-full max-w-[75ch] rounded-xl border border-stone-200 bg-white shadow-sm">
          <textarea
            className="max-h-40 min-h-[52px] w-full resize-none rounded-xl bg-transparent py-3.5 pl-5 pr-14 text-sm text-stone-800 outline-none placeholder:text-stone-400"
            rows={1}
            value={chatInput}
            onChange={(e) => onChatInputChange(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && !e.shiftKey) {
                e.preventDefault();
                if (canSend) onSend();
              }
            }}
            placeholder="Ask the search agent to refine or reveal a message…"
          />
          <div className="absolute bottom-2 right-2.5">
            <ComposerButton working={agentWorking} canSend={canSend} onSend={onSend} />
          </div>
        </div>
      </div>
    </div>
  );
}

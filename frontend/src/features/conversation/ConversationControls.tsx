import type { ConversationSummary } from "@/lib/types";


// AutomationMode values — must match automailic/domain.py AutomationMode.
const MODES: { value: string; label: string }[] = [
  { value: "manual", label: "Manual" },
  { value: "assisted", label: "Assisted" },
  { value: "automated", label: "Automated" },
];


// T07.C1 — trust/safety controls for a conversation (chrome, not agentic): set how
// autonomously the agent acts on this thread, and pause / resume / complete its
// automation. Reflects ConversationSummary.automation_mode + conversation_state.
export function ConversationControls({
  conversation,
  busy,
  onSetMode,
  onPause,
  onResume,
  onComplete,
}: {
  conversation: ConversationSummary;
  busy?: boolean;
  onSetMode: (mode: string) => void;
  onPause: () => void;
  onResume: () => void;
  onComplete: () => void;
}) {
  const state = conversation.conversation_state ?? "active";
  const mode = conversation.automation_mode ?? "manual";
  const paused = state === "paused";
  const completed = state === "completed" || state === "archived";

  return (
    <div className="flex items-center gap-2 text-xs">
      <label className="flex items-center gap-1.5 text-stone-500">
        <span className="hidden md:inline">Automation</span>
        <select
          value={mode}
          disabled={busy || completed}
          onChange={(e) => onSetMode(e.target.value)}
          aria-label="Automation mode"
          title="How autonomously the agent acts on this conversation"
          className="rounded-md border border-stone-300 bg-white px-2 py-1 text-xs text-stone-700 outline-none focus:border-[var(--ac-accent)] disabled:opacity-50"
        >
          {MODES.map((m) => (
            <option key={m.value} value={m.value}>
              {m.label}
            </option>
          ))}
        </select>
      </label>

      {completed ? (
        <span className="rounded-md bg-stone-100 px-2.5 py-1 font-medium text-stone-500">Completed</span>
      ) : (
        <>
          {paused ? (
            <button
              type="button"
              onClick={onResume}
              disabled={busy}
              className="rounded-md border border-stone-300 bg-white px-2.5 py-1 font-medium text-stone-600 hover:bg-stone-50 disabled:opacity-50"
            >
              Resume
            </button>
          ) : (
            <button
              type="button"
              onClick={onPause}
              disabled={busy}
              className="rounded-md border border-stone-300 bg-white px-2.5 py-1 font-medium text-stone-600 hover:bg-stone-50 disabled:opacity-50"
            >
              Pause
            </button>
          )}
          <button
            type="button"
            onClick={onComplete}
            disabled={busy}
            title="Mark this conversation complete"
            className="rounded-md px-2 py-1 text-stone-400 hover:text-stone-600 disabled:opacity-50"
          >
            Done
          </button>
        </>
      )}
    </div>
  );
}

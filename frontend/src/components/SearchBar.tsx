import type { SearchState } from "@/lib/types";

// The toolbar search bar — a four-state machine (docs/agentic-search.md §3):
//
//   IDLE       empty input; Enter submits a new search.
//   RUNNING    query collapsed to a chip + spinner; results stream below.
//   COLLAPSED  query chip; click the bar to EXPAND the agent panel.
//   EXPANDED   query chip (highlighted); click the bar to re-COLLAPSE.
//
// In every active state an `x` to the right dismisses the search and restores the
// previously selected folder/chat. The compressed-query chips are derived from the
// submitted text so the bar reads as a compact summary once a search is live.
export function SearchBar({
  state,
  draft,
  query,
  onDraftChange,
  onSubmit,
  onToggleExpand,
  onDismiss,
  onReset,
  autoFocus,
}: {
  state: SearchState;
  // The in-progress IDLE text (controlled). Ignored once a search is active.
  draft: string;
  // The submitted query summarized in the collapsed/expanded bar.
  query: string;
  onDraftChange: (value: string) => void;
  onSubmit: () => void;
  onToggleExpand: () => void;
  onDismiss: () => void;
  // Reset the search conversation — clears the agent + results, ready for a fresh query
  // (distinct from dismiss, which also restores the pre-search folder). Optional.
  onReset?: () => void;
  // Focus the idle input on mount — used by the mobile full-screen search overlay.
  autoFocus?: boolean;
}) {
  const active = state !== "idle";

  if (!active) {
    return (
      <div className="relative w-full">
        <SearchIcon className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-stone-400" />
        <input
          type="search"
          // eslint-disable-next-line jsx-a11y/no-autofocus
          autoFocus={autoFocus}
          value={draft}
          onChange={(e) => onDraftChange(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter" && draft.trim()) {
              e.preventDefault();
              onSubmit();
            }
          }}
          placeholder="Ask AI to find mail…"
          className="w-full rounded-full border border-stone-200 bg-white py-2 pl-9 pr-3 text-sm text-stone-800 outline-none placeholder:text-stone-400 focus:border-[var(--ac-accent)]"
        />
      </div>
    );
  }

  const running = state === "running";
  const expanded = state === "expanded";
  const chips = summarizeQuery(query);

  return (
    <div
      className={`flex w-full items-center gap-2 rounded-full border bg-white py-1.5 pl-3 pr-1.5 transition ${
        expanded ? "border-[var(--ac-accent)] shadow-sm" : "border-stone-200"
      }`}
    >
      {running ? (
        <Spinner />
      ) : (
        <SearchIcon className="shrink-0 text-stone-400" />
      )}
      {/* Clicking the bar body toggles the expanded agent panel. */}
      <button
        type="button"
        onClick={onToggleExpand}
        className="flex min-w-0 flex-1 items-center gap-1.5 text-left"
        title={expanded ? "Collapse the search panel" : "Expand the search panel"}
      >
        {chips.length ? (
          chips.map((chip, i) => (
            <span
              key={`${chip}-${i}`}
              className="shrink-0 rounded-full bg-stone-100 px-2 py-0.5 text-[11px] font-medium text-stone-600"
            >
              {chip}
            </span>
          ))
        ) : (
          <span className="truncate text-sm text-stone-500">{query || "Searching…"}</span>
        )}
        {running ? <span className="shrink-0 text-[11px] text-stone-400">searching…</span> : null}
      </button>
      {onReset ? (
        <button
          type="button"
          onClick={onReset}
          aria-label="Reset search conversation"
          title="Reset — start a fresh search conversation"
          className="flex h-6 w-6 shrink-0 items-center justify-center rounded-full text-stone-400 transition hover:bg-stone-100 hover:text-stone-600"
        >
          <svg width="13" height="13" viewBox="0 0 16 16" aria-hidden="true">
            <path
              d="M13 8a5 5 0 11-1.46-3.54M13 2.5V5h-2.5"
              fill="none"
              stroke="currentColor"
              strokeWidth="1.5"
              strokeLinecap="round"
              strokeLinejoin="round"
            />
          </svg>
        </button>
      ) : null}
      <button
        type="button"
        onClick={onDismiss}
        aria-label="Dismiss search"
        title="Dismiss search"
        className="flex h-6 w-6 shrink-0 items-center justify-center rounded-full text-stone-400 transition hover:bg-stone-100 hover:text-stone-600"
      >
        <svg width="12" height="12" viewBox="0 0 16 16" aria-hidden="true">
          <path d="M3 3l10 10M13 3L3 13" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" />
        </svg>
      </button>
    </div>
  );
}


// Derive compact chips from the submitted query so the collapsed bar reads as a
// summary (docs §3: `quotes`, `today`, `awaiting approval`). Heuristic only — the
// authoritative filters live in the agent's `search.query` call, not here.
function summarizeQuery(query: string): string[] {
  const text = query.trim();
  if (!text) return [];
  const chips: string[] = [];
  const lower = text.toLowerCase();
  if (/\btoday\b/.test(lower)) chips.push("today");
  if (/\b(this week|last 7|7d|past week)\b/.test(lower)) chips.push("this week");
  if (/\b(await|awaiting|pending|approval|approve)\b/.test(lower)) chips.push("awaiting approval");
  if (/\b(quote|estimate)\b/.test(lower)) chips.push("quotes");
  // Always lead with a trimmed echo of the raw query so the bar never looks empty.
  const echo = text.length > 32 ? `${text.slice(0, 32)}…` : text;
  return [echo, ...chips];
}


function SearchIcon({ className }: { className?: string }) {
  return (
    <svg width="15" height="15" viewBox="0 0 16 16" aria-hidden="true" className={className}>
      <circle cx="7" cy="7" r="4.5" fill="none" stroke="currentColor" strokeWidth="1.4" />
      <path d="M10.5 10.5L14 14" fill="none" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" />
    </svg>
  );
}


function Spinner() {
  return (
    <svg
      width="15"
      height="15"
      viewBox="0 0 16 16"
      aria-hidden="true"
      className="shrink-0 animate-spin text-[var(--ac-accent)]"
    >
      <circle cx="8" cy="8" r="6" fill="none" stroke="currentColor" strokeWidth="2" strokeOpacity="0.25" />
      <path d="M8 2a6 6 0 016 6" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" />
    </svg>
  );
}

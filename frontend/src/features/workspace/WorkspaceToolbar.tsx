import type { ReactNode } from "react";
import { MenuIcon, PlusIcon } from "@/components/icons";

import { SearchBar } from "@/components/SearchBar";
import type { SearchState } from "@/lib/types";

// The main-pane toolbar: mobile menu button, the agentic search bar (inline on md+,
// collapsing to a 🔍 that opens the full-screen overlay on mobile), and the
// New-message compose button. Presentational — search + compose state live in the
// parent.
export function WorkspaceToolbar({
  onOpenSidebar,
  onOpenMobileSearch,
  searchState,
  searchDraft,
  searchQuery,
  onSearchDraftChange,
  onSearchSubmit,
  onSearchToggleExpand,
  onSearchDismiss,
  onSearchReset,
  canCompose,
  onCompose,
  bell,
}: {
  onOpenSidebar: () => void;
  onOpenMobileSearch: () => void;
  searchState: SearchState;
  searchDraft: string;
  searchQuery: string;
  onSearchDraftChange: (value: string) => void;
  onSearchSubmit: () => void;
  onSearchToggleExpand: () => void;
  onSearchDismiss: () => void;
  onSearchReset: () => void;
  canCompose: boolean;
  onCompose: () => void;
  // The ambient Attention bell (Domain 13) — rendered to the right of search.
  bell?: ReactNode;
}) {
  return (
    <div className="flex items-center gap-2 border-b border-stone-200 px-5 py-2.5">
      <div className="mx-auto flex w-full max-w-[75ch] items-center gap-3">
        <button
          type="button"
          onClick={onOpenSidebar}
          aria-label="Open menu"
          className="-ml-1 shrink-0 rounded-lg p-2 text-stone-600 hover:bg-stone-100 md:hidden"
        >
          <MenuIcon width={18} height={18} />
        </button>
        {/* Inline search on md+; on mobile it collapses to the search icon below. */}
        <div className="hidden min-w-0 flex-1 md:block">
          <SearchBar
            state={searchState}
            draft={searchDraft}
            query={searchQuery}
            onDraftChange={onSearchDraftChange}
            onSubmit={onSearchSubmit}
            onToggleExpand={onSearchToggleExpand}
            onDismiss={onSearchDismiss}
            onReset={onSearchReset}
          />
        </div>
        {/* Mobile search entry — opens the full-screen search overlay (T07.F: search). */}
        <button
          type="button"
          onClick={onOpenMobileSearch}
          aria-label="Search"
          className="ml-auto shrink-0 rounded-lg p-2 text-stone-600 hover:bg-stone-100 md:hidden"
        >
          <svg width="18" height="18" viewBox="0 0 16 16" aria-hidden="true">
            <circle cx="7" cy="7" r="4.5" fill="none" stroke="currentColor" strokeWidth="1.4" />
            <path d="M10.5 10.5L14 14" fill="none" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" />
          </svg>
        </button>
        {bell ? <div className="shrink-0">{bell}</div> : null}
        <button
          type="button"
          onClick={onCompose}
          disabled={!canCompose}
          title={canCompose ? "New message" : "Connect a mailbox to compose"}
          className="inline-flex shrink-0 items-center gap-1.5 rounded-lg px-3 py-2 text-sm font-semibold disabled:cursor-default disabled:opacity-40"
          style={{ background: "var(--ac-accent)", color: "var(--ac-accent-contrast)" }}
        >
          <PlusIcon width={16} height={16} strokeWidth={2} />
          <span className="hidden sm:inline">New message</span>
        </button>
      </div>
    </div>
  );
}

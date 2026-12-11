import React, { useEffect, useRef, useState } from "react";

import { cn } from "@/lib/cn";

// How the open folder's list is ordered and what it leaves out. Read/flag filters run on
// the mail server (IMAP SEARCH); tag filters drop mail our classifier tagged, so they only
// apply to mail that arrived after the program started tagging.
export type FolderSort = "date_desc" | "date_asc" | "unread_first" | "flagged_first";
export type HideFlag = "read" | "unread" | "flagged" | "unflagged";

export interface FolderView {
  sort: FolderSort;
  hide: HideFlag[];
  hideTags: string[];
}

const STORAGE_KEY = "automailic.folderView";
export const DEFAULT_FOLDER_VIEW: FolderView = { sort: "date_desc", hide: [], hideTags: [] };

const SORTS: { value: FolderSort; label: string }[] = [
  { value: "date_desc", label: "Newest first" },
  { value: "date_asc", label: "Oldest first" },
  { value: "unread_first", label: "Unread first" },
  { value: "flagged_first", label: "Flagged first" },
];

const HIDES: { value: HideFlag; label: string }[] = [
  { value: "read", label: "Read" },
  { value: "unread", label: "Unread" },
  { value: "flagged", label: "Flagged" },
  { value: "unflagged", label: "Not flagged" },
];

// "Hide read" means "show unread", and so on: the server takes what to keep.
const KEEP: Record<HideFlag, string> = { read: "unread", unread: "read", flagged: "unflagged", unflagged: "flagged" };

export function loadFolderView(): FolderView {
  try {
    const raw = JSON.parse(window.localStorage.getItem(STORAGE_KEY) || "null");
    if (raw && typeof raw === "object") {
      return {
        sort: SORTS.some((s) => s.value === raw.sort) ? raw.sort : "date_desc",
        hide: Array.isArray(raw.hide) ? raw.hide.filter((h: string) => h in KEEP) : [],
        hideTags: Array.isArray(raw.hideTags) ? raw.hideTags.filter((t: unknown) => typeof t === "string") : [],
      };
    }
  } catch {
    /* fall through to defaults */
  }
  return DEFAULT_FOLDER_VIEW;
}

export function saveFolderView(view: FolderView): void {
  try {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(view));
  } catch {
    /* private mode: keep it for this tab only */
  }
}

// Query-string fragment for /api/mail/{mailbox}/messages.
export function folderViewQuery(view: FolderView): string {
  const parts = [`sort=${view.sort}`];
  const keep = view.hide.map((h) => KEEP[h]);
  if (keep.length) parts.push(`show=${encodeURIComponent(keep.join(","))}`);
  if (view.hideTags.length) parts.push(`hide_tags=${encodeURIComponent(view.hideTags.join(","))}`);
  return parts.join("&");
}

export function FolderViewControls({
  view,
  tags,
  onChange,
  onMarkAllRead,
}: {
  view: FolderView;
  tags: string[];
  onChange: (next: FolderView) => void;
  // Marks every unread message in the folder read (absent: no such action here).
  onMarkAllRead?: () => Promise<void>;
}) {
  const [marking, setMarking] = useState(false);
  const [open, setOpen] = useState(false);
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!open) return;
    const close = (event: MouseEvent) => {
      if (ref.current && !ref.current.contains(event.target as Node)) setOpen(false);
    };
    const escape = (event: KeyboardEvent) => event.key === "Escape" && setOpen(false);
    document.addEventListener("mousedown", close);
    document.addEventListener("keydown", escape);
    return () => {
      document.removeEventListener("mousedown", close);
      document.removeEventListener("keydown", escape);
    };
  }, [open]);

  const active = view.hide.length + view.hideTags.length;
  const toggleHide = (flag: HideFlag) => {
    // Hiding both halves of a pair would hide everything; picking one clears its opposite.
    const opposite = KEEP[flag] as HideFlag;
    const has = view.hide.includes(flag);
    const hide = has ? view.hide.filter((h) => h !== flag) : [...view.hide.filter((h) => h !== opposite), flag];
    onChange({ ...view, hide });
  };
  const toggleTag = (tag: string) => {
    const hideTags = view.hideTags.includes(tag) ? view.hideTags.filter((t) => t !== tag) : [...view.hideTags, tag];
    onChange({ ...view, hideTags });
  };
  const allTags = Array.from(new Set([...tags, ...view.hideTags])).sort();

  return (
    <div ref={ref} className="relative flex items-center gap-2">
      {onMarkAllRead ? (
        <button
          type="button"
          disabled={marking}
          onClick={() => {
            setMarking(true);
            void onMarkAllRead().finally(() => setMarking(false));
          }}
          className="rounded-md border border-stone-200 px-2 py-1 text-xs text-stone-600 hover:bg-stone-100 disabled:opacity-50"
        >
          {marking ? "Marking…" : "Mark all read"}
        </button>
      ) : null}
      <label className="sr-only" htmlFor="folder-sort">
        Sort
      </label>
      <select
        id="folder-sort"
        value={view.sort}
        onChange={(event) => onChange({ ...view, sort: event.target.value as FolderSort })}
        className="rounded-md border border-stone-200 bg-transparent px-2 py-1 text-xs text-stone-600 hover:bg-stone-100"
      >
        {SORTS.map((s) => (
          <option key={s.value} value={s.value}>
            {s.label}
          </option>
        ))}
      </select>
      <button
        type="button"
        aria-expanded={open}
        onClick={() => setOpen((o) => !o)}
        className={cn(
          "rounded-md border px-2 py-1 text-xs hover:bg-stone-100",
          active ? "border-sky-400 text-sky-600" : "border-stone-200 text-stone-600",
        )}
      >
        {active ? `Hiding ${active}` : "Hide…"}
      </button>
      {open ? (
        <div
          role="menu"
          className="absolute right-0 top-full z-30 mt-1 max-h-96 w-56 overflow-y-auto rounded-md border border-stone-200 bg-white p-2 text-xs text-stone-700 shadow-lg"
        >
          <p className="px-1 pb-1 font-semibold text-stone-500">Hide mail that is</p>
          {HIDES.map((h) => (
            <label key={h.value} className="flex cursor-pointer items-center gap-2 rounded px-1 py-1 hover:bg-stone-100">
              <input type="checkbox" checked={view.hide.includes(h.value)} onChange={() => toggleHide(h.value)} />
              {h.label}
            </label>
          ))}
          {allTags.length ? (
            <>
              <p className="px-1 pb-1 pt-2 font-semibold text-stone-500">Hide mail tagged</p>
              {allTags.map((tag) => (
                <label key={tag} className="flex cursor-pointer items-center gap-2 rounded px-1 py-1 hover:bg-stone-100">
                  <input type="checkbox" checked={view.hideTags.includes(tag)} onChange={() => toggleTag(tag)} />
                  {tag.replace(/_/g, " ")}
                </label>
              ))}
              <p className="px-1 pt-1 text-[11px] leading-snug text-stone-400">
                Tags come from your program's classifier, so older mail has none.
              </p>
            </>
          ) : null}
          {active ? (
            <button
              type="button"
              onClick={() => onChange({ ...view, hide: [], hideTags: [] })}
              className="mt-2 w-full rounded px-1 py-1 text-left text-sky-600 hover:bg-stone-100"
            >
              Show everything
            </button>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}

// Loads the next page as the bottom of the list comes near (the button below stays as a
// fallback). Fires again whenever it re-enters view, e.g. after a page appends.
export function LoadMoreSentinel({
  rootRef,
  onVisible,
}: {
  rootRef: React.RefObject<HTMLElement | null>;
  onVisible: () => void;
}) {
  const ref = useRef<HTMLDivElement>(null);
  const latest = useRef(onVisible);
  latest.current = onVisible;
  useEffect(() => {
    const target = ref.current;
    if (!target || typeof IntersectionObserver === "undefined") return;
    const observer = new IntersectionObserver(
      (entries) => {
        if (entries.some((entry) => entry.isIntersecting)) latest.current();
      },
      { root: rootRef.current, rootMargin: "0px 0px 600px 0px" },
    );
    observer.observe(target);
    return () => observer.disconnect();
  }, [rootRef]);
  return <div ref={ref} aria-hidden="true" className="h-px" />;
}

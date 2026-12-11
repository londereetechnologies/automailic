import { useEffect, useRef, useState } from "react";

import { CloseIcon, SearchIcon } from "@/components/icons";

// Plain keyword search over the open folder (the mail server's own search), distinct from
// the AI search in the toolbar. Typing applies the words after a short pause; Enter applies
// them now; Esc or the clear button empties the box and lists the whole folder again.
const DEBOUNCE_MS = 350;

export function MailListSearch({
  value,
  folderName,
  onSearch,
}: {
  // The search applied to the list now ("" for none). The box follows it when it changes
  // from outside (opening another folder clears it).
  value: string;
  folderName: string;
  onSearch: (query: string) => void;
}) {
  const [draft, setDraft] = useState(value);
  const timer = useRef<number | null>(null);
  const applied = useRef(value);

  // Only a change made elsewhere resets the box: the echo of our own search must not
  // overwrite what the user has typed since.
  useEffect(() => {
    if (value === applied.current) return;
    applied.current = value;
    cancel();
    setDraft(value);
  }, [value]);

  useEffect(() => () => cancel(), []);

  function cancel() {
    if (timer.current !== null) window.clearTimeout(timer.current);
    timer.current = null;
  }

  function apply(text: string) {
    cancel();
    const query = text.trim();
    if (query === applied.current) return;
    applied.current = query;
    onSearch(query);
  }

  function change(text: string) {
    setDraft(text);
    cancel();
    timer.current = window.setTimeout(() => apply(text), DEBOUNCE_MS);
  }

  function clear() {
    setDraft("");
    apply("");
  }

  return (
    <div className="relative" role="search">
      <SearchIcon className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-stone-400" />
      <input
        type="text"
        value={draft}
        onChange={(e) => change(e.target.value)}
        onKeyDown={(e) => {
          if (e.key === "Enter") {
            e.preventDefault();
            apply(draft);
          } else if (e.key === "Escape") {
            e.preventDefault();
            if (draft) clear();
            else e.currentTarget.blur();
          }
        }}
        placeholder={`Find in ${folderName} by keyword`}
        aria-label={`Keyword search in ${folderName}`}
        title="Matches words in the sender, subject and body. Esc clears."
        className="w-full rounded-md border border-stone-200 bg-stone-50 py-1.5 pl-8 pr-8 text-xs text-stone-800 outline-none placeholder:text-stone-400 focus:border-[var(--ac-accent)] focus:bg-white"
      />
      {draft ? (
        <button
          type="button"
          onClick={clear}
          aria-label="Clear keyword search"
          className="absolute right-1.5 top-1/2 -translate-y-1/2 rounded p-1 text-stone-400 hover:bg-stone-200 hover:text-stone-600"
        >
          <CloseIcon className="h-3 w-3" />
        </button>
      ) : null}
    </div>
  );
}

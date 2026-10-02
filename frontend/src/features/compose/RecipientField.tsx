import { useEffect, useRef, useState } from "react";

import { apiRequest } from "@/lib/api";


interface Contact {
  email: string;
  name?: string | null;
}


// A recipients field: existing addresses as removable chips + a typing input with
// contacts autocomplete (T05.B1 `/api/contacts/autocomplete`). Enter/comma/semicolon
// commit the typed address; Backspace on an empty input removes the last chip.
export function RecipientField({
  label,
  value,
  onChange,
  mailboxId,
  tenantId,
  autoFocus,
}: {
  label: string;
  value: string[];
  onChange: (next: string[]) => void;
  mailboxId?: string;
  tenantId: string;
  autoFocus?: boolean;
}) {
  const [draft, setDraft] = useState("");
  const [suggestions, setSuggestions] = useState<Contact[]>([]);
  const [open, setOpen] = useState(false);
  const [active, setActive] = useState(0);
  const debounceRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  useEffect(() => {
    if (!mailboxId || draft.trim().length < 1) {
      setSuggestions([]);
      setOpen(false);
      return;
    }
    if (debounceRef.current) clearTimeout(debounceRef.current);
    debounceRef.current = setTimeout(async () => {
      try {
        const res = await apiRequest<{ contacts: Contact[] }>(
          `/api/contacts/autocomplete?mailbox_id=${encodeURIComponent(mailboxId)}&q=${encodeURIComponent(draft.trim())}`,
          { tenantId },
        );
        const items = (res.contacts || []).filter((c) => c.email && !value.includes(c.email));
        setSuggestions(items);
        setOpen(items.length > 0);
        setActive(0);
      } catch {
        setSuggestions([]);
        setOpen(false);
      }
    }, 180);
    return () => {
      if (debounceRef.current) clearTimeout(debounceRef.current);
    };
  }, [draft, mailboxId, tenantId, value]);

  function addEmail(email: string) {
    const e = email.trim().replace(/[,;]+$/, "").trim();
    if (e && !value.includes(e)) onChange([...value, e]);
    setDraft("");
    setSuggestions([]);
    setOpen(false);
  }

  function removeEmail(email: string) {
    onChange(value.filter((v) => v !== email));
  }

  function onKeyDown(e: React.KeyboardEvent<HTMLInputElement>) {
    if (open && suggestions.length) {
      if (e.key === "ArrowDown") {
        e.preventDefault();
        setActive((a) => (a + 1) % suggestions.length);
        return;
      }
      if (e.key === "ArrowUp") {
        e.preventDefault();
        setActive((a) => (a - 1 + suggestions.length) % suggestions.length);
        return;
      }
      if (e.key === "Enter" || e.key === "Tab") {
        e.preventDefault();
        addEmail(suggestions[active].email);
        return;
      }
    }
    if ((e.key === "Enter" || e.key === "," || e.key === ";") && draft.trim()) {
      e.preventDefault();
      addEmail(draft);
      return;
    }
    if (e.key === "Backspace" && !draft && value.length) {
      removeEmail(value[value.length - 1]);
    }
  }

  return (
    <div className="relative flex items-start gap-2 border-b border-stone-100 px-3 py-2">
      <span className="w-12 shrink-0 pt-1 text-xs text-stone-500">{label}</span>
      <div className="flex min-w-0 flex-1 flex-wrap items-center gap-1.5">
        {value.map((email) => (
          <span
            key={email}
            className="inline-flex items-center gap-1 rounded-full bg-stone-100 px-2 py-0.5 text-xs text-stone-700"
          >
            {email}
            <button
              type="button"
              onClick={() => removeEmail(email)}
              aria-label={`Remove ${email}`}
              className="text-stone-400 hover:text-stone-600"
            >
              ×
            </button>
          </span>
        ))}
        <input
          className="min-w-[10ch] flex-1 bg-transparent py-0.5 text-sm text-stone-800 outline-none placeholder:text-stone-400"
          value={draft}
          autoFocus={autoFocus}
          onChange={(e) => setDraft(e.target.value)}
          onKeyDown={onKeyDown}
          onBlur={() => {
            if (draft.trim()) addEmail(draft);
            setTimeout(() => setOpen(false), 120);
          }}
          placeholder={value.length ? "" : "name@example.com"}
          autoComplete="off"
        />
      </div>
      {open && suggestions.length ? (
        <ul className="absolute left-14 top-full z-10 mt-1 max-h-56 w-[min(360px,calc(100%-3.5rem))] overflow-y-auto rounded-lg border border-stone-200 bg-white py-1 shadow-lg">
          {suggestions.map((c, i) => (
            <li key={c.email}>
              <button
                type="button"
                onMouseDown={(e) => {
                  e.preventDefault();
                  addEmail(c.email);
                }}
                className={`flex w-full flex-col items-start px-3 py-1.5 text-left text-sm hover:bg-stone-50 ${
                  i === active ? "bg-stone-50" : ""
                }`}
              >
                {c.name ? <span className="text-stone-800">{c.name}</span> : null}
                <span className={c.name ? "text-xs text-stone-400" : "text-stone-700"}>{c.email}</span>
              </button>
            </li>
          ))}
        </ul>
      ) : null}
    </div>
  );
}

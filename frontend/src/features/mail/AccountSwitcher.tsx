import type { MailboxSummary } from "@/lib/types";


// T07.C3 — the active-account selector at the top of the sidebar. With a single
// connected mailbox it's a static label; with several it becomes a picker that scopes
// the inbox / folders / compose to the chosen account. Hidden when none are connected.
export function AccountSwitcher({
  mailboxes,
  selectedId,
  onSelect,
}: {
  mailboxes: MailboxSummary[];
  selectedId: string | null;
  onSelect: (mailboxId: string) => void;
}) {
  if (!mailboxes.length) return null;
  const active = mailboxes.find((m) => m.mailbox_id === selectedId) ?? mailboxes[0];

  if (mailboxes.length === 1) {
    return (
      <div className="truncate px-3 pb-1 text-xs text-stone-500" title={active.address}>
        {active.address}
      </div>
    );
  }

  return (
    <label className="block px-2 pb-1">
      <span className="sr-only">Active account</span>
      <select
        value={active.mailbox_id}
        onChange={(e) => onSelect(e.target.value)}
        className="w-full truncate rounded-md border border-stone-300 bg-white px-2 py-1 text-xs text-stone-700 outline-none focus:border-[var(--ac-accent)]"
      >
        {mailboxes.map((m) => (
          <option key={m.mailbox_id} value={m.mailbox_id}>
            {m.address}
          </option>
        ))}
      </select>
    </label>
  );
}

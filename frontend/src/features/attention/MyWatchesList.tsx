import { useEffect, useState } from "react";
import { EyeIcon } from "@/components/icons";

import {
  createWatch,
  deleteWatch,
  listWatches,
  type Watch,
  type WatchCreate,
} from "@/features/attention/watches";

function summarize(watch: Watch): string {
  const m = watch.match;
  const who = (m.sender_domain as string) || (m.sender as string) || "anyone";
  const about = m.subject ? ` · ${m.subject as string}` : "";
  return `${who}${about}`;
}

// "My Watches" — the managed list of self-volunteered watches. Anything authored here (or in
// chat) shows up as an editable chrome object, so the user never needs chat syntax to undo a
// watch (docs/alerts-and-visibility.md §7). Minimal create form: who + about + how loud.
export function MyWatchesList({ tenantId }: { tenantId: string }) {
  const [watches, setWatches] = useState<Watch[]>([]);
  const [adding, setAdding] = useState(false);
  const [who, setWho] = useState("");
  const [about, setAbout] = useState("");
  const [mode, setMode] = useState<"once" | "every">("once");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const reload = () => {
    if (!tenantId) return;
    listWatches(tenantId)
      .then(setWatches)
      .catch(() => setWatches([]));
  };

  useEffect(reload, [tenantId]);

  const submit = async () => {
    const target = who.trim();
    if (!target) return;
    setBusy(true);
    setError(null);
    try {
      const body: WatchCreate = { mode };
      // A bare token with a dot is treated as a domain; otherwise a sender address fragment.
      if (target.includes("@")) body.sender = target;
      else body.sender_domain = target;
      if (about.trim()) body.about = about.trim();
      await createWatch(tenantId, body);
      setWho("");
      setAbout("");
      setMode("once");
      setAdding(false);
      reload();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Couldn't create watch");
    } finally {
      setBusy(false);
    }
  };

  const remove = async (id: string) => {
    await deleteWatch(tenantId, id).catch(() => undefined);
    reload();
  };

  return (
    <section className="flex flex-col gap-2 rounded-lg border border-stone-200 bg-stone-50 p-3">
      <div className="flex items-center justify-between">
        <h3 className="ac-section-title flex items-center gap-1.5">
          <EyeIcon width={14} height={14} /> My Watches
          <span className="text-muted">· {watches.length}</span>
        </h3>
        <button
          type="button"
          className="text-xs font-medium text-accent hover:underline"
          onClick={() => setAdding((v) => !v)}
        >
          {adding ? "Cancel" : "+ New watch"}
        </button>
      </div>

      {adding ? (
        <div className="flex flex-col gap-2 rounded-xl bg-stone-50 p-2">
          <input
            className="ac-input text-sm"
            placeholder="Who? (acme.com or sales@acme.com)"
            value={who}
            onChange={(e) => setWho(e.target.value)}
          />
          <input
            className="ac-input text-sm"
            placeholder="About? (optional — e.g. renewal)"
            value={about}
            onChange={(e) => setAbout(e.target.value)}
          />
          <div className="flex items-center gap-2 text-xs">
            <label className="flex items-center gap-1 text-muted">
              <input
                type="radio"
                checked={mode === "once"}
                onChange={() => setMode("once")}
              />
              Let me know once
            </label>
            <label className="flex items-center gap-1 text-muted">
              <input
                type="radio"
                checked={mode === "every"}
                onChange={() => setMode("every")}
              />
              Every message
            </label>
            <button
              type="button"
              className="ml-auto rounded-full bg-accent px-3 py-1 text-xs font-semibold text-on-accent disabled:opacity-50"
              disabled={busy || !who.trim()}
              onClick={() => void submit()}
            >
              Watch
            </button>
          </div>
          {error ? <p className="text-xs text-red-500">{error}</p> : null}
        </div>
      ) : null}

      {watches.length === 0 ? (
        <p className="px-1 text-xs text-muted">No active watches.</p>
      ) : (
        <ul className="flex flex-col gap-1">
          {watches.map((w) => (
            <li
              key={w.id}
              className="flex items-center justify-between rounded-lg px-2 py-1.5 text-sm hover:bg-stone-50"
            >
              <span className="min-w-0 truncate">
                <span className="font-medium text-ink">{summarize(w)}</span>
                <span className="ml-2 text-xs text-muted">
                  {w.mode === "every" ? "every message" : "once"}
                  {w.expires_at ? " · expires" : ""}
                </span>
              </span>
              <button
                type="button"
                className="shrink-0 text-xs text-muted hover:text-red-500"
                onClick={() => void remove(w.id)}
                aria-label="Remove watch"
              >
                Remove
              </button>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

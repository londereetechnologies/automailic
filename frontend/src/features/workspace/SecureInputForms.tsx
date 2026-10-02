import { SecureLockIcon } from "@/components/icons";
import type { SecureInputRequest } from "@/lib/types";

// The secure-input prompts that float above the composer: bundles (several fields
// collected together, e.g. a Graph app's tenant/client/secret) and singles (one
// field, e.g. a mailbox password). Values are entered directly and never pass
// through the conversation. Presentational — the parent owns the value map and
// submit handlers.
export function SecureInputForms({
  bundles,
  singles,
  values,
  onChange,
  submitting,
  onSubmitBundle,
  onSubmitSingle,
}: {
  bundles: [string, SecureInputRequest[]][];
  singles: SecureInputRequest[];
  values: Record<string, string>;
  onChange: (requestId: string, value: string) => void;
  // The bundle key / request id currently being submitted, or null.
  submitting: string | null;
  onSubmitBundle: (bundleKey: string, requests: SecureInputRequest[]) => void;
  onSubmitSingle: (req: SecureInputRequest) => void;
}) {
  return (
    <>
      {bundles.map(([bundleKey, requests]) => (
        <form
          key={bundleKey}
          onSubmit={(e) => {
            e.preventDefault();
            onSubmitBundle(bundleKey, requests);
          }}
          className="pointer-events-auto w-full max-w-[75ch] rounded-2xl border border-stone-300 bg-white p-3 shadow-md"
        >
          <div className="flex items-center gap-1.5">
            <SecureLockIcon className="text-stone-500" />
            <p className="text-sm font-semibold text-stone-800">Secure input requested</p>
          </div>
          <p className="mt-0.5 text-xs text-stone-500">
            Enter the values below. They're sent directly and never pass through the conversation.
          </p>
          <div className="mt-2 flex flex-col gap-2">
            {requests.map((req) => (
              <label key={req.request_id} className="flex flex-col gap-1">
                <span className="text-xs font-medium text-stone-600">
                  {req.description || req.field_name || req.name || "Secret"}
                </span>
                <input
                  type="password"
                  autoComplete="off"
                  value={values[req.request_id] || ""}
                  onChange={(e) => onChange(req.request_id, e.target.value)}
                  placeholder={req.field_name || "Enter value…"}
                  className="min-w-0 rounded-lg border border-stone-300 px-3 py-2 text-sm outline-none focus:border-[var(--ac-accent)]"
                />
              </label>
            ))}
            <button
              type="submit"
              disabled={
                submitting === bundleKey || !requests.some((req) => (values[req.request_id] || "").trim())
              }
              className="self-end rounded-lg px-3 py-2 text-sm font-semibold disabled:cursor-default disabled:opacity-50"
              style={{ background: "var(--ac-accent)", color: "var(--ac-accent-contrast)" }}
            >
              {submitting === bundleKey ? "Submitting…" : "Submit"}
            </button>
          </div>
        </form>
      ))}
      {singles.map((req) => (
        <form
          key={req.request_id}
          onSubmit={(e) => {
            e.preventDefault();
            onSubmitSingle(req);
          }}
          className="pointer-events-auto w-full max-w-[75ch] rounded-2xl border border-stone-300 bg-white p-3 shadow-md"
        >
          <div className="flex items-center gap-1.5">
            <SecureLockIcon className="text-stone-500" />
            <p className="text-sm font-semibold text-stone-800">Secure input requested</p>
          </div>
          <p className="mt-0.5 text-xs text-stone-500">
            {req.description || req.field_name || req.name || "Enter the requested secret."} It's sent directly and
            never passes through the conversation.
          </p>
          <div className="mt-2 flex gap-2">
            <input
              type="password"
              autoComplete="off"
              value={values[req.request_id] || ""}
              onChange={(e) => onChange(req.request_id, e.target.value)}
              placeholder="Enter value…"
              className="min-w-0 flex-1 rounded-lg border border-stone-300 px-3 py-2 text-sm outline-none focus:border-[var(--ac-accent)]"
            />
            <button
              type="submit"
              disabled={!(values[req.request_id] || "").trim() || submitting === req.request_id}
              className="shrink-0 rounded-lg px-3 py-2 text-sm font-semibold disabled:cursor-default disabled:opacity-50"
              style={{ background: "var(--ac-accent)", color: "var(--ac-accent-contrast)" }}
            >
              {submitting === req.request_id ? "Submitting…" : "Submit"}
            </button>
          </div>
        </form>
      ))}
    </>
  );
}

import type { CSSProperties } from "react";
import { TrustComputerBanner } from "@/features/setup/TrustComputerBanner";

// First-run model-provider connection screen, shown until the agent runtime reports
// ready. Self-contained presentation: the parent owns the form state (saveProvider
// also redeems the API key via secure-input requests) and passes it down.

export interface ProviderFormState {
  base_url: string;
  model: string;
  api_key: string;
}

const MODEL_DEFAULTS: Record<string, string> = {
  "openai.com": "gpt-5.4-mini",
  "anthropic.com": "claude-sonnet-5",
};

// Guess a sensible default model from the base URL's host (e.g. an OpenAI URL → a
// GPT default), so the field is pre-filled the moment the URL is recognized.
export function inferModel(baseUrl: string): string | null {
  const lower = baseUrl.toLowerCase();
  for (const [host, model] of Object.entries(MODEL_DEFAULTS)) {
    if (lower.includes(host)) return model;
  }
  return null;
}

export function ProviderSetupScreen({
  appName,
  brandingVars,
  form,
  onFormChange,
  saving,
  error,
  onSubmit,
}: {
  appName: string;
  brandingVars: CSSProperties;
  form: ProviderFormState;
  onFormChange: (next: ProviderFormState) => void;
  saving: boolean;
  error: string | null;
  onSubmit: () => void;
}) {
  return (
    <main style={brandingVars} className="ac-shell">
      <TrustComputerBanner />
      <div className="mx-auto max-w-xl py-16">
        <div className="rounded-2xl border border-stone-200 bg-white p-6 shadow-sm">
          <h1 className="text-2xl font-semibold text-stone-900">Welcome to {appName}</h1>
          <p className="mt-1 text-sm text-stone-500">
            Connect a model provider to get started. You can change this later.
          </p>

          <div className="mt-6 grid gap-4">
            <label className="grid gap-1.5 text-sm">
              <span className="font-medium text-stone-700">API Base URL</span>
              <input
                className="rounded-lg border border-stone-300 px-3 py-2 text-sm outline-none focus:border-[var(--ac-accent)]"
                type="url"
                value={form.base_url}
                onChange={(e) => {
                  const url = e.target.value;
                  const inferred = inferModel(url);
                  onFormChange({ ...form, base_url: url, model: inferred || form.model });
                }}
                placeholder="https://api.openai.com/v1"
              />
            </label>

            <label className="grid gap-1.5 text-sm">
              <span className="font-medium text-stone-700">Model</span>
              <input
                className="rounded-lg border border-stone-300 px-3 py-2 text-sm outline-none focus:border-[var(--ac-accent)]"
                type="text"
                value={form.model}
                onChange={(e) => onFormChange({ ...form, model: e.target.value })}
                placeholder="gpt-5.4-mini"
              />
            </label>

            <label className="grid gap-1.5 text-sm">
              <span className="font-medium text-stone-700">API Key</span>
              <input
                className="rounded-lg border border-stone-300 px-3 py-2 text-sm outline-none focus:border-[var(--ac-accent)]"
                type="password"
                value={form.api_key}
                onChange={(e) => onFormChange({ ...form, api_key: e.target.value })}
                placeholder="sk-…"
              />
            </label>

            {error ? <p className="text-sm text-red-600">{error}</p> : null}

            <button
              type="button"
              onClick={onSubmit}
              disabled={saving}
              className="rounded-lg px-4 py-2.5 font-semibold disabled:opacity-50"
              style={{ background: "var(--ac-accent)", color: "var(--ac-accent-contrast)" }}
            >
              {saving ? "Connecting…" : "Connect"}
            </button>
          </div>
        </div>
      </div>
    </main>
  );
}

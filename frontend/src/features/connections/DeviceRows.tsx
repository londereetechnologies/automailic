import { useCallback, useEffect, useState, type SVGProps } from "react";

import { apiRequest } from "@/lib/api";
import { cn } from "@/lib/cn";

import { actionErrorCopy, relativeTime } from "./copy";

// Remembered devices (docs/hosted-deploy-plan.md §4.4): the phones, desktop apps and browsers
// that stay signed in for this person. Shown in the Connections screen's "Devices and apps"
// list next to the Claude Code apps, so one list answers "what can reach my mail?".
// Rename and Sign out need the person's own session; an app token is refused server-side.

export interface DeviceRow {
  id: string;
  name: string;
  platform: "pwa" | "desktop" | "browser";
  created_at: string;
  last_seen_at: string | null;
  current: boolean;
}

const PLATFORM_LABEL: Record<DeviceRow["platform"], string> = {
  pwa: "Phone app",
  desktop: "Desktop app",
  browser: "Browser",
};

const SECONDARY =
  "rounded-md border border-line px-2.5 py-1 text-xs font-medium text-stone-700 hover:bg-stone-100 disabled:cursor-default disabled:opacity-50";

// GET /api/auth/devices. A server without device sessions (404), or a local, sign-in-free
// workspace (401), has none to show: the list just stays empty.
export function useDevices(tenantId: string): {
  devices: DeviceRow[];
  reload: () => void;
  drop: (id: string) => void;
  put: (id: string, name: string) => void;
} {
  const [devices, setDevices] = useState<DeviceRow[]>([]);
  const [nonce, setNonce] = useState(0);
  const reload = useCallback(() => setNonce((n) => n + 1), []);
  useEffect(() => {
    const controller = new AbortController();
    apiRequest<{ devices?: DeviceRow[] }>("/api/auth/devices", { tenantId: tenantId || undefined, signal: controller.signal })
      // This device first, then the most recently used.
      .then((res) => setDevices([...(res.devices ?? [])].sort((a, b) => Number(b.current) - Number(a.current))))
      .catch(() => {
        if (!controller.signal.aborted) setDevices([]);
      });
    return () => controller.abort();
  }, [tenantId, nonce]);
  const drop = useCallback((id: string) => setDevices((rows) => rows.filter((row) => row.id !== id)), []);
  const put = useCallback(
    (id: string, name: string) => setDevices((rows) => rows.map((row) => (row.id === id ? { ...row, name } : row))),
    [],
  );
  return { devices, reload, drop, put };
}

function Glyph({ platform, ...props }: { platform: DeviceRow["platform"] } & SVGProps<SVGSVGElement>) {
  const common = {
    width: 14,
    height: 14,
    viewBox: "0 0 24 24",
    fill: "none",
    stroke: "currentColor",
    strokeWidth: 2,
    strokeLinecap: "round" as const,
    strokeLinejoin: "round" as const,
    "aria-hidden": true,
    ...props,
  };
  if (platform === "pwa") {
    return (
      <svg {...common}>
        <rect x="7" y="2" width="10" height="20" rx="2" />
        <path d="M11 18h2" />
      </svg>
    );
  }
  if (platform === "desktop") {
    return (
      <svg {...common}>
        <rect x="3" y="4" width="18" height="12" rx="2" />
        <path d="M8 20h8M12 16v4" />
      </svg>
    );
  }
  return (
    <svg {...common}>
      <circle cx="12" cy="12" r="9" />
      <path d="M3 12h18M12 3a14 14 0 0 1 0 18M12 3a14 14 0 0 0 0 18" />
    </svg>
  );
}

export function DeviceRowItem({
  row,
  tenantId,
  onRevoked,
  onRenamed,
}: {
  row: DeviceRow;
  tenantId: string;
  onRevoked: (id: string) => void;
  onRenamed: (id: string, name: string) => void;
}) {
  const [mode, setMode] = useState<"idle" | "rename" | "confirm">("idle");
  const [draft, setDraft] = useState(row.name);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const seen = relativeTime(row.last_seen_at);
  const path = `/api/auth/devices/${encodeURIComponent(row.id)}`;

  async function rename() {
    const name = draft.trim();
    if (!name || name === row.name) {
      setMode("idle");
      return;
    }
    setBusy(true);
    setError(null);
    try {
      const res = await apiRequest<{ device: { name: string } }>(path, {
        method: "PATCH",
        tenantId: tenantId || undefined,
        body: { name },
      });
      onRenamed(row.id, res.device.name);
      setMode("idle");
    } catch (err) {
      setError(actionErrorCopy(err, "Couldn't rename it"));
    } finally {
      setBusy(false);
    }
  }

  async function revoke() {
    setBusy(true);
    setError(null);
    try {
      await apiRequest(`${path}/revoke`, { method: "POST", tenantId: tenantId || undefined });
      if (row.current) {
        // This device just signed itself out: back to the sign-in screen.
        window.location.reload();
        return;
      }
      onRevoked(row.id);
    } catch (err) {
      setError(actionErrorCopy(err, "Couldn't sign it out"));
      setBusy(false);
    }
  }

  return (
    <li className="list-none rounded-lg border border-line bg-surface px-4 py-3" data-device={row.id}>
      <div className="flex flex-wrap items-start gap-x-3 gap-y-2">
        <span className="mt-[2px] shrink-0 text-stone-500">
          <Glyph platform={row.platform} />
        </span>
        <div className="min-w-0 flex-1">
          {mode === "rename" ? (
            <form
              className="flex flex-wrap items-center gap-2"
              onSubmit={(event) => {
                event.preventDefault();
                void rename();
              }}
            >
              <input
                value={draft}
                onChange={(event) => setDraft(event.target.value)}
                maxLength={80}
                autoFocus
                aria-label="Device name"
                className="min-w-0 flex-1 rounded-md border border-line bg-surface px-2 py-1 text-sm text-ink"
              />
              <button type="submit" className={SECONDARY} disabled={busy}>
                {busy ? "Saving…" : "Save"}
              </button>
              <button
                type="button"
                className={SECONDARY}
                disabled={busy}
                onClick={() => {
                  setDraft(row.name);
                  setMode("idle");
                }}
              >
                Cancel
              </button>
            </form>
          ) : (
            <p className="flex flex-wrap items-baseline gap-x-2 text-sm">
              <span className="break-words font-semibold text-ink">{row.name}</span>
              {row.current ? <span className="text-xs font-medium text-emerald-600">This device</span> : null}
            </p>
          )}
          <p className="mt-0.5 flex flex-wrap items-center gap-x-1.5 text-xs text-muted">
            {[
              PLATFORM_LABEL[row.platform],
              row.current ? "Active now" : seen ? `Last active ${seen}` : "Not used yet",
              `Signed in ${relativeTime(row.created_at) ?? "recently"}`,
            ].map((part, index) => (
              <span key={index} className="inline-flex items-center gap-1.5">
                {index > 0 ? <span aria-hidden="true">·</span> : null}
                {part}
              </span>
            ))}
          </p>
        </div>
        {mode === "idle" ? (
          <span className="flex w-full items-center justify-end gap-2 sm:w-auto">
            <button type="button" className={SECONDARY} onClick={() => setMode("rename")}>
              Rename
            </button>
            <button type="button" className={SECONDARY} onClick={() => setMode("confirm")}>
              Sign out
            </button>
          </span>
        ) : null}
      </div>
      {error ? (
        <p className="mt-2 pl-[26px] text-xs text-red-600" role="alert">
          {error}
        </p>
      ) : null}
      {mode === "confirm" ? (
        <div
          role="alertdialog"
          aria-label={`Sign out ${row.name}?`}
          className="mt-3 rounded-lg border border-red-200 bg-red-50 px-3 py-2.5"
        >
          <p className="text-sm font-medium text-ink">Sign out {row.name}?</p>
          <p className="mt-0.5 text-xs text-muted">
            {row.current
              ? "This device signs out now and has to sign in again to reach your mail."
              : "It stops reaching your mail right away. Signing in on it again adds it back."}
          </p>
          <div className="mt-2 flex gap-2">
            <button
              type="button"
              onClick={() => void revoke()}
              disabled={busy}
              className={cn(
                "rounded-md border border-red-300 bg-red-100 px-2.5 py-1 text-xs font-semibold text-red-600 hover:bg-red-200 disabled:opacity-60",
              )}
            >
              {busy ? "Signing out…" : "Sign out"}
            </button>
            <button type="button" className={SECONDARY} disabled={busy} onClick={() => setMode("idle")}>
              Cancel
            </button>
          </div>
        </div>
      ) : null}
    </li>
  );
}

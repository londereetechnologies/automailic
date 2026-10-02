import { useRef, useState } from "react";

import { apiRequest } from "@/lib/api";

// The agentic file-drop widget (T03.E5). Renders in the timeline against a
// `config.file_drop_requested` event: the agent called `backup.import`, and this is where the
// user drops / browses / pastes the backup file. On upload the import runs server-side and the
// agent is woken with the result — the timeline updates via the realtime stream, and a
// `config.file_drop_fulfilled` event flips this widget's `status` to fulfilled/failed.
export interface FileDropWidgetProps {
  tenantId?: string;
  requestId: string;
  prompt: string;
  accept?: string;
  status: "awaiting" | "fulfilled" | "failed";
  filename?: string;
  summary?: string;
}

function fileToBase64(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      const result = String(reader.result ?? "");
      const comma = result.indexOf(",");
      resolve(comma >= 0 ? result.slice(comma + 1) : result);
    };
    reader.onerror = () => reject(reader.error);
    reader.readAsDataURL(file);
  });
}

export function FileDropWidget({
  tenantId,
  requestId,
  prompt,
  accept,
  status,
  filename,
  summary,
}: FileDropWidgetProps) {
  const [file, setFile] = useState<File | null>(null);
  const [passphrase, setPassphrase] = useState("");
  const [dragOver, setDragOver] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const inputRef = useRef<HTMLInputElement>(null);

  // Once fulfilled or failed, the drop surface is replaced by a compact result line.
  if (status !== "awaiting") {
    const ok = status === "fulfilled";
    return (
      <div
        className="rounded-xl border px-3 py-2 text-xs"
        style={{ borderColor: ok ? "var(--ac-border)" : "#fca5a5" }}
      >
        <span className={ok ? "text-stone-600" : "text-red-600"}>
          {ok ? "Imported" : "Import failed"}
          {filename ? ` — ${filename}` : ""}
        </span>
        {summary ? <p className="mt-0.5 text-stone-500">{summary}</p> : null}
      </div>
    );
  }

  function pick(selected: File | null) {
    setFile(selected);
    setError(null);
  }

  async function submit() {
    if (!file || busy) return;
    setBusy(true);
    setError(null);
    try {
      const file_base64 = await fileToBase64(file);
      await apiRequest("/api/backups/import", {
        method: "POST",
        tenantId,
        body: { request_id: requestId, file_base64, passphrase, filename: file.name },
      });
      // Success: the server wakes the agent and emits file_drop_fulfilled; the stream
      // re-renders this widget into its result state. Nothing else to do here.
    } catch (err) {
      setError(err instanceof Error ? err.message : "Import failed. Check the passphrase and try again.");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="rounded-xl border" style={{ borderColor: "var(--ac-border)" }}>
      <div
        onDragOver={(e) => {
          e.preventDefault();
          setDragOver(true);
        }}
        onDragLeave={() => setDragOver(false)}
        onDrop={(e) => {
          e.preventDefault();
          setDragOver(false);
          pick(e.dataTransfer.files?.[0] ?? null);
        }}
        onPaste={(e) => {
          const pasted = e.clipboardData?.files?.[0];
          if (pasted) pick(pasted);
        }}
        className="flex flex-col items-center justify-center gap-2 rounded-t-xl px-4 py-6 text-center text-xs transition-colors"
        style={{ background: dragOver ? "var(--ac-hover)" : "transparent" }}
      >
        <p className="text-stone-600">{prompt}</p>
        {file ? (
          <p className="font-medium text-stone-700">{file.name}</p>
        ) : (
          <p className="text-stone-400">Drag &amp; drop, paste, or browse{accept ? ` (${accept})` : ""}</p>
        )}
        <input
          ref={inputRef}
          type="file"
          accept={accept}
          className="hidden"
          onChange={(e) => pick(e.target.files?.[0] ?? null)}
        />
        <button
          type="button"
          onClick={() => inputRef.current?.click()}
          className="rounded-md border px-3 py-1 font-medium text-stone-600 hover:bg-stone-50"
          style={{ borderColor: "var(--ac-border)" }}
        >
          Browse…
        </button>
      </div>

      <div className="flex flex-col gap-2 border-t px-3 py-2" style={{ borderColor: "var(--ac-border)" }}>
        <input
          type="password"
          value={passphrase}
          onChange={(e) => setPassphrase(e.target.value)}
          placeholder="Backup passphrase"
          className="rounded-md border px-2 py-1 text-xs"
          style={{ borderColor: "var(--ac-border)" }}
        />
        {error ? <p className="text-[11px] text-red-600">{error}</p> : null}
        <button
          type="button"
          disabled={!file || busy}
          onClick={() => void submit()}
          className="self-end rounded-md px-3 py-1 text-xs font-semibold text-on-accent disabled:opacity-50"
          style={{ background: "var(--ac-accent, #0f766e)" }}
        >
          {busy ? "Importing…" : "Import"}
        </button>
      </div>
    </div>
  );
}

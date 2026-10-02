import { useCallback, useEffect, useRef, useState } from "react";

import {
  getProgram,
  listPrograms,
  putProgram,
  type ProgramDocument,
  type ProgramPutResult,
  type ProgramScope,
  type ProgramStep,
} from "@/features/automation/program";
import { SetupCompletionBanner } from "@/features/automation/SetupCompletionBanner";

function describeWhen(when: Record<string, unknown>): string {
  const parts: string[] = [];
  for (const [key, value] of Object.entries(when)) {
    if (value == null || (Array.isArray(value) && value.length === 0) || value === "") continue;
    const shown = Array.isArray(value)
      ? value.join(", ")
      : typeof value === "object"
        ? JSON.stringify(value)
        : String(value);
    parts.push(`${key.replace(/_/g, " ")} is ${shown}`);
  }
  return parts.length ? parts.join(" and ") : "every message";
}

function describeAction(action: unknown): string {
  if (typeof action === "string") return action;
  if (action && typeof action === "object") {
    const [verb, value] = Object.entries(action as Record<string, unknown>)[0] ?? ["", null];
    if (verb === "classify" && value && typeof value === "object") {
      const spec = value as { name?: string; classes?: Record<string, string> };
      return `classify ${spec.name ?? ""} into ${Object.keys(spec.classes ?? {}).join(", ")}`;
    }
    if (verb === "run" && value && typeof value === "object") {
      const run = value as { tool?: string; as?: string };
      return `run ${run.tool ?? ""}${run.as ? ` as ${run.as}` : ""}`;
    }
    if (verb === "set" && value && typeof value === "object") {
      return `set ${Object.entries(value as Record<string, unknown>)
        .map(([k, v]) => `${k} = ${Array.isArray(v) ? v.join(", ") : typeof v === "object" ? JSON.stringify(v) : String(v)}`)
        .join("; ")}`;
    }
    const shown = Array.isArray(value) ? value.join(", ") : typeof value === "object" ? JSON.stringify(value) : String(value);
    return `${verb} ${shown}`;
  }
  return String(action);
}

function scopeLabel(scope: string): string {
  if (scope === "org") return "Organization";
  if (scope.startsWith("mailbox:")) return "Mailbox";
  return scope;
}

// The Automation tab: one program at a time, read top to bottom. Overview renders the
// compiled steps in execution order; Source is the document. Check compiles without
// saving; Save compiles and applies. Errors name the line and the fix.
export function ProgramEditor({ tenantId }: { tenantId: string }) {
  const [scopes, setScopes] = useState<ProgramScope[]>([]);
  const [scope, setScope] = useState<string | null>(null);
  const [doc, setDoc] = useState<ProgramDocument | null>(null);
  const [text, setText] = useState("");
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState<"check" | "save" | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [result, setResult] = useState<ProgramPutResult | null>(null);
  const savedTextRef = useRef("");
  const [view, setView] = useState<"overview" | "source">("overview");

  const load = useCallback(
    async (target: string | null) => {
      setLoading(true);
      setLoadError(null);
      setResult(null);
      try {
        const next = await getProgram(tenantId, target);
        setDoc(next);
        setScope(next.scope);
        setText(next.text);
        savedTextRef.current = next.text;
      } catch (err) {
        setLoadError(err instanceof Error ? err.message : "Could not load the automation program.");
      } finally {
        setLoading(false);
      }
    },
    [tenantId],
  );

  useEffect(() => {
    void listPrograms(tenantId)
      .then(setScopes)
      .catch(() => setScopes([]));
    void load(null);
  }, [tenantId, load]);

  const dirty = text !== savedTextRef.current;

  async function submit(dryRun: boolean) {
    setBusy(dryRun ? "check" : "save");
    setResult(null);
    try {
      let res = await putProgram(tenantId, text, { scope, dryRun });
      // A save that deletes steps must name them: confirm with the user, then resend.
      const removing = res.would_remove ?? [];
      if (!dryRun && !res.applied && removing.length > 0) {
        const list = removing.map((name) => `• ${name}`).join("\n");
        if (window.confirm(`Saving removes ${removing.length === 1 ? "this step" : "these steps"}:\n${list}\n\nRemove ${removing.length === 1 ? "it" : "them"}?`)) {
          res = await putProgram(tenantId, text, { scope, dryRun, removeSteps: removing });
        }
      }
      setResult(res);
      if (!dryRun && res.applied) {
        savedTextRef.current = text;
        const fresh = await getProgram(tenantId, scope);
        setDoc(fresh);
        setText(fresh.text);
        savedTextRef.current = fresh.text;
        void listPrograms(tenantId).then(setScopes).catch(() => undefined);
      }
    } catch (err) {
      setResult({ applied: false, errors: [err instanceof Error ? err.message : "Request failed."] });
    } finally {
      setBusy(null);
    }
  }

  if (loading && !doc) {
    return <p className="p-4 text-sm text-muted">Loading automation…</p>;
  }
  if (loadError) {
    return (
      <div className="p-4 text-sm text-red-700">
        {loadError}{" "}
        <button type="button" className="underline" onClick={() => void load(scope)}>
          Retry
        </button>
      </div>
    );
  }

  const steps = doc?.steps ?? [];
  const liveProblems = doc ? [...doc.errors] : [];

  return (
    <div className="flex min-h-0 flex-1 flex-col gap-3 p-3 md:p-4">
      <SetupCompletionBanner tenantId={tenantId} />
      <header className="flex flex-wrap items-center justify-between gap-2">
        <div className="min-w-0">
          <h2 className="text-base font-semibold text-ink">{doc?.title ?? "Automation"}</h2>
          <p className="text-xs text-muted">
            Runs top to bottom for every message that arrives. No priorities: the order you read is the order it runs.
            {doc ? ` ${doc.step_count} step${doc.step_count === 1 ? "" : "s"}.` : ""}
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          {scopes.length > 1 ? (
            <select
              aria-label="Which program"
              value={scope ?? ""}
              onChange={(event) => void load(event.target.value)}
              className="rounded-md border border-line bg-surface px-2 py-1 text-xs text-ink"
            >
              {scopes.map((entry) => (
                <option key={entry.scope} value={entry.scope}>
                  {scopeLabel(entry.scope)} · {entry.title} ({entry.step_count})
                </option>
              ))}
            </select>
          ) : null}
          <div className="inline-flex rounded-md border border-line p-0.5 text-xs">
            {(["overview", "source"] as const).map((v) => (
              <button
                key={v}
                type="button"
                onClick={() => setView(v)}
                className={`rounded px-2 py-1 font-medium ${view === v ? "bg-surface text-ink" : "text-muted hover:text-ink"}`}
              >
                {v === "overview" ? "Overview" : "Edit source"}
              </button>
            ))}
          </div>
          <button
            type="button"
            onClick={() => {
              setText(savedTextRef.current);
              setResult(null);
            }}
            disabled={!dirty || busy !== null}
            className="rounded-lg border border-line bg-surface px-3 py-1.5 text-sm text-muted hover:text-ink disabled:opacity-40"
          >
            Revert
          </button>
          <button
            type="button"
            onClick={() => void submit(true)}
            disabled={busy !== null}
            className="rounded-lg border border-line bg-surface px-3 py-1.5 text-sm text-ink disabled:opacity-40"
          >
            {busy === "check" ? "Compiling…" : "Check"}
          </button>
          <button
            type="button"
            onClick={() => void submit(false)}
            disabled={!dirty || busy !== null}
            className="rounded-lg bg-accent px-3 py-1.5 text-sm font-medium text-on-accent disabled:opacity-40"
          >
            {busy === "save" ? "Saving…" : "Save"}
          </button>
        </div>
      </header>

      {result ? <ResultPanel result={result} /> : null}
      {!result && liveProblems.length > 0 ? (
        <div className="rounded-xl border border-red-200 bg-red-50 px-3 py-2 text-sm text-red-800">
          <p className="font-medium">The saved program does not compile:</p>
          <ul className="mt-1 list-disc pl-5">
            {liveProblems.map((e) => (
              <li key={e}>{e}</li>
            ))}
          </ul>
        </div>
      ) : null}
      {!result && doc && doc.warnings.length > 0 ? (
        <ul className="rounded-xl border border-line bg-surface px-3 py-2 text-sm text-muted">
          {doc.warnings.map((w) => (
            <li key={w}>{w}</li>
          ))}
        </ul>
      ) : null}

      {view === "overview" && doc?.runs_after && doc.runs_after.length > 0 ? (
        <details className="rounded-lg border border-line bg-surface px-4 py-2 text-xs text-muted">
          <summary className="cursor-pointer">
            Before this program, the organization program runs ({doc.runs_after.length} step
            {doc.runs_after.length === 1 ? "" : "s"})
          </summary>
          <ol className="mt-1 list-none space-y-0.5 font-mono">
            {doc.runs_after.map((line) => (
              <li key={line}>{line}</li>
            ))}
          </ol>
        </details>
      ) : null}

      {view === "overview" ? (
        <ol className="flex min-h-0 flex-1 flex-col gap-2 overflow-y-auto">
          {steps.length === 0 ? (
            <li className="rounded-lg border border-line bg-surface px-4 py-6 text-center text-sm text-muted">
              No steps yet. Tell the agent what you want automated, or switch to Edit source.
            </li>
          ) : (
            steps.map((step, index) => <StepRow key={step.id} step={step} index={index} />)
          )}
        </ol>
      ) : null}

      <textarea
        value={text}
        onChange={(event) => setText(event.target.value)}
        spellCheck={false}
        aria-label="Automation program"
        className={`min-h-[50vh] flex-1 resize-none rounded-xl border border-line bg-surface p-3 font-mono text-[13px] leading-5 text-ink focus:border-accent focus:outline-none ${view === "source" ? "" : "hidden"}`}
      />
    </div>
  );
}

function StepRow({ step, index }: { step: ProgramStep; index: number }) {
  const actions = Array.isArray(step.do) ? step.do : [];
  const stops = actions.some((a) => a === "stop");
  return (
    <li className={`rounded-lg border border-line bg-surface px-4 py-3 ${step.enabled ? "" : "opacity-60"}`}>
      <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
        <span className="font-mono text-[11px] text-muted">{String(index + 1).padStart(2, "0")}</span>
        <span className="text-sm font-semibold text-ink">{step.name}</span>
        {!step.enabled ? <span className="text-[11px] text-muted">disabled</span> : null}
        {step.dry_run ? <span className="text-[11px] text-muted">dry run</span> : null}
        {step.one_shot ? <span className="text-[11px] text-muted">once</span> : null}
        {stops ? <span className="rounded-full border border-line px-2 py-0.5 text-[11px] text-muted">stops here</span> : null}
        <span className="ml-auto font-mono text-[11px] text-muted">fired {step.fire_count}×</span>
      </div>
      {step.description ? <p className="mt-1 text-xs text-muted">{step.description}</p> : null}
      <dl className="mt-2 grid gap-1 text-sm sm:grid-cols-[4rem_1fr]">
        <dt className="text-muted">When</dt>
        <dd className="text-ink">
          {describeWhen(step.when)}
          {step.unless.length > 0 ? (
            <span className="text-muted"> unless {step.unless.map(describeWhen).join(" or ")}</span>
          ) : null}
        </dd>
        <dt className="text-muted">Do</dt>
        <dd className="text-ink">
          <ol className="list-decimal pl-4">
            {actions.map((action, i) => (
              <li key={i}>{describeAction(action)}</li>
            ))}
          </ol>
        </dd>
        {step.declares_tags.length > 0 || step.reads_tags.length > 0 ? (
          <>
            <dt className="text-muted">Tags</dt>
            <dd className="text-xs text-muted">
              {step.declares_tags.length > 0 ? `declares ${step.declares_tags.join(", ")}` : ""}
              {step.declares_tags.length > 0 && step.reads_tags.length > 0 ? " · " : ""}
              {step.reads_tags.length > 0 ? `reads ${step.reads_tags.join(", ")}` : ""}
            </dd>
          </>
        ) : null}
      </dl>
    </li>
  );
}

function ResultPanel({ result }: { result: ProgramPutResult }) {
  const errors = result.errors ?? [];
  const warnings = result.warnings ?? [];
  const changed = (result.created?.length ?? 0) + (result.updated?.length ?? 0) + (result.deleted?.length ?? 0);
  return (
    <div
      className={`rounded-xl border px-3 py-2 text-sm ${
        errors.length > 0 ? "border-red-200 bg-red-50 text-red-800" : "border-line bg-surface text-ink"
      }`}
    >
      {errors.length > 0 ? (
        <>
          <p className="font-medium">Not applied. Fix these first:</p>
          <ul className="mt-1 list-disc pl-5">
            {errors.map((e) => (
              <li key={e}>{e}</li>
            ))}
          </ul>
        </>
      ) : result.applied ? (
        <p className="font-medium">
          Saved.{" "}
          {changed > 0 || result.reordered
            ? `${result.created?.length ?? 0} added, ${result.updated?.length ?? 0} changed, ${result.deleted?.length ?? 0} removed${result.reordered ? ", order changed" : ""}.`
            : "No step changes."}
        </p>
      ) : (
        <p className="font-medium">
          Compiles.{" "}
          {changed > 0 || result.reordered
            ? `Saving would add ${result.created?.length ?? 0}, change ${result.updated?.length ?? 0}, remove ${result.deleted?.length ?? 0}${result.reordered ? " and reorder" : ""}.`
            : "Nothing would change."}
        </p>
      )}
      {errors.length === 0 && result.changes && Object.keys(result.changes).length > 0 ? (
        <ul className="mt-1 list-disc pl-5 text-muted">
          {Object.entries(result.changes).map(([step, lines]) => (
            <li key={step}>
              <span className="text-ink">{step}</span>: {lines.join("; ")}
            </li>
          ))}
        </ul>
      ) : null}
      {warnings.length > 0 ? (
        <ul className="mt-1 list-disc pl-5 text-muted">
          {warnings.map((w) => (
            <li key={w}>{w}</li>
          ))}
        </ul>
      ) : null}
    </div>
  );
}

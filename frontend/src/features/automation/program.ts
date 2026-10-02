import { apiRequest } from "@/lib/api";

// An automation program: ONE Markdown document per plane (the organization program that runs
// for every mailbox, and each mailbox's own program that runs after it). Steps run top to
// bottom; there is no priority. The backend compiles the document on save and refuses it
// with line-numbered errors when a step reads something no step above it declares.

export interface ProgramStep {
  id: string;
  name: string;
  description?: string | null;
  enabled: boolean;
  dry_run: boolean;
  line?: number | null;
  when: Record<string, unknown>;
  unless: Record<string, unknown>[];
  do: unknown[];
  reads_tags: string[];
  declares_tags: string[];
  fire_count: number;
  tags: string[];
  one_shot: boolean;
  expires_at: string | null;
}

export interface ProgramDocument {
  scope: string;
  title: string;
  text: string;
  steps: ProgramStep[];
  policies: Record<string, unknown>[];
  errors: string[];
  warnings: string[];
  step_count: number;
  can_edit?: boolean;
  // For a mailbox program: one line per organization-program step, which runs first.
  runs_after?: string[];
}

export interface ProgramScope {
  scope: string;
  title: string;
  step_count: number;
}

export interface ProgramPutResult {
  applied: boolean;
  dry_run?: boolean;
  scope?: string;
  errors?: string[];
  warnings?: string[];
  created?: string[];
  updated?: string[];
  deleted?: string[];
  reordered?: boolean;
  // Steps the edit would delete that were not confirmed in remove_steps. The save is refused
  // until they are confirmed, so a truncated document can never silently wipe steps.
  would_remove?: string[];
  // Per changed step, what changed ("description removed", "when.sender: +2 -1", ...).
  changes?: Record<string, string[]>;
}

export interface ProgramTraceEntry {
  program: string;
  step: string;
  status: string;
  why: string;
  produced_tags?: string[];
}

export interface ProgramExplainResult {
  message: Record<string, unknown>;
  outcome: unknown[];
  model_calls: string[];
  stopped_at: string[];
  trace: ProgramTraceEntry[];
}

export async function listPrograms(tenantId: string): Promise<ProgramScope[]> {
  const res = await apiRequest<{ programs: ProgramScope[] }>("/api/programs", { tenantId });
  return res.programs;
}

export async function getProgram(tenantId: string, scope?: string | null): Promise<ProgramDocument> {
  const query = scope ? `?scope=${encodeURIComponent(scope)}` : "";
  return apiRequest<ProgramDocument>(`/api/program${query}`, { tenantId });
}

export async function putProgram(
  tenantId: string,
  text: string,
  options: { scope?: string | null; dryRun?: boolean; removeSteps?: string[] } = {},
): Promise<ProgramPutResult> {
  return apiRequest<ProgramPutResult>("/api/program", {
    method: "PUT",
    tenantId,
    body: {
      text,
      scope: options.scope ?? null,
      dry_run: Boolean(options.dryRun),
      remove_steps: options.removeSteps ?? [],
    },
  });
}

export async function explainProgram(
  tenantId: string,
  body: { message_id?: string; conversation_id?: string; context?: Record<string, unknown>; scope?: string | null },
): Promise<ProgramExplainResult> {
  return apiRequest<ProgramExplainResult>("/api/program/explain", { method: "POST", tenantId, body });
}

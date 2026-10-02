import { apiRequest } from "@/lib/api";

// A self-volunteered watch (Domain 13) — a USER-scope rule with a notify/escalate effect,
// surfaced as a managed chrome object so it never lives only in chat.
export interface Watch {
  id: string;
  label: string;
  mode: "once" | "every";
  match: Record<string, unknown>;
  expires_at: string | null;
  one_shot: boolean;
}

export interface WatchCreate {
  sender?: string;
  sender_domain?: string;
  subject?: string;
  about?: string;
  mode?: "once" | "every";
  until?: string;
  label?: string;
}

export async function listWatches(tenantId: string): Promise<Watch[]> {
  const res = await apiRequest<{ watches: Watch[] }>("/api/watches", { tenantId });
  return res.watches;
}

export async function createWatch(tenantId: string, body: WatchCreate): Promise<Watch> {
  const res = await apiRequest<{ watch: Watch }>("/api/watches", {
    method: "POST",
    tenantId,
    body,
  });
  return res.watch;
}

export async function deleteWatch(tenantId: string, watchId: string): Promise<void> {
  await apiRequest<{ deleted: boolean }>(`/api/watches/${encodeURIComponent(watchId)}`, {
    method: "DELETE",
    tenantId,
  });
}

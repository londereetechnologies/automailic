import { apiRequest } from "@/lib/api";

// The "setup complete" switch (backend: setup/onboarding.py). A person marks initial setup
// complete here or by asking the assistant; after that, configuration changes from connected
// apps such as Claude Code need their approval in automailic. It can be reopened. Once the
// first-rule tutorial (the spam/scam filter offer) is completed or declined, automailic
// recommends marking setup complete until it is.

export interface SetupCompletion {
  setup_complete: boolean;
  setup_completed_at: string | null;
  setup_completed_by: string | null;
  setup_reopened_at: string | null;
  first_rule_tutorial: "pending" | "completed" | "declined";
  recommend_setup_complete: boolean;
  recommendation: string | null;
}

export async function getSetupCompletion(tenantId: string): Promise<SetupCompletion> {
  return apiRequest<SetupCompletion>("/api/setup/completion", { tenantId });
}

export async function setSetupComplete(tenantId: string, complete: boolean): Promise<SetupCompletion> {
  return apiRequest<SetupCompletion>("/api/setup/completion", { method: "POST", tenantId, body: { complete } });
}

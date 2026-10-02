import { useMemo, useState } from "react";

import { apiRequest } from "@/lib/api";
import type { SecureInputRequest } from "@/lib/types";

// Secure-input prompts the agent requests but that must be entered directly by the
// operator (mailbox passwords, Graph app secrets) — never via the chat stream. Owns
// the prompt list, the per-field values, and the submit calls. The post-submit
// connection re-verification lives in the parent's connection core and is passed in
// as `onAfterSubmit` (the one coupling point).
export function useSecureInputs({
  tenantId,
  onAfterSubmit,
}: {
  tenantId: string;
  onAfterSubmit: () => Promise<void> | void;
}) {
  const [secureInputs, setSecureInputs] = useState<SecureInputRequest[]>([]);
  const [secureValues, setSecureValues] = useState<Record<string, string>>({});
  const [secureSubmitting, setSecureSubmitting] = useState<string | null>(null);

  // Prompts group into one form per bundle (fields sharing a bundle_key, e.g. a Graph
  // app's tenant/client/secret); ungrouped prompts stay standalone (e.g. a single
  // mailbox password).
  const { secureBundles, secureSingles } = useMemo(() => {
    const bundles = new Map<string, SecureInputRequest[]>();
    const singles: SecureInputRequest[] = [];
    for (const req of secureInputs) {
      if (req.bundle_key) {
        const list = bundles.get(req.bundle_key) ?? [];
        list.push(req);
        bundles.set(req.bundle_key, list);
      } else {
        singles.push(req);
      }
    }
    return { secureBundles: [...bundles.entries()], secureSingles: singles };
  }, [secureInputs]);

  async function reload() {
    try {
      const payload = await apiRequest<{ requests: SecureInputRequest[] }>(
        "/api/setup/secure-input-requests",
        { tenantId },
      );
      // The agent-runtime API key is handled by the provider step's own form;
      // everything else (mailbox passwords, etc.) is surfaced here.
      setSecureInputs((payload.requests || []).filter((r) => r.metadata?.scope !== "agent_runtime"));
    } catch {
      /* ignore transient poll errors */
    }
  }

  function setSecureValue(requestId: string, value: string) {
    setSecureValues((prev) => ({ ...prev, [requestId]: value }));
  }

  function clearValues(requestIds: string[]) {
    setSecureValues((prev) => {
      const next = { ...prev };
      for (const id of requestIds) delete next[id];
      return next;
    });
  }

  async function submitSecureInput(req: SecureInputRequest) {
    const value = (secureValues[req.request_id] || "").trim();
    if (!value || secureSubmitting) return;
    setSecureSubmitting(req.request_id);
    try {
      await apiRequest(`/api/setup/secure-input-requests/${encodeURIComponent(req.request_id)}`, {
        method: "POST",
        tenantId,
        body: { value },
      });
      clearValues([req.request_id]);
      await reload();
      // The secret was just provided — re-verify the live connection and surface the
      // Inbox if it now works.
      await onAfterSubmit();
    } finally {
      setSecureSubmitting(null);
    }
  }

  async function submitSecureBundle(bundleKey: string, requests: SecureInputRequest[]) {
    if (secureSubmitting) return;
    const values: Record<string, string> = {};
    for (const req of requests) {
      const value = (secureValues[req.request_id] || "").trim();
      if (value && req.field_name) values[req.field_name] = value;
    }
    if (Object.keys(values).length === 0) return;
    setSecureSubmitting(bundleKey);
    try {
      await apiRequest(`/api/setup/secure-input-bundles/${encodeURIComponent(bundleKey)}`, {
        method: "POST",
        tenantId,
        body: { values },
      });
      clearValues(requests.map((r) => r.request_id));
      await reload();
      await onAfterSubmit();
    } finally {
      setSecureSubmitting(null);
    }
  }

  return {
    secureInputs,
    secureBundles,
    secureSingles,
    secureValues,
    setSecureValue,
    secureSubmitting,
    reload,
    submitSecureInput,
    submitSecureBundle,
  };
}

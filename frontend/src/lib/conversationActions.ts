import { apiRequest, type ApiRequestOptions } from "@/lib/api";
import type { ConversationSummary } from "@/lib/types";

// The conversation action verbs shared by both hosts — the browser workspace and the
// embedded plugin panel. Only the request shape is shared here; each host's transport
// supplies its own route prefix, auth, and (for mode) HTTP method. Streaming and the
// event store stay host-specific (SSE + LRU cache in the browser; WS-poll + a single
// array in the plugin) because those paradigms genuinely differ — see the Phase 3
// assessment. This is just the layer most prone to drift if duplicated.
// Result of uploading a file into a conversation's VFS (T03.E5 slice 3).
export interface UploadedFile {
  file_ref: string;
  filename: string;
  mime_type: string;
  is_image: boolean;
}

export interface ConversationActions {
  // `clientMessageId` is the idempotency key (browser type-ahead); omit where unused.
  // `fileRefs` are VFS refs of files attached to this message (already uploaded).
  chat(conversationId: string, text: string, clientMessageId?: string, fileRefs?: string[]): Promise<void>;
  // Upload a file into the conversation VFS; returns its ref to attach to a chat message.
  uploadFile(conversationId: string, file: File): Promise<UploadedFile>;
  resolveApproval(conversationId: string, requestId: string, action: "approve" | "deny"): Promise<void>;
  // Returns the updated summary; the browser applies it, the plugin ignores it.
  setMode(conversationId: string, mode: string): Promise<ConversationSummary>;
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

function makeActions(opts: {
  // Build the full URL for a conversation sub-path (e.g. "chat", "approve", "mode").
  url: (conversationId: string, subpath: string) => string;
  // Per-host auth/scoping flags handed to apiRequest.
  auth: () => Pick<ApiRequestOptions, "tenant" | "tenantId" | "plugin" | "pluginSessionToken">;
  // The browser exposes mode as PATCH; the plugin as POST.
  modeMethod: "PATCH" | "POST";
}): ConversationActions {
  const { url, auth, modeMethod } = opts;
  return {
    async chat(conversationId, text, clientMessageId, fileRefs) {
      const body: Record<string, unknown> = { text };
      if (clientMessageId) body.client_message_id = clientMessageId;
      if (fileRefs && fileRefs.length) body.file_refs = fileRefs;
      await apiRequest(url(conversationId, "chat"), { method: "POST", ...auth(), body });
    },
    async uploadFile(conversationId, file) {
      return apiRequest<UploadedFile>(url(conversationId, "files"), {
        method: "POST",
        ...auth(),
        body: {
          filename: file.name,
          content_type: file.type || undefined,
          content_base64: await fileToBase64(file),
        },
      });
    },
    async resolveApproval(conversationId, requestId, action) {
      await apiRequest(url(conversationId, action), {
        method: "POST",
        ...auth(),
        body:
          action === "deny"
            ? { request_id: requestId, reason: "Denied by operator" }
            : { request_id: requestId },
      });
    },
    async setMode(conversationId, mode) {
      return apiRequest<ConversationSummary>(url(conversationId, "mode"), {
        method: modeMethod,
        ...auth(),
        body: { mode },
      });
    },
  };
}

// Browser workspace transport: tenant-scoped, /api/conversations/* routes, PATCH mode.
export function browserConversationActions(tenantId: string): ConversationActions {
  return makeActions({
    url: (id, sub) => `/api/conversations/${encodeURIComponent(id)}/${sub}`,
    auth: () => ({ tenantId }),
    modeMethod: "PATCH",
  });
}

// Embedded plugin transport: plugin-session-scoped, absolute /api/plugin/conversations/*
// routes against the host's backend, POST mode.
export function pluginConversationActions(
  backendBaseUrl: string,
  sessionToken: string,
): ConversationActions {
  return makeActions({
    url: (id, sub) => `${backendBaseUrl}/api/plugin/conversations/${encodeURIComponent(id)}/${sub}`,
    auth: () => ({ tenant: false, plugin: true, pluginSessionToken: sessionToken }),
    modeMethod: "POST",
  });
}

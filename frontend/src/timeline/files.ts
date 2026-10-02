/**
 * File chip data + link builders shared by the timeline, the approval cards, and the
 * draft editor. A chip points at exact bytes: a conversation file (`fileRef` + `version`,
 * served by /api/conversations/{id}/files/content) or a draft's stored copy (`draftId` +
 * `attachmentId`, served by /api/drafts/{id}/attachments/{attachment_id}).
 */
import type { AttachmentMeta } from "@/lib/types";

export interface FileHrefOptions {
  /** Exact /workspace version (what an approval pinned); omit for the current one. */
  version?: number | null;
  /** Render in the browser (PDFs / raster images only — the server enforces it). */
  inline?: boolean;
}

/** Host-supplied URL builder for a conversation file ref (carries conversation + tenant). */
export type FileHref = (ref: string, opts?: FileHrefOptions) => string;

/** For hosts that authenticate with headers (the plugin): fetch the bytes, then open them. */
export type OpenFile = (file: FileChipData, opts: { inline: boolean }) => void;

export interface FileChipData {
  filename: string;
  mimeType?: string;
  sizeBytes?: number;
  pages?: number;
  sha256?: string;
  source?: string;
  fileRef?: string;
  version?: number | null;
  draftId?: string;
  attachmentId?: string;
}

/** How a surface reaches file bytes. Any subset may be present. */
export interface FileLinks {
  href?: FileHref;
  tenantId?: string;
  openFile?: OpenFile;
}

export function conversationFileHref(conversationId: string | null | undefined, tenantId: string): FileHref {
  return (ref, opts) => {
    if (!conversationId) return "#";
    const params = new URLSearchParams({ ref });
    if (opts?.version != null) params.set("version", String(opts.version));
    if (opts?.inline) params.set("disposition", "inline");
    if (tenantId) params.set("tenant", tenantId);
    return `/api/conversations/${encodeURIComponent(conversationId)}/files/content?${params.toString()}`;
  };
}

export function draftAttachmentHref(draftId: string, attachmentId: string, tenantId: string | undefined, inline: boolean): string {
  const params = new URLSearchParams();
  if (inline) params.set("disposition", "inline");
  if (tenantId) params.set("tenant", tenantId);
  const query = params.toString();
  return `/api/drafts/${encodeURIComponent(draftId)}/attachments/${encodeURIComponent(attachmentId)}${query ? `?${query}` : ""}`;
}

function normalizedMime(mime: string | undefined): string {
  return (mime ?? "").split(";")[0].trim().toLowerCase();
}

/** Mirrors the server's inline rule: PDFs and non-SVG images only. */
export function isInlinePreviewable(mime: string | undefined): boolean {
  const m = normalizedMime(mime);
  return m === "application/pdf" || (m.startsWith("image/") && !m.includes("svg"));
}

export function isRasterImage(mime: string | undefined): boolean {
  const m = normalizedMime(mime);
  return m.startsWith("image/") && !m.includes("svg");
}

export function isPdf(mime: string | undefined, filename?: string): boolean {
  return normalizedMime(mime) === "application/pdf" || /\.pdf$/i.test(filename ?? "");
}

/** The URL for a chip, or null when this surface can only open it via `openFile`. */
export function fileChipHref(file: FileChipData, links: FileLinks | undefined, inline: boolean): string | null {
  if (!links) return null;
  if (file.draftId && file.attachmentId && links.tenantId !== undefined) {
    return draftAttachmentHref(file.draftId, file.attachmentId, links.tenantId, inline);
  }
  if (file.fileRef && links.href) return links.href(file.fileRef, { version: file.version, inline });
  return null;
}

function num(value: unknown): number | undefined {
  return typeof value === "number" && Number.isFinite(value) ? value : undefined;
}

function str(value: unknown): string | undefined {
  return typeof value === "string" && value ? value : undefined;
}

/** Normalize one snake_case attachment/file record (events, previews, tool results). */
export function chipFromMeta(raw: unknown): FileChipData | null {
  if (!raw || typeof raw !== "object") return null;
  const r = raw as Partial<AttachmentMeta> & Record<string, unknown>;
  const fileRef = str(r.file_ref) && String(r.file_ref).startsWith("/") ? String(r.file_ref) : undefined;
  const filename = str(r.filename) ?? (fileRef ? fileRef.split("/").pop() : undefined);
  if (!filename) return null;
  return {
    filename,
    mimeType: str(r.mime_type),
    sizeBytes: num(r.size_bytes),
    pages: num(r.pages),
    sha256: str(r.sha256),
    source: str(r.source),
    fileRef,
    version: num(r.version) ?? null,
    draftId: str(r.draft_id),
    attachmentId: str(r.attachment_id) ?? str(r.id),
  };
}

export function chipsFromMeta(list: unknown): FileChipData[] {
  if (!Array.isArray(list)) return [];
  return list.map(chipFromMeta).filter((c): c is FileChipData => c !== null);
}

// Common types by extension, for refs that arrive as bare paths (no metadata). Only used to
// decide whether to offer Preview / a thumbnail — the server's inline rule is authoritative.
const MIME_BY_EXTENSION: Record<string, string> = {
  pdf: "application/pdf",
  png: "image/png",
  jpg: "image/jpeg",
  jpeg: "image/jpeg",
  gif: "image/gif",
  webp: "image/webp",
  svg: "image/svg+xml",
  txt: "text/plain",
  md: "text/markdown",
  csv: "text/csv",
  json: "application/json",
  html: "text/html",
  zip: "application/zip",
  docx: "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
  xlsx: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
  pptx: "application/vnd.openxmlformats-officedocument.presentationml.presentation",
};

export function guessMimeType(filename: string): string | undefined {
  const ext = filename.includes(".") ? filename.split(".").pop()?.toLowerCase() : undefined;
  return ext ? MIME_BY_EXTENSION[ext] : undefined;
}

/** Chips for bare VFS refs (e.g. a delegated task's `output_file_refs`): current version. */
export function chipsFromRefs(refs: unknown): FileChipData[] {
  if (!Array.isArray(refs)) return [];
  return refs
    .filter((ref): ref is string => typeof ref === "string" && ref.startsWith("/"))
    .map((ref) => {
      const filename = ref.split("/").pop() || ref;
      return { filename, fileRef: ref, mimeType: guessMimeType(filename), version: null };
    });
}

/**
 * Files a tool result produced: the `files: [...]` list (MCP file outputs captured into the
 * conversation file system) and/or a legacy top-level `file_ref`.
 */
export function filesOfResult(result: unknown): FileChipData[] {
  if (!result || typeof result !== "object") return [];
  const r = result as Record<string, unknown>;
  const files = chipsFromMeta(r.files).filter((f) => f.fileRef);
  if (files.length) return files;
  const single = chipFromMeta({
    file_ref: r.file_ref,
    filename: r.filename,
    mime_type: r.mime_type,
    size_bytes: r.size_bytes,
    version: r.version,
    pages: r.pages,
  });
  return single?.fileRef ? [single] : [];
}

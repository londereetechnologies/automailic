/**
 * FileChip — one file (a tool's output, an outbound attachment, a draft's stored copy):
 * type icon, name, size · pages, and Preview (PDF / raster images, new tab) + Download.
 * Raster images show a thumbnail when the surface can address the bytes by URL. A host that
 * shows previews in place (the Attention approval queue) passes `onPreview`.
 */
import { useState } from "react";

import { CloseIcon, DownloadIcon, EyeIcon, FileIcon, ImageIcon } from "@/components/icons";
import { cn } from "@/lib/cn";
import { formatBytes } from "@/lib/format";
import {
  fileChipHref,
  isInlinePreviewable,
  isPdf,
  isRasterImage,
  type FileChipData,
  type FileLinks,
} from "./files";

function typeLabel(file: FileChipData): string {
  if (isPdf(file.mimeType, file.filename)) return "PDF";
  const ext = file.filename.includes(".") ? file.filename.split(".").pop() : "";
  if (ext && ext.length <= 5) return ext.toUpperCase();
  const sub = (file.mimeType ?? "").split("/")[1]?.split(/[;+]/)[0];
  return sub ? sub.toUpperCase() : "FILE";
}

function metaLine(file: FileChipData): string {
  const parts = [typeLabel(file)];
  if (typeof file.sizeBytes === "number") parts.push(formatBytes(file.sizeBytes));
  if (file.pages) parts.push(`${file.pages} page${file.pages === 1 ? "" : "s"}`);
  if (file.source === "forwarded") parts.push("from original");
  return parts.join(" · ");
}

const actionClass =
  "inline-flex h-7 items-center gap-1 rounded-md px-2 text-[11px] font-medium text-stone-600 hover:bg-stone-100 hover:text-stone-800";

export function FileChip({
  file,
  links,
  onRemove,
  onPreview,
  className,
}: {
  file: FileChipData;
  links?: FileLinks;
  onRemove?: () => void;
  /** Show a previewable file in place (the host renders it) instead of opening a new tab. */
  onPreview?: (file: FileChipData) => void;
  className?: string;
}) {
  const previewable = isInlinePreviewable(file.mimeType) || isPdf(file.mimeType, file.filename);
  const previewHref = previewable ? fileChipHref(file, links, true) : null;
  const downloadHref = fileChipHref(file, links, false);
  const opener = !downloadHref && links?.openFile && file.fileRef ? links.openFile : null;
  // A thumbnail that fails to load (file gone, no access) falls back to the type icon.
  const [thumbFailed, setThumbFailed] = useState(false);
  const thumbHref = isRasterImage(file.mimeType) && !thumbFailed ? previewHref : null;

  return (
    <div
      className={cn(
        "flex min-w-0 max-w-full items-center gap-2 rounded-md border border-stone-200 bg-white py-1 pl-1.5 pr-1",
        className,
      )}
    >
      {thumbHref ? (
        <img
          src={thumbHref}
          alt=""
          loading="lazy"
          onError={() => setThumbFailed(true)}
          className="h-8 w-8 shrink-0 rounded-sm border border-stone-200 object-cover"
        />
      ) : (
        <span className="flex h-8 w-8 shrink-0 items-center justify-center rounded-sm bg-stone-100 text-stone-500" aria-hidden="true">
          {isRasterImage(file.mimeType) ? <ImageIcon width={15} height={15} /> : <FileIcon width={15} height={15} />}
        </span>
      )}
      <span className="min-w-0 flex-1">
        <span className="block truncate text-xs font-medium text-stone-800" title={file.fileRef ?? file.filename}>
          {file.filename}
        </span>
        <span className="block truncate text-[10px] text-stone-400">{metaLine(file)}</span>
      </span>
      <span className="flex shrink-0 items-center">
        {previewHref && onPreview ? (
          <button
            type="button"
            onClick={() => onPreview(file)}
            className={actionClass}
            aria-label={`Preview ${file.filename}`}
            title="Show a preview here"
          >
            <EyeIcon width={13} height={13} /> Preview
          </button>
        ) : previewHref ? (
          <a
            href={previewHref}
            target="_blank"
            rel="noopener noreferrer"
            className={actionClass}
            aria-label={`Preview ${file.filename}`}
            title="Open a preview in a new tab"
          >
            <EyeIcon width={13} height={13} /> Preview
          </a>
        ) : opener && previewable ? (
          <button type="button" onClick={() => opener(file, { inline: true })} className={actionClass} aria-label={`Preview ${file.filename}`}>
            <EyeIcon width={13} height={13} /> Preview
          </button>
        ) : null}
        {downloadHref ? (
          <a href={downloadHref} download={file.filename} className={actionClass} aria-label={`Download ${file.filename}`} title="Download">
            <DownloadIcon width={13} height={13} />
          </a>
        ) : opener ? (
          <button type="button" onClick={() => opener(file, { inline: false })} className={actionClass} aria-label={`Download ${file.filename}`} title="Download">
            <DownloadIcon width={13} height={13} />
          </button>
        ) : null}
        {onRemove ? (
          <button
            type="button"
            onClick={onRemove}
            className="inline-flex h-7 w-7 items-center justify-center rounded-md text-stone-400 hover:bg-stone-100 hover:text-red-600"
            aria-label={`Remove ${file.filename}`}
            title="Remove"
          >
            <CloseIcon width={13} height={13} />
          </button>
        ) : null}
      </span>
    </div>
  );
}

export function FileChipList({
  files,
  links,
  onRemove,
  onPreview,
  className,
}: {
  files: FileChipData[];
  links?: FileLinks;
  onRemove?: (index: number) => void;
  onPreview?: (file: FileChipData) => void;
  className?: string;
}) {
  if (!files.length) return null;
  return (
    // Chips flow into as many ~16rem columns as fit (one per row in narrow cards) so the
    // filename stays readable instead of being squeezed into a fixed two-column grid.
    <div className={cn("grid gap-1.5 [grid-template-columns:repeat(auto-fit,minmax(min(100%,16rem),1fr))]", className)}>
      {files.map((file, index) => (
        <FileChip
          key={`${file.fileRef ?? file.attachmentId ?? file.filename}-${file.version ?? ""}-${index}`}
          file={file}
          links={links}
          onRemove={onRemove ? () => onRemove(index) : undefined}
          onPreview={onPreview}
        />
      ))}
    </div>
  );
}

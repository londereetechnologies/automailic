// Drag mail from the message list onto a sidebar folder (HTML5 drag and drop).
//
// The dragged payload is the provider ids of the thread's messages in the open folder,
// under a private MIME type so folder rows accept only mail dragged from this app
// (not files, links or text). Browsers hide drag data until drop, but the *type* is
// visible during dragover — that is what a folder checks to light up as a target.

import type { DragEvent } from "react";

export const MAIL_DRAG_TYPE = "application/x-automailic-messages";

export interface MailDragPayload {
  /** Provider message ids to move — every message of the thread this folder shows. */
  ids: string[];
}

export function isMailDrag(event: DragEvent): boolean {
  return Array.from(event.dataTransfer.types).includes(MAIL_DRAG_TYPE);
}

export function startMailDrag(event: DragEvent, payload: MailDragPayload, label: string): void {
  event.dataTransfer.effectAllowed = "move";
  event.dataTransfer.setData(MAIL_DRAG_TYPE, JSON.stringify(payload));
  // A compact ghost ("Subject" / "3 messages") instead of the browser's snapshot of the
  // full-width row, which covers the sidebar it is being dragged onto.
  const ghost = document.createElement("div");
  ghost.textContent = label;
  ghost.style.cssText =
    "position:fixed;top:-1000px;left:-1000px;max-width:240px;padding:6px 10px;border-radius:8px;" +
    "background:#1c1917;color:#fff;font:500 12px/1.3 system-ui,sans-serif;white-space:nowrap;" +
    "overflow:hidden;text-overflow:ellipsis;box-shadow:0 4px 12px rgba(0,0,0,.2)";
  document.body.appendChild(ghost);
  event.dataTransfer.setDragImage(ghost, 12, 12);
  // The browser snapshots the ghost synchronously; remove it on the next tick.
  window.setTimeout(() => ghost.remove(), 0);
}

export function readMailDrag(event: DragEvent): MailDragPayload | null {
  try {
    const parsed = JSON.parse(event.dataTransfer.getData(MAIL_DRAG_TYPE)) as Partial<MailDragPayload>;
    const ids = Array.isArray(parsed.ids) ? parsed.ids.filter((id): id is string => typeof id === "string") : [];
    return ids.length ? { ids } : null;
  } catch {
    return null;
  }
}

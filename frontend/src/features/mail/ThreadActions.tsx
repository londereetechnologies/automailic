import { useEffect, useRef, useState, type KeyboardEvent, type ReactNode } from "react";

import {
  ArchiveIcon,
  EnvelopeIcon,
  EnvelopeOpenIcon,
  FolderMoveIcon,
  StarIcon,
  TrashIcon,
} from "@/components/icons";
import { cn } from "@/lib/cn";
import type { FolderNode } from "@/lib/types";

// The open thread's toolbar: archive, trash, read/unread, star and "Move to…". Every
// action works on all of the thread's messages in the open folder (star: the newest one,
// unstar: every starred one). Icon buttons with labels for screen readers and tooltips;
// on a phone this is the way to move mail (there is no drag and drop on touch).

// The folder a provider calls Trash / Archive, judged by its last path segment, so the
// toolbar can leave out an action that would do nothing (or, in Trash, delete for good).
const TRASH_NAMES = /^(trash|deleted|deleted items|deleted messages|bin)$/i;
const ARCHIVE_NAMES = /^(archive|all mail)$/i;

// A folder's display name and the last segment of its id ("[Gmail]/Trash" → "Trash").
function folderNames(folder: { id: string; name: string }): string[] {
  return [folder.name, folder.id.split("/").pop() || folder.id];
}

export function isTrashFolder(folder: { id: string; name: string }): boolean {
  return folderNames(folder).some((name) => TRASH_NAMES.test(name));
}

export function isArchiveFolder(folder: { id: string; name: string }): boolean {
  return folderNames(folder).some((name) => ARCHIVE_NAMES.test(name));
}

type FlatFolder = { node: FolderNode; depth: number };

function flatten(nodes: FolderNode[], depth = 0, out: FlatFolder[] = []): FlatFolder[] {
  for (const node of nodes) {
    out.push({ node, depth });
    if (node.children?.length) flatten(node.children, depth + 1, out);
  }
  return out;
}

function ToolbarButton({
  label,
  onClick,
  disabled,
  pressed,
  children,
}: {
  label: string;
  onClick: () => void;
  disabled?: boolean;
  pressed?: boolean;
  children: ReactNode;
}) {
  return (
    <button
      type="button"
      aria-label={label}
      title={label}
      aria-pressed={pressed}
      disabled={disabled}
      onClick={onClick}
      className="flex h-8 w-8 items-center justify-center rounded-md text-stone-500 transition hover:bg-stone-100 hover:text-stone-800 focus-visible:outline focus-visible:outline-2 focus-visible:outline-[var(--ac-accent)] disabled:opacity-40"
    >
      {children}
    </button>
  );
}

export function ThreadActions({
  unread,
  starred,
  currentFolder,
  folders,
  busy,
  onArchive,
  onTrash,
  onToggleRead,
  onToggleStar,
  onMove,
}: {
  unread: boolean;
  starred: boolean;
  currentFolder: { id: string; name: string };
  folders: FolderNode[];
  // An action on this thread is still in flight: the buttons wait for it.
  busy?: boolean;
  onArchive: () => void;
  onTrash: () => void;
  onToggleRead: () => void;
  onToggleStar: () => void;
  onMove: (target: FolderNode) => void;
}) {
  const [menuOpen, setMenuOpen] = useState(false);
  const wrapRef = useRef<HTMLDivElement>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const menuRef = useRef<HTMLDivElement>(null);
  const targets = flatten(folders).filter(({ node }) => node.id !== currentFolder.id);

  useEffect(() => {
    if (!menuOpen) return;
    // Focus the first folder so arrow keys work straight away.
    menuRef.current?.querySelector<HTMLButtonElement>("[role=menuitem]")?.focus();
    const close = (event: MouseEvent) => {
      if (wrapRef.current && !wrapRef.current.contains(event.target as Node)) setMenuOpen(false);
    };
    document.addEventListener("mousedown", close);
    return () => document.removeEventListener("mousedown", close);
  }, [menuOpen]);

  function onMenuKey(event: KeyboardEvent<HTMLDivElement>) {
    const items = Array.from(menuRef.current?.querySelectorAll<HTMLButtonElement>("[role=menuitem]") ?? []);
    const at = items.indexOf(document.activeElement as HTMLButtonElement);
    const focus = (i: number) => items[(i + items.length) % items.length]?.focus();
    if (event.key === "Escape") {
      event.preventDefault();
      setMenuOpen(false);
      triggerRef.current?.focus();
    } else if (event.key === "ArrowDown") {
      event.preventDefault();
      focus(at + 1);
    } else if (event.key === "ArrowUp") {
      event.preventDefault();
      focus(at - 1);
    } else if (event.key === "Home") {
      event.preventDefault();
      focus(0);
    } else if (event.key === "End") {
      event.preventDefault();
      focus(items.length - 1);
    } else if (event.key === "Tab") {
      setMenuOpen(false);
    }
  }

  return (
    <div ref={wrapRef} role="toolbar" aria-label="Thread actions" className="relative flex items-center gap-0.5">
      {isArchiveFolder(currentFolder) ? null : (
        <ToolbarButton label="Archive" onClick={onArchive} disabled={busy}>
          <ArchiveIcon />
        </ToolbarButton>
      )}
      {isTrashFolder(currentFolder) ? null : (
        <ToolbarButton label="Move to Trash" onClick={onTrash} disabled={busy}>
          <TrashIcon />
        </ToolbarButton>
      )}
      <ToolbarButton label={unread ? "Mark as read" : "Mark as unread"} onClick={onToggleRead} disabled={busy}>
        {unread ? <EnvelopeOpenIcon /> : <EnvelopeIcon />}
      </ToolbarButton>
      <ToolbarButton label={starred ? "Unstar" : "Star"} onClick={onToggleStar} disabled={busy} pressed={starred}>
        <StarIcon
          fill={starred ? "currentColor" : "none"}
          className={starred ? "text-amber-500" : undefined}
        />
      </ToolbarButton>
      <button
        ref={triggerRef}
        type="button"
        aria-label="Move to…"
        title="Move to…"
        aria-haspopup="menu"
        aria-expanded={menuOpen}
        disabled={busy || !targets.length}
        onClick={() => setMenuOpen((open) => !open)}
        onKeyDown={(event) => {
          if (event.key === "ArrowDown" && !menuOpen) {
            event.preventDefault();
            setMenuOpen(true);
          }
        }}
        className={cn(
          "flex h-8 w-8 items-center justify-center rounded-md text-stone-500 transition hover:bg-stone-100 hover:text-stone-800 focus-visible:outline focus-visible:outline-2 focus-visible:outline-[var(--ac-accent)] disabled:opacity-40",
          menuOpen && "bg-stone-100 text-stone-800",
        )}
      >
        <FolderMoveIcon />
      </button>
      {menuOpen ? (
        <div
          ref={menuRef}
          role="menu"
          aria-label="Move to folder"
          onKeyDown={onMenuKey}
          className="ac-overlay-enter absolute left-0 top-full z-30 mt-1 max-h-80 w-60 md:left-auto md:right-0 overflow-y-auto rounded-md border border-stone-200 bg-white p-1 text-xs text-stone-700 shadow-lg"
        >
          <p className="px-2 pb-1 pt-1 font-semibold text-stone-500">Move to</p>
          {targets.map(({ node, depth }) => (
            <button
              key={node.id}
              type="button"
              role="menuitem"
              tabIndex={-1}
              onClick={() => {
                setMenuOpen(false);
                onMove(node);
              }}
              style={{ paddingLeft: `${0.5 + depth * 0.75}rem` }}
              className="block w-full truncate rounded py-1.5 pr-2 text-left hover:bg-stone-100 focus:bg-stone-100 focus:outline-none"
            >
              {node.name}
            </button>
          ))}
        </div>
      ) : null}
    </div>
  );
}

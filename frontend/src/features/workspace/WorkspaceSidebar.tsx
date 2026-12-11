import { useEffect, useRef, useState, type DragEvent } from "react";

import { AccountSwitcher } from "@/features/mail/AccountSwitcher";
import { isMailDrag, readMailDrag } from "@/features/mail/dragMail";
import { folderDeleteWarning, folderErrorMessage, isSystemFolder } from "@/features/mail/folderActions";
import { PlugIcon, PlusIcon, RulesIcon } from "@/components/icons";
import type { ConversationSummary, FolderNode, MailboxSummary } from "@/lib/types";

// "connections": the Connections screen (features/connections) — tools, mailboxes, apps.
export type SidebarTab = "inbox" | "chats" | "attention" | "automation" | "connections";

// The left navigation column: account switcher, Inbox/Chats tabs, and the active
// tab's body (folder tree or chat list). Off-canvas drawer below md, static column
// on md+. Purely presentational — the parent owns selection state and passes
// callbacks; this component renders and reports intent (including closing the
// mobile drawer on a pick).
export function WorkspaceSidebar({
  open,
  onClose,
  appName,
  mailboxes,
  selectedMailboxId,
  onSelectAccount,
  activeTab,
  onSelectTab,
  mailConfigured,
  mailboxTooltip,
  newMailCount,
  attentionBadge,
  creatingChat,
  onNewChat,
  chats,
  activeConversationId,
  searchActive,
  onSelectChat,
  folders,
  folderError,
  currentFolderId,
  onSelectFolder,
  onDropMessages,
  mailProvider,
  onCreateFolder,
  onRenameFolder,
  onDeleteFolder,
}: {
  open: boolean;
  onClose: () => void;
  appName: string;
  mailboxes: MailboxSummary[];
  selectedMailboxId: string | null;
  onSelectAccount: (id: string) => void;
  activeTab: SidebarTab;
  onSelectTab: (tab: SidebarTab) => void;
  mailConfigured: boolean;
  mailboxTooltip?: string;
  newMailCount: number;
  // Cross-conversation "needs you" alert count (Domain 13) — badges the Attention tab.
  attentionBadge: number;
  creatingChat: boolean;
  onNewChat: () => void;
  chats: ConversationSummary[];
  activeConversationId: string | null;
  searchActive: boolean;
  onSelectChat: (id: string) => void;
  folders: FolderNode[];
  folderError: string | null;
  currentFolderId: string | null;
  onSelectFolder: (node: FolderNode) => void;
  // Mail dragged from the list and dropped on a folder: move those messages there.
  onDropMessages?: (node: FolderNode, ids: string[]) => void;
  // Folder management. Each rejects with the server's reason, which the sidebar shows.
  // `mailProvider` (MailboxSummary.provider) says what deleting does to the mail inside.
  mailProvider?: string | null;
  onCreateFolder?: (name: string, parent: FolderNode | null) => Promise<void>;
  onRenameFolder?: (node: FolderNode, name: string) => Promise<void>;
  onDeleteFolder?: (node: FolderNode) => Promise<void>;
}) {
  // Which folder's inline name field is open: a new one (at the top, or inside `parent`)
  // or a rename of `node`. One at a time, and at most one menu or delete prompt.
  const [editing, setEditing] = useState<
    { kind: "create"; parent: FolderNode | null } | { kind: "rename"; node: FolderNode } | null
  >(null);
  const [menuFor, setMenuFor] = useState<string | null>(null);
  const [deleting, setDeleting] = useState<FolderNode | null>(null);
  const manage: FolderManage | undefined =
    onCreateFolder && onRenameFolder && onDeleteFolder
      ? {
          editing,
          menuFor,
          setMenuFor,
          startCreate: (parent) => {
            setMenuFor(null);
            setEditing({ kind: "create", parent });
          },
          startRename: (node) => {
            setMenuFor(null);
            setEditing({ kind: "rename", node });
          },
          startDelete: (node) => {
            setMenuFor(null);
            setDeleting(node);
          },
          submit: async (name) => {
            if (!editing) return;
            if (editing.kind === "create") await onCreateFolder(name, editing.parent);
            else await onRenameFolder(editing.node, name);
            setEditing(null);
          },
          cancel: () => setEditing(null),
        }
      : undefined;

  return (
    <>
      {/* Mobile drawer backdrop — tap to dismiss (hidden on md+). Kept mounted so it can
          fade in/out with the drawer (T07.G1); transparent + click-through when closed. */}
      <div
        className={`fixed inset-0 z-30 bg-black/40 transition-opacity duration-200 md:hidden ${
          open ? "opacity-100" : "pointer-events-none opacity-0"
        }`}
        onClick={onClose}
        aria-hidden="true"
      />
      <aside
        className={`fixed inset-y-0 left-0 z-40 flex w-[85%] max-w-xs transform flex-col border-r border-stone-200 bg-stone-50 transition-transform duration-200 md:static md:z-auto md:w-64 md:max-w-none md:translate-x-0 md:bg-stone-50/60 md:shadow-none ${
          open ? "translate-x-0 shadow-xl" : "-translate-x-full"
        }`}
      >
        <div className="px-4 pb-2 pt-5">
          <h1 className="text-base font-semibold text-stone-800">{appName}</h1>
        </div>
        <AccountSwitcher mailboxes={mailboxes} selectedId={selectedMailboxId} onSelect={onSelectAccount} />
        <div className="flex gap-1 px-2 pt-1">
          <SidebarTabButton
            label="Inbox"
            active={activeTab === "inbox"}
            disabled={!mailConfigured}
            title={mailboxTooltip}
            badge={activeTab !== "inbox" ? newMailCount : 0}
            onClick={() => mailConfigured && onSelectTab("inbox")}
          />
          <SidebarTabButton label="Chats" active={activeTab === "chats"} onClick={() => onSelectTab("chats")} />
        </div>
        <div className="min-h-0 flex-1 overflow-y-auto p-2">
          {activeTab === "attention" ? (
            <p className="px-3 py-2 text-xs text-stone-400">
              Alerts that need you — shown in the main panel.
            </p>
          ) : activeTab === "connections" ? (
            <p className="px-3 py-2 text-xs text-stone-400">
              Every tool and account the assistant works with — shown in the main panel. Ask the
              assistant to add one or change what it may do without asking.
            </p>
          ) : activeTab === "automation" ? (
            <p className="px-3 py-2 text-xs text-stone-400">
              Your automation program: the steps that run, top to bottom, on every message that
              arrives. Ask the agent to change it, or edit it in the main panel.
            </p>
          ) : activeTab === "chats" ? (
            <div className="flex flex-col gap-1">
              <button
                type="button"
                onClick={onNewChat}
                disabled={creatingChat}
                className="mb-1 flex min-h-11 items-center gap-2 rounded-lg border border-stone-200 bg-white px-3 py-2 text-sm font-medium text-stone-700 hover:bg-stone-50 disabled:opacity-50 md:min-h-0"
              >
                <PlusIcon width={14} height={14} strokeWidth={2} /> New chat
              </button>
              {chats.map((c) => (
                <button
                  key={c.conversation_id}
                  type="button"
                  onClick={() => onSelectChat(c.conversation_id)}
                  className={`flex min-h-11 items-center truncate rounded-lg px-3 py-2 text-left text-sm md:min-h-0 ${
                    !searchActive && c.conversation_id === activeConversationId
                      ? "bg-white font-medium text-stone-900 shadow-sm"
                      : "text-stone-600 hover:bg-white/70"
                  }`}
                >
                  {c.subject || "New chat"}
                </button>
              ))}
              {!chats.length ? <p className="px-3 py-2 text-xs text-stone-400">No conversations yet.</p> : null}
            </div>
          ) : mailConfigured ? (
            folderError ? (
              <p className="px-3 py-2 text-xs text-red-500" title={folderError}>
                Couldn’t load folders: {folderError}
              </p>
            ) : (
              <>
                {manage ? (
                  <div className="flex items-center justify-between px-3 pb-1 pt-0.5">
                    <span className="text-[11px] font-semibold uppercase tracking-wide text-stone-400">Folders</span>
                    <button
                      type="button"
                      onClick={() => manage.startCreate(null)}
                      title="New folder"
                      aria-label="New folder"
                      className="flex h-7 w-7 items-center justify-center rounded-md text-stone-500 hover:bg-white hover:text-stone-800"
                    >
                      <PlusIcon width={14} height={14} strokeWidth={2} />
                    </button>
                  </div>
                ) : null}
                {manage && editing?.kind === "create" && !editing.parent ? (
                  <FolderNameInput depth={0} placeholder="New folder name" manage={manage} />
                ) : null}
                <FolderTreeNodes
                  nodes={folders}
                  depth={0}
                  // While a search is active the folder selection is visually cleared
                  // (but remembered in the session for restore on dismiss).
                  selectedId={searchActive ? null : currentFolderId}
                  onSelect={onSelectFolder}
                  sourceFolderId={currentFolderId}
                  onDropMessages={onDropMessages}
                  manage={manage}
                />
              </>
            )
          ) : (
            <p className="px-3 py-2 text-xs text-stone-400">Connect a mailbox to browse folders.</p>
          )}
        </div>
        {/* Automation rules is a window onto the agent's config, not a peer of Inbox/Chats
            (chrome-vs-agent rule): a quiet entry at the foot of the sidebar. */}
        <button
          type="button"
          onClick={() => onSelectTab("automation")}
          className={`flex min-h-11 items-center gap-2 border-t border-stone-200 px-4 text-xs md:min-h-10 ${
            activeTab === "automation" ? "text-stone-900" : "text-stone-500 hover:text-stone-700"
          }`}
        >
          <RulesIcon width={14} height={14} />
          <span>Automation</span>
        </button>
        {/* --- connections --- a quiet entry beside Automation: a window onto what the
            assistant is connected to (trust and access), not a settings screen. */}
        <button
          type="button"
          onClick={() => onSelectTab("connections")}
          className={`flex min-h-11 items-center gap-2 border-t border-stone-200 px-4 text-xs md:min-h-10 ${
            activeTab === "connections" ? "text-stone-900" : "text-stone-500 hover:text-stone-700"
          }`}
        >
          <PlugIcon width={14} height={14} />
          <span>Connections</span>
        </button>
      </aside>
      {deleting && onDeleteFolder ? (
        <DeleteFolderDialog
          node={deleting}
          warning={folderDeleteWarning(mailProvider, deleting)}
          onCancel={() => setDeleting(null)}
          onConfirm={async () => {
            await onDeleteFolder(deleting);
            setDeleting(null);
          }}
        />
      ) : null}
    </>
  );
}

// The sidebar's folder-management state and actions, handed down the tree.
type FolderManage = {
  editing: { kind: "create"; parent: FolderNode | null } | { kind: "rename"; node: FolderNode } | null;
  menuFor: string | null;
  setMenuFor: (id: string | null) => void;
  startCreate: (parent: FolderNode | null) => void;
  startRename: (node: FolderNode) => void;
  startDelete: (node: FolderNode) => void;
  submit: (name: string) => Promise<void>;
  cancel: () => void;
};

function SidebarTabButton({
  label,
  active,
  disabled,
  title,
  badge,
  onClick,
}: {
  label: string;
  active: boolean;
  disabled?: boolean;
  title?: string;
  // New-item count to surface as a badge (e.g. newly-arrived mail). 0/undefined hides it.
  badge?: number;
  onClick: () => void;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      disabled={disabled}
      title={title}
      className={`flex min-h-11 min-w-0 flex-1 items-center justify-center gap-1.5 overflow-hidden whitespace-nowrap rounded-lg px-2 py-1.5 text-sm font-medium transition md:min-h-0 ${
        active
          ? "bg-white text-stone-900 shadow-sm"
          : disabled
            ? "cursor-not-allowed text-stone-300"
            : "text-stone-500 hover:text-stone-700"
      }`}
    >
      <span className="truncate">{label}</span>
      {badge ? (
        <span className="rounded-full bg-[var(--ac-accent)] px-1.5 py-0.5 text-[10px] font-semibold leading-none text-[var(--ac-accent-contrast)]">
          {badge}
        </span>
      ) : null}
    </button>
  );
}

function FolderTreeNodes({
  nodes,
  depth,
  selectedId,
  onSelect,
  sourceFolderId,
  onDropMessages,
  manage,
}: {
  nodes: FolderNode[];
  depth: number;
  selectedId: string | null;
  onSelect: (node: FolderNode) => void;
  // The folder the list shows — dragged mail is already there, so it is not a target.
  sourceFolderId: string | null;
  onDropMessages?: (node: FolderNode, ids: string[]) => void;
  manage?: FolderManage;
}) {
  if (!nodes.length && depth === 0) {
    return <p className="px-3 py-2 text-xs text-stone-400">No folders.</p>;
  }
  return (
    <>
      {nodes.map((node) => (
        <div key={node.id}>
          {manage?.editing?.kind === "rename" && manage.editing.node.id === node.id ? (
            <FolderNameInput depth={depth} initial={node.name} placeholder="Folder name" manage={manage} />
          ) : (
            <div className="group relative">
              <FolderRow
                node={node}
                depth={depth}
                selected={node.id === selectedId}
                onSelect={onSelect}
                onDropMessages={node.id !== sourceFolderId ? onDropMessages : undefined}
                menuSpace={Boolean(manage)}
              />
              {manage ? <FolderMenu node={node} manage={manage} /> : null}
            </div>
          )}
          {manage?.editing?.kind === "create" && manage.editing.parent?.id === node.id ? (
            <FolderNameInput depth={depth + 1} placeholder="New subfolder name" manage={manage} />
          ) : null}
          {node.children?.length ? (
            <FolderTreeNodes
              nodes={node.children}
              depth={depth + 1}
              selectedId={selectedId}
              onSelect={onSelect}
              sourceFolderId={sourceFolderId}
              onDropMessages={onDropMessages}
              manage={manage}
            />
          ) : null}
        </div>
      ))}
    </>
  );
}

function FolderRow({
  node,
  depth,
  selected,
  onSelect,
  onDropMessages,
  menuSpace,
}: {
  node: FolderNode;
  depth: number;
  selected: boolean;
  onSelect: (node: FolderNode) => void;
  // Unset: this folder doesn't take drops (it's the one the mail is in).
  onDropMessages?: (node: FolderNode, ids: string[]) => void;
  // Leave room on the right for the folder's "…" menu button, which sits over the row.
  menuSpace?: boolean;
}) {
  // A mail drag is hovering this folder: ring it as the drop target.
  const [dropping, setDropping] = useState(false);
  const accepts = (e: DragEvent) => Boolean(onDropMessages) && isMailDrag(e);

  return (
    <button
      type="button"
      onClick={() => onSelect(node)}
      onDragOver={(e) => {
        if (!accepts(e)) return;
        e.preventDefault(); // marks this element a valid drop target
        e.dataTransfer.dropEffect = "move";
        if (!dropping) setDropping(true);
      }}
      onDragLeave={(e) => {
        // Moving onto a child span fires dragleave on the row: ignore that.
        if (!e.currentTarget.contains(e.relatedTarget as Node | null)) setDropping(false);
      }}
      onDrop={(e) => {
        setDropping(false);
        if (!accepts(e)) return;
        e.preventDefault();
        const payload = readMailDrag(e);
        if (payload) onDropMessages?.(node, payload.ids);
      }}
      className={`flex min-h-11 w-full items-center justify-between rounded-lg px-3 py-1.5 text-left text-sm md:min-h-0 ${
        dropping
          ? "bg-white text-stone-900 ring-2 ring-[var(--ac-accent)]"
          : selected
            ? "bg-white font-medium text-stone-900 shadow-sm"
            : "text-stone-600 hover:bg-white/70"
      }`}
      style={{ paddingLeft: `${12 + depth * 14}px`, paddingRight: menuSpace ? "2.25rem" : undefined }}
    >
      <span className="truncate">{node.name}</span>
      <span
        className="ml-2 flex shrink-0 items-center gap-1.5 text-xs"
        title={`${node.unread ?? 0} unread · ${node.total ?? 0} total`}
      >
        {node.unread ? (
          <span className="rounded-full bg-[var(--ac-accent)] px-1.5 py-0.5 text-[10px] font-semibold leading-none text-[var(--ac-accent-contrast)]">
            {node.unread}
          </span>
        ) : null}
        {node.total ? <span className="text-stone-400">{node.total}</span> : null}
      </span>
    </button>
  );
}

// The "…" button on a folder row and its menu: a subfolder, rename, delete. System folders
// (Inbox, Sent, Trash…) only offer a subfolder — the server refuses the rest anyway.
function FolderMenu({ node, manage }: { node: FolderNode; manage: FolderManage }) {
  const open = manage.menuFor === node.id;
  const system = isSystemFolder(node);
  const ref = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!open) return;
    const close = (e: MouseEvent) => {
      if (!ref.current?.contains(e.target as Node)) manage.setMenuFor(null);
    };
    const escape = (e: KeyboardEvent) => {
      if (e.key === "Escape") manage.setMenuFor(null);
    };
    document.addEventListener("mousedown", close);
    document.addEventListener("keydown", escape);
    return () => {
      document.removeEventListener("mousedown", close);
      document.removeEventListener("keydown", escape);
    };
  }, [open, manage]);

  const item = "block w-full rounded px-2 py-1.5 text-left hover:bg-stone-100";
  return (
    <div ref={ref} className="absolute inset-y-0 right-1 flex items-center">
      <button
        type="button"
        aria-label={`${node.name} folder actions`}
        aria-haspopup="menu"
        aria-expanded={open}
        title="Folder actions"
        onClick={() => manage.setMenuFor(open ? null : node.id)}
        className={`flex h-7 w-7 items-center justify-center rounded-md text-stone-500 hover:bg-stone-200/70 hover:text-stone-800 focus:opacity-100 ${
          open ? "bg-stone-200/70 opacity-100" : "md:opacity-0 md:group-hover:opacity-100"
        }`}
      >
        <svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">
          <circle cx="5" cy="12" r="1.8" />
          <circle cx="12" cy="12" r="1.8" />
          <circle cx="19" cy="12" r="1.8" />
        </svg>
      </button>
      {open ? (
        <div
          role="menu"
          className="absolute right-0 top-full z-30 mt-1 w-44 rounded-md border border-stone-200 bg-white p-1 text-sm text-stone-700 shadow-lg"
        >
          <button type="button" role="menuitem" className={item} onClick={() => manage.startCreate(node)}>
            New subfolder
          </button>
          {!system ? (
            <>
              <button type="button" role="menuitem" className={item} onClick={() => manage.startRename(node)}>
                Rename
              </button>
              <button
                type="button"
                role="menuitem"
                className={`${item} text-red-600`}
                onClick={() => manage.startDelete(node)}
              >
                Delete…
              </button>
            </>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}

// An inline folder-name field in the tree: Enter saves, Escape cancels. The server's
// refusal (a clash, a reserved name) shows under it and keeps it open.
function FolderNameInput({
  depth,
  initial = "",
  placeholder,
  manage,
}: {
  depth: number;
  initial?: string;
  placeholder: string;
  manage: FolderManage;
}) {
  const [value, setValue] = useState(initial);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const submit = async () => {
    const name = value.trim();
    if (!name || busy) return;
    if (name === initial) return manage.cancel();
    setBusy(true);
    setError(null);
    try {
      await manage.submit(name);
    } catch (err) {
      setError(folderErrorMessage(err));
      setBusy(false);
    }
  };
  return (
    <form
      className="py-0.5 pr-1"
      style={{ paddingLeft: `${8 + depth * 14}px` }}
      onSubmit={(e) => {
        e.preventDefault();
        void submit();
      }}
    >
      <input
        autoFocus
        value={value}
        maxLength={128}
        disabled={busy}
        placeholder={placeholder}
        aria-label={placeholder}
        onFocus={(e) => e.currentTarget.select()}
        onChange={(e) => {
          setValue(e.target.value);
          setError(null);
        }}
        onKeyDown={(e) => {
          if (e.key === "Escape") manage.cancel();
        }}
        onBlur={() => {
          // Leaving an untouched field closes it; typed text stays until saved or escaped.
          if (!busy && value.trim() === initial.trim()) manage.cancel();
        }}
        className="w-full rounded-md border border-stone-300 bg-white px-2 py-1 text-sm text-stone-800 outline-none focus:border-[var(--ac-accent)] disabled:opacity-60"
      />
      {error ? <p className="px-1 pt-1 text-xs text-red-600">{error}</p> : null}
      <p className="px-1 pt-0.5 text-[11px] text-stone-400">Enter to save · Esc to cancel</p>
    </form>
  );
}

// "Delete this folder?" — says what the provider does with the mail inside.
function DeleteFolderDialog({
  node,
  warning,
  onCancel,
  onConfirm,
}: {
  node: FolderNode;
  warning: string;
  onCancel: () => void;
  onConfirm: () => Promise<void>;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    const escape = (e: KeyboardEvent) => {
      if (e.key === "Escape" && !busy) onCancel();
    };
    document.addEventListener("keydown", escape);
    return () => document.removeEventListener("keydown", escape);
  }, [busy, onCancel]);
  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/40 p-4" onClick={() => !busy && onCancel()}>
      <div
        role="alertdialog"
        aria-modal="true"
        aria-labelledby="delete-folder-title"
        aria-describedby="delete-folder-warning"
        className="w-full max-w-sm rounded-xl bg-white p-5 shadow-xl"
        onClick={(e) => e.stopPropagation()}
      >
        <h2 id="delete-folder-title" className="text-base font-semibold text-stone-900">
          Delete “{node.name}”?
        </h2>
        <p id="delete-folder-warning" className="mt-2 text-sm text-stone-600">
          {warning}
        </p>
        {error ? <p className="mt-2 text-sm text-red-600">{error}</p> : null}
        <div className="mt-5 flex justify-end gap-2">
          <button
            type="button"
            autoFocus
            onClick={onCancel}
            disabled={busy}
            className="rounded-lg border border-stone-200 px-3 py-1.5 text-sm text-stone-700 hover:bg-stone-50 disabled:opacity-50"
          >
            Cancel
          </button>
          <button
            type="button"
            disabled={busy}
            onClick={async () => {
              setBusy(true);
              setError(null);
              try {
                await onConfirm();
              } catch (err) {
                setError(folderErrorMessage(err));
                setBusy(false);
              }
            }}
            className="rounded-lg bg-red-600 px-3 py-1.5 text-sm font-medium text-white hover:bg-red-700 disabled:opacity-50"
          >
            {busy ? "Deleting…" : "Delete folder"}
          </button>
        </div>
      </div>
    </div>
  );
}

import { useState, type DragEvent } from "react";

import { AccountSwitcher } from "@/features/mail/AccountSwitcher";
import { isMailDrag, readMailDrag } from "@/features/mail/dragMail";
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
}) {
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
              <FolderTreeNodes
                nodes={folders}
                depth={0}
                // While a search is active the folder selection is visually cleared
                // (but remembered in the session for restore on dismiss).
                selectedId={searchActive ? null : currentFolderId}
                onSelect={onSelectFolder}
                sourceFolderId={currentFolderId}
                onDropMessages={onDropMessages}
              />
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
    </>
  );
}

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
}: {
  nodes: FolderNode[];
  depth: number;
  selectedId: string | null;
  onSelect: (node: FolderNode) => void;
  // The folder the list shows — dragged mail is already there, so it is not a target.
  sourceFolderId: string | null;
  onDropMessages?: (node: FolderNode, ids: string[]) => void;
}) {
  if (!nodes.length && depth === 0) {
    return <p className="px-3 py-2 text-xs text-stone-400">No folders.</p>;
  }
  return (
    <>
      {nodes.map((node) => (
        <div key={node.id}>
          <FolderRow
            node={node}
            depth={depth}
            selected={node.id === selectedId}
            onSelect={onSelect}
            onDropMessages={node.id !== sourceFolderId ? onDropMessages : undefined}
          />
          {node.children?.length ? (
            <FolderTreeNodes
              nodes={node.children}
              depth={depth + 1}
              selectedId={selectedId}
              onSelect={onSelect}
              sourceFolderId={sourceFolderId}
              onDropMessages={onDropMessages}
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
}: {
  node: FolderNode;
  depth: number;
  selected: boolean;
  onSelect: (node: FolderNode) => void;
  // Unset: this folder doesn't take drops (it's the one the mail is in).
  onDropMessages?: (node: FolderNode, ids: string[]) => void;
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
      style={{ paddingLeft: `${12 + depth * 14}px` }}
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

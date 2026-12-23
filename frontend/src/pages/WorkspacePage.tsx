import React, { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { TrustComputerBanner } from "@/features/setup/TrustComputerBanner";

import { apiRequest, apiStreamLines } from "@/lib/api";
import { browserConversationActions } from "@/lib/conversationActions";
import { QueuedMessage } from "@/components/QueuedMessage";
import { FailedMessage } from "@/components/FailedMessage";
import { SearchBar } from "@/components/SearchBar";
import { SearchPanel } from "@/components/SearchPanel";
import { SearchResults } from "@/components/SearchResults";
import { QueuedConversationView } from "@/components/QueuedConversationView";
import { ComposeModal } from "@/features/compose/ComposeModal";
import { type DraftSubmit } from "@/features/compose/DraftEditor";
import { ConversationControls } from "@/features/conversation/ConversationControls";
import {
  ProviderSetupScreen,
  type ProviderFormState,
} from "@/features/setup/ProviderSetupScreen";
import { ExpandedThread } from "@/features/mail/ExpandedThread";
import { ThreadPeek } from "@/features/mail/ThreadPeek";
import { ThreadActions } from "@/features/mail/ThreadActions";
import { ThreadPreviewRow } from "@/features/mail/ThreadPreviewRow";
import { groupThreads, type MailThread } from "@/features/mail/threads";
import { MailSyncButton } from "@/features/mail/MailSyncButton";
import { flattenFolders, folderSubtreeIds } from "@/features/mail/folderActions";
import { MailListSearch } from "@/features/mail/MailListSearch";
import {
  FolderViewControls,
  LoadMoreSentinel,
  folderViewQuery,
  loadFolderView,
  saveFolderView,
  type FolderView,
} from "@/features/mail/FolderViewControls";
import { useMailSync } from "@/features/mail/useMailSync";
import { ChatComposer } from "@/features/workspace/ChatComposer";
import { SecureInputForms } from "@/features/workspace/SecureInputForms";
import { SsoRetryBanner } from "@/features/workspace/SsoRetryBanner";
import { StreamHealthBanner } from "@/components/StreamHealthBanner";
import { SkeletonList } from "@/components/Skeleton";
import { Toasts } from "@/components/Toasts";
import { useSlowAfter } from "@/lib/useAsync";
import { useToasts } from "@/lib/useToasts";
import { useAgenticSearch } from "@/features/workspace/useAgenticSearch";
import { useChatComposer } from "@/features/workspace/useChatComposer";
import { useConversationControls } from "@/features/workspace/useConversationControls";
import { useConversationDrafts } from "@/features/workspace/useConversationDrafts";
import { useConversationEvents } from "@/features/workspace/useConversationEvents";
import { useThreadCache } from "@/features/workspace/useThreadCache";
import { useMailWatch } from "@/features/workspace/useMailWatch";
import { useSecureInputs } from "@/features/workspace/useSecureInputs";
import { WorkspaceSidebar, type SidebarTab } from "@/features/workspace/WorkspaceSidebar";
import { WorkspaceToolbar } from "@/features/workspace/WorkspaceToolbar";
import { AttentionView } from "@/features/attention/AttentionView";
import { ProgramEditor } from "@/features/automation/ProgramEditor";
import { AttentionBell } from "@/features/attention/AttentionBell";
import { MyWatchesList } from "@/features/attention/MyWatchesList";
import { DeviceNotifyToggle } from "@/features/attention/DeviceNotifyToggle";
import { InstallAppCard } from "@/features/attention/InstallAppCard";
import { useAlertStream } from "@/features/attention/useAlertStream";
import { transitionAlert } from "@/features/attention/api";
import type { Alert } from "@/features/attention/types";
import { mailboxConnectOutcome } from "@/lib/mailboxConnect";
import { takeMcpSignInResume } from "@/features/connections/useMcpSignIn";
// --- connections --- the Connections screen and its hand-offs (features/connections)
import { ConnectionsView } from "@/features/connections/ConnectionsView";
import { useConnectionsNavigation, type AskAssistantDetail } from "@/features/connections/navigation";
// --- end connections ---
import { cn } from "@/lib/cn";
import { nextNavState, useHistoryBackClose } from "@/lib/useHistoryBackClose";
import { useIsMobile } from "@/lib/useIsMobile";
import { useReducedMotion } from "@/lib/useReducedMotion";
import { useViewTransition } from "@/lib/useViewTransition";
import { getQueryParam } from "@/lib/context";
import { listenForOpenRequests } from "@/lib/notify";
import { useEventStream } from "@/lib/realtime";
import { useAgentLiveness } from "@/lib/useAgentLiveness";
import { senderDisplay } from "@/lib/format";
import {
  clearSsoState,
  completeSsoRedirect,
  pendingSsoResume,
  ssoAttemptedFor,
  startSsoRedirect,
} from "@/lib/msal";
import {
  DEFAULT_BRANDING,
  type AgentRuntimeBootstrapSummary,
  type Branding,
  type ConversationSummary,
  type FolderNode,
  type FoldersResponse,
  type MailboxSummary,
  type MailHealthcheck,
  type MailMessageSummary,
  type SecureInputRequest,
  type SsoDescriptor,
  type ThreadMessage,
  type UiContext,
} from "@/lib/types";
import {
  ConversationTimeline,
  buildTimeline,
  collectDrafts,
  conversationFileHref,
  isAgentWorking,
  type DraftState,
} from "@/timeline";

/** What /api/mail/{mailbox}/changes answers: a cursor, the folders that changed, and whether to reload everything. */
type MailChanges = { cursor: string | null; folders: string[]; reset: boolean };

const SYSTEM_MAILBOX_ID = "__system__";


interface WorkspacePageProps {
  context: UiContext;
}





// Event type discriminants — must match automailic/events.py EventType values.
const EVT = {
  userChat: "chat.user",
  agentResponse: "chat.agent",
  runStarted: "agent.run_started",
  runCompleted: "agent.run_completed",
  runFailed: "agent.run_failed",
  toolStarted: "tool.call_started",
  toolCompleted: "tool.call_completed",
  toolFailed: "tool.call_failed",
  toolBlocked: "tool.call_blocked",
  emailSent: "email.sent",
  emailDraft: "email.draft_created",
  emailSendFailed: "email.send_failed",
} as const;

// buildTimeline and isAgentWorking are imported from @/timeline; the search-stream
// extraction helpers now live in useAgenticSearch.


// Recently opened folders' lists (rows, cursor, total), most recent last: reopening one
// shows it at once while the server refreshes it. Kept for the page's lifetime.
type CachedFolderList = { messages: MailMessageSummary[]; nextCursor: string | null; total: number | null };
const folderListCache = new Map<string, CachedFolderList>();
const FOLDER_LIST_CACHE_SIZE = 12;

function folderListKey(mailboxId: string, folderId: string, view: FolderView): string {
  return `${mailboxId}\u0000${folderId}\u0000${folderViewQuery(view)}`;
}

// The list request's query: the folder view, plus the keyword search when there is one.
// Searched lists are never cached (see loadFolderList), so they can't stand in for a folder.
function folderListQuery(view: FolderView, search: string): string {
  return search ? `${folderViewQuery(view)}&q=${encodeURIComponent(search)}` : folderViewQuery(view);
}

function rememberFolderList(key: string, entry: CachedFolderList): void {
  folderListCache.delete(key);
  folderListCache.set(key, entry);
  while (folderListCache.size > FOLDER_LIST_CACHE_SIZE) {
    const oldest = folderListCache.keys().next().value;
    if (oldest === undefined) break;
    folderListCache.delete(oldest);
  }
}

// New rows keep a preview already streamed into the old copy of the row (the server may
// not have stored it yet), so a refresh never blanks a preview the user could see.
function keepStreamedPreviews(next: MailMessageSummary[], before: MailMessageSummary[]): MailMessageSummary[] {
  const known = new Map(before.map((m) => [m.provider_message_id, m]));
  return next.map((m) => {
    const prior = known.get(m.provider_message_id);
    return m.preview_pending && prior && !prior.preview_pending
      ? { ...m, snippet: prior.snippet, attachment_count: prior.attachment_count, has_attachments: prior.has_attachments, preview_pending: false }
      : m;
  });
}

// The list is newest first; rows put back after a failed or undone move keep that order.
function newestFirst(a: MailMessageSummary, b: MailMessageSummary): number {
  return (
    (Date.parse(b.received_at || b.date || b.created_at || "") || 0) -
    (Date.parse(a.received_at || a.date || a.created_at || "") || 0)
  );
}

// Taking mail out of the open folder: to the mailbox's archive, its trash, or a folder.
type Relocation = { kind: "archive" } | { kind: "trash" } | { kind: "move"; target: FolderNode };
// A message that left, and the id it has where it went (null: the server didn't say).
type MovedMessage = { row: MailMessageSummary; at: string | null };
const RELOCATION_WORDS: Record<Relocation["kind"], { done: string; verb: string; fail: string; where: string }> = {
  archive: { done: "Archived", verb: "archived", fail: "archive it", where: "" },
  trash: { done: "Moved", verb: "moved", fail: "move it to", where: "Trash" },
  move: { done: "Moved", verb: "moved", fail: "move it to", where: "" },
};

export function WorkspacePage({ context }: WorkspacePageProps) {
  const tenantId = getQueryParam("tenantId") || context.default_tenant_id || "";
  // The cross-surface conversation action verbs (chat / approve / mode), scoped to
  // this tenant. Shared with the plugin panel via the same ConversationActions shape.
  const actions = useMemo(() => browserConversationActions(tenantId), [tenantId]);
  // Transient notices for failed control actions (pause/resume/mode/cancel/approval).
  const { toasts, push: pushToast, dismiss: dismissToast } = useToasts();

  const [branding, setBranding] = useState<Branding>(DEFAULT_BRANDING);
  // The current operator's permission roles — gate which blocked calls they may approve.
  const [userRoles, setUserRoles] = useState<string[]>([]);
  const [runtimeStatus, setRuntimeStatus] = useState<AgentRuntimeBootstrapSummary | null>(null);
  const [providerForm, setProviderForm] = useState<ProviderFormState>({
    base_url: "https://api.openai.com/v1",
    model: "gpt-5.4-mini",
    api_key: "",
  });
  const [providerSaving, setProviderSaving] = useState(false);
  const [providerError, setProviderError] = useState<string | null>(null);

  const [mailboxes, setMailboxes] = useState<MailboxSummary[]>([]);
  const [activeTab, setActiveTab] = useState<SidebarTab>("chats");
  // Domain 13 — the cross-conversation alert stream feeds the Attention tab + its badge.
  const { alerts: attentionAlerts, badge: attentionBadge, upsert: upsertAlert } = useAlertStream(tenantId);
  const [chats, setChats] = useState<ConversationSummary[]>([]);
  const [folders, setFolders] = useState<FolderNode[]>([]);
  const [folderError, setFolderError] = useState<string | null>(null);
  const [creatingChat, setCreatingChat] = useState(false);

  // Mail browsing: which mailbox/folder is open, the message list, and the open message.
  const [currentMailboxId, setCurrentMailboxId] = useState<string | null>(null);
  // The account selected in the sidebar switcher (T07.C3); null until bootstrap
  // picks the first real mailbox.
  const [selectedMailboxId, setSelectedMailboxId] = useState<string | null>(null);
  const [currentFolder, setCurrentFolder] = useState<{ id: string; name: string } | null>(null);
  const [messages, setMessages] = useState<MailMessageSummary[]>([]);
  const [messagesLoading, setMessagesLoading] = useState(false);
  const [messagesNextCursor, setMessagesNextCursor] = useState<string | null>(null);
  const [messagesLoadingMore, setMessagesLoadingMore] = useState(false);
  const [messagesError, setMessagesError] = useState<string | null>(null);
  // How many messages the open folder holds under the current filters (server-reported;
  // null when the provider can't say), the sort/hide choices, and the program's tag names.
  const [messagesTotal, setMessagesTotal] = useState<number | null>(null);
  // The keyword search applied to the open folder's list ("" for none).
  const [mailSearch, setMailSearch] = useState("");
  // Keep the cached copy of the open folder current: streamed previews, pages loaded by
  // scrolling and rows marked read all show when the folder is reopened.
  useEffect(() => {
    const key = folderListKeyRef.current;
    if (!key || messagesLoading || messagesError) return;
    rememberFolderList(key, { messages, nextCursor: messagesNextCursor, total: messagesTotal });
  }, [messages, messagesNextCursor, messagesTotal, messagesLoading, messagesError]);

  // Mail changes anywhere — new mail, a program filing it, a flag set on the phone — reach
  // the server's folder index within a sync; this long poll hears which folders changed so
  // the open list refreshes, stale cached folders are dropped and the sidebar counts update.
  const lastCountsRefreshRef = useRef(0);
  const onMailChangesRef = useRef<(folders: string[], reset: boolean) => void>(() => {});
  onMailChangesRef.current = (folders, reset) => {
    const mailboxId = currentMailboxId;
    if (!mailboxId) return;
    for (const key of [...folderListCache.keys()]) {
      const [cachedMailbox, cachedFolder] = key.split("\u0000");
      if (cachedMailbox === mailboxId && (reset || folders.includes(cachedFolder))) folderListCache.delete(key);
    }
    if (currentFolder && (reset || folders.includes(currentFolder.id))) void refreshCurrentFolderMessages();
    // Counts are a STATUS per folder on the server: at most every 30 seconds.
    const now = Date.now();
    if (now - lastCountsRefreshRef.current > 30_000) {
      lastCountsRefreshRef.current = now;
      void loadFolders(mailboxId);
    }
  };
  useEffect(() => {
    if (!currentMailboxId) return;
    const mailboxId = currentMailboxId;
    const controller = new AbortController();
    let cursor: string | null = null;
    void (async () => {
      while (!controller.signal.aborted) {
        try {
          const query: string = cursor ? `?since=${encodeURIComponent(cursor)}&wait=25` : "";
          const result: MailChanges = await apiRequest<MailChanges>(
            `/api/mail/${encodeURIComponent(mailboxId)}/changes${query}`,
            { tenantId, signal: controller.signal },
          );
          if (!result.cursor) return; // this server keeps no folder index
          if (cursor && (result.reset || result.folders.length)) onMailChangesRef.current(result.folders, result.reset);
          cursor = result.cursor;
        } catch {
          if (controller.signal.aborted) return;
          await new Promise((resolve) => setTimeout(resolve, 5_000)); // server restarting: retry
        }
      }
    })();
    return () => controller.abort();
  }, [currentMailboxId, tenantId]);
  const [folderView, setFolderView] = useState<FolderView>(() => loadFolderView());
  const [programTags, setProgramTags] = useState<string[]>([]);
  // Each folder load takes a number; a response for an older load (a folder the user has
  // already left, or a superseded sort) is dropped instead of overwriting the list.
  const listRequestRef = useRef(0);
  const folderListKeyRef = useRef<string | null>(null);
  // Previews stream in after the list draws (the list itself is headers only); a stream for
  // a folder the user has left is cancelled.
  const previewAbortRef = useRef<AbortController | null>(null);
  // The tag names the automation program can give mail, for the list's "Hide mail tagged" menu.
  useEffect(() => {
    let cancelled = false;
    apiRequest<{ steps?: { declares_tags?: string[] }[] }>("/api/program", { tenantId })
      .then((program) => {
        if (cancelled) return;
        setProgramTags(Array.from(new Set((program.steps || []).flatMap((step) => step.declares_tags || []))));
      })
      .catch(() => {
        /* no program, or not allowed to read it: the menu offers tags seen on loaded mail */
      });
    return () => {
      cancelled = true;
    };
  }, [tenantId]);
  // Which thread (grouping key) is expanded inline, and whether an open is in flight.
  const [openThreadKey, setOpenThreadKey] = useState<string | null>(null);
  // T07.G1: a brief "closing" latch keeps the thread pane mounted so it can animate out
  // (the converging close) before the list returns. Cleared by a timer (or instantly under
  // reduced motion).
  const [threadClosing, setThreadClosing] = useState(false);
  const closeTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  // T07.G4 — during a close transition, the destination list row carries the shared morph
  // name so the thread header morphs back *into* its row (reverse of the open morph).
  // Cleared once the transition settles so a later open never double-tags a row.
  const [morphThreadKey, setMorphThreadKey] = useState<string | null>(null);
  const isMobile = useIsMobile();
  const reducedMotion = useReducedMotion();
  // T07.G2 — pane morph via the View Transitions API (Chromium; degrades to instant).
  const { navigate: viewTransition, enabled: vtEnabled } = useViewTransition();
  // Mobile sidebar drawer (T07.F4): off-canvas below md, static column on md+.
  const [sidebarOpen, setSidebarOpen] = useState(false);
  // Mobile search: below md the toolbar shows only a magnifying-glass icon; tapping it
  // opens the agentic search full-screen. Ignored on md+ (inline toolbar search).
  const [searchMobileOpen, setSearchMobileOpen] = useState(false);
  // Desktop search split: the agent panel's height (draggable divider) and whether the
  // results pane is hidden so the agent conversation gets the whole column.
  const [searchPanelHeight, setSearchPanelHeight] = useState<number>(() => {
    try {
      const raw = localStorage.getItem("ac.search.panelHeight");
      const n = raw ? Number(raw) : NaN;
      return Number.isFinite(n) && n > 120 ? n : 360;
    } catch {
      return 360;
    }
  });
  const [searchResultsHidden, setSearchResultsHidden] = useState(false);
  const searchSplitRef = useRef<HTMLDivElement>(null);
  function startSearchDivider(event: React.MouseEvent) {
    event.preventDefault();
    const startY = event.clientY;
    const startHeight = searchPanelHeight;
    const container = searchSplitRef.current;
    const max = container ? container.clientHeight - 120 : 900;
    const onMove = (e: MouseEvent) => {
      const next = Math.max(140, Math.min(max, startHeight + (e.clientY - startY)));
      setSearchPanelHeight(next);
    };
    const onUp = () => {
      window.removeEventListener("mousemove", onMove);
      window.removeEventListener("mouseup", onUp);
      try {
        localStorage.setItem("ac.search.panelHeight", String(searchSplitRef.current ? searchPanelHeightRef.current : startHeight));
      } catch {
        /* best effort */
      }
    };
    window.addEventListener("mousemove", onMove);
    window.addEventListener("mouseup", onUp);
  }
  const searchPanelHeightRef = useRef(searchPanelHeight);
  searchPanelHeightRef.current = searchPanelHeight;
  const [openingThread, setOpeningThread] = useState(false);

  const [conversationId, setConversationId] = useState<string | null>(null);
  // Live mirrors for the async startup below: it only fills in a conversation / tab nobody
  // has picked yet, so it must see what's current when its slow steps finish.
  const conversationIdRef = useRef(conversationId);
  conversationIdRef.current = conversationId;
  const activeTabRef = useRef(activeTab);
  activeTabRef.current = activeTab;
  // Per-conversation event cache (caching plan #1): switching renders cached events
  // synchronously and the stream resumes from the cached cursor (only new events).
  const { events, appendEvent, clearConversation, cursorFor } = useConversationEvents(conversationId);
  // Thread caches (caching plan #2 + #3): stored emails by conversation id +
  // thread-completion summaries by thread key. threadMessages (the open thread's
  // canonical emails) derives from the cache, so a re-open paints instantly.
  const {
    threadMessages,
    cacheThreadMessages,
    hasThreadMessages,
    completionFor,
    cacheCompletion,
  } = useThreadCache(conversationId);
  // Mirrors openThreadKey for async guards — a background revalidation must only
  // touch view state if the user is still on the thread it was launched for. Synced
  // every render so it tracks all close paths (folder/account switch, collapse).
  const openThreadKeyRef = useRef<string | null>(null);
  openThreadKeyRef.current = openThreadKey;
  // The open conversation's header controls + tool-approval resolution + run cancel.
  // Owns the active conversation summary (set by openThread via setActiveConversation)
  // and refreshes the chats list after a control changes the summary.
  const {
    activeConversation,
    setActiveConversation,
    controlBusy,
    resolveToolApproval,
    cancelRun,
    setConversationMode,
    pauseConversation,
    resumeConversation,
    completeConversation,
  } = useConversationControls({
    tenantId,
    conversationId,
    actions,
    onChanged: () => void loadChats(),
    onError: pushToast,
  });
  // New-message compose modal (T07.B1).
  const [composing, setComposing] = useState(false);
  const [composeSending, setComposeSending] = useState(false);
  const [composeError, setComposeError] = useState<string | null>(null);
  const [ssoBusy, setSsoBusy] = useState(false);

  // Secure-input prompts (mailbox passwords, Graph app secrets) the agent requests
  // but that the operator enters directly — never via the chat stream. Owns the
  // prompt list + form values; delegates post-submit connection re-verification to
  // refreshAfterCredentialChange (the parent's connection core).
  const {
    secureInputs,
    secureBundles,
    secureSingles,
    secureValues,
    setSecureValue,
    secureSubmitting,
    reload: reloadSecureInputs,
    submitSecureInput,
    submitSecureBundle,
  } = useSecureInputs({ tenantId, onAfterSubmit: refreshAfterCredentialChange });

  // Result of the live connection healthcheck (null until first run). The Inbox is
  // gated on this — a verified connection — rather than just settings being present.
  const [connection, setConnection] = useState<MailHealthcheck | null>(null);

  // Agentic inbox search (WS-C) — the four-state machine, ephemeral search
  // conversation + its stream, results/timeline, and reveal target. Kept in its own
  // hook so an active search never disturbs the thread/chat view it overlays.
  const {
    searchState,
    searchDraft,
    setSearchDraft,
    searchSession,
    searchChatInput,
    setSearchChatInput,
    searchSending,
    revealedId,
    searchResults,
    searchTimeline,
    searchAgentWorking,
    searchActive,
    submitSearch,
    sendSearchChat,
    resolveSearchApproval,
    dismissActiveSearch,
    toggleSearchExpand,
    resetSearch,
    openQueueConversationId,
    openQueueConversation,
    leaveQueueConversation,
  } = useAgenticSearch({
    tenantId,
    origin: { folder: currentFolder, mailboxId: currentMailboxId, conversationId },
    onRestoreOrigin: (mailboxId, folder) => {
      setCurrentMailboxId(mailboxId);
      setCurrentFolder(folder);
    },
  });
  // The queued conversation the operator currently has open (Domain 12, T12.3) — the
  // row matching the pinned id, used to render its full working view over the queue.
  const openQueueResult = useMemo(
    () =>
      openQueueConversationId
        ? searchResults.find((r) => r.conversationId === openQueueConversationId) ?? null
        : null,
    [openQueueConversationId, searchResults],
  );
  // Conversation file URLs (exact versions, inline previews) for the timeline's file chips —
  // the open conversation's and the search agent's. The endpoint takes the tenant as a query
  // param because a plain <a download> / <img> can't set the X-Tenant-Id header.
  const fileHref = useMemo(() => conversationFileHref(conversationId, tenantId), [conversationId, tenantId]);
  const searchFileHref = useMemo(
    () => conversationFileHref(searchSession?.conversationId, tenantId),
    [searchSession?.conversationId, tenantId],
  );

  const realMailboxes = useMemo(() => mailboxes.filter((m) => m.mailbox_id !== SYSTEM_MAILBOX_ID), [mailboxes]);
  const graphMailbox = useMemo(() => realMailboxes.find((m) => m.provider === "microsoft_graph" && !m.server_sign_in), [realMailboxes]);
  // The account being viewed — drives inbox/folders/healthcheck. Defaults to the
  // first real mailbox; the sidebar account switcher (T07.C3) changes it.
  const activeMailbox = useMemo(
    () => realMailboxes.find((m) => m.mailbox_id === selectedMailboxId) ?? realMailboxes[0] ?? null,
    [realMailboxes, selectedMailboxId],
  );
  const mailConfigured = connection?.ok === true;
  const mailboxTooltip = mailConfigured
    ? undefined
    : connection?.reason === "no_credential"
      ? "Waiting on the mailbox password"
      : connection?.reason === "connect_failed"
        ? `Connection failed${connection.error ? `: ${connection.error}` : ""}`
        : "Connect a mailbox to enable";

  // New-mail badge: diff-poll for inbound mail once the connection is verified,
  // cleared when the Inbox tab is opened.
  const { newMailCount } = useMailWatch({
    tenantId,
    enabled: mailConfigured,
    inboxActive: activeTab === "inbox",
  });
  // "Sync now" (docs/mail-push.md): the inbox header's check-for-new-mail control, plus a
  // catch-up sync when the window regains focus after a quiet minute. New mail then shows
  // the usual way: a quiet refresh of the open folder.
  const mailSync = useMailSync({
    tenantId,
    mailbox: activeMailbox,
    enabled: mailConfigured,
    onSynced: () => void refreshCurrentFolderMessages(true),
  });

  const eventsEndRef = useRef<HTMLDivElement>(null);
  // The inbox list scroller + the offset stashed when opening a thread, so collapsing
  // back restores the user's place in the list (T07.F1).
  const listScrollRef = useRef<HTMLDivElement>(null);
  const savedListScrollRef = useRef(0);

  const brandingVars = useMemo(
    () =>
      ({
        "--ac-accent": branding.accent,
        "--ac-accent-contrast": branding.accent_contrast,
        "--ac-user-bubble": branding.user_bubble,
        "--ac-user-bubble-text": branding.user_bubble_text,
      }) as React.CSSProperties,
    [branding],
  );

  async function loadBranding() {
    try {
      const payload = await apiRequest<{ branding: Branding }>("/api/config/branding", { tenantId });
      if (payload.branding) setBranding({ ...DEFAULT_BRANDING, ...payload.branding });
    } catch {
      /* keep defaults */
    }
  }

  async function loadCurrentUser() {
    try {
      const me = await apiRequest<{ roles?: string[] }>("/api/me", { tenantId });
      setUserRoles(me.roles || []);
    } catch {
      setUserRoles([]);
    }
  }

  async function loadRuntimeStatus() {
    try {
      const summary = await apiRequest<AgentRuntimeBootstrapSummary>("/api/config/agent-runtime", { tenantId });
      setRuntimeStatus(summary);
      if (summary.model) {
        setProviderForm((prev) => ({ ...prev, model: summary.model!, base_url: summary.base_url || prev.base_url }));
      }
      return summary;
    } catch {
      return null;
    }
  }

  async function saveProvider() {
    setProviderSaving(true);
    setProviderError(null);
    try {
      await apiRequest("/api/config/agent-runtime", {
        method: "POST",
        tenantId,
        body: {
          enabled: true,
          provider: "openai_compatible",
          model: providerForm.model,
          base_url: providerForm.base_url,
        },
      });
      if (providerForm.api_key.trim()) {
        const secureRequests = await apiRequest<{ requests: SecureInputRequest[] }>(
          "/api/setup/secure-input-requests",
          { tenantId },
        );
        for (const req of secureRequests.requests) {
          if (req.metadata?.scope === "agent_runtime") {
            await apiRequest(`/api/setup/secure-input-requests/${encodeURIComponent(req.request_id)}`, {
              method: "POST",
              tenantId,
              body: { value: providerForm.api_key.trim() },
            });
          }
        }
      }
      const updatedStatus = await loadRuntimeStatus();
      if (updatedStatus?.ready) {
        await ensureConversation();
      }
    } catch (err) {
      setProviderError(err instanceof Error ? err.message : "Failed to save provider configuration.");
    } finally {
      setProviderSaving(false);
    }
  }

  async function loadMailboxes() {
    try {
      const payload = await apiRequest<{ mailboxes: MailboxSummary[] }>("/api/mail/mailboxes", { tenantId });
      setMailboxes(payload.mailboxes || []);
      return payload.mailboxes || [];
    } catch {
      return [];
    }
  }

  // A live connection check: opens IMAP/SMTP and authenticates server-side, so the
  // Inbox only enables once the mailbox genuinely works — not merely once settings
  // and a password string exist. Returns true when the connection is verified live.
  async function runHealthcheck(boxes?: MailboxSummary[], targetMailboxId?: string): Promise<boolean> {
    const real = (boxes ?? mailboxes).filter((m) => m.mailbox_id !== SYSTEM_MAILBOX_ID);
    if (!real.length) {
      setConnection({ ok: false, reason: "no_mailbox" });
      return false;
    }
    // Check the requested account, else the selected one if it's present, else the first.
    const target =
      targetMailboxId ??
      (selectedMailboxId && real.some((m) => m.mailbox_id === selectedMailboxId)
        ? selectedMailboxId
        : real[0].mailbox_id);
    try {
      const result = await apiRequest<MailHealthcheck>(
        `/api/mail/${encodeURIComponent(target)}/healthcheck`,
        { method: "POST", tenantId },
      );
      setConnection(result);
      return Boolean(result.ok);
    } catch (err) {
      setConnection({ ok: false, reason: "error", error: err instanceof Error ? err.message : undefined });
      return false;
    }
  }

  async function loadFolders(mailboxId: string): Promise<FolderNode[]> {
    setCurrentMailboxId(mailboxId);
    try {
      // The tree first (one LIST), then again with unread/total counts (a STATUS per
      // folder, a few seconds on a big mailbox) — the sidebar never waits on the counts.
      const payload = await apiRequest<FoldersResponse>(
        `/api/mail/${encodeURIComponent(mailboxId)}/folders?counts=false`,
        { tenantId },
      );
      setFolders(payload.tree || []);
      setFolderError(null);
      void apiRequest<FoldersResponse>(`/api/mail/${encodeURIComponent(mailboxId)}/folders`, { tenantId })
        .then((counted) => {
          if (counted.tree?.length) setFolders(counted.tree);
        })
        .catch(() => {
          /* counts are optional: keep the tree */
        });
      return payload.tree || [];
    } catch (err) {
      // Don't silently swallow: a failed folder load (e.g. Graph 403 — missing
      // Mail.Read consent or no Exchange Online mailbox) is indistinguishable from
      // an empty mailbox unless we surface the provider's reason.
      setFolders([]);
      setFolderError(err instanceof Error ? err.message : "Failed to load folders.");
      return [];
    }
  }

  // Switch the active account (T07.C3): re-verify that mailbox live, reset the browse
  // state, and load its folders. Scopes every mail surface to the chosen account.
  async function selectAccount(mailboxId: string) {
    if (mailboxId === activeMailbox?.mailbox_id) return;
    setSelectedMailboxId(mailboxId);
    setCurrentFolder(null);
    setMailSearch("");
    setOpenThreadKey(null);
    setMessages([]);
    setActiveConversation(null);
    if (await runHealthcheck(mailboxes, mailboxId)) {
      void loadFolders(mailboxId);
    }
  }

  // Open a folder: load its messages into the preview list and collapse any open thread.
  // `inMailbox` is for async callers (startup) whose closure predates the mailbox state.
  async function selectFolder(node: FolderNode, inMailbox?: string) {
    const mailboxId = inMailbox ?? currentMailboxId;
    if (!mailboxId) return;
    setCurrentFolder({ id: node.id, name: node.name });
    setOpenThreadKey(null);
    setMailSearch("");
    await loadFolderList(mailboxId, node.id, folderView, "");
  }

  // Fill in previews for rows that have none yet, as the server reads them (a few at a time,
  // stored on the server so each is read only once).
  function streamPreviews(mailboxId: string, rows: MailMessageSummary[], request: number) {
    const ids = rows.filter((m) => m.preview_pending).map((m) => m.provider_message_id);
    if (!ids.length) return;
    const controller = previewAbortRef.current ?? new AbortController();
    previewAbortRef.current = controller;
    type PreviewLine = { provider_message_id: string; snippet?: string | null; attachment_count?: number; failed?: boolean };
    void apiStreamLines<PreviewLine>(
      `/api/mail/${encodeURIComponent(mailboxId)}/previews`,
      { ids },
      (line) => {
        if (request !== listRequestRef.current) return;
        setMessages((prev) =>
          prev.map((m) =>
            m.provider_message_id !== line.provider_message_id
              ? m
              : {
                  ...m,
                  snippet: line.snippet ?? m.snippet,
                  attachment_count: line.attachment_count ?? m.attachment_count,
                  has_attachments: line.failed ? m.has_attachments : (line.attachment_count ?? 0) > 0,
                  preview_pending: false,
                },
          ),
        );
      },
      { tenantId, signal: controller.signal },
    ).catch(() => {
      /* cancelled, or the provider lists previews itself: rows keep what they have */
    });
  }

  // Load the first page of a folder with the given view (and keyword search), replacing the list.
  async function loadFolderList(mailboxId: string, folderId: string, view: FolderView, search = mailSearch) {
    const request = ++listRequestRef.current;
    previewAbortRef.current?.abort();
    previewAbortRef.current = null;
    const key = folderListKey(mailboxId, folderId, view);
    // Search results stay out of the folder cache: a null key keeps them from being stored.
    folderListKeyRef.current = search ? null : key;
    // A folder opened recently shows what it had straight away; the fetch below refreshes it.
    const cached = search ? undefined : folderListCache.get(key);
    setMessages(cached?.messages ?? []);
    setMessagesTotal(cached?.total ?? null);
    setMessagesNextCursor(cached?.nextCursor ?? null);
    setMessagesError(null);
    setMessagesLoading(!cached);
    try {
      const payload = await apiRequest<{ messages: MailMessageSummary[]; next_cursor?: string | null; total?: number | null }>(
        `/api/mail/${encodeURIComponent(mailboxId)}/messages?folder=${encodeURIComponent(folderId)}&${folderListQuery(view, search)}`,
        { tenantId },
      );
      if (request !== listRequestRef.current) return;
      setMessages(keepStreamedPreviews(payload.messages || [], cached?.messages ?? []));
      setMessagesNextCursor(payload.next_cursor ?? null);
      setMessagesTotal(payload.total ?? null);
      streamPreviews(mailboxId, payload.messages || [], request);
    } catch (err) {
      if (request !== listRequestRef.current) return;
      setMessagesError(err instanceof Error ? err.message : "Failed to load messages.");
    } finally {
      if (request === listRequestRef.current) setMessagesLoading(false);
    }
  }

  // Mark the open folder's unread mail read, in the mailbox (one bulk store on the server).
  async function markFolderRead() {
    const mailboxId = currentMailboxId;
    const folder = currentFolder;
    if (!mailboxId || !folder) return;
    if (!window.confirm(`Mark every unread message in ${folder.name} as read?`)) return;
    try {
      const result = await apiRequest<{ count: number }>(`/api/mail/${encodeURIComponent(mailboxId)}/mark-read`, {
        method: "POST",
        tenantId,
        body: { folder: folder.id },
      });
      setMessages((prev) => prev.map((m) => (m.flags?.read === false ? { ...m, flags: { ...m.flags, read: true } } : m)));
      pushToast(`Marked ${result.count.toLocaleString()} message${result.count === 1 ? "" : "s"} in ${folder.name} read.`);
      void loadFolders(mailboxId);
      if (folderView.hide.includes("read")) void loadFolderList(mailboxId, folder.id, folderView);
    } catch (err) {
      pushToast(err instanceof Error && err.message ? `Couldn't mark them read: ${err.message}` : "Couldn't mark them read.");
    }
  }

  // Where things stand now, for callbacks that outlive the render that made them (a
  // toast's Undo runs seconds later, perhaps after the user opened another folder).
  const latestMailRef = useRef({ mailboxId: currentMailboxId, folderId: currentFolder?.id ?? null, refresh: refreshCurrentFolderMessages });
  latestMailRef.current = { mailboxId: currentMailboxId, folderId: currentFolder?.id ?? null, refresh: refreshCurrentFolderMessages };

  // Drop cached lists of a mailbox's folders (all but `keep`), stale after mail moved.
  function dropCachedFolderLists(mailboxId: string, keep?: string) {
    for (const key of [...folderListCache.keys()]) {
      const [cachedMailbox, cachedFolder] = key.split("\u0000");
      if (cachedMailbox === mailboxId && cachedFolder !== keep) folderListCache.delete(key);
    }
  }

  // Put rows back in the list (newest first), skipping any already there.
  function restoreRows(rows: MailMessageSummary[]) {
    if (!rows.length) return;
    setMessages((prev) => {
      const present = new Set(prev.map((m) => m.provider_message_id));
      return [...prev, ...rows.filter((m) => !present.has(m.provider_message_id))].sort(newestFirst);
    });
    setMessagesTotal((total) => (total == null ? total : total + rows.length));
  }

  // Leave the open thread for the list at once (no close animation, no list refresh: the
  // caller has just changed the list itself and a refresh could race its request).
  function closeThreadNow() {
    if (closeTimerRef.current) {
      clearTimeout(closeTimerRef.current);
      closeTimerRef.current = null;
    }
    setThreadClosing(false);
    setOpenThreadKey(null);
  }

  // Archive, trash or move messages of the open folder (a dragged thread, the open
  // thread's toolbar). The rows leave the list at once; any the server couldn't take come
  // back, with a toast. What did go can be undone from the toast: each message is moved
  // back to this folder by the id the server says it has now.
  async function relocateMessages(ids: string[], how: Relocation) {
    const mailboxId = currentMailboxId;
    const source = currentFolder;
    if (!mailboxId || !source) return;
    if (how.kind === "move" && how.target.id === source.id) return;
    const wanted = new Set(ids);
    const moving = messages.filter((m) => wanted.has(m.provider_message_id));
    if (!moving.length) return;
    const request = listRequestRef.current;
    const movingIds = new Set(moving.map((m) => m.provider_message_id));
    if (openedThread?.messages.some((m) => movingIds.has(m.provider_message_id))) closeThreadNow();
    setMessages((prev) => prev.filter((m) => !movingIds.has(m.provider_message_id)));
    setMessagesTotal((total) => (total == null ? total : Math.max(0, total - moving.length)));

    const results = await Promise.allSettled(
      moving.map((m) =>
        apiRequest<{ provider_message_id?: string | null }>(
          `/api/mail/${encodeURIComponent(mailboxId)}/messages/${encodeURIComponent(m.provider_message_id)}/${how.kind}`,
          how.kind === "move" ? { method: "POST", tenantId, body: { folder: how.target.id } } : { method: "POST", tenantId },
        ),
      ),
    );
    const failed = moving.filter((_, i) => results[i].status === "rejected");
    const moved: MovedMessage[] = moving.flatMap((row, i) => {
      const result = results[i];
      return result.status === "fulfilled" ? [{ row, at: result.value?.provider_message_id ?? null }] : [];
    });

    // The destination's cached list is stale now (the source's follows `messages`).
    if (moved.length) {
      dropCachedFolderLists(mailboxId, source.id);
      void loadFolders(mailboxId);
    }
    const words = RELOCATION_WORDS[how.kind];
    const where = how.kind === "move" ? how.target.name : words.where;
    const undo = moved.some((m) => m.at)
      ? { label: "Undo", onClick: () => void undoRelocation(mailboxId, source, moved) }
      : undefined;

    if (failed.length) {
      // Put the rows back only if the user is still on the folder they came from.
      if (request === listRequestRef.current) restoreRows(failed);
      const reason = results.find((r): r is PromiseRejectedResult => r.status === "rejected")?.reason;
      const detail = reason instanceof Error && reason.message ? `: ${reason.message}` : ".";
      pushToast(
        moved.length
          ? `${words.done} ${moved.length} of ${moving.length} messages${where ? ` to ${where}` : ""}; the rest couldn't be ${words.verb}${detail}`
          : `Couldn't ${words.fail}${where ? ` ${where}` : ""}${detail}`,
        "error",
        { action: undo, timeoutMs: 8000 },
      );
      return;
    }
    pushToast(
      moved.length === 1
        ? `${words.done}${where ? ` to ${where}` : ""}.`
        : `${words.done} ${moved.length} messages${where ? ` to ${where}` : ""}.`,
      "info",
      { action: undo, timeoutMs: undo ? 8000 : undefined },
    );
  }

  // Undo a relocation: move each message back to the folder it came from.
  async function undoRelocation(mailboxId: string, source: { id: string; name: string }, moved: MovedMessage[]) {
    const results = await Promise.allSettled(
      moved.map(({ at }) =>
        at
          ? apiRequest<{ provider_message_id?: string | null }>(
              `/api/mail/${encodeURIComponent(mailboxId)}/messages/${encodeURIComponent(at)}/move`,
              { method: "POST", tenantId, body: { folder: source.id } },
            )
          : Promise.reject(new Error("the mail server didn't say where it went")),
      ),
    );
    const back = moved.flatMap(({ row }, i) => {
      const result = results[i];
      // Rows come back under the id they have now; one whose new id is unknown comes
      // back with the folder refresh below instead.
      const id = result.status === "fulfilled" ? result.value?.provider_message_id : null;
      return id ? [{ ...row, provider_message_id: id }] : [];
    });
    const undone = results.filter((r) => r.status === "fulfilled").length;
    const latest = latestMailRef.current;
    if (undone && latest.mailboxId === mailboxId) {
      dropCachedFolderLists(mailboxId, latest.folderId === source.id ? source.id : undefined);
      void loadFolders(mailboxId);
      if (latest.folderId === source.id) {
        restoreRows(back);
        void latest.refresh(true);
      }
    }
    if (undone < moved.length) {
      const reason = results.find((r): r is PromiseRejectedResult => r.status === "rejected")?.reason;
      const detail = reason instanceof Error && reason.message ? `: ${reason.message}` : ".";
      pushToast(
        undone
          ? `Moved ${undone} of ${moved.length} messages back to ${source.name}; the rest couldn't be${detail}`
          : `Couldn't move it back to ${source.name}${detail}`,
      );
      return;
    }
    pushToast(`Moved back to ${source.name}.`, "info");
  }

  // Mail dragged from the list onto a sidebar folder, or "Move to…" in the thread toolbar.
  function moveMessagesToFolder(target: FolderNode, ids: string[]) {
    return relocateMessages(ids, { kind: "move", target });
  }

  // Mark a thread read or unread: every message of it in this folder that isn't already.
  // Marking the open thread unread returns to the list, or seeing it would mark it read.
  async function setThreadRead(thread: MailThread, read: boolean) {
    const mailboxId = currentMailboxId;
    if (!mailboxId) return;
    const changing = thread.messages.filter((m) => (m.flags?.read !== false) !== read);
    const targets = changing.length ? changing : thread.messages;
    const prior = new Map(targets.map((m) => [m.provider_message_id, m.flags]));
    if (!read && thread.key === openThreadKey) closeThreadNow();
    setMessages((prev) =>
      prev.map((m) => (prior.has(m.provider_message_id) ? { ...m, flags: { ...m.flags, read } } : m)),
    );
    try {
      await apiRequest(`/api/mail/${encodeURIComponent(mailboxId)}/mark-read`, {
        method: "POST",
        tenantId,
        body: { ids: [...prior.keys()], read },
      });
      void loadFolders(mailboxId);
      if (folderView.hide.includes(read ? "read" : "unread")) void refreshCurrentFolderMessages();
    } catch (err) {
      setMessages((prev) =>
        prev.map((m) => (prior.has(m.provider_message_id) ? { ...m, flags: prior.get(m.provider_message_id) } : m)),
      );
      const detail = err instanceof Error && err.message ? `: ${err.message}` : ".";
      pushToast(`Couldn't mark it ${read ? "read" : "unread"}${detail}`);
    }
  }

  // Star a thread (its newest message, as most mail apps do) or unstar it (every starred
  // message of it), via the per-message flags patch.
  async function setThreadStarred(thread: MailThread, starred: boolean) {
    const mailboxId = currentMailboxId;
    if (!mailboxId) return;
    const targets = starred ? [thread.latest] : thread.messages.filter((m) => m.flags?.starred);
    if (!targets.length) return;
    const prior = new Map(targets.map((m) => [m.provider_message_id, m.flags]));
    setMessages((prev) =>
      prev.map((m) => (prior.has(m.provider_message_id) ? { ...m, flags: { ...m.flags, starred } } : m)),
    );
    const results = await Promise.allSettled(
      targets.map((m) =>
        apiRequest(
          `/api/mail/${encodeURIComponent(mailboxId)}/messages/${encodeURIComponent(m.provider_message_id)}/flags`,
          { method: "POST", tenantId, body: { flags: { starred } } },
        ),
      ),
    );
    const failed = new Set(targets.filter((_, i) => results[i].status === "rejected").map((m) => m.provider_message_id));
    if (failed.size) {
      setMessages((prev) =>
        prev.map((m) => (failed.has(m.provider_message_id) ? { ...m, flags: prior.get(m.provider_message_id) } : m)),
      );
      const reason = results.find((r): r is PromiseRejectedResult => r.status === "rejected")?.reason;
      const detail = reason instanceof Error && reason.message ? `: ${reason.message}` : ".";
      pushToast(`Couldn't ${starred ? "star" : "unstar"} it${detail}`);
      return;
    }
    if (folderView.hide.includes(starred ? "flagged" : "unflagged")) void refreshCurrentFolderMessages();
  }

  // --- Folder management (sidebar): create, rename, delete. Each throws the server's refusal
  // so the sidebar can show it in place; the tree reloads after a change.
  function forgetCachedFolderLists(mailboxId: string, folderIds: Iterable<string>) {
    const gone = new Set(folderIds);
    for (const key of [...folderListCache.keys()]) {
      const [cachedMailbox, cachedFolder] = key.split("\u0000");
      if (cachedMailbox === mailboxId && gone.has(cachedFolder)) folderListCache.delete(key);
    }
  }

  async function createFolder(name: string, parent: FolderNode | null) {
    const mailboxId = currentMailboxId;
    if (!mailboxId) return;
    await apiRequest(`/api/mail/${encodeURIComponent(mailboxId)}/folders`, {
      method: "POST",
      tenantId,
      body: { name, parent_id: parent?.id ?? null },
    });
    await loadFolders(mailboxId);
    pushToast(parent ? `Created ${name} in ${parent.name}.` : `Created ${name}.`, "info");
  }

  async function renameFolder(node: FolderNode, name: string) {
    const mailboxId = currentMailboxId;
    if (!mailboxId) return;
    const result = await apiRequest<{ folder_id: string }>(
      `/api/mail/${encodeURIComponent(mailboxId)}/folders/${encodeURIComponent(node.id)}`,
      { method: "PATCH", tenantId, body: { name } },
    );
    const affected = folderSubtreeIds(node);
    forgetCachedFolderLists(mailboxId, affected);
    const tree = await loadFolders(mailboxId);
    pushToast(`Renamed ${node.name} to ${name}.`, "info");
    // The open folder was this one or inside it: follow it to its new name (IMAP, Gmail and
    // the sandbox address folders by path, so the id changes with the name; Outlook's not).
    const open = currentFolder;
    if (!open || !affected.includes(open.id)) return;
    const movedId = result.folder_id === node.id ? open.id : result.folder_id + open.id.slice(node.id.length);
    const target = flattenFolders(tree).find((n) => n.id === movedId);
    if (!target) return void openFallbackFolder(mailboxId, tree);
    if (target.id === open.id) setCurrentFolder({ id: target.id, name: target.name });
    else void selectFolder(target, mailboxId);
  }

  async function deleteFolder(node: FolderNode) {
    const mailboxId = currentMailboxId;
    if (!mailboxId) return;
    await apiRequest(`/api/mail/${encodeURIComponent(mailboxId)}/folders/${encodeURIComponent(node.id)}`, {
      method: "DELETE",
      tenantId,
    });
    const affected = folderSubtreeIds(node);
    forgetCachedFolderLists(mailboxId, affected);
    const tree = await loadFolders(mailboxId);
    pushToast(`Deleted ${node.name}.`, "info");
    // The open folder is gone: show the Inbox instead.
    if (currentFolder && affected.includes(currentFolder.id)) openFallbackFolder(mailboxId, tree);
  }

  function openFallbackFolder(mailboxId: string, tree: FolderNode[]) {
    const flat = flattenFolders(tree);
    const inbox = flat.find((n) => n.name.toLowerCase() === "inbox") ?? flat[0];
    if (inbox) void selectFolder(inbox, mailboxId);
    else {
      setCurrentFolder(null);
      setMessages([]);
    }
  }

  function searchMail(search: string) {
    setMailSearch(search);
    if (currentMailboxId && currentFolder) void loadFolderList(currentMailboxId, currentFolder.id, folderView, search);
  }

  function changeFolderView(next: FolderView) {
    setFolderView(next);
    saveFolderView(next);
    if (currentMailboxId && currentFolder) void loadFolderList(currentMailboxId, currentFolder.id, next);
  }

  // Quietly re-fetch the current folder's messages (no loading flash) so list-level state
  // — e.g. unread StatusDots after a thread is marked viewed (T07.F6) — refreshes when the
  // user returns to the list.
  // Append the next page of the open folder (the list is not capped at one page).
  async function loadMoreMessages() {
    const mailboxId = currentMailboxId;
    if (!mailboxId || !currentFolder || !messagesNextCursor || messagesLoadingMore) return;
    const request = listRequestRef.current;
    setMessagesLoadingMore(true);
    try {
      const payload = await apiRequest<{ messages: MailMessageSummary[]; next_cursor?: string | null }>(
        `/api/mail/${encodeURIComponent(mailboxId)}/messages?folder=${encodeURIComponent(currentFolder.id)}&${folderListQuery(folderView, mailSearch)}&cursor=${encodeURIComponent(messagesNextCursor)}`,
        { tenantId },
      );
      if (request !== listRequestRef.current) return;
      setMessages((prev) => {
        const seen = new Set(prev.map((m) => m.provider_message_id));
        return [...prev, ...(payload.messages || []).filter((m) => !seen.has(m.provider_message_id))];
      });
      streamPreviews(mailboxId, payload.messages || [], request);
      setMessagesNextCursor(payload.next_cursor ?? null);
    } finally {
      setMessagesLoadingMore(false);
    }
  }

  async function refreshCurrentFolderMessages(fresh = false) {
    const mailboxId = currentMailboxId;
    if (!mailboxId || !currentFolder) return;
    const request = listRequestRef.current;
    // Re-read as many rows as are loaded (up to the API's 200), so a refresh after the user
    // scrolled down doesn't drop the pages they loaded.
    const pageSize = Math.min(200, Math.max(50, messages.length));
    try {
      const payload = await apiRequest<{ messages: MailMessageSummary[]; next_cursor?: string | null; total?: number | null }>(
        `/api/mail/${encodeURIComponent(mailboxId)}/messages?folder=${encodeURIComponent(currentFolder.id)}&${folderListQuery(folderView, mailSearch)}&page_size=${pageSize}${fresh ? "&fresh=true" : ""}`,
        { tenantId },
      );
      if (request !== listRequestRef.current) return;
      // Keep previews already streamed into rows the server hasn't stored yet.
      setMessages((prev) => keepStreamedPreviews(payload.messages || [], prev));
      setMessagesNextCursor(payload.next_cursor ?? null);
      setMessagesTotal(payload.total ?? null);
      streamPreviews(mailboxId, payload.messages || [], request);
    } catch {
      /* keep the current list on a transient error */
    }
  }

  // Load the open conversation's stored emails into the thread cache — the canonical
  // source the thread timeline renders from (records carry the provider id for
  // body/reply). threadMessages derives from this cache, so the view updates on write.
  async function loadThreadMessages(targetConversationId: string) {
    try {
      const payload = await apiRequest<{ messages: ThreadMessage[] }>(
        `/api/conversations/${encodeURIComponent(targetConversationId)}/messages`,
        { tenantId },
      );
      cacheThreadMessages(targetConversationId, payload.messages || []);
    } catch {
      cacheThreadMessages(targetConversationId, []);
    }
  }

  // Thread-complete a thread from the mailserver (so we hold the whole thread, keyed
  // on our oldest message — not a provider id) and cache the resulting summary by
  // thread key (caching plan #3). Returns the summary, or null if completion failed.
  async function completeThread(mailboxId: string, thread: MailThread): Promise<ConversationSummary | null> {
    const result = await apiRequest<{ conversation: ConversationSummary | null }>(
      `/api/mail/${encodeURIComponent(mailboxId)}/messages/${encodeURIComponent(thread.latest.provider_message_id)}/conversation`,
      { method: "POST", tenantId },
    );
    const summary = result.conversation ?? null;
    if (summary) cacheCompletion(thread.key, summary);
    return summary;
  }

  // Background refresh for a thread opened from cache: re-run completion (catches
  // newly-arrived mail) and reload its stored emails, but only apply to the view if
  // the user is still on this thread — otherwise just keep the caches warm.
  async function revalidateThread(mailboxId: string, thread: MailThread) {
    try {
      const summary = await completeThread(mailboxId, thread);
      const convId = summary?.conversation_id ?? null;
      const stillOpen = openThreadKeyRef.current === thread.key;
      if (stillOpen && summary) setActiveConversation(summary);
      if (convId) await loadThreadMessages(convId);
    } catch {
      /* keep the cached content; the next open revalidates again */
    }
  }

  // Open a thread. Caching plan #2/#3: when the thread-completion summary *and* its
  // stored emails are both cached, paint instantly from cache and revalidate in the
  // background. Otherwise show the loading screen while we complete + load cold.
  async function openThread(thread: MailThread) {
    const mailboxId = currentMailboxId;
    if (!mailboxId || openingThread) return;
    // Cancel any in-flight close animation so re-opening doesn't get clobbered.
    if (closeTimerRef.current) {
      clearTimeout(closeTimerRef.current);
      closeTimerRef.current = null;
    }
    // Forward navigation: morph the pane (VT) or settle in via CSS enter (T07.G1/G2).
    viewTransition(
      () => {
        setThreadClosing(false);
        setOpenThreadKey(thread.key);
      },
      { direction: "forward" },
    );

    const cachedSummary = completionFor(thread.key);
    const cachedConvId = cachedSummary?.conversation_id ?? null;
    if (cachedSummary && cachedConvId && hasThreadMessages(cachedConvId)) {
      // Instant open — cached emails derive from the conversation id; the SSE stream
      // resumes from the event cache. Revalidate off the critical path.
      setConversationId(cachedConvId);
      setActiveConversation(cachedSummary);
      setOpeningThread(false);
      void revalidateThread(mailboxId, thread);
      return;
    }

    // Cold (or partially-cached) open. Clear the prior conversation's state
    // *synchronously* — otherwise the pane renders a mix of two threads (new subject
    // over the prior thread's emails/timeline/controls). Nulling conversationId also
    // tears down the prior SSE stream and empties the cache-derived events/emails.
    setOpeningThread(true);
    setConversationId(null);
    setActiveConversation(null);
    try {
      const summary = await completeThread(mailboxId, thread);
      const convId = summary?.conversation_id ?? null;
      setConversationId(convId);
      setActiveConversation(summary);
      if (convId) await loadThreadMessages(convId);
    } catch {
      // Fall back to a pure mail view (no agentic overlay) if completion fails.
      setConversationId(null);
      setActiveConversation(null);
    } finally {
      setOpeningThread(false);
    }
  }

  function finalizeClose() {
    if (closeTimerRef.current) {
      clearTimeout(closeTimerRef.current);
      closeTimerRef.current = null;
    }
    setThreadClosing(false);
    setOpenThreadKey(null);
    // Reflect any read-state change (T07.F6) in the list dots on return.
    void refreshCurrentFolderMessages();
  }

  function closeThread() {
    if (threadClosing) return;
    if (vtEnabled) {
      // Back navigation: the View Transition animates the pane swap (no closing latch).
      // Tag the destination row so the thread header morphs back into it (T07.G4), then
      // clear the tag once the morph settles.
      setMorphThreadKey(openThreadKey);
      viewTransition(finalizeClose, { direction: "back" });
      window.setTimeout(() => setMorphThreadKey(null), 450);
      return;
    }
    if (reducedMotion) {
      finalizeClose();
      return;
    }
    // Fallback (no VT): play the exit while the pane stays mounted, then finalize.
    setThreadClosing(true);
    closeTimerRef.current = setTimeout(finalizeClose, 200);
  }

  // Clear a pending close timer if the page unmounts mid-animation.
  useEffect(() => () => {
    if (closeTimerRef.current) clearTimeout(closeTimerRef.current);
  }, []);

  // Mark the open conversation viewed (T07.F6) once its latest content is on-screen. Bumps
  // the server's last_viewed_at, clearing both mail unread_count and agent_unread (so the
  // StatusDot settles to "read"). Guarded by a per-(conversation, event-count) signature so
  // we POST once per batch of new content seen — not on every scroll tick. Best-effort.
  const viewedSigRef = useRef<string>("");
  // Signature = the newest *content* event. Counting every event (including the
  // system.conversation_viewed row this very POST appends) re-armed the POST on its own
  // echo and looped for as long as the thread stayed open.
  const lastContentEventId = (() => {
    for (let i = events.length - 1; i >= 0; i -= 1) {
      if (events[i].type !== "system.conversation_viewed") return events[i].id ?? `${i}`;
    }
    return "";
  })();
  const markConversationViewed = useCallback(() => {
    if (!conversationId) return;
    const sig = `${conversationId}:${lastContentEventId}`;
    if (viewedSigRef.current === sig) return;
    viewedSigRef.current = sig;
    void apiRequest(`/api/conversations/${encodeURIComponent(conversationId)}/view`, {
      method: "POST",
      tenantId,
      body: { host: "workspace" },
    })
      .then(() => {
        // The server marked the thread's mail read in the mailbox; show it read here too.
        setMessages((prev) =>
          prev.map((m) =>
            m.conversation?.conversation_id === conversationId && m.flags?.read === false
              ? { ...m, flags: { ...m.flags, read: true } }
              : m,
          ),
        );
        void loadChats();
      })
      .catch(() => {
        // Best-effort; the next time the bottom is seen (new event count) retries.
        viewedSigRef.current = "";
      });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [conversationId, lastContentEventId, tenantId]);

  // Direct reply to a single email in the open thread (POST /reply) from the rich
  // DraftEditor; refresh stored emails so the sent message appears inline.
  async function replyToMessage(providerMessageId: string, draft: DraftSubmit) {
    const mailboxId = currentMailboxId;
    if (!mailboxId) return;
    await apiRequest(`/api/mail/${encodeURIComponent(mailboxId)}/reply`, {
      method: "POST",
      tenantId,
      body: {
        in_reply_to_message_id: providerMessageId,
        to: draft.to,
        cc: draft.cc,
        bcc: draft.bcc,
        subject: draft.subject || undefined,
        body: draft.bodyText,
        body_html: draft.bodyHtml,
        attachments: draft.attachments,
      },
    });
    if (conversationId) await loadThreadMessages(conversationId);
  }

  // Forward a single email (POST /forward) with the DraftEditor's note as the prepended
  // body. The provider references the original; recipients come from the draft.
  async function forwardMessage(providerMessageId: string, draft: DraftSubmit) {
    const mailboxId = currentMailboxId;
    if (!mailboxId) return;
    await apiRequest(`/api/mail/${encodeURIComponent(mailboxId)}/forward`, {
      method: "POST",
      tenantId,
      body: {
        original_message_id: providerMessageId,
        to: draft.to,
        cc: draft.cc,
        body_prepended: draft.bodyText || undefined,
        attachments: draft.attachments,
      },
    });
    if (conversationId) await loadThreadMessages(conversationId);
  }

  // Send a brand-new message composed in the modal (T07.B1). Sends from the active
  // account; on success closes the modal. The sent copy lands in the account's Sent
  // folder.
  async function sendNewMessage(draft: DraftSubmit) {
    if (!activeMailbox || composeSending) return;
    setComposeSending(true);
    setComposeError(null);
    try {
      await apiRequest(`/api/mail/${encodeURIComponent(activeMailbox.mailbox_id)}/send`, {
        method: "POST",
        tenantId,
        body: {
          to: draft.to,
          cc: draft.cc,
          bcc: draft.bcc,
          subject: draft.subject,
          body: draft.bodyText,
          body_html: draft.bodyHtml,
          attachments: draft.attachments,
        },
      });
      setComposing(false);
      void loadChats();
    } catch (err) {
      setComposeError(err instanceof Error ? err.message : "Failed to send.");
    } finally {
      setComposeSending(false);
    }
  }

  async function loadChats() {
    try {
      const payload = await apiRequest<{ conversations: ConversationSummary[] }>(
        "/api/conversations?kind=chat&limit=50",
        { tenantId },
      );
      const list = payload.conversations || [];
      setChats(list);
      return list;
    } catch {
      return [];
    }
  }

  // Create a fresh chat and let the AGENT take the first turn (greeting + onboarding)
  // via the start trigger — no canned user message required.
  async function createChat() {
    if (creatingChat) return null;
    setCreatingChat(true);
    try {
      const result = await apiRequest<{ conversation: ConversationSummary }>("/api/conversations", {
        method: "POST",
        tenantId,
        body: { subject: "New chat", mailbox_id: SYSTEM_MAILBOX_ID },
      });
      const id = result.conversation.conversation_id;
      // Show the new chat immediately; the agent's greeting streams in over SSE.
      clearConversation(id);
      setConversationId(id);
      setActiveTab("chats");
      setCreatingChat(false);
      void loadChats();
      await apiRequest(`/api/conversations/${encodeURIComponent(id)}/start`, {
        method: "POST",
        tenantId,
        body: { reason: "Start a new conversation" },
      });
      return id;
    } finally {
      setCreatingChat(false);
    }
  }

  // On first ready load: resume the most recent chat, or open a fresh one (agent greets).
  async function ensureConversation() {
    const list = await loadChats();
    if (list.length) {
      setConversationId(list[0].conversation_id);
      return list[0].conversation_id;
    }
    return await createChat();
  }

  // After any credential change, re-verify the connection and, if it works, load
  // the inbox folders so the tab flips without a reload. Passed to useSecureInputs as
  // its post-submit hook and reused by the SSO flow.
  async function refreshAfterCredentialChange() {
    const boxes = await loadMailboxes();
    if (await runHealthcheck(boxes)) {
      const real = boxes.filter((m) => m.mailbox_id !== SYSTEM_MAILBOX_ID);
      if (real[0]) void loadFolders(real[0].mailbox_id);
    }
  }

  // Begin interactive Microsoft sign-in by navigating the whole tab to Microsoft
  // (MSAL redirect flow — no popup, no popup-blocker). The page unloads; the return
  // is handled on next load by the resume effect below.
  async function beginSso(mailboxId: string) {
    if (ssoBusy) return;
    setSsoBusy(true);
    try {
      const descriptor = await apiRequest<SsoDescriptor>(
        `/api/mail/${encodeURIComponent(mailboxId)}/sso-descriptor`,
        { tenantId },
      );
      if (!descriptor.ready) {
        setConnection({ ok: false, reason: descriptor.reason, error: descriptor.error });
        setSsoBusy(false);
        return;
      }
      await startSsoRedirect(descriptor, { mailboxId, tenantId, conversationId });
      // Navigation started — nothing after this runs.
    } catch (err) {
      setConnection({ ok: false, reason: "sso_failed", error: err instanceof Error ? err.message : "Sign-in failed." });
      setSsoBusy(false);
    }
  }

  // Manual retry after an auto-launch that didn't connect: clear the once-per-session
  // guard and start sign-in again.
  function retrySso(mailboxId: string) {
    clearSsoState();
    void beginSso(mailboxId);
  }

  // ── Search lifecycle ─────────────────────────────────────────────────────

  // A reload must land the user back where they were (tab + folder + chat); if that state
  // is gone, the inbox folder — never a folderless "select a folder" screen.
  const viewStateKey = `ac.workspace.${tenantId}`;
  function readSavedView(): { tab?: SidebarTab; folderId?: string; folderName?: string; conversationId?: string } {
    try {
      const raw = localStorage.getItem(viewStateKey);
      return raw ? (JSON.parse(raw) as ReturnType<typeof readSavedView>) : {};
    } catch {
      return {};
    }
  }
  // Persisting waits until startup has read the saved view: the mount-time write (tab
  // "chats", no conversation) used to wipe it before the async startup got there, so a
  // reload never actually came back to the chat that was open.
  const viewRestoredRef = useRef(false);
  useEffect(() => {
    if (!viewRestoredRef.current) return;
    try {
      localStorage.setItem(
        viewStateKey,
        JSON.stringify({ tab: activeTab, folderId: currentFolder?.id, folderName: currentFolder?.name, conversationId }),
      );
    } catch {
      /* private mode etc. — best effort */
    }
  }, [viewStateKey, activeTab, currentFolder, conversationId]);

  // A notification tapped while the workspace is already open (lib/notify.ts): open its
  // conversation in place. A link for another workspace loads that workspace instead.
  useEffect(() => {
    return listenForOpenRequests(({ url, tenantId: linkTenant, conversationId: linked }) => {
      if (linkTenant && tenantId && linkTenant !== tenantId) {
        window.location.assign(url.toString());
        return;
      }
      if (!linked) {
        setActiveTab("attention");
        return;
      }
      setConversationId(linked);
      setActiveTab("chats");
      setSidebarOpen(false);
    });
  }, [tenantId]);

  useEffect(() => {
    // StrictMode runs this twice in dev; only the live run may steer the view. (A stale run
    // finishing later snapped the selection back after the user had already moved on.)
    let cancelled = false;
    void loadBranding();
    void loadCurrentUser();
    void loadRuntimeStatus().then(async (status) => {
      if (cancelled) return;
      const saved = readSavedView();
      viewRestoredRef.current = true;
      if (!status?.ready) return;
      // Back from a hosted-tool sign-in that had to run in this tab (popup blocked): reopen
      // the conversation it started from (features/connections/useMcpSignIn).
      const resume = takeMcpSignInResume(tenantId);
      const tabAtStart = activeTabRef.current;

      // The conversation doesn't depend on the (possibly slow) mail checks below, so it is
      // settled first: the sign-in's conversation, else the chat open before the reload, else
      // the most recent chat, else a new one. Startup only fills in — it never replaces a
      // conversation picked meanwhile (a sidebar click, an opened thread).
      let resumed = false;
      let chosen: string | null = null;
      if (resume?.conversationId && conversationIdRef.current === null) {
        chosen = resume.conversationId;
        setConversationId(chosen);
        setActiveTab("chats");
        resumed = true;
      }
      // Opened from a notification (lib/notify.ts alertUrl): go straight to its conversation.
      // The parameter is dropped from the address so a later reload resumes normally.
      const linked = getQueryParam("conversation");
      if (linked) {
        const url = new URL(window.location.href);
        url.searchParams.delete("conversation");
        window.history.replaceState(window.history.state, "", url);
        if (!resumed && conversationIdRef.current === null) {
          chosen = linked;
          setConversationId(chosen);
          setActiveTab("chats");
          resumed = true;
        }
      }
      const list = await loadChats();
      if (cancelled) return;
      if (!resumed && conversationIdRef.current === null) {
        const savedChat = list.find((c) => c.conversation_id === saved.conversationId);
        chosen = (savedChat ?? list[0])?.conversation_id ?? null;
        if (chosen) setConversationId(chosen);
        else chosen = await createChat();
      }

      const boxes = await loadMailboxes();
      if (cancelled) return;
      const real = boxes.filter((m) => m.mailbox_id !== SYSTEM_MAILBOX_ID);
      // Back from connecting a mailbox: land in it, or say on Connections why it didn't work.
      const connected = mailboxConnectOutcome();
      if (connected?.error) setActiveTab("connections");
      const target = (real.find((m) => m.mailbox_id === connected?.mailboxId) ?? real[0])?.mailbox_id ?? null;
      setSelectedMailboxId(target);
      const connectionWorks = await runHealthcheck(boxes, target ?? undefined);
      if (cancelled) return;
      // The landing tab — unless the sign-in resume chose Chats, or the user moved on while
      // the mail check ran (switched tabs, or opened another conversation).
      if (!resumed && activeTabRef.current === tabAtStart && conversationIdRef.current === chosen) {
        // --- connections --- back from a same-tab sign-in started on Connections lands there.
        const savedTab = connected
          ? (connected.error ? "connections" : "inbox")
          : !resume?.conversationId && resume?.view === "connections" ? "connections" : saved.tab;
        const wantsChats =
          savedTab === "chats" || savedTab === "automation" || savedTab === "attention" || savedTab === "connections";
        setActiveTab(connectionWorks && !wantsChats ? "inbox" : (savedTab && savedTab !== "inbox" ? savedTab : "chats"));
      }
      if (connectionWorks && target) {
        const tree = await loadFolders(target);
        if (cancelled) return;
        const flat: FolderNode[] = [];
        const walk = (nodes: FolderNode[]) => nodes.forEach((n) => { flat.push(n); walk(n.children || []); });
        walk(tree);
        const restored = saved.folderId ? flat.find((n) => n.id === saved.folderId) : undefined;
        const inbox = flat.find((n) => n.name.toLowerCase() === "inbox") ?? flat[0];
        const pick = restored ?? inbox;
        if (pick) void selectFolder(pick, target);
      }
    });
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [tenantId]);

  // T07.A1 — live event delivery over SSE, replacing the old 3s event poll. The
  // hook resets on conversation switch and tails new events as they're appended.
  const { streamHealth, retry: retryStream } = useEventStream({
    conversationId,
    tenantId,
    // Events live in the conversation cache now; only the per-conversation
    // transient (the type-ahead queue) resets on switch.
    onReset: () => resetQueued(),
    onEvent: appendEvent,
    initialCursor: cursorFor(conversationId),
  });

  // Secure-input prompts and agent-driven branding aren't carried on the event
  // stream, so a light poll still picks them up while a conversation is open.
  useEffect(() => {
    if (!conversationId) return;
    void reloadSecureInputs();
    const id = setInterval(() => {
      void reloadSecureInputs();
      void loadBranding();
    }, 4000);
    return () => clearInterval(id);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [conversationId]);

  // Returning from the Microsoft sign-in redirect: capture the token, store it, and
  // re-verify the connection so the Inbox flips — no button or popup involved.
  useEffect(() => {
    const resume = pendingSsoResume();
    if (!resume) return;
    let cancelled = false;
    setSsoBusy(true);
    void (async () => {
      try {
        const descriptor = await apiRequest<SsoDescriptor>(
          `/api/mail/${encodeURIComponent(resume.mailboxId)}/sso-descriptor`,
          { tenantId: resume.tenantId },
        );
        const token = await completeSsoRedirect(descriptor);
        clearSsoState();
        if (cancelled) return;
        if (token) {
          const result = await apiRequest<MailHealthcheck>(
            `/api/mail/${encodeURIComponent(resume.mailboxId)}/sso-callback`,
            {
              method: "POST",
              tenantId: resume.tenantId,
              // Carry the originating chat so the backend can wake the agent to
              // confirm/celebrate once the mailbox verifies live.
              body: { ...token, conversation_id: resume.conversationId ?? null },
            },
          );
          setConnection(result);
          await refreshAfterCredentialChange();
        } else {
          // MSAL returned without a fresh token (e.g. consent was already granted and
          // the redirect carried no new code). The connection may already be live —
          // re-verify so the Inbox flips instead of staying stuck disabled.
          await refreshAfterCredentialChange();
        }
      } catch (err) {
        clearSsoState();
        if (!cancelled) {
          setConnection({ ok: false, reason: "sso_failed", error: err instanceof Error ? err.message : "Sign-in failed." });
        }
      } finally {
        if (!cancelled) setSsoBusy(false);
      }
    })();
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // The sequence of the latest completed mailbox-config tool call. When the agent
  // configures a mailbox mid-chat the bootstrap-loaded mailbox list goes stale, so
  // nothing would surface `graphMailbox` to auto-launch sign-in. Watching for the
  // tool's completion lets us reload and pick the new mailbox up.
  const mailboxConfigSeq = useMemo(() => {
    for (let i = events.length - 1; i >= 0; i--) {
      const ev = events[i];
      if (ev.type !== EVT.toolCompleted) continue;
      const payload = (ev.payload || {}) as Record<string, unknown>;
      if (String(payload.tool_name ?? "") === "drivers.configure_mailbox") {
        return (ev as { sequence?: number | null }).sequence ?? i;
      }
    }
    return null;
  }, [events]);

  // Re-load mailboxes + re-verify after the agent configures one, so a newly-created
  // delegated Graph mailbox surfaces as `graphMailbox` and the auto-launch effect
  // below fires its sign-in (rather than the agent telling the user to click a button).
  useEffect(() => {
    if (mailboxConfigSeq == null) return;
    void (async () => {
      const boxes = await loadMailboxes();
      const real = boxes.filter((m) => m.mailbox_id !== SYSTEM_MAILBOX_ID);
      if (real[0] && selectedMailboxId == null) setSelectedMailboxId(real[0].mailbox_id);
      await runHealthcheck(boxes);
    })();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [mailboxConfigSeq]);

  // Auto-launch sign-in once a delegated Microsoft mailbox is configured but not yet
  // connected — so the user never has to hunt for a button. Guarded (once per mailbox
  // per session, and never while a redirect is mid-flight) to avoid loops.
  useEffect(() => {
    if (!graphMailbox || mailConfigured || ssoBusy) return;
    if (pendingSsoResume() || ssoAttemptedFor(graphMailbox.mailbox_id)) return;
    void beginSso(graphMailbox.mailbox_id);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [graphMailbox, mailConfigured, ssoBusy]);

  // Connection heartbeat: while a mailbox is configured but not yet authorized, poll the
  // backend for the configured→authorized transition. The backend fires the "mailbox
  // went live" celebration exactly once on the rising edge — whatever achieved it
  // (delegated sign-in, a password, app creds) — so this catches authorizations that
  // arrive without a fresh sign-in token (e.g. consent already granted, MSAL silent)
  // and flips the Inbox on the moment the connection is real. Stops once authorized.
  useEffect(() => {
    const target = activeMailbox?.mailbox_id;
    if (!target || mailConfigured) return;
    let cancelled = false;
    const tick = async () => {
      try {
        const result = await apiRequest<MailHealthcheck>(
          `/api/mail/${encodeURIComponent(target)}/confirm-connection`,
          { method: "POST", tenantId, body: { conversation_id: conversationId } },
        );
        if (cancelled) return;
        setConnection(result);
        if (result.ok) void loadFolders(target);
      } catch {
        /* transient; the next tick retries */
      }
    };
    const id = setInterval(() => void tick(), 4000);
    return () => {
      cancelled = true;
      clearInterval(id);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeMailbox?.mailbox_id, mailConfigured, conversationId, tenantId]);

  const timeline = useMemo(() => {
    const items = buildTimeline(events);
    // A completed call isn't fully resolved while any secure-input it requested
    // is still outstanding — keep it "awaiting_secret" until the secret lands.
    const pendingSecretIds = new Set(secureInputs.map((r) => r.request_id));
    for (const item of items) {
      if (
        item.kind === "tool" &&
        item.status === "done" &&
        item.secretRequestIds?.some((id) => pendingSecretIds.has(id))
      ) {
        item.status = "awaiting_secret";
      }
    }
    return items;
  }, [events, secureInputs]);
  const agentWorking = useMemo(() => isAgentWorking(events), [events]);
  // The run is parked on the human when a tool call is awaiting approval (or a secure input,
  // or a hosted tool's sign-in). That silence is expected, so the liveness heartbeat must not
  // escalate to "gone quiet".
  const awaitingApproval = useMemo(
    () =>
      timeline.some(
        (item) =>
          (item.kind === "tool" && (item.status === "blocked" || item.status === "awaiting_secret")) ||
          (item.kind === "mcp_oauth" && item.status === "required"),
      ),
    [timeline],
  );
  // Folder message-list load running long enough to warrant the "taking longer" caption.
  const messagesSlow = useSlowAfter(messagesLoading);
  // Turn "working" into a heartbeat: stalled/stuck escalation keyed off event arrivals
  // (events.length ignores stream keep-alives) and suppressed when the stream is down.
  const { phase: agentPhase, keepWaiting } = useAgentLiveness({
    agentWorking,
    eventSignal: events.length,
    streamHealth,
    blocked: awaitingApproval,
  });

  // Chat composer: input text, send, and the type-ahead queue (a message typed while
  // the agent is working is held and posted when the run finishes).
  const {
    chatInput,
    onChatInputChange,
    sendMessage,
    canSend,
    queuedMessage,
    failedMessage,
    retryFailed,
    dismissFailed,
    resetQueued,
    attachments,
    attachFiles,
    removeAttachment,
    uploading,
  } = useChatComposer({ conversationId, agentWorking, actions });

  // --- connections --- alert deep links ("Open Connections") and "ask the assistant"
  // hand-offs ("Add a tool…") arrive as window events (features/connections/navigation).
  const [connectionsFocus, setConnectionsFocus] = useState<string | null>(null);
  // The chat the assistant hand-off opened: its composer holds the pre-filled sentence.
  const [prefilledChatId, setPrefilledChatId] = useState<string | null>(null);
  async function startAssistantChat({ text, subject }: AskAssistantDetail) {
    if (creatingChat) return;
    setCreatingChat(true);
    try {
      const result = await apiRequest<{ conversation: ConversationSummary }>("/api/conversations", {
        method: "POST",
        tenantId,
        body: { subject: subject || "New chat", mailbox_id: SYSTEM_MAILBOX_ID },
      });
      const id = result.conversation.conversation_id;
      clearConversation(id);
      setConversationId(id);
      setPrefilledChatId(id);
      setActiveTab("chats");
      setSidebarOpen(false);
      void loadChats();
      // Pre-filled, not sent: the person finishes the sentence; sending it wakes the assistant.
      onChatInputChange(text);
    } catch (err) {
      pushToast(err instanceof Error && err.message ? `Couldn't start a chat: ${err.message}` : "Couldn't start a chat.");
    } finally {
      setCreatingChat(false);
    }
  }
  useConnectionsNavigation({
    onOpenConnections: ({ serverId }) => {
      setConnectionsFocus(serverId ?? null);
      setActiveTab("connections");
      setSidebarOpen(false);
    },
    onAskAssistant: (detail) => void startAssistantChat(detail),
  });
  // --- end connections ---

  // Drafts folded from the open conversation's event stream: standalone drafts render
  // as editable widgets in the timeline; reply/forward drafts (byReplyTo) prepopulate
  // their message's reply area in the thread.
  const drafts = useMemo(() => collectDrafts(events), [events]);
  // User-draft persistence (Domain 07): reply/forward + standalone draft CRUD,
  // autosave, send, and the AI rewrite. Stateless API surface; on send it refreshes
  // the open thread's stored emails so the sent message appears inline.
  const {
    emailDraftHandlers,
    standaloneDraftHandlers,
    editDraftWithAi,
    createStandaloneDraft,
    updateDraft,
    sendDraft,
    discardDraft,
  } = useConversationDrafts({
    tenantId,
    conversationId,
    replyMailboxId: currentMailboxId,
    standaloneMailboxId: activeMailbox?.mailbox_id,
    onDraftSent: () => {
      if (conversationId) void loadThreadMessages(conversationId);
    },
  });


  // Group the folder's messages into threads for the preview list.
  const threads = useMemo(() => groupThreads(messages), [messages]);

  // Thread-takeover neighbors (T07.F1): the prev/next threads bracketing the open one,
  // surfaced as pinned "peek" bars. Both peeks return to the list (they do not toggle
  // threads); null at the list ends, where the peek reads "Back to list".
  const openThreadIndex = useMemo(
    () => threads.findIndex((t) => t.key === openThreadKey),
    [threads, openThreadKey],
  );
  const openedThread = openThreadIndex >= 0 ? threads[openThreadIndex] : null;
  const prevThread = openThreadIndex > 0 ? threads[openThreadIndex - 1] : null;
  const nextThread =
    openThreadIndex >= 0 && openThreadIndex < threads.length - 1 ? threads[openThreadIndex + 1] : null;

  // Restore the list's scroll position when collapsing a thread back to the list. The
  // list unmounts while a thread is open, so we stash its offset on open (in the row
  // click) and reapply it the moment the list remounts.
  useLayoutEffect(() => {
    if (openThreadKey === null && listScrollRef.current) {
      listScrollRef.current.scrollTop = savedListScrollRef.current;
    }
  }, [openThreadKey]);

  useEffect(() => {
    eventsEndRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [timeline.length, agentWorking]);

  // T07.G3 — the open thread is reflected in browser history so Back closes it AND Forward
  // re-opens it, on every form factor. Two halves that can't loop (each guards on whether
  // state already matches the current entry's acThread):
  //   • this effect syncs history *to* state for in-app open/close (push on open; rewind on
  //     close);
  //   • the popstate handler below syncs state *to* history for browser/device Back/Forward.
  // Latest open/close + thread list are read through refs so the once-mounted listener
  // never goes stale (openThreadKeyRef is declared above and already kept in sync).
  const threadsRef = useRef<MailThread[]>([]);
  threadsRef.current = threads;
  const openThreadRef = useRef(openThread);
  openThreadRef.current = openThread;
  const closeThreadRef = useRef(closeThread);
  closeThreadRef.current = closeThread;

  useEffect(() => {
    if (typeof window === "undefined") return;
    const entryThread = (window.history.state as { acThread?: string | null } | null)?.acThread ?? null;
    if (openThreadKey === entryThread) return; // already in sync (history-driven change)
    if (openThreadKey) {
      window.history.pushState(nextNavState({ acThread: openThreadKey }), "");
    } else if (entryThread !== null) {
      window.history.back(); // closed in-app → rewind the thread entry
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [openThreadKey]);

  useEffect(() => {
    function onPop(event: PopStateEvent) {
      const target = (event.state as { acThread?: string | null } | null)?.acThread ?? null;
      if (target === openThreadKeyRef.current) return; // thread unchanged (overlay nav, etc.)
      if (target === null) {
        closeThreadRef.current();
      } else {
        const thread = threadsRef.current.find((t) => t.key === target);
        if (thread) void openThreadRef.current(thread);
      }
    }
    window.addEventListener("popstate", onPop);
    return () => window.removeEventListener("popstate", onPop);
  }, []);

  // Overlays remain simple LIFO layers (mobile-only surfaces).
  useHistoryBackClose(isMobile && sidebarOpen, () => setSidebarOpen(false));
  useHistoryBackClose(isMobile && (searchMobileOpen || searchActive), () => {
    if (searchActive) void dismissActiveSearch();
    setSearchMobileOpen(false);
  });

  const isReady = runtimeStatus?.ready === true;

  if (!isReady) {
    return (
      <ProviderSetupScreen
        appName={branding.app_name}
        brandingVars={brandingVars}
        form={providerForm}
        onFormChange={setProviderForm}
        saving={providerSaving}
        error={providerError}
        onSubmit={() => void saveProvider()}
      />
    );
  }

  return (
    <main style={brandingVars} className="flex h-[100dvh] w-full">
      {/* Sidebar: Inbox (folder tree) / Chats (admin conversations) tabs. Off-canvas drawer
          below md, static column on md+ (T07.F4). */}
      <WorkspaceSidebar
        open={sidebarOpen}
        onClose={() => setSidebarOpen(false)}
        appName={branding.app_name}
        mailboxes={realMailboxes}
        selectedMailboxId={selectedMailboxId}
        onSelectAccount={(id) => void selectAccount(id)}
        activeTab={activeTab}
        onSelectTab={setActiveTab}
        mailConfigured={mailConfigured}
        mailboxTooltip={mailboxTooltip}
        newMailCount={newMailCount}
        attentionBadge={attentionBadge}
        creatingChat={creatingChat}
        onNewChat={() => {
          setSidebarOpen(false);
          void createChat();
        }}
        chats={chats}
        activeConversationId={conversationId}
        searchActive={searchActive}
        onSelectChat={(id) => {
          // Cached events render synchronously; the stream resumes from the cache cursor.
          setConversationId(id);
          setSidebarOpen(false);
        }}
        folders={folders}
        folderError={folderError}
        currentFolderId={currentFolder?.id ?? null}
        onSelectFolder={(node) => {
          setSidebarOpen(false);
          void selectFolder(node);
        }}
        onDropMessages={(node, ids) => void moveMessagesToFolder(node, ids)}
        mailProvider={activeMailbox?.provider ?? null}
        onCreateFolder={createFolder}
        onRenameFolder={renameFolder}
        onDeleteFolder={deleteFolder}
      />

      {/* Main pane */}
      <section className="relative flex min-h-0 min-w-0 flex-1 flex-col">
        {/* Local HTTPS: until this computer trusts automailic's certificate, offer the fix. */}
        <TrustComputerBanner />
        {/* Toolbar — agentic search bar + the New message compose button. */}
        <WorkspaceToolbar
          onOpenSidebar={() => setSidebarOpen(true)}
          onOpenMobileSearch={() => setSearchMobileOpen(true)}
          searchState={searchState}
          searchDraft={searchDraft}
          searchQuery={searchSession?.query ?? ""}
          onSearchDraftChange={setSearchDraft}
          onSearchSubmit={() => void submitSearch()}
          onSearchToggleExpand={toggleSearchExpand}
          onSearchDismiss={() => void dismissActiveSearch()}
          onSearchReset={() => void resetSearch()}
          canCompose={!!activeMailbox}
          onCompose={() => {
            setComposeError(null);
            setComposing(true);
          }}
          bell={
            <AttentionBell
              alerts={attentionAlerts}
              badge={attentionBadge}
              onOpenAttention={() => setActiveTab("attention")}
              onOpenAlert={(alert: Alert) => {
                if (alert.source.conversation_id) {
                  setConversationId(alert.source.conversation_id);
                  setActiveTab("chats");
                  setSidebarOpen(false);
                }
              }}
            />
          }
        />

        {/* Stream-health: renders only when the live event stream is degraded. */}
        <StreamHealthBanner health={streamHealth} onRetry={retryStream} />

        {/* Mobile full-screen agentic search — opened via the toolbar search icon. Covers the pane
            and runs the same SearchBar + agent panel + results as desktop. */}
        {searchMobileOpen || searchActive ? (
          <div className="ac-overlay-enter fixed inset-0 z-40 flex flex-col bg-white md:hidden">
            <div className="flex items-center gap-2 border-b border-stone-200 px-3 py-2.5">
              <div className="min-w-0 flex-1">
                <SearchBar
                  state={searchState}
                  draft={searchDraft}
                  query={searchSession?.query ?? ""}
                  onDraftChange={setSearchDraft}
                  onSubmit={() => void submitSearch()}
                  onToggleExpand={toggleSearchExpand}
                  onDismiss={() => {
                    void dismissActiveSearch();
                    setSearchMobileOpen(false);
                  }}
                  onReset={() => void resetSearch()}
                  autoFocus
                />
              </div>
              <button
                type="button"
                onClick={() => {
                  if (searchActive) void dismissActiveSearch();
                  setSearchMobileOpen(false);
                }}
                className="shrink-0 rounded-lg px-2 py-2 text-sm font-medium text-stone-600 hover:bg-stone-100"
              >
                Cancel
              </button>
            </div>
            {searchActive ? (
              <div className="flex min-h-0 flex-1 flex-col">
                {searchState === "expanded" ? (
                  // EXPANDED — the agent panel fills the screen (results hidden behind it).
                  <SearchPanel
                    query={searchSession?.query ?? ""}
                    timeline={searchTimeline}
                    agentWorking={searchAgentWorking}
                    onCollapse={toggleSearchExpand}
                    onResolveApproval={(rid, action) => void resolveSearchApproval(rid, action)}
                    userRoles={userRoles}
                    chatInput={searchChatInput}
                    onChatInputChange={setSearchChatInput}
                    canSend={searchChatInput.trim().length > 0 && !searchAgentWorking && !searchSending}
                    onSend={() => void sendSearchChat()}
                    downloadHref={searchFileHref}
                    tenantId={tenantId}
                    fill
                  />
                ) : (
                  <div className="min-h-0 flex-1 overflow-y-auto overscroll-y-contain">
                    <SearchResults
                      results={searchResults}
                      loading={searchAgentWorking}
                      revealedId={revealedId}
                      tenantId={tenantId}
                    />
                  </div>
                )}
              </div>
            ) : (
              <div className="flex flex-1 items-center justify-center p-8 text-center text-sm text-stone-400">
                Search your inbox — type a query and press Enter.
              </div>
            )}
          </div>
        ) : null}

        {searchActive ? (
          // While a search is active, the conversation-list area shows the results in
          // place of the folder's messages. EXPANDED drops the agent panel (timeline +
          // chat) above the results, reusing the thread-panel timeline + composer.
          // Desktop only — on mobile the search runs full-screen in the overlay below.
          <div ref={searchSplitRef} className="hidden min-h-0 min-w-0 flex-1 flex-col md:flex">
            {openQueueResult ? (
              // The operator opened a queued conversation to work it. Leaving it
              // (onBack) is the navigate-away boundary that re-evaluates the queue.
              <QueuedConversationView
                conversationId={openQueueResult.conversationId}
                subject={openQueueResult.subject}
                pendingTool={openQueueResult.pendingTool}
                tenantId={tenantId}
                userRoles={userRoles}
                onBack={() => void leaveQueueConversation()}
              />
            ) : (
              <>
                {searchState === "expanded" ? (
                  <>
                    <SearchPanel
                      query={searchSession?.query ?? ""}
                      timeline={searchTimeline}
                      agentWorking={searchAgentWorking}
                      onCollapse={toggleSearchExpand}
                      onResolveApproval={(rid, action) => void resolveSearchApproval(rid, action)}
                      userRoles={userRoles}
                      chatInput={searchChatInput}
                      onChatInputChange={setSearchChatInput}
                      canSend={searchChatInput.trim().length > 0 && !searchAgentWorking && !searchSending}
                      onSend={() => void sendSearchChat()}
                      downloadHref={searchFileHref}
                      tenantId={tenantId}
                      heightPx={searchPanelHeight}
                      resultsHidden={searchResultsHidden}
                      onHideResults={() => setSearchResultsHidden((v) => !v)}
                    />
                    {!searchResultsHidden ? (
                      <div
                        role="separator"
                        aria-orientation="horizontal"
                        title="Drag to resize"
                        onMouseDown={startSearchDivider}
                        className="h-1.5 shrink-0 cursor-row-resize bg-stone-200 transition hover:bg-accent"
                      />
                    ) : null}
                  </>
                ) : (
                  <div className="flex items-center gap-2 border-b border-stone-200 px-4 py-2">
                    <p className="min-w-0 flex-1 truncate text-sm font-semibold text-stone-900">Search · {searchSession?.query ?? ""}</p>
                    <button
                      type="button"
                      onClick={toggleSearchExpand}
                      className="shrink-0 rounded-md border border-stone-200 px-2 py-1 text-[11px] font-medium text-stone-600 hover:bg-stone-100"
                    >
                      Show agent
                    </button>
                  </div>
                )}
                <div className={`min-h-0 min-w-0 flex-1 overflow-y-auto overscroll-y-contain ${searchState === "expanded" && searchResultsHidden ? "hidden" : ""}`}>
                  <SearchResults
                    results={searchResults}
                    loading={searchAgentWorking}
                    revealedId={revealedId}
                    tenantId={tenantId}
                    onOpen={(result) => openQueueConversation(result.conversationId)}
                    emptyHint={
                      searchAgentWorking
                        ? undefined
                        : // The "queue clear" framing only fits the awaiting-approval task
                          // queue; a plain content search that found nothing falls back to
                          // the default "no matches" hint (SearchResults).
                          searchSession?.filter?.awaiting_approval
                          ? "Queue clear. Nothing left awaiting you."
                          : undefined
                    }
                  />
                </div>
              </>
            )}
          </div>
        ) : activeTab === "attention" ? (
          // Domain 13 — the first-class Attention surface: the cross-conversation alert
          // stream, banded (Needs you / Watching / FYI), draining to a confident "all clear".
          <div className="min-h-0 min-w-0 flex-1 overflow-y-auto p-3 md:p-4">
            <div className="mb-4 flex flex-col gap-3">
              <InstallAppCard />
              <DeviceNotifyToggle tenantId={tenantId} />
              <MyWatchesList tenantId={tenantId} />
            </div>
            <AttentionView
              alerts={attentionAlerts}
              onOpen={(alert: Alert) => {
                if (alert.source.conversation_id) {
                  setConversationId(alert.source.conversation_id);
                  setActiveTab("chats");
                  setSidebarOpen(false);
                }
              }}
              onAck={(alert: Alert) => void transitionAlert(tenantId, alert.id, "ack").then(upsertAlert)}
              onResolve={(alert: Alert) => void transitionAlert(tenantId, alert.id, "resolve").then(upsertAlert)}
              onClaim={(alert: Alert) => void transitionAlert(tenantId, alert.id, "claim").then(upsertAlert)}
            />
          </div>
        ) : activeTab === "connections" ? (
          // --- connections --- every tool and account: whether it works, what runs without asking.
          <ConnectionsView
            tenantId={tenantId}
            alerts={attentionAlerts}
            focusServerId={connectionsFocus}
            onFocusHandled={() => setConnectionsFocus(null)}
          />
        ) : activeTab === "automation" ? (
          <div className="flex min-h-0 min-w-0 flex-1 flex-col overflow-y-auto">
            <ProgramEditor tenantId={tenantId} />
          </div>
        ) : activeTab === "inbox" ? (
          !currentFolder ? (
            <div className="flex flex-1 items-center justify-center p-8 text-center text-sm text-stone-400">
              Select a folder to view mail.
            </div>
          ) : openThreadKey !== null ? (
            // THREAD STATE (T07.F1) — the open thread takes over the pane. Prev/next
            // neighbors collapse to pinned "peek" bars; the ExpandedThread conversation is
            // the pane's ONLY scroller. Tapping a peek (or the header back) returns to the
            // list — it does not toggle to that neighbor.
            <div className={cn("ac-vt-pane flex min-h-0 min-w-0 flex-1 flex-col", threadClosing ? "ac-thread-exit" : vtEnabled ? null : "ac-thread-enter")}>
              <ThreadPeek
                direction="prev"
                sender={prevThread ? senderDisplay(prevThread.latest.from_name, prevThread.latest.from_address) : undefined}
                subject={prevThread?.latest.subject}
                onReturn={closeThread}
              />
              <div className="min-h-0 min-w-0 flex-1">
                <ExpandedThread
                  subject={threads[openThreadIndex]?.latest.subject || "(no subject)"}
                  messages={threadMessages}
                  mailboxId={currentMailboxId!}
                  tenantId={tenantId}
                  timeline={timeline}
                  agentWorking={agentWorking}
                  agentPhase={agentPhase}
                  onKeepWaiting={keepWaiting}
                  loading={openingThread}
                  onCollapse={closeThread}
                  onReply={replyToMessage}
                  onForward={forwardMessage}
                  onAiEdit={editDraftWithAi}
                  onResolveApproval={(rid, action) => void resolveToolApproval(rid, action)}
                  userRoles={userRoles}
                  downloadHref={fileHref}
                  replyDrafts={drafts.byReplyTo}
                  emailDraftHandlers={emailDraftHandlers}
                  draftHandlers={standaloneDraftHandlers}
                  chatInput={chatInput}
                  onChatInputChange={onChatInputChange}
                  canSend={canSend}
                  onSend={() => void sendMessage()}
                  onStop={() => void cancelRun(conversationId)}
                  controls={
                    activeConversation ? (
                      <ConversationControls
                        conversation={activeConversation}
                        busy={controlBusy}
                        onSetMode={setConversationMode}
                        onPause={pauseConversation}
                        onResume={resumeConversation}
                        onComplete={completeConversation}
                      />
                    ) : null
                  }
                  actions={
                    openedThread ? (
                      <ThreadActions
                        unread={openedThread.unread}
                        starred={openedThread.messages.some((m) => m.flags?.starred)}
                        currentFolder={currentFolder}
                        folders={folders}
                        onArchive={() =>
                          void relocateMessages(openedThread.messages.map((m) => m.provider_message_id), { kind: "archive" })
                        }
                        onTrash={() =>
                          void relocateMessages(openedThread.messages.map((m) => m.provider_message_id), { kind: "trash" })
                        }
                        onToggleRead={() => void setThreadRead(openedThread, openedThread.unread)}
                        onToggleStar={() =>
                          void setThreadStarred(openedThread, !openedThread.messages.some((m) => m.flags?.starred))
                        }
                        onMove={(target) =>
                          void moveMessagesToFolder(target, openedThread.messages.map((m) => m.provider_message_id))
                        }
                      />
                    ) : null
                  }
                  queuedMessage={queuedMessage}
                  failedMessage={failedMessage}
                  onRetryFailed={retryFailed}
                  onDismissFailed={dismissFailed}
                  onViewed={markConversationViewed}
                />
              </div>
              <ThreadPeek
                direction="next"
                sender={nextThread ? senderDisplay(nextThread.latest.from_name, nextThread.latest.from_address) : undefined}
                subject={nextThread?.latest.subject}
                onReturn={closeThread}
              />
            </div>
          ) : (
            // LIST STATE — the thread-preview list is the pane's only scroller.
            <div className="ac-vt-pane flex min-h-0 min-w-0 flex-1 flex-col">
              <div className="flex items-center justify-between gap-2 border-b border-stone-200 px-5 py-3">
                <div className="flex min-w-0 items-center gap-2">
                  <span className="truncate text-sm font-semibold text-stone-700">{currentFolder.name}</span>
                  <MailSyncButton sync={mailSync} provider={activeMailbox?.provider} />
                </div>
                <div className="flex shrink-0 items-center gap-3">
                  <FolderViewControls
                    view={folderView}
                    tags={Array.from(new Set([...programTags, ...messages.flatMap((m) => m.tags ?? [])]))}
                    onChange={changeFolderView}
                    onMarkAllRead={markFolderRead}
                  />
                  <span
                    className="text-xs text-stone-400"
                    title={
                      messagesTotal != null
                        ? `${messages.length} of ${messagesTotal} loaded`
                        : `${messages.length} loaded`
                    }
                  >
                    {messagesTotal != null ? messagesTotal.toLocaleString() : threads.length}
                  </span>
                </div>
              </div>
              <div className="border-b border-stone-200 px-5 py-2">
                <MailListSearch value={mailSearch} folderName={currentFolder.name} onSearch={searchMail} />
              </div>
              <div ref={listScrollRef} className="min-h-0 min-w-0 flex-1 overflow-y-auto overscroll-y-contain">
                {messagesLoading ? (
                  <SkeletonList variant="list" rows={5} slow={messagesSlow} />
                ) : messagesError ? (
                  <p className="px-5 py-3 text-xs text-red-500" title={messagesError}>{messagesError}</p>
                ) : !threads.length && mailSearch ? (
                  <div className="px-5 py-6 text-center text-xs text-stone-500">
                    <p>
                      Nothing in {currentFolder.name} matches <span className="font-medium text-stone-700">“{mailSearch}”</span>.
                    </p>
                    <button
                      type="button"
                      onClick={() => searchMail("")}
                      className="mt-2 font-medium text-[var(--ac-accent)] hover:underline"
                    >
                      Clear search
                    </button>
                  </div>
                ) : !threads.length ? (
                  <p className="px-5 py-3 text-xs text-stone-400">No messages in this folder.</p>
                ) : (
                  threads.map((thread) => (
                    <ThreadPreviewRow
                      key={thread.key}
                      thread={thread}
                      dimmed={false}
                      // During a close transition, the row matching the thread being closed
                      // carries the shared morph name so the header morphs back into it (G4).
                      morph={thread.key === morphThreadKey}
                      // Drag onto a sidebar folder to move the thread (desktop; touch has no HTML5 drag).
                      draggable={!isMobile}
                      // Stash the list scroll offset before the thread takes over, so
                      // collapsing back restores the user's place (see useLayoutEffect).
                      onClick={() => {
                        savedListScrollRef.current = listScrollRef.current?.scrollTop ?? 0;
                        void openThread(thread);
                      }}
                    />
                  ))
                )}
                {openingThread ? <p className="px-5 py-2 text-xs text-stone-400">Opening…</p> : null}
                {!messagesLoading && messagesNextCursor ? <LoadMoreSentinel rootRef={listScrollRef} onVisible={loadMoreMessages} /> : null}
                {!messagesLoading && messagesNextCursor ? (
                  <button
                    type="button"
                    onClick={() => void loadMoreMessages()}
                    disabled={messagesLoadingMore}
                    className="m-3 w-[calc(100%-1.5rem)] rounded-md border border-stone-200 bg-stone-50 px-3 py-2 text-xs font-medium text-stone-600 hover:bg-stone-100 disabled:opacity-50"
                  >
                    {messagesLoadingMore ? "Loading…" : "Load more"}
                  </button>
                ) : null}
              </div>
            </div>
          )
        ) : (
          <>
            {/* Conversation — scrolls; the composer floats over the bottom. */}
            <div className="min-h-0 flex-1 overflow-y-auto overscroll-y-contain px-6 pb-36 pt-5">
              <div className="mx-auto flex max-w-[75ch] flex-col gap-4">
                <ConversationTimeline
                  items={timeline}
                  surface="browser-wide"
                  agentWorking={agentWorking}
                  agentPhase={agentPhase}
                  onStopRun={() => void cancelRun(conversationId)}
                  onKeepWaiting={keepWaiting}
                  userRoles={userRoles}
                  onResolveApproval={(requestId, action) => void resolveToolApproval(requestId, action)}
                  downloadHref={fileHref}
                  draftHandlers={standaloneDraftHandlers}
                  tenantId={tenantId}
                />
                {!timeline.length && !agentWorking ? (
                  <p className="py-10 text-center text-sm text-stone-400">
                    {/* --- connections --- a hand-off chat waits for the person to send. */}
                    {conversationId === prefilledChatId
                      ? "Finish the message below and send it — the assistant takes it from there."
                      : "Starting conversation…"}
                  </p>
                ) : null}
                {queuedMessage ? <QueuedMessage text={queuedMessage} /> : null}
                {failedMessage ? (
                  <FailedMessage text={failedMessage} onRetry={retryFailed} onDismiss={dismissFailed} />
                ) : null}
                <div ref={eventsEndRef} />
              </div>
            </div>

            {/* Floating composer — separate from the conversation, hovering over it. */}
            <div className="pointer-events-none absolute inset-x-0 bottom-0 flex flex-col items-center gap-2 px-4 pb-[max(1.5rem,env(safe-area-inset-bottom))]">
              <SecureInputForms
                bundles={secureBundles}
                singles={secureSingles}
                values={secureValues}
                onChange={setSecureValue}
                submitting={secureSubmitting}
                onSubmitBundle={(bundleKey, requests) => void submitSecureBundle(bundleKey, requests)}
                onSubmitSingle={(req) => void submitSecureInput(req)}
              />
              {graphMailbox && !mailConfigured && !ssoBusy && ssoAttemptedFor(graphMailbox.mailbox_id) ? (
                <SsoRetryBanner
                  error={connection?.reason === "sso_failed" ? connection.error : null}
                  onRetry={() => retrySso(graphMailbox.mailbox_id)}
                />
              ) : null}
              <ChatComposer
                value={chatInput}
                onChange={onChatInputChange}
                onSend={() => void sendMessage()}
                onStop={() => void cancelRun(conversationId)}
                canSend={canSend}
                working={agentWorking}
                attachments={attachments}
                onAttachFiles={(files) => void attachFiles(files)}
                onRemoveAttachment={removeAttachment}
                uploading={uploading}
                warn={Boolean(activeConversation?.contained)}
                warnReason={activeConversation?.contained_reason}
              />
            </div>
          </>
        )}
      </section>

      {composing ? (
        <ComposeModal
          fromAddress={activeMailbox?.address}
          mailboxId={activeMailbox?.mailbox_id}
          tenantId={tenantId}
          sending={composeSending}
          error={composeError}
          onSend={(draft) => void sendNewMessage(draft)}
          onClose={() => setComposing(false)}
          onAiEdit={editDraftWithAi}
          canDraft={!!activeMailbox}
          onCreateDraft={createStandaloneDraft}
          onUpdateDraft={updateDraft}
          onSendDraft={sendDraft}
          onDiscardDraft={discardDraft}
        />
      ) : null}

      {/* Transient failure notices for control actions (Vitals). */}
      <Toasts toasts={toasts} onDismiss={dismissToast} />
    </main>
  );
}



// TypingIndicator, ApprovalHandler, TimelineRow, ToolRow, ToolDetail are now
// provided by @/timeline (ConversationTimeline + TypingIndicator exports).

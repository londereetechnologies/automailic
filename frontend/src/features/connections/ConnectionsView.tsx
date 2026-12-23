import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";

import { ChevronDownIcon, InboxIcon, PersonIcon, PlugIcon, SecureLockIcon, TerminalIcon } from "@/components/icons";
import { SkeletonList } from "@/components/Skeleton";
import { StatusBeacon } from "@/components/StatusBeacon";
import { cn } from "@/lib/cn";

import { checkMailboxConnection, checkToolConnection, disconnectMcpOAuth, revokeApp } from "./api";
import {
  ASSISTANT_PROMPTS,
  actionErrorCopy,
  approvalExceptionCopy,
  checkedCopy,
  connectionStatusLabel,
  disconnectCopy,
  fileExceptionCopy,
  fileSendingCopy,
  mailboxHelpPrompt,
  peopleConnectedCopy,
  relativeTime,
  revokeCopy,
  signOutEveryoneCopy,
  toolCountCopy,
  toolHelpPrompt,
} from "./copy";
import { startMailboxConnect } from "@/lib/mailboxConnect";

import { AddMailbox } from "./AddMailbox";
import { DeviceRowItem, useDevices } from "./DeviceRows";
import { McpSignInButton, McpSignInStatus } from "./McpSignInControls";
import { askAssistant } from "./navigation";
import type {
  AppConnectionRow,
  ConnectionStatus,
  ConnectionTool,
  MailboxConnectionRow,
  ToolConnectionRow,
} from "./types";
import { useConnections } from "./useConnections";
import { useMcpSignIn } from "./useMcpSignIn";

// The Connections screen: every tool and account automailic is connected to — whether each
// works, which account it uses, what it may do without asking — with the fixes that must
// bypass the assistant (Sign in, Reconnect, Disconnect, Check now, Revoke). It is a trust-and-
// access panel, not a settings screen: adding a tool or changing what runs without asking
// opens a chat with the setup assistant instead (docs/connections.md).

// Structural subset of the workspace's alerts: a connection alert appearing or resolving
// (a sign-in finished, a connection expired) refreshes the rows.
interface ConnectionAlertLike {
  id: string;
  state: string;
  category?: string;
  source?: { kind?: string };
}

export interface ConnectionsViewProps {
  tenantId: string;
  alerts?: ConnectionAlertLike[];
  // Bring this tool server's row into view (a deep link from an alert).
  focusServerId?: string | null;
  onFocusHandled?: () => void;
}

const ATTENTION: ReadonlySet<ConnectionStatus> = new Set(["needs_sign_in", "reconnect", "error", "needs_secret"]);

const SECONDARY =
  "rounded-md border border-line px-2.5 py-1 text-xs font-medium text-stone-700 hover:bg-stone-100 disabled:cursor-default disabled:opacity-50";
const LINK = "text-xs font-medium text-[var(--ac-accent)] hover:underline disabled:opacity-50";

function statusTone(status: string): { dot: string; text: string } {
  if (status === "connected") return { dot: "bg-emerald-500", text: "text-emerald-600" };
  if (status === "error") return { dot: "bg-red-500", text: "text-red-600" };
  if (status === "needs_sign_in" || status === "reconnect" || status === "needs_secret") {
    return { dot: "bg-amber-500", text: "text-amber-600" };
  }
  return { dot: "border border-stone-400 bg-transparent", text: "text-muted" };
}

function StatusDot({ status, busy }: { status: string; busy?: boolean }) {
  if (busy) return <StatusBeacon state="loading" kind="api" showLabel={false} className="mt-[5px]" />;
  return <span className={cn("mt-[6px] block h-2 w-2 shrink-0 rounded-full", statusTone(status).dot)} aria-hidden="true" />;
}

function Meta({ parts }: { parts: Array<ReactNode | null | undefined | false> }) {
  const shown = parts.filter(Boolean);
  if (!shown.length) return null;
  return (
    <p className="mt-0.5 flex flex-wrap items-center gap-x-1.5 text-xs text-muted">
      {shown.map((part, index) => (
        <span key={index} className="inline-flex items-center gap-1.5">
          {index > 0 ? <span aria-hidden="true">·</span> : null}
          {part}
        </span>
      ))}
    </p>
  );
}

function ReadOnlyNote({ reason }: { reason: string }) {
  return (
    <p className="mt-2 flex items-center gap-1.5 text-xs text-muted">
      <SecureLockIcon width={12} height={12} className="shrink-0" />
      {reason}
    </p>
  );
}

function Confirm({
  title,
  body,
  action,
  busy,
  onConfirm,
  onCancel,
}: {
  title: string;
  body: string;
  action: string;
  busy: boolean;
  onConfirm: () => void;
  onCancel: () => void;
}) {
  return (
    <div role="alertdialog" aria-label={title} className="mt-3 rounded-lg border border-red-200 bg-red-50 px-3 py-2.5">
      <p className="text-sm font-medium text-ink">{title}</p>
      <p className="mt-0.5 text-xs text-muted">{body}</p>
      <div className="mt-2 flex gap-2">
        <button
          type="button"
          onClick={onConfirm}
          disabled={busy}
          className="rounded-md border border-red-300 bg-red-100 px-2.5 py-1 text-xs font-semibold text-red-600 hover:bg-red-200 disabled:opacity-60"
        >
          {busy ? `${action}…` : action}
        </button>
        <button type="button" onClick={onCancel} disabled={busy} className={SECONDARY}>
          Cancel
        </button>
      </div>
    </div>
  );
}

function Section({
  title,
  count,
  icon,
  children,
  footer,
}: {
  title: string;
  count?: number;
  icon: ReactNode;
  children: ReactNode;
  footer?: ReactNode;
}) {
  return (
    <section className="flex flex-col gap-2">
      <h3 className="ac-section-title flex items-center gap-2">
        <span className="text-stone-500">{icon}</span>
        {title}
        {count ? <span className="text-muted">· {count}</span> : null}
      </h3>
      <div className="flex flex-col gap-2">{children}</div>
      {footer}
    </section>
  );
}

function Empty({ children }: { children: ReactNode }) {
  return <p className="rounded-lg border border-dashed border-line px-4 py-3 text-xs text-muted">{children}</p>;
}

// A counter that moves whenever the server's word on a row changes, so a sign-in's local,
// optimistic phase gives way to it (useMcpSignIn's `authoritative`).
function useRevision(key: string): number {
  const [seen, setSeen] = useState({ key, revision: 0 });
  if (seen.key !== key) {
    const next = { key, revision: seen.revision + 1 };
    setSeen(next);
    return next.revision;
  }
  return seen.revision;
}

// ---------------------------------------------------------------------------------------------
// Tool servers
// ---------------------------------------------------------------------------------------------

function ToolList({ title, tools, asksFirst }: { title: string; tools: ConnectionTool[]; asksFirst: boolean }) {
  if (!tools.length) return null;
  return (
    <div>
      <p className="text-[11px] font-semibold uppercase tracking-[0.08em] text-muted">
        {title} · {tools.length}
      </p>
      <ul className="mt-1 flex flex-col gap-1.5">
        {tools.map((tool) => (
          <li key={tool.name} className={cn("text-sm", tool.available ? "" : "opacity-60")}>
            <span className="text-ink" title={tool.name}>
              {tool.label}
            </span>
            {tool.description ? <span className="text-xs text-muted"> — {tool.description}</span> : null}
            {tool.set_by && !asksFirst ? (
              <span className="text-xs text-muted"> (set in the {tool.set_by.program})</span>
            ) : null}
            {tool.exceptions.map((exception) => (
              <span
                key={`${exception.kind}:${exception.name ?? ""}:${exception.program}`}
                className="mt-0.5 block text-xs text-agent"
              >
                {approvalExceptionCopy(exception, tool.runs_without_asking)}
              </span>
            ))}
            {/* Tools that take files: files sent to an outside tool ask first unless a workflow or
                an admin policy allows it (amber when they go without asking). */}
            {tool.files ? (
              <span className={cn("mt-0.5 block text-xs", tool.files.asks_first ? "text-muted" : "text-agent")}>
                {fileSendingCopy(tool.files)}
              </span>
            ) : null}
            {tool.files?.exceptions.map((exception) => (
              <span
                key={`files:${exception.kind}:${exception.name ?? ""}:${exception.program}`}
                className="mt-0.5 block text-xs text-agent"
              >
                {fileExceptionCopy(exception, tool.files?.asks_first ?? true)}
              </span>
            ))}
          </li>
        ))}
      </ul>
    </div>
  );
}

function ToolRow({
  row,
  tenantId,
  focused,
  onRow,
  onReload,
}: {
  row: ToolConnectionRow;
  tenantId: string;
  focused: boolean;
  onRow: (row: ToolConnectionRow) => void;
  onReload: () => void;
}) {
  const [expanded, setExpanded] = useState(false);
  // Which sign-out is being confirmed: this connection, or (a per-user tool) everyone's.
  const [confirming, setConfirming] = useState<"disconnect" | "disconnect_all" | null>(null);
  const [busy, setBusy] = useState<"check" | "disconnect" | "disconnect_all" | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const perUser = row.connection === "per_user";
  const revision = useRevision(`${row.state}|${row.status}|${row.account ?? ""}`);
  const signInPending = row.status === "needs_sign_in" || row.status === "reconnect";
  const { state: signIn, signIn: startSignIn } = useMcpSignIn({
    serverId: row.id,
    serverName: row.name,
    tenantId: tenantId || undefined,
    returnView: "connections",
    authoritative: { revision, pending: signInPending },
  });
  // The popup reported back: read the row again (its message also reloads the whole screen).
  useEffect(() => {
    if (signIn.phase === "connected") onReload();
  }, [signIn.phase, onReload]);

  const can = (action: string) => row.actions.includes(action as ToolConnectionRow["actions"][number]);
  const signInAction = can("reconnect") ? "Reconnect" : can("sign_in") ? "Sign in" : null;
  const view = signIn.phase === "idle" ? "required" : signIn.phase;
  const tone = statusTone(row.status);
  const available = row.available_tool_count;
  const asksFirst = row.tools.filter((tool) => !tool.runs_without_asking);
  const runsFree = row.tools.filter((tool) => tool.runs_without_asking);

  async function check() {
    setBusy("check");
    setActionError(null);
    try {
      onRow(await checkToolConnection(row.id, tenantId || undefined));
    } catch (err) {
      setActionError(actionErrorCopy(err, "Couldn't check it"));
    } finally {
      setBusy(null);
    }
  }

  async function disconnect(allUsers: boolean) {
    setBusy(allUsers ? "disconnect_all" : "disconnect");
    setActionError(null);
    try {
      await disconnectMcpOAuth(row.id, tenantId || undefined, { allUsers });
      setConfirming(null);
      onReload();
    } catch (err) {
      setActionError(actionErrorCopy(err, allUsers ? "Couldn't sign everyone out" : "Couldn't disconnect it"));
    } finally {
      setBusy(null);
    }
  }

  const accountLine =
    row.state === "connected" && row.account
      ? `${perUser ? "Signed in" : "Connected"} as ${row.account}`
      : null;
  // Only whoever manages the workspace's connections is told how many people are connected.
  const peopleLine = perUser && row.connected_users !== null ? peopleConnectedCopy(row.connected_users) : null;
  const confirmText =
    confirming === "disconnect_all"
      ? signOutEveryoneCopy(row.name, row.connected_users ?? 0)
      : disconnectCopy(row.name, row.tool_count, perUser);

  return (
    <li
      id={`connection-${row.id}`}
      data-connection={row.id}
      className={cn(
        "list-none rounded-lg border bg-surface px-4 py-3 transition-shadow",
        focused ? "border-[var(--ac-accent)] shadow-[0_0_0_3px_var(--ac-accent-soft)]" : "border-line",
      )}
    >
      <div className="flex flex-wrap items-start gap-x-3 gap-y-2">
        <StatusDot status={row.status} busy={busy === "check"} />
        <div className="min-w-0 flex-1">
          <p className="flex flex-wrap items-baseline gap-x-2 text-sm">
            <span className="font-semibold text-ink">{row.name}</span>
            <span className={cn("text-xs font-medium", tone.text)}>
              {busy === "check" ? "Checking…" : connectionStatusLabel(row.status)}
            </span>
          </p>
          <Meta
            parts={[
              <span className={row.local ? undefined : "font-mono text-[11px]"}>{row.runs_on}</span>,
              accountLine,
              peopleLine,
              checkedCopy(row.checked_at),
            ]}
          />
          {row.error && row.status !== "connected" ? <p className="mt-1 text-xs text-red-600">{row.error}</p> : null}
          {row.error && row.status === "connected" ? (
            <p className="mt-1 text-xs text-muted">Last problem: {row.error}</p>
          ) : null}
          {signInPending && row.provider_host && row.provider_host !== row.runs_on && view === "required" ? (
            <p className="mt-0.5 text-xs text-muted">You'll approve access at {row.provider_host}</p>
          ) : null}
        </div>
        {signInAction ? (
          <McpSignInButton view={view} label={signInAction} onSignIn={startSignIn} />
        ) : null}
      </div>

      <McpSignInStatus
        view={view}
        serverName={row.name}
        onSignIn={startSignIn}
        error={signIn.error}
        connectedText={`Connected${row.account ? ` as ${row.account}` : ""}`}
        className="mt-2 pl-5"
      />

      <div className="mt-2 flex flex-wrap items-center gap-x-3 gap-y-2 pl-5">
        {row.tool_count > 0 ? (
          <button
            type="button"
            onClick={() => setExpanded((open) => !open)}
            aria-expanded={expanded}
            className="inline-flex items-center gap-1 text-xs font-medium text-stone-700 hover:text-ink"
          >
            <ChevronDownIcon
              width={13}
              height={13}
              className={cn("transition-transform", expanded ? "rotate-0" : "-rotate-90")}
            />
            {toolCountCopy(row.tool_count)}
            {available < row.tool_count ? (
              <span className="font-normal text-muted">
                · {available === 0 && signInPending ? "available once signed in" : `${available} available`}
              </span>
            ) : null}
          </button>
        ) : (
          <span className="text-xs text-muted">{signInPending ? "Its tools appear once you sign in" : "No tools found yet"}</span>
        )}
        <span className="ml-auto flex flex-wrap items-center gap-2">
          {can("ask_assistant") ? (
            <button type="button" className={LINK} onClick={() => askAssistant(toolHelpPrompt(row.name, row.status))}>
              {row.status === "needs_secret" ? "Add its key…" : "Get help fixing it…"}
            </button>
          ) : null}
          {can("check") ? (
            <button type="button" className={SECONDARY} onClick={() => void check()} disabled={busy !== null}>
              {busy === "check" ? "Checking…" : "Check now"}
            </button>
          ) : null}
          {can("disconnect") && !confirming ? (
            <button type="button" className={SECONDARY} onClick={() => setConfirming("disconnect")} disabled={busy !== null}>
              {perUser ? "Sign out" : "Disconnect"}
            </button>
          ) : null}
          {can("disconnect_all") && !confirming ? (
            <button
              type="button"
              className={SECONDARY}
              onClick={() => setConfirming("disconnect_all")}
              disabled={busy !== null}
            >
              Sign everyone out
            </button>
          ) : null}
        </span>
      </div>

      {actionError ? <p className="mt-2 pl-5 text-xs text-red-600" role="alert">{actionError}</p> : null}

      {confirming ? (
        <div className="pl-5">
          <Confirm
            title={confirmText.title}
            body={confirmText.body}
            action={confirming === "disconnect_all" ? "Sign everyone out" : perUser ? "Sign out" : "Disconnect"}
            busy={busy === confirming}
            onConfirm={() => void disconnect(confirming === "disconnect_all")}
            onCancel={() => setConfirming(null)}
          />
        </div>
      ) : null}

      {expanded ? (
        <div className="mt-3 grid gap-3 border-t border-line pt-3 pl-5 sm:grid-cols-2">
          <ToolList title="Runs without asking" tools={runsFree} asksFirst={false} />
          <ToolList title="Asks you first" tools={asksFirst} asksFirst />
        </div>
      ) : null}

      {row.read_only_reason ? (
        <div className="pl-5">
          <ReadOnlyNote reason={row.read_only_reason} />
        </div>
      ) : null}
    </li>
  );
}

// ---------------------------------------------------------------------------------------------
// Mailboxes and apps
// ---------------------------------------------------------------------------------------------

function MailboxRow({
  row,
  tenantId,
  onRow,
}: {
  row: MailboxConnectionRow;
  tenantId: string;
  onRow: (row: MailboxConnectionRow) => void;
}) {
  const [busy, setBusy] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);
  const tone = statusTone(row.status);
  const address = row.address || row.id;

  async function check() {
    setBusy(true);
    setActionError(null);
    try {
      onRow(await checkMailboxConnection(row.id, tenantId || undefined));
    } catch (err) {
      setActionError(actionErrorCopy(err, "Couldn't check it"));
    } finally {
      setBusy(false);
    }
  }

  async function signIn() {
    if (!row.server_sign_in) return;
    setBusy(true);
    setActionError(null);
    try {
      await startMailboxConnect(row.server_sign_in, { loginHint: row.address, tenantId: tenantId || undefined });
    } catch (err) {
      setActionError(actionErrorCopy(err, "Couldn't start the sign-in"));
      setBusy(false);
    }
  }

  return (
    <li className="list-none rounded-lg border border-line bg-surface px-4 py-3">
      <div className="flex flex-wrap items-start gap-x-3 gap-y-2">
        <StatusDot status={row.status} busy={busy} />
        <div className="min-w-0 flex-1">
          <p className="flex flex-wrap items-baseline gap-x-2 text-sm">
            <span className="break-all font-semibold text-ink">{address}</span>
            <span className={cn("text-xs font-medium", tone.text)}>
              {busy ? "Checking…" : connectionStatusLabel(row.status)}
            </span>
          </p>
          <Meta parts={[row.provider_label, row.owned ? "Yours" : null, checkedCopy(row.checked_at)]} />
          {row.error ? <p className="mt-1 text-xs text-red-600">{row.error}</p> : null}
        </div>
        <span className="flex flex-wrap items-center gap-2">
          {row.actions.includes("sign_in") && row.server_sign_in ? (
            <button type="button" className={SECONDARY} onClick={() => void signIn()} disabled={busy}>
              Sign in again
            </button>
          ) : null}
          {row.actions.includes("ask_assistant") ? (
            <button type="button" className={LINK} onClick={() => askAssistant(mailboxHelpPrompt(address))}>
              Reconnect…
            </button>
          ) : null}
          {row.actions.includes("check") ? (
            <button type="button" className={SECONDARY} onClick={() => void check()} disabled={busy}>
              {busy ? "Checking…" : "Check now"}
            </button>
          ) : null}
        </span>
      </div>
      {actionError ? <p className="mt-2 pl-5 text-xs text-red-600" role="alert">{actionError}</p> : null}
      {row.read_only_reason && row.status !== "connected" ? (
        <div className="pl-5">
          <ReadOnlyNote reason={row.read_only_reason} />
        </div>
      ) : null}
    </li>
  );
}

function AppRow({ row, tenantId, onRevoked }: { row: AppConnectionRow; tenantId: string; onRevoked: (id: string) => void }) {
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);
  const status = row.status === "active" ? "connected" : "reconnect";
  const lastUsed = relativeTime(row.last_used_at);
  const text = revokeCopy(row.name);

  async function revoke() {
    setBusy(true);
    setActionError(null);
    try {
      await revokeApp(row.id, tenantId || undefined);
      onRevoked(row.id);
    } catch (err) {
      setActionError(actionErrorCopy(err, "Couldn't revoke it"));
      setBusy(false);
    }
  }

  return (
    <li className="list-none rounded-lg border border-line bg-surface px-4 py-3">
      <div className="flex flex-wrap items-start gap-x-3 gap-y-2">
        <StatusDot status={status} />
        <div className="min-w-0 flex-1">
          <p className="flex flex-wrap items-baseline gap-x-2 text-sm">
            <span className="font-semibold text-ink">{row.name}</span>
            <span className={cn("text-xs font-medium", statusTone(status).text)}>
              {row.status === "active" ? "Active" : "Access expired"}
            </span>
          </p>
          <p className="mt-0.5 text-xs text-stone-700">{row.summary}</p>
          <Meta parts={[lastUsed ? `Last used ${lastUsed}` : "Never used", row.created_at ? `Added ${relativeTime(row.created_at)}` : null]} />
        </div>
        {row.actions.includes("revoke") && !confirming ? (
          <button type="button" className={SECONDARY} onClick={() => setConfirming(true)}>
            Revoke
          </button>
        ) : null}
      </div>
      {actionError ? <p className="mt-2 pl-5 text-xs text-red-600" role="alert">{actionError}</p> : null}
      {confirming ? (
        <div className="pl-5">
          <Confirm
            title={text.title}
            body={text.body}
            action="Revoke"
            busy={busy}
            onConfirm={() => void revoke()}
            onCancel={() => setConfirming(false)}
          />
        </div>
      ) : null}
    </li>
  );
}

// ---------------------------------------------------------------------------------------------
// The screen
// ---------------------------------------------------------------------------------------------

export function ConnectionsView({ tenantId, alerts, focusServerId, onFocusHandled }: ConnectionsViewProps) {
  // A connection alert appearing, moving or resolving means a row's status moved.
  const refreshKey = useMemo(
    () =>
      (alerts ?? [])
        .filter((alert) => alert.category === "connection" || alert.source?.kind === "mcp_oauth")
        .map((alert) => `${alert.id}:${alert.state}`)
        .sort()
        .join(","),
    [alerts],
  );
  const { data, phase, error, reload, putTool, putMailbox, dropApp } = useConnections(tenantId, { refreshKey });
  const devices = useDevices(tenantId);

  // Deep link: scroll the named server's row into view and hold a highlight for a moment.
  const [focused, setFocused] = useState<string | null>(null);
  const handled = useRef<string | null>(null);
  const onFocusHandledRef = useRef(onFocusHandled);
  onFocusHandledRef.current = onFocusHandled;
  useEffect(() => {
    if (!focusServerId || !data || handled.current === focusServerId) return;
    handled.current = focusServerId;
    setFocused(focusServerId);
    document.getElementById(`connection-${focusServerId}`)?.scrollIntoView({ block: "center", behavior: "smooth" });
  }, [focusServerId, data]);
  useEffect(() => {
    if (!focused) return;
    const timer = window.setTimeout(() => {
      setFocused(null);
      handled.current = null;
      onFocusHandledRef.current?.();
    }, 2400);
    return () => window.clearTimeout(timer);
  }, [focused]);

  const shared = data?.tools.filter((row) => row.connection === "workspace") ?? [];
  const personal = data?.tools.filter((row) => row.connection === "per_user") ?? [];
  const everything = [...(data?.tools ?? []), ...(data?.mailboxes ?? [])];
  const needing = everything.filter((row) => ATTENTION.has(row.status));

  return (
    <div className="min-h-0 min-w-0 flex-1 overflow-y-auto overscroll-y-contain">
      <div className="mx-auto flex w-full max-w-3xl flex-col gap-6 px-4 py-5 md:px-6">
        <header className="flex flex-wrap items-start justify-between gap-3">
          <div className="min-w-0">
            <h2 className="text-base font-semibold text-ink">Connections</h2>
            <p className="mt-0.5 max-w-prose text-xs text-muted">
              Every tool and account the assistant works with: whether it works, which account it uses and what it
              may do without asking you first.
            </p>
            {data ? (
              <p className={cn("mt-1.5 text-xs font-medium", needing.length ? "text-amber-600" : "text-emerald-600")}>
                {needing.length
                  ? `${needing.length} need${needing.length === 1 ? "s" : ""} attention`
                  : everything.length
                    ? "Everything is connected"
                    : null}
              </p>
            ) : null}
          </div>
          <button
            type="button"
            className="ac-button ac-button-secondary px-3 py-1.5 text-xs"
            onClick={() => askAssistant(ASSISTANT_PROMPTS.addTool)}
          >
            Add a tool…
          </button>
        </header>

        {!data && (phase === "loading" || phase === "slow") ? (
          <SkeletonList variant="list" rows={4} slow={phase === "slow"} />
        ) : null}
        {!data && phase === "error" ? (
          <div className="rounded-lg border border-red-200 bg-red-50 px-4 py-3 text-sm" role="alert">
            <p className="font-medium text-red-600">Couldn't load your connections.</p>
            {error ? <p className="mt-0.5 text-xs text-muted">{error}</p> : null}
            <button type="button" className={cn(SECONDARY, "mt-2")} onClick={reload}>
              Try again
            </button>
          </div>
        ) : null}
        {data && error ? (
          <p className="text-xs text-muted" role="status">
            Couldn't refresh just now ({error}).{" "}
            <button type="button" className={LINK} onClick={reload}>
              Try again
            </button>
          </p>
        ) : null}

        {data ? (
          <>
            <Section
              title="Shared with the workspace"
              count={shared.length}
              icon={<PlugIcon width={13} height={13} />}
              footer={
                shared.length ? (
                  <button
                    type="button"
                    className={cn(LINK, "self-start")}
                    onClick={() => askAssistant(ASSISTANT_PROMPTS.approvals)}
                  >
                    Change what runs without asking…
                  </button>
                ) : null
              }
            >
              {shared.length ? (
                <ul className="flex flex-col gap-2">
                  {shared.map((row) => (
                    <ToolRow
                      key={row.id}
                      row={row}
                      tenantId={tenantId}
                      focused={focused === row.id}
                      onRow={putTool}
                      onReload={reload}
                    />
                  ))}
                </ul>
              ) : (
                <Empty>No tools are connected yet. Use “Add a tool…” to ask the assistant to connect one.</Empty>
              )}
            </Section>

            <Section title="Your accounts" count={personal.length} icon={<PersonIcon width={13} height={13} />}>
              {personal.length ? (
                <ul className="flex flex-col gap-2">
                  {personal.map((row) => (
                    <ToolRow
                      key={row.id}
                      row={row}
                      tenantId={tenantId}
                      focused={focused === row.id}
                      onRow={putTool}
                      onReload={reload}
                    />
                  ))}
                </ul>
              ) : (
                <Empty>Tools each person signs in to with their own account show up here.</Empty>
              )}
            </Section>

            <Section
              title="Mailboxes"
              count={data.mailboxes.length}
              icon={<InboxIcon width={13} height={13} />}
              footer={<AddMailbox tenantId={tenantId} />}
            >
              {data.mailboxes.length ? (
                <ul className="flex flex-col gap-2">
                  {data.mailboxes.map((row) => (
                    <MailboxRow key={row.id} row={row} tenantId={tenantId} onRow={putMailbox} />
                  ))}
                </ul>
              ) : (
                <Empty>No mailbox is connected yet.</Empty>
              )}
            </Section>

            <Section
              title="Devices and apps"
              count={devices.devices.length + data.apps.length}
              icon={<TerminalIcon width={13} height={13} />}
            >
              {devices.devices.length ? (
                <ul className="flex flex-col gap-2" aria-label="Signed-in devices">
                  {devices.devices.map((row) => (
                    <DeviceRowItem
                      key={row.id}
                      row={row}
                      tenantId={tenantId}
                      onRevoked={devices.drop}
                      onRenamed={devices.put}
                    />
                  ))}
                </ul>
              ) : null}
              {data.apps.length ? (
                <ul className="flex flex-col gap-2" aria-label="Claude Code apps">
                  {data.apps.map((row) => (
                    <AppRow key={row.id} row={row} tenantId={tenantId} onRevoked={dropApp} />
                  ))}
                </ul>
              ) : (
                <Empty>
                  No Claude Code apps are connected.{" "}
                  <button type="button" className={LINK} onClick={() => askAssistant(ASSISTANT_PROMPTS.connectApp)}>
                    Connect Claude Code…
                  </button>
                </Empty>
              )}
            </Section>
          </>
        ) : null}
      </div>
    </div>
  );
}

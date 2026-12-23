# Connections screen

**Status:** built (Sep 2026, Wave 2). Code: `src/automailic/api/routes/connections.py` (read model +
Check now), `frontend/src/features/connections/` (`ConnectionsView.tsx`, `useConnections.ts`,
`navigation.ts`, `types.ts`, additions to `api.ts` / `copy.ts` / `useMcpSignIn.ts`,
`McpSignInAlertAction.tsx`), fenced `--- connections ---` blocks in `api/app.py` (router),
`tool_framework.py` (`approval_after_rules`), `WorkspaceSidebar.tsx`, `WorkspacePage.tsx`,
`icons.tsx` (`PersonIcon`). Tests: `tests/test_connections_api.py`. Wave 3 (P): the "files" line
(`tool_framework.file_send_approval`, `setup/file_policy.py`) and the chat equivalents of every
action (`setup/connection_tools.py`, `mcp.sign_out` `all_users`); tests
`tests/test_file_send_policy.py`, `tests/test_connections_chat_parity.py`.

**The owner's condition (Sep 2026): nobody may NEED this screen.** Everything it does is also
reachable by talking to the assistant, or from the alert or card that raised the issue — see
"Everything here, in chat" below — and it stays a quiet footer entry.

## What it is

One place where an operator or advisor sees every tool and account the assistant works with —
whether each works, which account it uses, what it may do without asking — and fixes connection
problems without going through chat: **Sign in**, **Reconnect**, **Disconnect**, **Check now**,
**Revoke**. It is reached from the quiet **Connections** entry at the foot of the sidebar (beside
Automation) and from the **Open Connections** link on a *Finish connecting / Reconnect* alert.

It is a **trust-and-access panel, not a settings screen**. The owner's rule: chrome is for
reading, navigation, prose, trust/safety controls that must bypass the agent, and secret entry.
Signing in and out, re-checking and revoking are exactly those controls. Everything that
*changes configuration* — adding a tool, changing what runs without asking, reconnecting a
mailbox with a password, connecting Claude Code — stays with the setup assistant: those links
(**Add a tool…**, **Change what runs without asking…**, **Reconnect…**, **Get help fixing it…**,
**Connect Claude Code…**) open a new chat with the assistant with a sentence pre-filled in the
composer (not sent), and the person finishes it.

## What it shows

Four groups:

| group | rows | from |
|---|---|---|
| Shared with the workspace | MCP servers with a workspace connection | `SetupService.list_mcp_servers` |
| Your accounts | MCP servers where each person signs in with their own account (`connection: per_user`) | same |
| Mailboxes | the real mailboxes the caller may see | `visibility.ConversationAccess.can_see_mailbox` |
| Claude Code apps | the bridge apps the caller registered (not revoked) | `BridgeService.apps.list` |

A **tool server row**: display name, where it runs (**On this computer** for stdio, else the
remote **host[:port] only**), status, *Connected as …* (or *Signed in as …*), *Checked N ago*,
the problem if any, and **N tools** expanding into **Runs without asking** / **Asks you first**
with each tool's label and first sentence, and — in amber, the agent's colour — where that
flips: *"Runs without asking in the Walt Disney World quotes workflow"*, *"… when “Quote
requests” applies (Organization program)"*. A tool that takes files (an outside tool with a
base64 file parameter) adds one line: *"Asks before sending files"* (muted), or in amber
*"Sends files without asking — allowed by admin policy for this server"* / *"… for this tool"* /
*"… allowed by the Organization program"*, plus the workflows or steps that flip it (*"Sends files
without asking in the … workflow"*). Files sent to outside tools ask first by default — see
`docs/generated-attachments.md` §3b.

Under the **Mailboxes** rows: **Add Gmail** / **Add Outlook** (when the server has that client's
secret), how many mailboxes the caller may connect, and for a manager **−** / **+** to change it. A
mailbox added this way shows **Sign in again** to its owner when its sign-in stops working. See
`docs/container-deployment.md` §2b.

Statuses: Connected · Needs sign-in · Reconnect needed · Error · Waiting for its key · Not
connected · Turned off · Not checked yet (mailboxes). The header sums up *N need attention*.

## Where each field comes from

| field | source |
|---|---|
| `connection`, `auth`, `state`, `account`, `checked_at`, `error`, `can_manage`, `connected_users` | `McpOAuthManager.describe_connection(tenant, server, user_id=<session user, or None for the trusted host>)`; on a build without it, derived from `auth_summary` (workspace level; `can_manage` = workspace manager) |
| `name`, `provider_host` | `McpOAuthManager.display_name` / `provider_host_for` (status doc) |
| `runs_on` | the manifest's transport / URL host — never the URL itself |
| tools, `available` | tool registry, tag `mcp_server:<id>` (health `healthy` and enabled) |
| `runs_without_asking` | `tool_framework.approval_after_rules` — the approval gate's own rule step — over the tool's default (`requires_approval` / `side_effects`, operator overrides included) and the organization program's tool policies |
| `exceptions` | each enabled, in-force, non-dry-run program step (org program, and the mailbox programs the caller may see) and mailbox tool policy whose effects flip that decision; steps of a **live** workflow (`list_workflows`) are named as the workflow |
| tool `files` (`asks_first`, `allowed_by`, `exceptions`) | only for tools that take files (`tool_framework.sends_files_out`): `tool_framework.file_send_approval` — the gate's file rule — over the same effects, with the tool's operator override and the server's `mcp.set_file_policy` read through `ToolRegistry.file_send_policy`; `allowed_by` is `{"kind": "admin", "scope": "tool"|"server"}` or `{"kind": "policy", "program": …}` |
| `needs_secret` | a pending secure-input request naming the server |
| mailbox status | the mail watch (`WatchStateStore`: last poll, failures, stopped on an auth error → *Reconnect needed*), a pending secure input (→ *Needs sign-in*), and the last **Check now** — whichever is newest |
| app `summary` | the app's scopes in plain words; `last_used_at` = `last_seen_at` |
| `checked_at` / last check | `connections.last_check.<mcp|mailbox>.<id>` (plaintext config: ok, when, scrubbed reason), written by Check now |

A `GET` never opens a connection. The only live checks are **Check now**:

- `POST /api/connections/mcp/{id}/check` — a hosted sign-in first runs the background check
  (`check_server`: renew ahead of expiry; a dead grant takes the Reconnect path), then
  `refresh_mcp_server` (connect and rediscover the tools) for shared servers; a per-user
  connection runs `check_server` for the caller's own sign-in only. Nothing to check before a
  sign-in. Returns `{"connection": <fresh row>}`.
- `POST /api/connections/mailboxes/{id}/check` — `SetupService.healthcheck_mailbox`; when it
  passes and the caller manages the mailbox, a mail watch the supervisor stopped is restarted
  (as a fresh sign-in does). Returns `{"mailbox": <fresh row>}`.

Sign in / Reconnect reuse `POST /api/mcp/servers/{id}/oauth/start` through `useMcpSignIn`
(popup, or the same-tab fallback — the resume marker's `view: "connections"` brings the person
back to this screen); Disconnect reuses `…/oauth/disconnect` (after a confirmation that says
what stops working); Revoke reuses `POST /api/bridge/apps/{id}/revoke`.

Each row carries `actions` — what the caller may do now — so the screen never offers a
button the server would refuse.

## Permissions

- Tenant resolution and session pinning as everywhere (`deps.get_tenant_id`); app tokens never
  reach these routes (the bridge gate's allowlist); enforced mode needs a session.
- **Shared connections**: everyone sees them; only a workspace manager — the trusted host (no
  session), an org_admin, or the workspace owner (`McpOAuthManager.is_connection_manager`) —
  may act. Others get `can_manage: false`, `actions: []`, *"Only an admin can change the shared
  connection"*, and a 403 from Check now.
- **Per-user connections** ("Your accounts"): each row is the viewer's own sign-in
  (`describe_connection` with the caller), and each person signs in or out of their own
  account (`…/oauth/start` binds the sign-in to the caller). Managers also see *N people
  connected* (`connected_users`, only set for them) and **Sign everyone out** (action
  `disconnect_all` → `…/oauth/disconnect?all_users=true`, after a confirmation).
- **Someone else's sign-in card**: an `mcp.oauth_required` card carrying `connection:
  "per_user"` and a `user_id` that isn't the viewer's shows its Sign in button disabled with
  *"Only the person this chat belongs to can connect their own account."*
  (`features/connections/viewer.ts`: the viewer is `GET /api/auth/me`'s user, or on the trusted
  host `GET /api/me`'s; unknown → the button stays live and the server decides — it answers 403).
- **Mailboxes**: only those the caller may see (Domain 14 rule); Check now needs visibility (403
  otherwise); reconnecting (and the watch restart) needs mailbox authority
  (`require_mailbox_authority`: owner, `mailbox_admin:<id>`, org_admin).
- **Program exceptions**: the org program, plus only the mailbox programs of mailboxes the
  caller may see.
- **Apps**: only the caller's own registrations.

## Secret-free

The projection never carries credential values, secret refs, headers, env, command lines, token
hints or URLs; `error` text (from the sign-in status, the mail watch, a failed check) is scrubbed:
URLs shrink to their host, `Bearer …`, `password=…`, `token: …` and anything long and
token-shaped become `[hidden]`, clipped to 200 characters. `tests/test_connections_api.py`
asserts this on the serialized JSON after a real (fake-provider) sign-in, with secrets planted
in env, headers, the URL, a mailbox password, app tokens and a failing check's error.

## Live updates

Rows re-read when a sign-in finishes anywhere (the callback page's `postMessage` and its
`BroadcastChannel("automailic:mcp-oauth")`), when a connection alert appears or resolves (the
workspace passes its alert stream), when the window regains focus, and after every action (Check
now returns the fresh row). The first load follows the Vitals API idiom (skeleton after 250 ms,
"taking longer than usual" after 8 s, a retry on failure); later refreshes are quiet.

## Deep links and hand-offs

`features/connections/navigation.ts` — window events the workspace handles, so other surfaces
need no workspace imports: `openConnections({serverId})` (switch to Connections and highlight
that row) and `askAssistant({text, subject})` (new chat, `text` pre-filled). A popover that
should close when Connections opens can use `useOnOpenConnections`.

## Everything here, in chat

The owner kept this screen on one condition: a user must never NEED it. Each action has a chat
path (or lives on the alert / card that raised the issue), with the same permission rules:

| on this screen | by talking to the assistant (Integrations skill) or on the card |
|---|---|
| Sign in, Reconnect | `mcp.sign_in` — a Sign in / Reconnect card in the chat; the *Finish connecting* / *Reconnect* alert carries its own **Sign in** button |
| Sign out / Disconnect | `mcp.sign_out` (approval-gated; a shared tool needs a workspace manager, a per-person tool signs out the chat's owner) |
| Sign everyone out (per-person tools) | `mcp.sign_out` with `all_users: true` — only when the chat's owner is an org_admin or the workspace owner |
| Check now — tool server | `connections.check {server_id}` — the same `_run_mcp_check` (renew a hosted sign-in ahead of expiry, then reconnect and rediscover), the same `can_manage` rule (a shared server: workspace managers; a per-person one: the owner's own sign-in), and it records the same last check, so the screen agrees |
| Check now — mailbox | `connections.check {mailbox_id}` — a live healthcheck for a mailbox the chat's owner may see; if it works again and they hold mailbox authority, a mail watch the supervisor stopped is restarted (the supervisor is handed over by `api/app.py`: `attach_mail_watch`). Unlike `drivers.healthcheck_mailbox` it stays available while the mailbox is marked broken |
| what runs without asking / asks first / asks before sending files | `connections.list` — this screen's rows for the chat's owner (the same `_approval_index` / `_tool_row`), plus their mailboxes and their Claude Code apps |
| Change what runs without asking / what may receive files | workflows and program steps (`workflow.*`, `program.*`), `mcp.set_file_policy` |
| Revoke a Claude Code app | `apps.revoke` (the Claude Code skill) |
| Add a tool…, Get help fixing it…, Reconnect… (mailbox), Connect Claude Code… | already chat hand-offs |

`connections.list` / `connections.check` (`src/automailic/setup/connection_tools.py`) run this
module's own read model and Check now (imported lazily; `_pending_secrets` and `_run_mcp_check`
moved to module level, unchanged) as the person the conversation belongs to — so chat and screen
can never disagree. Nothing else in the main UI depends on this screen: alerts keep their own
Sign in button (the **Open Connections** link beside it is optional), and the sidebar entry stays
a quiet footer item next to Automation.

## Limitations / next

- The mailbox status is only as fresh as the mail watch (a mailbox added after the server started
  has no watch until a restart) or the last Check now.
- Removing a tool server, or changing its approval settings, is the assistant's job; the screen
  links there rather than editing.
- `apps.list` / `apps.revoke` (the Claude Code bridge tools) don't yet apply the HTTP rule that a
  non-manager sees and revokes only the apps they registered.

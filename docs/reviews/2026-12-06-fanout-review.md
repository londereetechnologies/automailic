# Automailic — multi-agent code review (2026-12-06)

15 read-only reviewers (7 Sonnet: architecture / UI defects / polish; 8 Haiku: per-area scanners) covered
backend, drivers, connectors, frontend, plugin hosts, bridge, CLI, CI. Each finding below is tagged:

- **✅ verified** — re-checked against the code (and, where noted, executed) during consolidation.
- **reported** — from one reviewer, not independently re-checked. Treat as a lead, not a fact.

Line numbers are as of commit `4f20463` plus the uncommitted `cli.py` / `README.md` / `tests/test_cli.py` changes.

---

## 0. Fix-first list (highest leverage)

| # | Issue | Why it's first |
|---|---|---|
| 1 | IMAP/SMTP connect **without TLS certificate verification** | Any network MITM gets the mailbox password/token |
| 2 | No Host/Origin check + `require_session=False` locally → **DNS-rebinding** drives the whole API | Any web page the user visits can read/send mail |
| 3 | Approval-gate bypasses reachable from **prompt-injected email** (`program.upsert_step` → `approval: auto`, `runtime.set_model` base_url, MCP `readOnlyHint`) | The product's core promise is "asks before it acts" |
| 4 | `/api/plugin/session` **mints tokens for any tenant/user** without verifying the external token | Full account access for anyone who can reach the port |
| 5 | **Queued approval triggers are coalesced away** → approved sends never happen | Silent loss of user-approved actions |
| 6 | **Poison message stalls a mailbox forever** | Ingest stops; user sees no new mail |
| 7 | IMAP `RFC822` fetch **marks the whole inbox read**; Gmail history paging **skips mail** | Visible data damage on first run |
| 8 | Frontend: **queued/typed chat text is sent to the wrong conversation** on switch | Agent acts on an instruction meant for another thread |
| 9 | Approve/Deny/search **block for the whole agent turn** (no `background_wake`) | Primary buttons hang; double-clicks double-act |
| 10 | Encryption root falls back to **in-memory key** on Postgres | Every stored secret unreadable after restart |

---

## 1. Security & the approval gate

### Status after the security pass (2026-12-06, uncommitted)

Regression tests: `tests/test_security_hardening.py` (20 tests) plus updated `tests/test_url_tools.py`.

| Finding | Status | Where |
|---|---|---|
| IMAP/SMTP TLS unverified | **Fixed** — verifying `ssl.create_default_context()` on all four connect paths | `drivers/imap_smtp.py` |
| DNS rebinding / cross-site requests | **Fixed** — pure-ASGI `HostOriginGuard` (Host allowlist on the trusted host; Origin check on unsafe methods + WebSockets in every mode); `ApiSettings.allowed_hosts` | `api/host_guard.py`, `api/app.py`, `cli.py` |
| CORS app-wide with credentials | **Fixed** — `PathScopedCORS`: Outlook/Gmail embed origins only on `/api/plugin/*` | `api/host_guard.py` |
| Plugin session minting unauthenticated | **Fixed** when `require_session` is on — external token verified with the provider; verified email must be the user's or one of their mailboxes; `local_dev`/`client_session` refused | `plugin_api.py`, `routes/plugin.py` |
| Plugin approve skips `enforce_approval_permission` | **Fixed** | `routes/plugin.py` |
| `X-Actor-Roles` trusted | **Fixed** — with a session, roles come from the database (`live_roles`); the header is only honoured on the trusted host with no session | `api/app.py`, `routes/org.py` |
| Invitation accept overwrites an existing user | **Fixed** (409); list/get need org admin and never return the token | `identity.py`, `routes/org.py` |
| `DELETE /api/watches/{id}` unguarded | **Fixed** — only the caller's own `watch` rule | `routes/watches.py` |
| `GET /api/audit` unguarded | **Fixed** — org admin | `api/app.py` |
| Drafts into any conversation | **Fixed** — `require_actionable` + mailbox must match | `routes/drafts.py` |
| Program writes agent-writable | **Fixed** — approval resolver: required when the run wasn't started by a person, or when the args relax approval (`auto_approve`, `approval: auto/none/off`, `replies: send`, permissions) | `setup/tool_registration.py` |
| `runtime.set_model` base_url | **Fixed** — approval required to change `base_url` or provider (first-time provider set is allowed only from a person's own turn) | `setup/tool_registration.py` |
| SSRF in `web.call_url` | **Fixed** — DNS-resolved check on every redirect hop, connected-peer re-check, no userinfo | `url_tools.py` |
| Hidden text reaches the model | **Fixed** — `display:none`, `visibility:hidden`, `font-size:0`, `opacity:0`, `mso-hide:all`, `hidden`, `aria-hidden` removed before text extraction | `email_rendering.py` |
| IMAP draft send leaks Bcc | **Fixed** | `drivers/imap_smtp.py` |
| `rotate_dek/kek` no approval | **Fixed** — `side_effects=True`, `requires_approval=True` | `security_tools.py` |
| Signature HTML unsanitized | **Fixed** — sanitized at apply time (covers stored and per-call overrides) | `signatures.py` |
| In-memory root key on Postgres | **Fixed** — startup refuses without `AUTOMAILIC_MASTER_KEY` or keychain | `bootstrap.py` |
| *(found while testing)* `sanitize_html` crashed on `<form><input>` | **Fixed** — skip descendants of dropped elements | `html_email.py` |
| Program write authority fails open on `actor_user_id=None` | **Not changed.** `None` is the trusted-host and automated-run case; automated runs are now held by the approval resolver above. Fail-closed needs a decision on trusted-host semantics. | `setup/programs.py` |
| MCP `readOnlyHint` skips approval | **Not changed.** Deliberate, tested design with a per-tool operator override; the operator chose to connect the server. Revisit if untrusted servers are expected. | `setup/tooling.py` |
| Bridge sandboxing, MCP env expansion, stdio sandbox, display-sanitizer SVG bypasses, OAuth origin, audit log persistence | **Open** — not part of this pass | — |

**Correction:** `runtime.set_model` and `signatures.set` are *not* offered on mail threads. The registration loop adds `ADMIN_TOOL_TAG` to every setup tool outside `MAIL_THREAD_CONFIG_TOOLS`, so the "no tag" claims below are wrong. The remaining risk was admin-mode chats and forced rules, which the new approval resolvers cover.


### Critical / high
- ✅ **IMAP/SMTP TLS unverified.** `IMAP4_SSL`, `SMTP_SSL`, `starttls()` built with no SSL context → Python 3.13 falls back to `_create_stdlib_context()` (ran: `verify_mode=0`, `check_hostname=False`). [imap_smtp.py:840-854](../../src/automailic/drivers/imap_smtp.py). Fix: pass `ssl.create_default_context()`.
- ✅ **DNS rebinding / CSRF on the local API.** No `TrustedHostMiddleware`, Host or Origin check anywhere in `src/`; `require_session` defaults `False` (only `True` when remote, [cli.py:728](../../src/automailic/cli.py)); CSRF only enforced when a session cookie exists ([app.py:470-487](../../src/automailic/api/app.py)). Fix: Host allowlist (localhost/127.0.0.1/[::1]), Origin check on unsafe methods + WebSockets, per-install secret header even in local mode. This one fix neutralises many items below.
- ✅ **CORS is app-wide with credentials**, though documented as plugin-only ([app.py:418-434](../../src/automailic/api/app.py), `plugin_cors_enabled=True` default).
- ✅ **Plugin session token minting is unauthenticated.** `create_session` trusts caller-supplied `tenant_id`/`user_id`; `external_token` only checked non-empty; route is exempt from the session gate and CSRF ([plugin_api.py:49-73,149-184](../../src/automailic/plugin_api.py), [_constants.py:28-31](../../src/automailic/api/_constants.py)).
- ✅ **`runtime.set_model` changes `base_url` with no approval** (admin-tagged, see correction above) ([tool_registration.py:1195-1227](../../src/automailic/setup/tool_registration.py)); the stored API key is kept and sent to the new URL. An injected email can redirect the key + full prompts to an attacker host. Fix: approval + admin, allowlist base URLs, drop the secret on base_url change.
- reported **Program steps are agent-writable without approval** and can set `approval: auto` / `auto_approve_tools` / `replies: send`; `skills.activate` (ungated) unlocks `program.*`; catch-all globs are accepted by `approval_after_rules` ([tool_registration.py:1743](../../src/automailic/setup/tool_registration.py) ✅ `requires_approval=False`; [tool_framework.py:208-219](../../src/automailic/tool_framework.py); [rules.py:599](../../src/automailic/rules.py)).
- ✅ **Program write authority fails open** when `actor_user_id is None` ([setup/programs.py:190](../../src/automailic/setup/programs.py)); `invoke_tool` sets `None` on lookup failure/ownerless mailboxes.
- ✅ **MCP `readOnlyHint` (server-supplied) skips approval** ([setup/tooling.py:855-868](../../src/automailic/setup/tooling.py)).
- ✅ **Plugin approve path skips `enforce_approval_permission`** that the web route applies ([routes/plugin.py:201-222](../../src/automailic/api/routes/plugin.py) vs [conversations.py:590](../../src/automailic/api/routes/conversations.py)).
- ✅ **Org-admin roles come from the client header `X-Actor-Roles`** ([app.py:1435-1447](../../src/automailic/api/app.py)).
- ✅ **Invitation accept overwrites any user id** with invitation roles/email ([org.py:87-101](../../src/automailic/api/routes/org.py), [identity.py:695-704](../../src/automailic/identity.py)); reported: tokens are returned in list/get responses and stored in plaintext.
- ✅ **`DELETE /api/watches/{id}` has no visibility/writer guard** ([watches.py:106-117](../../src/automailic/api/routes/watches.py)).
- ✅ **`GET /api/audit` has no admin check** ([app.py:1550-1556](../../src/automailic/api/app.py)).
- ✅ **Drafts can be written into any conversation** — no `require_actionable`, no mailbox match ([drafts.py:67-70](../../src/automailic/api/routes/drafts.py)).
- ✅ **SSRF in `web.call_url`**: string-only host check (ran: `2130706433`, `0x7f000001`, `127.1` pass) + `follow_redirects=True` with no per-hop check ([url_tools.py:49,60](../../src/automailic/url_tools.py)). Reuse `net_guard.guarded_download`.
- ✅ **Hidden text reaches the model.** `to_markdown` keeps `display:none` content (ran) — classic hidden prompt-injection carrier ([email_rendering.py:218,285](../../src/automailic/email_rendering.py)).
- ✅ **IMAP draft send leaks Bcc** (raw stored bytes sent without stripping) ([imap_smtp.py:310-317](../../src/automailic/drivers/imap_smtp.py)).
- ✅ **`security.rotate_dek/kek` declared `side_effects=False`** — no approval on a data-destroying op ([security_tools.py](../../src/automailic/security_tools.py)).
- ✅ **Bridge workers are not sandboxed by default**: `Read/Write/Edit` pre-approved, `acceptEdits`, `restricted=False` ([bridge/apps.py](../../src/automailic/bridge/apps.py)); README claims a private task dir.
- reported **MCP import expands arbitrary process env (e.g. `DATABASE_URL`) into remote URL/headers** ([mcp_config_import.py:158-160,313-330](../../src/automailic/mcp_config_import.py)).
- reported **Stdio sandbox allows any absolute path** (`/bin/sh -c …`) ([mcp_sandbox.py:145-165](../../src/automailic/mcp_sandbox.py)); `safe_env` is dead code.
- reported **Signature HTML is never sanitized** and `signatures.set` needs no approval ([signatures.py:72-76](../../src/automailic/signatures.py)).
- reported **Display sanitizer bypasses**: `<svg><style><img onerror>` and SVG `<animate href=javascript:>` survive; CSS escapes bypass `_scrub_css` (mitigated by sandbox + CSP) ([html_email.py:221-288](../../src/automailic/html_email.py)).
- reported **Remote images proxied by default** — still a read receipt for the sender ([html_email.py:25-32](../../src/automailic/html_email.py)).
- reported Approver modifications execute without re-preview; `email.delete`/`delete_folder`/`calendar.respond` have no approval preview; `send_draft` skips the ORG_SHARED author check; `discard_draft` ungated; model can flip draft→send mode.
- reported OAuth `callback_origin` accepts any loopback origin; `_public_origin` trusts `X-Forwarded-*`; MCP server URLs have no private-IP check; bearer tokens allowed over plain http.
- reported `auth.py` accepts Graph/Google access tokens with no audience check; `.mcp.json` literals with passwords stored in plaintext; schema guard depth/$ref caps bypassable.

### Key management (data loss)
- ✅ **In-memory root key on non-file DBs** (Postgres) when no env/keychain key ([keyprovider.py:154-167](../../src/automailic/security/keyprovider.py)). Fail at startup instead.
- reported `rotate_kek`/`rotate_dek`/`migrate_tenant` see no keys through the async adapter; `rotate_dek` is non-transactional (crash mid-loop = unrecoverable); root-key first-mint race; self-signed key briefly world-readable ([tls.py:75-82](../../src/automailic/tls.py)).
- ✅ **Audit log is in-memory only** — `init_audit()` with no store; `SQLiteAuditStore` never constructed ([app.py:360](../../src/automailic/api/app.py)).

---

## 2. Mail correctness & ingest

### Status after the mail-correctness pass (2026-12-06, uncommitted)

Regression tests: `tests/test_mail_correctness.py` (10 tests) plus updated `tests/test_gmail_driver.py` and `tests/test_imap_smtp_driver.py` (the fake IMAP server now sets `\Seen` on non-PEEK fetches, like a real one).

| Finding | Status | Where |
|---|---|---|
| Approval triggers coalesced away (fix-first #5, from §3) | **Fixed** — every queued `approval_resolved` / `secure_input_provided` runs in order; only ambient triggers (mail, chat, view) coalesce to the latest | `agent_runtime/trigger.py` |
| Poison message stalls the mailbox | **Fixed** — per-message isolation; a message failing 3 rounds in a row is dead-lettered to `WatchState.extra["dead_letters"]` and the cursor advances; auth errors still stop the mailbox; vanished messages are skipped | `ingest/supervisor.py` |
| IMAP marks everything read | **Fixed** — `BODY.PEEK[]`; poll reads only the Message-ID header (also PEEK) | `drivers/imap_smtp.py` |
| IMAP first poll ingests the whole inbox as live mail | **Fixed** — priming round records the high-water UID and emits nothing, like the other providers; history stays the supervisor's backfill | `drivers/imap_smtp.py` |
| No `UIDVALIDITY` handling | **Fixed** — cursor is `"<uidvalidity>:<uid>"` (bare UIDs still accepted); on change, the last 3 days are re-scanned and Message-ID de-duplication drops repeats | `drivers/imap_smtp.py` |
| One IMAP connection shared across threads | **Fixed** — driver exposes `serial_lock`; the async adapter and the watch thread hold it per call | `drivers/imap_smtp.py`, `email.py` |
| Gmail history paging skips mail | **Fixed** — all pages walked in one poll; the cursor reaches the head only after the last page; at the page cap it stops at the last processed record with `fully_drained=False` | `drivers/gmail.py` |
| `Retry-After` never honoured | **Fixed** — `HttpResponse.headers` is case-insensitive; `parse_retry_after` handles seconds and HTTP-dates, clamps to 0–300 s | `drivers/rest.py`, `gmail.py`, `graph.py` |
| Cross-tenant mailbox resolution | **Fixed** — every ingest caller passes `tenant_id`; without one, an id present in several tenants raises instead of picking the first | `conversation_manager/*`, `ingest/supervisor.py`, `plugin_api.py`, `api/app.py` |
| `to_markdown` `RecursionError` on deep nesting | **Fixed** — falls back to iterative visible-text extraction | `email_rendering.py` |
| Reported-only items below (Graph delta, folder-wide EXPUNGE, SEARCH injection, Graph draft escaping, non-transactional ingest, malformed Date/charset, webhook clientState) | **Open** — not verified or changed in this pass | — |


- ✅ **Poison message stalls the mailbox**: no per-event try/except; cursor saved only after the whole batch ([supervisor.py:400-412](../../src/automailic/ingest/supervisor.py)). Dead-letter + advance.
- ✅ **IMAP marks everything read** — `UID FETCH (RFC822 FLAGS)` instead of `BODY.PEEK[]`; first poll fetches the whole inbox ([imap_smtp.py:717](../../src/automailic/drivers/imap_smtp.py)).
- ✅ **No `UIDVALIDITY` handling** — folder rebuilds silently skip new mail.
- ✅ **IMAP shares one `imaplib` connection across `to_thread` workers with no lock** — interleaved SELECT/FETCH → wrong-folder flag/move ([email.py:678-686](../../src/automailic/email.py)).
- ✅ **Gmail `history.list` ignores `nextPageToken`** and jumps cursor to head — bursts lose mail ([gmail.py poll_changes](../../src/automailic/drivers/gmail.py)).
- ✅ **`Retry-After` never honored** — `dict(response.headers)` is lowercase; drivers look up `"Retry-After"` ([rest.py:130](../../src/automailic/drivers/rest.py)); HTTP-date values would also crash `int()`.
- ✅ **Cross-tenant mailbox resolution** — first mailbox id match across all tenants; every tenant's mailbox id is `"primary"` ([inbox_threading.py:250-255](../../src/automailic/conversation_manager/inbox_threading.py)).
- ✅ `to_markdown` raises `RecursionError` on 2,000 nested `<div>`s (ran); ingest-path reachability not traced.
- reported Graph delta first call emits the whole inbox; read/flag updates re-emit as new mail; 410/404 resync not handled.
- reported Folder-wide `EXPUNGE` after single-UID delete/move removes other clients' `\Deleted` messages.
- reported IMAP SEARCH query interpolated raw (quote/CRLF injection).
- reported Graph native drafts: `text_body` → HTML without escaping.
- reported Ingest is non-transactional (message row before `email.received` → lost event on crash); concurrent ingests duplicate conversations; `materialize_thread` ingests historical mail as live (triggers rules/routing).
- reported Malformed `Date` / unknown charset aborts a whole list page; calendar `TZID` ignored (naive datetimes); `resolve_agent_message_id` disagrees with the projector's collision-free length.
- reported Graph webhook `clientState` lost on restart; `watch()` uses placeholder topic/URL.

---

## 3. Backend architecture defects (surface as UI bugs)

- ✅ **Approval triggers coalesced away**: queued triggers are drained and only `drained[-1]` runs ([trigger.py:124-128, 209-217](../../src/automailic/agent_runtime/trigger.py)). Two approvals during a busy turn → one run stuck in WAITING_APPROVAL; card shows "granted", mail never sent.
- ✅ **Lock leak**: setup after lock acquisition runs outside `try/finally` ([trigger.py:131-141](../../src/automailic/agent_runtime/trigger.py)) → 5-minute dead conversation, queued triggers stranded.
- ✅ **Stray cancel flag**: `/cancel` sets the flag with no active run ([conversations.py:404-408](../../src/automailic/api/routes/conversations.py)) → user's next message is cancelled.
- ✅ **Approve/Deny/search block for the whole agent turn** — `dispatch_wake=True` without `background_wake` ([conversations.py:614-619](../../src/automailic/api/routes/conversations.py), [events.py:63-67](../../src/automailic/conversation_manager/events.py), search.py:108,266).
- ✅ **SSE live tail drops `sequence <= cursor`** — out-of-order bus publishes lose events permanently ([conversations.py:366](../../src/automailic/api/routes/conversations.py)); no persistence-poll tail despite the EventBus docstring (cross-process events never reach open streams).
- ✅ **Blocking SQLite + Python cosine inside async `rag/index.query`** freezes every request/SSE stream ([rag/index.py:202-203](../../src/automailic/rag/index.py)).
- ✅ **Alert snooze is a no-op** (`needs_you()` ignores `snoozed_until`) ([alerts/store.py:237-243](../../src/automailic/alerts/store.py), [models.py:109-116](../../src/automailic/alerts/models.py)).
- reported Approve/deny not idempotent (double-click → double `approval.granted`, double resume, counter goes to 0 with a card pending).
- reported Duplicate event ids still publish + wake (retried chat → duplicate agent reply).
- reported Conversation is a whole-record JSON blob; many read-modify-write paths overwrite `pending_approvals`, `current_agent_run_id`, `event_count`; `release_lock` before clearing run id.
- reported Recovery (`reap_stale_runs`, `reconcile_pending_wakes`) only at supervisor start and only if mail watch enabled; `apply_inactivity_policy` has no callers; one process-wide `AgentRuntime` chosen from the first tenant with a key.
- reported Lifespan blocks first request on serial mailbox connects/logins; inline embedding per ingested message; healthcheck force-reconnects the shared driver every 4 s from the UI.
- reported `ThreadedAsyncPersistenceDriver.transaction()` enters/exits on different threads (latent deadlock) — explains why nothing uses transactions.
- reported Alerts are process-memory only and approval alerts are generated by a 2 s poller that runs only while a stream is open.
- reported Persistence: list `limit` applied before Python-side filters (short pages); rule-tagged messages never match tag search; SQLite/Postgres drift (search semantics, delete cascades); no migration runner; one corrupt event row breaks a conversation's replay.

---

## 4. UI — stale / wrong-thread content

- ✅ **Type-ahead message posts to the wrong chat** — flush effect sees B's id with A's `queuedMessage` before `resetQueued` lands ([useChatComposer.ts:126-132](../../frontend/src/features/workspace/useChatComposer.ts)). `chatInput` and its idempotency key also carry across conversations.
- ✅ **Draft edits dropped on switch** — unmount only clears the autosave timer ([DraftEditor.tsx:470-475](../../frontend/src/features/compose/DraftEditor.tsx)).
- ✅ **`loadChats` swallows errors → startup creates a new chat** on any transient failure ([WorkspacePage.tsx:838-849, 990-996](../../frontend/src/pages/WorkspacePage.tsx)).
- ✅ **Streamed agent text never rendered** — zero `chat.agent_delta` handling in `frontend/src`; deltas accumulate in the event cache.
- reported One `conversationId` shared by Chats tab and Inbox thread; `activeConversation` not reset → controls (Pause/Complete) act on the wrong conversation, containment warning shown on unrelated chat.
- reported `selectFolder` / `loadMoreMessages` / `refreshCurrentFolderMessages` / `selectAccount` / `loadFolders` have no stale-response guard; refresh resets list but keeps cursor (pages silently skipped).
- reported `selectedMailboxId` vs `currentMailboxId` diverge on account switch → replies/forwards through the previous account.
- reported Failed `loadThreadMessages` caches `[]` (poisoning); cold `openThread` has no post-await guard; completion cache keyed without mailbox.
- reported "Retry now" on the stream banner wipes queued message, failed bubble and attachments (`onReset` on every effect run).
- reported Alerts: upsert-only client, resolved-while-hidden alerts never removed, snapshot can resurrect resolved alerts, no tenant reset.
- reported Agentic search: stale refreshes overwrite newer state; WS frame → full refetch (O(n²)) + 2 s poll.
- reported `EmailCard` stuck "Loading" after collapse/expand mid-load; `useMailSync` state not per-mailbox; `useMailWatch` double-counts.
- reported Drafts have no version precondition; client merges `version` in arrival order; send is non-atomic (double send).
- reported Timeline keyed by array index, events not sorted by sequence; timestamps compared with `localeCompare`.

## 5. UI — blocking & parallelism

- reported First paint gated on `/api/config/agent-runtime`; every reload flashes the provider-setup form (null = "needs setup").
- reported Startup is a 7-step serial waterfall including a live IMAP login; parallelise `loadChats`/`loadMailboxes`, fire folders/messages alongside the healthcheck.
- reported Polling duplicates push: branding + secure inputs every 4 s (re-renders the whole 1,873-line page each tick), mail watch every 5 s scanning all conversations server-side.
- reported No default timeout/abort in `apiRequest`; `WorkspacePage` passes no signals.
- reported Server-side serial loops that should be bounded `gather`: `/folders` (3 provider calls), `/messages` (4–6 DB hops per row), `/api/connections` rows, `materialize_thread`, startup MCP refresh, initial sync. (Add the IMAP connection lock **before** parallelising IMAP.)

## 6. Plugin / extension / widgets

- ✅ Extension service worker throws at load — `chrome.alarms` used without the `alarms` permission ([service-worker.ts:110](../../extension/service-worker.ts), [manifest.json](../../extension/manifest.json)); manifest also requests unneeded `gmail.readonly`.
- reported Session exchange contract mismatch (client sends no `tenant_id`/`user_id`, reads `data.token` vs server's `session_token`; `office_sso` not in enum) → real Outlook/Gmail panels can't connect.
- reported Context route ignores camelCase `messageId`/`threadId` and returns a flat shape the panel doesn't read; "Start agent" can't work.
- reported Panel keeps the previous thread when selection clears; `loadEvents` has no conversation guard (A's events appended to B; shared `lastSeqRef`).
- reported Gmail content script binds to the first `[data-legacy-message-id]` in the DOM; runtime messages accepted without sender check; no per-tab state.
- reported WS URL carries the session token and targets a non-existent route; badge reads `count` but server returns `pending_approvals`; Outlook `removeHandlerAsync` without handler; remote-widget origin check never matches (`"null"` origin).

## 7. Maintainability, redundancy, portability

- God modules: `WorkspacePage.tsx` (1,873 lines, ~60 `useState`, no router), `api/app.py` (1,557 lines, 78-key `SimpleNamespace` service locator), `register_builtin_setup_tools` (~2,230-line function), `invoke_tool` (~390 lines), `mcp_oauth.py` (3,491 lines).
- Layering: `ingest/supervisor.py` imports from `api.app`; routes reach into `deps.runtime.*` internals; callers read `manager._drivers`; driver capabilities discovered via `hasattr`.
- Redundant implementations: ≥4 HTML→text converters, 3 sanitizers with different policies, ≥4 address parsers; two SSRF policies (`net_guard` vs `mcp_oauth._address_refused`); three program/rule write paths with different checks; five "is this read-only?" functions; duplicated retry/token/watch-loop code per driver; SQLite and Postgres drivers (~3,100 lines) drifting.
- Portability: ✅ `os.killpg`/`SIGKILL` in `bridge/spawn.py:608` (AttributeError on Windows, not caught); stdio sandbox rejects Windows absolute paths; POSIX-only `chmod` assumptions for key files; Windows reserved filenames not handled; `fnmatch` case-folds on Windows (globs match differently per OS); `dev-backend.sh` hard-codes `.venv/bin/python`.
- CI: pytest on ubuntu only; no ruff/mypy, no macOS/Windows, no frontend tests, Docker build not exercised, actions pinned by tag. Dockerfile runs as root and `EXPOSE 3000` is unreachable with the default host.
- ✅ **Uncommitted `cli.py` change**: `request_agent_key_in_browser` returns `False` silently when no pending request matches ([cli.py:629-631](../../src/automailic/cli.py)) and the terminal prompt fallback was removed → `automailic chat` can exit with no output. Add a message + test.

---

## 8. "Does this look professional?" — UI/UX review

**Verdict.** Not yet Linear/Superhuman-grade, but the foundation is better than most OSS agents: a named token layer ("Signal"), a deliberate graphite + cyan/amber palette, a vitals motion vocabulary with reduced-motion support, and a keyboard-driven approval queue. What breaks the professional feel is that the token system is a façade and the details are developer-grade.

✅ Spot-checked counts: `outline-none` ×20 vs `focus-visible` ×1; `text-[10px]/[11px]` ×100; `text-stone-400` ×115 (≈3.5:1 contrast on surface — fails AA at that size); `isComposing` ×0 (Enter sends mid-IME composition); Tailwind `white`/`stone`/`slate`/`gray` are remapped to dark tokens; fonts load from Google Fonts CDN.

**Top issues**
1. Token layer inverted/leaky — ~573 legacy neutral classes vs ~136 semantic; `bg-white` means "dark surface"; off-palette hexes (`#2563eb`, `#c0432b`, pastel avatars, white email iframe).
2. Type scale tiny and ad-hoc (100 arbitrary 10/11px sizes).
3. Secondary text fails contrast.
4. No visible focus; no global shortcuts/⌘K; no focus-trapped dialogs; Enter-to-send ignores IME.
5. Raw `err.message` (39 sites), internal tool ids (`email.send_draft`), raw permission ids and "jailbreak / prompt-injection" copy leak into UI.
6. Icon system inconsistent (8 stroke widths, inline SVGs, text glyphs `× ‹ ⤢ ▲`).
7. Light-theme leftovers in a dark-only app (white HTML mail, `color-mix(…, white)`).
8. Trust surface: good previews, but no undo-send, no "sending from X" line, no "Sent" receipt, `window.confirm` dialogs, 4 s toasts with no action slot.
9. Empty/loading/error states are bare one-liners; no error boundary; no "last synced".
10. First run is a 3-field form with no presets/test-connection; sign-in has no branding; no favicon.

**Roadmap**
- *Quick wins (≤1 day each):* global `:focus-visible` ring; raise `--ac-n-400`; 12px floor; fix `ChatComposer.tsx:70,171`, `ThreadPreviewRow`, `StatusDot` colors; `role="alert"` + action slot on toasts; `!isComposing` guard; replace `window.confirm`; self-host fonts + favicon; human labels for tools/permissions; delete dead `.ac-item/.ac-hero/.ac-card` CSS.
- *Medium (≤1 week):* `errorCopy()` mapper; `EmptyState`/`ErrorState`/`PageSkeleton`; one icon library; `Button`/`IconButton`/`Badge`/`Input` primitives; hotkey layer + ⌘K; undo-send + "sending from" + sent receipts; dark treatment for HTML mail; 3-step onboarding with "Test connection".
- *Design-system level:* real semantic tokens + codemod + delete legacy aliases + lint bans on arbitrary values/hex; 5-step type scale, 4px spacing, 3 radii, 3 elevations; light theme via token swap; Storybook + visual regression; a11y program (axe in CI, roving tabindex, 44px targets); unified motion tokens.

---

## 9. Suggested sequencing

1. **Stop the bleeding (security):** TLS context for IMAP/SMTP; Host/Origin + local auth header; lock down `/api/plugin/session`; remove `X-Actor-Roles`; gate `runtime.set_model`, program writes, `signatures.set`, MCP `readOnlyHint`; fail-closed authority; strip hidden HTML before the model sees it; fix `web.call_url` SSRF; fail startup without a durable root key.
2. **Stop data loss:** per-message ingest isolation; `BODY.PEEK[]` + `UIDVALIDITY`; Gmail paging; never coalesce approval triggers; lock leak; idempotent approvals; Bcc strip; IMAP connection lock.
3. **UI correctness:** per-conversation composer/queue state; split chat vs. thread conversation ids; request-generation guards on folder/account/thread loads; draft autosave flush; render `agent_delta`; alert snapshot-on-reconnect.
4. **Responsiveness:** `background_wake` on approve/deny/search; move RAG off the loop; parallelise startup + server fan-outs; kill polling that duplicates push.
5. **Structure:** split `WorkspacePage` (router + per-feature state), service layer behind `app.py`, one SSRF/sanitizer/HTML→text/address module, one approval-decision function; CI lint/types/OS matrix.
6. **Polish:** quick wins → primitives → token overhaul.

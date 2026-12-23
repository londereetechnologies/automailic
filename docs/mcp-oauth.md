# Signing in to hosted MCP servers (MCP OAuth)

**Status:** built (Sep 2026). Code: `src/automailic/mcp_oauth.py` (flow, token store, `httpx.Auth`),
`src/automailic/api/routes/mcp_oauth.py` (start / callback / disconnect),
`src/automailic/setup/mcp_oauth_tools.py` (agent tools), fenced `# --- mcp oauth ---` blocks in
`mcp_runtime.py`, `setup/tooling.py`, `setup/models.py`, `mcp_config_import.py`, `events.py`,
`conversation_manager/{models,wake}.py`, `prompt_assembly.py`, `alerts/{models,store}.py`,
`bootstrap.py`, `api/app.py` (router + the background-check task), `api/_constants.py` (callback
exempt from the session gate's JSON 401), `cli.py`. Tests: `tests/test_mcp_oauth.py` (unit, fake provider on
`httpx.MockTransport`), `tests/test_mcp_oauth_routes.py` (HTTP surface, tenant isolation, agent
tools), `tests/test_mcp_oauth_e2e.py` (the hosted Content Hub mock,
`demo/travel_agency/hosted/content_hub.py`), `tests/test_mcp_oauth_ux.py` (display names, account
identity, sign-in alerts, grouped sign-in, background checks, branding, the session page),
`tests/test_mcp_oauth_per_user.py` (per-user connections: two advisors, an org_admin and the hub mock).

## Why

Automailic could connect MCP servers over stdio, or over HTTP with static headers. Hosted SaaS MCP
servers — Figma, Canva, Google Drive, Notion, HubSpot, most hosted CRMs/CMSs — instead use the
**MCP authorization flow**: OAuth 2.1 authorization code + PKCE, with discovery (RFC 9728 protected
resource metadata → RFC 8414 / OIDC authorization-server metadata), dynamic client registration
(RFC 7591) and resource indicators (RFC 8707). The operator is non-technical, so automailic runs this
as a **server-side web flow**: they click "Sign in to <server>", approve on the provider's own consent
screen in a popup, and the server's tools light up. The agent never sees a credential.

A connection is either **shared with the workspace** (the default: one sign-in per tenant + server —
the agency's CMS, a Figma team) or **per user** (each person signs in with their own account — their
own Drive, calendar or mail); see *Per-user connections*.

## The flow

```
Operator (UI)              Automailic API                         MCP server / its authorization server
─────────────              ─────────────                         ────────────────────────────────────
                           import / refresh ── POST initialize ─▶ 401 WWW-Authenticate: Bearer
                           ◀── auth.type := "oauth" (persisted), status needs_sign_in, tools hidden
"Sign in" ── POST …/oauth/start {conversation_id?} ─▶
                           probe (401 challenge) ─────────────────▶ resource_metadata, scope
                           GET PRM (RFC 9728) ────────────────────▶ authorization_servers, scopes
                           GET AS metadata (RFC 8414 / OIDC) ─────▶ endpoints, issuer, PKCE, iss support
                           POST /register (RFC 7591, if needed) ──▶ client_id (public, "none")
                           store pending state (sha256(state) → verifier, redirect, user, conv, origin)
◀── {authorization_url, expires_at}
popup → authorization_url ─────────────────────────────────────────▶ consent screen
popup ◀────────────── 302 <app origin>/api/mcp/oauth/callback?code&state&iss
popup ── GET callback ──▶  consume state (single use), check TTL, session user, iss (RFC 9207)
                           POST /token (code + verifier + same redirect_uri + resource) ─▶ tokens
                           store tokens (encrypted); status connected; resolve Reconnect alert
                           refresh the server → tools discovered, HEALTHY
                           mcp.oauth_connected → originating + waiting conversations (wakes the agent)
◀── HTML: postMessage({type:"automailic:mcp-oauth", server_id, status}) to the opener, close()
```

Every MCP request then goes through `McpOAuthHttpAuth` (an `httpx.Auth` on the streamable-HTTP /
SSE transport): it reads the current access token from the store, refreshes ahead of expiry
(60 s skew), refreshes **once** on a 401 and retries, and raises `McpSignInRequired` when no usable
token remains.

## Contract

### Manifest

`McpServerManifest.auth: McpAuthConfig | None` (http/sse only; `auth` on a stdio server is a
validation error):

```json
{"type": "oauth", "client_id": "optional", "client_secret": {"secret_ref": "…"} | {"secure_field": {…}},
 "scopes": ["optional"], "authorization_server": "optional https URL", "resource": "optional https URL"}
```

`client_secret` has the same value shapes as headers but may never be a literal: a `secure_field`
becomes a secure-input request stored at `mcp.secret.<server_id>.oauth_client_secret`. An HTTP server
whose connect attempt answers **401 + `WWW-Authenticate: Bearer`** is marked `auth.type = "oauth"`
automatically (persisted) — at import/refresh/startup, or when a tool call to an unmarked server gets
that answer — which is how a Claude `.mcp.json` entry with just a URL becomes a sign-in.
`mcp_config_import` also accepts an `"auth": {"type": "oauth", …}` or Claude-style
`"oauth": {"clientId", "clientSecret", "scopes"}` block (the secret becomes a secure field, never read
from the file). Re-registering a server at a new URL forgets its sign-in; re-registering without
`auth` at the same URL keeps the auto-detected marking. Optional `display_name` (see *Friendly names*).

### Friendly names

Every surface — events, alerts, tool results, the generated `mcp.<id>` skill, `GET /api/mcp/servers`,
`automailic mcp list`, the callback page — shows a **display name**, never the id
(`mcp_oauth.display_name_for`):

1. an explicit label: the manifest's `display_name`, or a `name` a person formatted (anything but the
   id itself / a lower-case slug such as an import key `"hub"`);
2. the server's own RFC 9728 `resource_name` (the Content Hub sends "Castle & Compass Content Hub"),
   persisted in the status doc at discovery (flattened, ≤ 80 chars);
3. the prettified id: ids of ≤ 3 characters upper-cased (`cms` → `CMS`), otherwise title-cased words
   with common acronyms kept (`google-drive` → `Google Drive`, `my-crm` → `My CRM`).

`provider_host` is where the operator approves access: the authorization endpoint's `host[:port]`
(e.g. `mcp.figma.com`, `127.0.0.1:8765`).

### HTTP

`GET /api/mcp/servers` — each server row's `name` is its display name (also as `display_name`) and it
gains `auth`:

```json
{"server_id": "hub", "name": "Castle & Compass Content Hub", "display_name": "Castle & Compass Content Hub",
 "transport": "http", "enabled": true,
 "auth": {"type": "oauth", "status": "connected", "account": "alex@castleandcompass.example",
          "scopes": ["content.read", "openid", "email", "profile"], "expires_at": "2026-09-27T00:30:52+00:00",
          "authorization_server": "http://127.0.0.1:8765", "provider_host": "127.0.0.1:8765",
          "last_checked_at": "2026-09-26T23:30:52+00:00", "next_check_at": "2026-09-27T05:30:52+00:00"}}
```

`type`: `oauth` | `headers` (a credential header / secret-ref header is configured) | `none`.
`status`: `connected` | `needs_sign_in` | `expired` | `error` | `not_applicable` (stdio / non-OAuth).
Optional: `account` (see *Account identity* — display only), `scopes` (granted), `expires_at`
(access-token expiry; refreshed silently when a refresh token exists), `authorization_server`
(issuer), `provider_host`, `last_checked_at` / `next_check_at` (the background checks), `error` (last
sign-in/refresh problem; present alongside `connected` when a later attempt failed but the connection
still works). A step-up request (insufficient scope) shows `needs_sign_in` while the existing token
keeps working for what it already covers.

`POST /api/mcp/servers/{server_id}/oauth/start` with `{}`, or with `"conversation_id": "…"` and/or
`"opened_outside": true` (the sign-in opens in the system browser, as in the desktop app) (anything
else is a 422; the conversation must exist in the tenant — 404 — and the caller must be able to act
on it — 403, Domain 14 `ConversationVisibility.require_actionable`) →

```json
{"authorization_url": "https://auth.example.com/authorize?response_type=code&client_id=…&redirect_uri=…&state=…&code_challenge=…&code_challenge_method=S256&resource=https%3A%2F%2Fmcp.example.com%2Fmcp&scope=content.read+openid+email+profile&nonce=…",
 "expires_at": "2026-09-26T21:57:53+00:00",
 "attempt_id": "…"}
```

`redirect_uri` = `<Origin of this request>/api/mcp/oauth/callback` when that Origin is a loopback
origin (the Vite dev proxy, e.g. `http://127.0.0.1:5173`) or equals the public origin; otherwise
`_public_origin(request) + "/api/mcp/oauth/callback"`. The same origin is recorded as the app origin
(the `postMessage` target). Errors: 404 unknown server; 422
`{"error": {"code": "mcp_oauth_config", "message": "…"}}` (e.g. *"Notion doesn't support automatic app
registration. Create an OAuth app … and add its client ID …"*); 502 `mcp_oauth_unavailable`.

`GET /api/mcp/oauth/callback?code&state[&iss]` or `?error&error_description&state` → a small HTML
page (200 connected / 400 failed / 401 session problem): inline CSS and one inline script, both
nonce'd, CSP `default-src 'none'; script-src 'nonce-…'; style-src 'nonce-…'; img-src 'none';
connect-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'`,
`Referrer-Policy: no-referrer`, `Cache-Control: no-store`. The script strips `?code&state` from the
address bar, posts `{"type": "automailic:mcp-oauth", "server_id", "status": "connected"|"failed",
"error"?}` on a same-origin `BroadcastChannel("automailic:mcp-oauth")`, then — with an opener —
`postMessage`s it to the recorded app origin (never `*`) and closes; without an opener (same-tab
flow, or a provider whose COOP severed it) it returns to the `returnUrl` the UI stashed in
`sessionStorage["automailic.mcp_oauth.pending"]` (same origin only), else `/ui`. For a sign-in
`opened_outside`, the page posts nothing and doesn't load the app: it says to return to Automailic.

`GET /api/mcp/oauth/attempts/{attempt_id}` → `{"status": "pending"|"connected"|"failed",
"server_id", "error"?}` (`no-store`): how a started sign-in stands, for when the callback page can't
message the UI (the system browser, or a provider that severed `window.opener`). It gives an error
code, never the provider's text. 404 for an unknown or expired attempt (10 minutes), or one that
someone else started. The UI polls it while it waits, alongside listening for the message.

**Session problems.** The callback path is exempt from the session gate's JSON 401
(`_AUTH_EXEMPT_PREFIXES`); the route enforces the session itself. When sessions are enforced and the
popup has no session (or an expired one), or a session for a different tenant/user than the one who
started the sign-in, the state is consumed, nothing is exchanged, `mcp.oauth_failed`
(`session_expired` / `session_mismatch`) is appended, and the page (same CSP, status 401) says
*"Your session expired — sign in again, then click Sign in to <name> again"* (or that they're signed
in as someone else) with a link to `/ui`. It posts the failure to the opener but doesn't close or
redirect — the operator has to read it.

`POST /api/mcp/servers/{server_id}/oauth/disconnect` → revoke (RFC 7009, best effort: refresh token,
then access token), delete the tokens, hide the tools → `{"status": "needs_sign_in"}`. The status
remembers the deliberate sign-out, so no "Finish connecting" alert nags about it until someone asks
for a sign-in again.

### Events (appended to the originating conversation when one is known)

| type | payload | wakes? |
|---|---|---|
| `mcp.oauth_required` | `{server_id, server_name, reason: "not_connected"\|"expired"\|"insufficient_scope", scopes?, authorization_server?, provider_host?, group_id?}` | no — the UI renders a Sign in card |
| `mcp.oauth_connected` | `{server_id, server_name, account?, scopes, tools: <count>}` | **yes** (`WakeTrigger.MCP_OAUTH_CONNECTED`, automated like `MAILBOX_CONNECTED`) |
| `mcp.oauth_failed` | `{server_id, server_name, error, error_description?}` | no |

`server_name` is the display name. Cards requested by one `mcp.sign_in` call share its `group_id`
(the tool call id). `mcp.oauth_required` from a failing tool call is appended at most once per
conversation × reason × connection generation; every conversation that got one is remembered as
*waiting* and receives `mcp.oauth_connected` when the connection completes — even if the operator
signed in from Settings or the Attention alert — and the server's `mcp.<server_id>` skill is
activated there so the woken agent sees the tools. `prompt_assembly` projects
`mcp.oauth_connected` / `mcp.oauth_failed` as system notes (provider strings flattened and clipped).

### Agent tools (`mcp.*`, unlocked by the Integrations skill; admin-tagged like the other MCP tools)

- `mcp.sign_in {server_id?, server_ids?: [..], force?}` → one `mcp.oauth_required` per server, all
  with the call's `group_id`, and per-server statuses:
  `{"status": "sign_in_requested", "group_id", "servers": [{"status", "server_id", "server_name",
  "reason", "provider_host"?}, …], "instructions": "… STOP here …"}` (with one server the result is
  also flat: `{"status", "server_id", "server_name", …}`). A server can be `already_connected` (unless
  `force`), `not_applicable` (stdio / never challenges) or `error` (unknown id). Side-effect-free, no
  approval.
- `mcp.sign_out {server_id}` → `{"status": "needs_sign_in", "server_id", "server_name"}` (approval-gated).
  `{server_id, all_users: true}` — a per-user server only, and only when the conversation's owner
  is an org_admin or the workspace owner — removes every person's sign-in (the Connections screen's
  **Sign everyone out**) → `{"status": "needs_sign_in", "disconnected_users": n, "connection": "per_user", …}`.
- `mcp.auth_status {server_id?}` → `{"servers": [{"server_id", "name", "auth": {…}}]}` (read-only).
- `mcp.import_config` / `mcp.refresh` report `"status": "needs_sign_in"` instead of an error and add
  no cards themselves: import returns `sign_in_required: [ids]` plus `next_step` *"Call mcp.sign_in
  ONCE with server_ids=[…]"*; refresh returns `server_name`, `auth`, `pending_sign_in` (every server
  of the tenant waiting for a sign-in, except deliberate sign-outs) and the same grouped `next_step`.
  `tools.list` shows `auth_status` on each tool of an OAuth server.

A tool call that hits "sign-in required" fails cleanly (`error_code: "McpSignInRequiredError"`) and
puts a single card in its conversation: *"Castle & Compass Content Hub needs you to sign in again —
the connection expired and couldn't be renewed. I've asked the operator to reconnect it (a 'Sign in to
Castle & Compass Content Hub' prompt is shown in this conversation). You'll be woken when it's
connected — tell the user and don't retry until then."*

### Alerts

Each server has at most one sign-in alert (Domain 13, `dedup_key "mcp_oauth:<server_id>"`, category
`connection`, audience role `operator`, `source {"kind": "mcp_oauth", "conversation_id"?}`,
`metadata {"action": {"kind": "mcp_sign_in", "server_id", "server_name", "provider_host"?}}` —
`AlertRecord.metadata` is a new optional field):

- **`Finish connecting <name>`**, severity `info`, whenever a server enters `needs_sign_in`: import,
  refresh, startup detection, a tool-call 401 on an unmarked server, a step-up, or an agent's
  `mcp.sign_in` — except a server the operator deliberately signed out of.
- **`Reconnect <name>`**, severity `warning`, when a connection can't be renewed (refresh token
  revoked/expired, `invalid_grant`, a token rejected right after a refresh) — found by a tool call or,
  ahead of time, by the background checks.

It resolves itself on connect, sign-out and unregister.

## Discovery and registration

1. **Probe** — one unauthenticated `initialize` POST (GET for SSE); a 401 carries
   `WWW-Authenticate: Bearer resource_metadata="…", scope="…"`. The parser is RFC 7235-tolerant
   (case-insensitive names, quoted strings with escapes, several challenges).
2. **Protected-resource metadata** (RFC 9728) — the challenge URL, then the path-based and root
   well-known URLs (`mcp.client.auth.utils.build_protected_resource_metadata_discovery_urls`). Its
   `resource` must cover the server URL.
3. **Authorization-server metadata** — RFC 8414 path-insert, OIDC path-insert, OIDC appended
   (`build_oauth_authorization_server_metadata_discovery_urls`). The `issuer` must equal the
   authorization server it was discovered for (RFC 8414 §3.3); `code_challenge_methods_supported`,
   when present, must include `S256`. A 2025-03-26 server with neither document (but a 401) gets the
   default `/authorize`, `/token`, `/register` under its origin.
4. **Client** — the manifest's pre-registered `client_id` (+ secret: `client_secret_basic`, or
   `client_secret_post` when that's all the server supports); else a stored dynamic registration for
   this issuer + exact redirect URI + current client name that covers the requested scopes; else
   RFC 7591 registration with `token_endpoint_auth_method "none"` (public client + PKCE; a secret
   method only if the server doesn't allow `none`) and every scope the server advertises (so a later
   step-up needs no new client on servers that treat the registered scope as a ceiling). Neither DCR
   nor a client id → status `error` with a message telling the operator to add a client id.
   **`client_name`** — what the provider's consent screen shows — is the tenant's branding app name
   (`config.set_branding`), else `"<tenant name> via Automailic"`; it is stored with the registration
   and a branding change re-registers on the next sign-in (the old client keeps refreshing the
   tokens it issued until then).
5. **Scopes requested** — the manifest's, else the challenge's, else the PRM `scopes_supported`;
   plus any scopes recorded by an `insufficient_scope` step-up (granted ∪ asked); plus `openid`,
   `email`, `profile` (only those the server advertises, and only when the manifest doesn't pin its
   scopes — with an OIDC `nonce`); plus `offline_access` when the server advertises it.

## Account identity

After the code exchange the connection gets an `account` label (display only — never used for a
decision), first match wins, stored in the non-secret status (`account`, `account_source`) and shown
as `auth.account` and in `mcp.oauth_connected.account`:

1. **id_token** claims `email` → `preferred_username` → `name`. The id_token must echo the sign-in's
   `nonce`; it is verified against the provider's `jwks_uri` (asymmetric algorithms, `aud` = our
   client, `iss`, `exp`) when PyJWT and a JWKS are available (`account_source: id_token_verified`),
   used unverified otherwise (`id_token`), and ignored if verification fails. Then account fields some
   non-OIDC providers put in the token response (`workspace_name`, `team`…; `token_response`).
2. **userinfo** — the OIDC `userinfo_endpoint` with the new access token, only when it is on the
   authorization server's own host (issuer / authorization / token endpoint).
3. **whoami** — a READ-ONLY tool named `whoami`, `get_me`, `me`, `get_current_user` or
   `current_user` with no required arguments, called once after tool discovery; `email` → `name` →
   `login` (also inside `account` / `user` / …).
4. otherwise none.

A refresh that returns an id_token updates the label.

## Storage

| key (per tenant) | holds | at rest |
|---|---|---|
| `mcp.secret.oauth.<server_id>.tokens` | access/refresh token, expiry, granted scopes, client id, issuer, token/revocation endpoints, resource, account label | encrypted (vault: `mcp.secret.*`) |
| `mcp.secret.oauth.<server_id>.clients` | DCR registrations by `client_id` (incl. any client secret) | encrypted |
| `mcp.secret.oauth_state.<sha256(state)>` | pending sign-in: PKCE verifier, tenant/server/user/conversation, redirect URI, app origin, 10-min expiry | encrypted |
| `mcp.oauth_attempt.<attempt_id>` | one started sign-in's result: server, who started it, status, error code, 10-min expiry; left out of migration bundles | plaintext (no secrets) |
| `mcp.secret.<server_id>.oauth_client_secret` | a pre-registered client secret (secure input) | encrypted |
| `mcp.oauth.<server_id>` | status, reason, account (+ source), granted/required scopes, error, discovery cache, `resource_name`, `last_checked_at` / `next_check_at`, `signed_out`, generation, waiting conversations, `token` facts (`expires_at`, `renewable`, `scopes`, `issuer`, `account` — never a token) | plaintext (no secrets) |

Per-user servers add `mcp.secret.oauth.<server_id>.user.<user_id>.tokens` (encrypted, one per
person) and `mcp.oauth.<server_id>.user.<user_id>` (that person's plaintext status: status, reason,
account, scopes, required scopes, error, `last_checked_at` / `next_check_at`, `signed_out`,
generation, waiting conversations); server-level facts (discovery, `resource_name`) stay in
`mcp.oauth.<server_id>`. The key builders take a `subject` (`"workspace"` → `….tokens`; a user →
`….user.<user_id>.tokens`), and the pool identity is `oauth:<tenant>:<server>:<subject>`. Keys are
only unambiguous for dot-free server ids, so registration refuses an id containing `.` and the token
store refuses to read or write under one. Unregistering a server revokes and deletes all of it —
every person's sign-in included.

## Refresh, expiry and step-up

- **Ahead of expiry**: a token within 60 s of `expires_at` is refreshed before the request.
- **On 401**: refresh once (or pick up a token another caller already refreshed) and retry; a second
  401 → `expired`.
- **Rotation**: a refresh response's new refresh token replaces the old one; otherwise the old one is
  kept. Refreshes are serialised per tenant + server (+ subject) with an `asyncio.Lock` and re-read
  the store under the lock, so concurrent calls make one refresh — essential with providers that
  revoke the whole grant when a rotated-out refresh token is reused.
- **Can't renew** (`invalid_grant`/any 4xx from the token endpoint, no refresh token, missing
  client): tokens deleted, status `expired`, Reconnect alert, `mcp.oauth_required (expired)` in the
  conversation whose call failed. Provider down (5xx/429/network): tokens kept, `error` recorded, the
  call fails as retryable.
- **Step-up**: a 403 `WWW-Authenticate: Bearer error="insufficient_scope", scope="…"` records
  granted ∪ asked as `required_scopes`, status `needs_sign_in` (reason `insufficient_scope`), fails
  the call naming only the missing scopes, and the next sign-in requests the union.
- Pooled MCP sessions are keyed by the manifest fingerprint + auth *identity* (never token values),
  so refreshes need no reconnect; a session broken by a sign-in failure is dropped.
- A server that needs a sign-in keeps its tools registered but `UNAVAILABLE` (hidden) after
  `mcp.refresh`/import/startup; the callback's refresh rediscovers them `HEALTHY`. (A tool call that
  hits expiry mid-run leaves them visible so repeat calls fail with the clean message rather than
  aborting the run.)

### Background checks

An app-lifespan task (`McpOAuthManager.run_background_checks`, cancelled at shutdown) makes a first
pass ~60 s after startup, then one every `AUTOMAILIC_MCP_OAUTH_CHECK_INTERVAL_SECONDS` (default 21600,
±10 % jitter; ≤ 0 disables). For each OAuth server with tokens it refreshes when the access token
would expire before the next check plus a 15-minute margin: a 4xx → the expired path (so the
`Reconnect` alert appears before customer work hits it); a 5xx / 429 / network error → the error is
recorded, the tokens kept, and the next pass retries. A token without a refresh token that has already
expired → expired. Each pass records `last_checked_at` / `next_check_at` in the status (shown in
`auth`). The clock, sleep and jitter source are injectable for tests.

## Per-user connections

**Status:** built (Wave 2, Sep 2026). Code: `mcp_oauth.py` (subject rule, per-person storage/status,
alerts, checks, mode switch, `describe_connection`), `api/routes/mcp_oauth.py` (binding + who may
manage), `setup/tooling.py` (manifest checks, `set_mcp_connection`, discovery, executor, the per-run
filter), `setup/mcp_oauth_tools.py` (`mcp.set_connection`), `mcp_runtime.py` (pool identity), fenced
`# --- mcp oauth: per-user connections ---` blocks in `setup/models.py`, `setup/base.py`
(`_mcp_summary`), `tool_framework.py` (`set_conversation_tool_filter`), `events.py` (card fields),
`builtin_skills.py`, `cli.py`. Tests: `tests/test_mcp_oauth_per_user.py`.

Each hosted server is either **shared with the workspace**
(`connection: "workspace"`, the default — unchanged, except that with sessions only an org_admin or
the workspace owner may connect or disconnect it) or **per user**
(`connection: "per_user"`): each person signs in with their own account, and a tool call always acts
with the sign-in of the person who owns the conversation — never anyone else's.

### Setting the mode

- Manifest field `McpServerManifest.connection: "workspace" | "per_user"` (http/sse only; `per_user`
  on a stdio server is a validation error). A per-user server always signs in with OAuth (registration
  adds `auth: {"type": "oauth"}` when missing) and can't also carry a shared credential (a
  credential/secret-ref header or `MCP_AUTH_HEADER` is refused).
- The setup assistant sets it through `tools.register` (the manifest; admin-gated) or the new
  `mcp.set_connection {server_id, connection}` tool (admin-tagged, approval-gated with
  `required_permission "admin"`). The Integrations skill tells it to ask *"Should everyone share one
  sign-in, or should each person sign in with their own account?"* when adding a hosted tool that is
  personal by nature (Drive, OneDrive, a calendar, email).
- CLI: `automailic mcp set-connection <server_id> workspace|per-user`.
- `.mcp.json` import keeps the default for a new server; a re-registration or re-import that doesn't
  say (no `connection` in the manifest) keeps the mode an admin chose.
- `_mcp_summary` (setup status, `mcp.list`, `GET /api/mcp/servers`, `automailic mcp list`) carries
  `connection` for every server.

**Switching never carries a token over** (`McpOAuthManager.switch_connection_mode`):

- **workspace → per_user**: the shared sign-in is revoked at the provider (best effort, RFC 7009) and
  deleted, and the shared connection's status/alert is cleared. Decision: *revoke*, not keep — it was
  one person's account acting for everyone; keeping it dormant would let a later switch back silently
  resume as that person (possibly someone who has left). Each person then signs in themselves.
- **per_user → workspace**: every person's sign-in is revoked and deleted with their status docs and
  alerts; none becomes the shared one. Someone who may manage shared connections signs in again, and
  the tools stay hidden until then.
- Sign-ins in progress are cancelled (their pending states purged), and the callback independently
  refuses a sign-in whose kind no longer matches the server (`connection_changed`) — so nothing ever
  lands in the other mode.

### Whose sign-in a call uses

`McpOAuthManager.subject_for_call(tenant, manifest, conversation_id=…)` is the single rule, used by
the tool executor, discovery, `mcp.sign_in`, `mcp.sign_out`, `mcp.auth_status` and the per-run
availability filter:

- workspace server → the workspace connection;
- per-user server → the conversation's owner: the mailbox owner for a mail thread (including
  automated on-arrival runs with no human present), the owner stamp of a chat (else the operator, as
  Domain 14's visibility rule says).

It is derived from the conversation record at call time. The approver of a gated call, an org_admin
reading someone else's thread, the HTTP caller, a bridge app and `ToolExecutionContext.actor_user_id`
never enter into it. A conversation with no one who can sign in (a shared mailbox's `__shared__`
owner, a missing conversation) resolves to *nobody*: the call fails closed with a plain message, and
no token is used. `McpOAuthHttpAuth` for a per-user server refuses the workspace subject and a
workspace server refuses a user's, so neither mode can read the other's token.

Warm pooled sessions are keyed by `(tenant, server, identity, fingerprint)` with identity
`oauth:<tenant>:<server>:<subject>`: a per-user server has one session per person, sessions are never
shared across people, and one person's sign-out closes only their sessions.

### Availability per person

A per-user server's tools are registered for the tenant (from declared tools, or from discovery with
**any** connected person's sign-in — tool schemas only; after a sign-in, with that person's), and
hidden per run: `ToolRegistry.set_conversation_tool_filter` (a named, hide-only filter applied last
in `get_tools_for_conversation`, so a hidden tool can't be invoked either) removes them from a run
whose owner has no usable sign-in (none, or an expired one without a refresh token). The generated
`mcp.<server_id>` skill tells the agent that the tools use the conversation owner's own account and
what to say when they're missing. A call that hits a sign-in problem anyway (revoked mid-flight)
fails with `McpSignInRequiredError` and a Sign in card for that person. `mcp.sign_in` (and the grouped
"Connect your tools" card) posts the card for the conversation's owner; `mcp.oauth_required` then
carries `"connection": "per_user", "user_id": "<owner>"` (both omitted for a shared server's card, so
those are unchanged). `mcp.auth_status` shows the owner's own state; `mcp.sign_out` signs the owner
out (for a shared server it now requires the conversation owner to be an org_admin or the workspace
owner). `mcp.refresh` / import results for a per-user server say `connection: "per_user"` and speak
about the requester's own sign-in.

### Sign-in binding (HTTP)

- `POST /api/mcp/servers/{id}/oauth/start` for a per-user server binds the flow to the caller (the
  session's user; without a session — the trusted single-user host — the workspace owner): the
  pending state's `subject` and `actor_user_id` are that person, and the callback stores the tokens
  under them only (the popup's session must be the same user, as before). A `conversation_id`, if
  given, must belong to the caller (403 otherwise — an org_admin can't connect, or wake, someone
  else's conversation). 409 `mcp_oauth_no_user` when there is no person to connect for.
- A **shared** server's start / disconnect is now limited to a workspace manager — an org_admin
  (live roles) or the workspace owner (the system mailbox's owner — or, before one exists, the
  tenant's only user): 403 otherwise, through the one gate
  `ConversationVisibility.require_workspace_manager` (rule: `automailic.visibility.is_workspace_manager`).
  No session keeps the trusted-host behaviour. Bridge app tokens are refused (403).
- `POST /api/mcp/servers/{id}/oauth/disconnect`: a per-user server disconnects the caller's own
  sign-in (`{"status": "needs_sign_in"}`); `?user_id=<id>` removes one person's (themself, or an
  org_admin / the workspace owner); `?all_users=true` (org_admin / workspace owner) removes every
  person's — for when an advisor leaves — → `{"status": "needs_sign_in", "disconnected_users": N}`.
  `user_id` on a shared server is a 400. CLI: `automailic mcp login <id> [--user <id>]`,
  `automailic mcp logout <id> [--user <id> | --all-users]` (default: the operator).

### The Connections screen: `describe_connection`

`await McpOAuthManager.describe_connection(tenant_id, server_id, *, user_id)` → (secret-free; 404-able
with `McpOAuthNotFoundError`)

```json
{"connection": "workspace"|"per_user", "auth": "none"|"token"|"oauth",
 "state": "connected"|"needs_sign_in"|"expired"|"error"|"not_applicable",
 "account": "…"|null, "checked_at": "ISO-8601"|null, "error": "short, sanitized"|null,
 "can_manage": true|false, "connected_users": 3|null}
```

- per_user: `state` / `account` / `checked_at` / `error` are *user_id*'s own; `can_manage` is true for
  any real user (their own sign-in); `connected_users` (people holding a usable sign-in) only when
  *user_id* is an org_admin or the workspace owner, else null.
- workspace: the shared connection; `can_manage` only for an org_admin or the workspace owner;
  `connected_users` null.
- not OAuth: `auth` `"token"` (a shared key / credential header / secret env) or `"none"`; `state`
  `connected` when its discovered tools are healthy, `error` (*"Its key hasn't been provided yet."*)
  when a key it needs is missing, else `not_applicable`; `can_manage` for a token server = admin/owner.
- `user_id=None` is the trusted local caller (no sessions), treated as the workspace owner.
- `checked_at` = the last background check, else when it connected — `null` once signed out.
- Nothing is decrypted: states come from key presence and the non-secret `token` facts each
  save records in the status doc (`expires_at`, `renewable`, `scopes`, `issuer`, `account`), and a
  shared key is checked by presence — so the Connections screen (and `GET /api/mcp/servers`,
  `mcp.auth_status`) leave no `decrypt.secret` audit entries. A sign-in saved before facts
  existed is read once to record them.
- `error` is plain words; a rejected OAuth app (`invalid_client`) reads *"The tool no longer
  recognises this app — sign in again"* (or, for an admin-supplied client ID, *"The app
  registration was rejected — ask an admin to check the tool's client ID"*).

The server summary's `auth` block for a per-user server without a user is a **workspace-level
roll-up** — `status` `connected` (at least one person is signed in) / `needs_sign_in` (nobody yet) /
`error` (a server-level discovery/registration problem), plus `"connection": "per_user"`,
`authorization_server`, `provider_host` — and never anyone's `account`, `scopes` or expiry.
`list_mcp_server_summaries(tenant, user_id=…)` returns a person's own block instead. (The keys other
readers depend on — `server_id`, `name`/`display_name`, `transport`, `enabled`, `auth.status` — keep
their meaning.)

### When the provider forgets the app (`invalid_client`)

A provider can drop a dynamically registered client (the demo hub keeps them in memory; real
providers revoke or expire them). When the token endpoint answers `invalid_client` — on a
refresh or a code exchange — the connection is marked expired and **every stored registration
with that provider is dropped** (`mcp.secret.oauth.<server_id>.clients`), so the next sign-in
registers the app afresh: Reconnect works without re-importing the server. Other people's
sign-ins through a dropped registration are asked to reconnect on their next refresh. A client
pre-registered in the manifest (`auth.client_id`) is never dropped; people are told to ask an
admin to check the tool's client ID.

### Alerts and background checks

- A per-user connection's alerts go only to that person: `AudienceSpec(kind="user", ref=<user_id>)`,
  `dedup_key "mcp_oauth:<server_id>:user:<user_id>"`, `metadata.action.connection = "per_user"`,
  *"Finish connecting <name>"* (*"Your assistant needed <name>, but you haven't connected it yet…"*) or
  *"Reconnect <name>"* (expired). Shared connections keep `mcp_oauth:<server_id>` to role `operator`.
- No nagging: a person is alerted about a per-user server only when a conversation of theirs needed
  it — its tools were about to be offered in their run (a skill, rule or workflow activated them) but
  were hidden, an explicit `mcp.sign_in`, a call that failed on their sign-in — and not after they
  deliberately signed out. The "needed it" alert is raised once per process per (server, person)
  until they connect. Refresh/import/startup with no conversation alert nobody.
- The 6-hourly check covers every subject holding tokens: the workspace connection of a shared server
  and every person's of a per-user server (results keyed `"<server_id>@<user_id>"`), each refreshed
  under its own lock, recording `last_checked_at` / `next_check_at` in that person's status; a dead
  grant raises that person's *Reconnect* alert.
- Connecting resolves that person's alert (only); a person's sign-out resolves theirs;
  `all_users`, a mode switch and unregistering resolve them all.

## Security properties

- **Secrets never leave the server**: tokens, codes, PKCE verifiers and client secrets are never in
  API responses, tool results, events, prompts, logs or plaintext config (tested by scanning all of
  them, and the raw SQLite rows). httpx logs no bodies; the uvicorn access-log line for the callback
  is redacted to `…/callback?<redacted>`; the page drops `?code&state` from history and sends no
  Referer.
- **State**: 256-bit, single use (deleted before anything else happens), 10-minute TTL, stored only
  as its SHA-256 and bound to tenant, server, acting user, conversation, exact redirect URI and app
  origin. The callback resolves the tenant from the stored state (never a header); with a session it
  must be the same tenant and the user who started it; with sessions enforced a session is required.
  The callback is exempt from the session gate's JSON 401 only so it can answer with the friendly
  page: without the right session it consumes the state and exchanges nothing — the same outcome as
  before, rendered as HTML.
- **Identity** is display-only: id_tokens must carry the sign-in's `nonce` and are verified against
  the provider's JWKS when possible; the access token goes to userinfo only on the authorization
  server's own host; the whoami heuristic calls only a tool the server declares read-only.
- **PKCE S256** always; **`iss`** (RFC 9207) must match when present and is required when the server
  advertises support; **issuer** of discovered metadata must match (mix-up defence); the token
  request reuses the exact `redirect_uri`; **RFC 8707 `resource`** is sent on authorize, token and
  refresh requests.
- **SSRF**: every discovered endpoint must be https — http only for loopback hosts, and loopback
  only when the MCP server itself is on loopback (local dev/tests); private, link-local, reserved,
  CGNAT and IPv6-embedded private addresses are refused for IP literals and for every DNS answer of
  server-fetched endpoints; no userinfo/fragments; metadata redirects are followed manually (max 3,
  each hop re-checked); token/registration/revocation POSTs never follow redirects; 15 s timeouts;
  bounded response sizes.
- **Postmessage** only to the recorded app origin; the callback page's script and style run under a
  per-response nonce; provider-supplied text is HTML-escaped and JSON-escaped for script context.
- Tenant isolation: the new routes resolve the tenant through `deps.get_tenant_id` (covered by
  `tests/test_tenant_isolation_routes.py`'s audit) and all storage is tenant-scoped.

## CLI

`automailic mcp login <server_id> [--no-browser] [--timeout 300] [--user <id>]` runs the same flow with
an RFC 8252 loopback redirect (`http://127.0.0.1:<random port>/callback`, a one-off listener) and
prints the result + `auth`; `automailic mcp logout <server_id> [--user <id> | --all-users]` signs out;
`automailic mcp set-connection <server_id> workspace|per-user` switches the mode; `automailic mcp list`
shows each server's `connection` and `auth`. `--user` (default: the operator) only applies to per-user
servers.

## Limitations / next

- **System-browser sign-in with enforced sessions.** The callback needs an Automailic session in the
  browser that completes the sign-in, and the system browser usually has none. So the desktop app
  can sign in to tools against a local server, but not yet against one that enforces sessions.
- The tool call id isn't in `ToolExecutionContext.metadata` yet (`tool_framework.py`), so
  `mcp.sign_in` reads it from its own `tool.call_started` event to use as the `group_id`.

- **Per-user connections** are built (see above). The MCP / tool registration routes in
  `routes/config.py` now need a workspace manager, and `GET /api/mcp/servers` shows each caller
  their own per-user status (the trusted host: the operator's). A tenant-level chat is acted on
  only by its owner (`ConversationVisibility._require_chat_actor`), so nobody else's instruction
  can make its agent use the owner's sign-ins. The "needed it" alert marker is per process (a
  restart may alert once more).
- Alerts addressed to one person (`audience.kind = "user"`) are shown by `/api/alerts` according to
  their source conversation (Domain 14); one with no conversation (a background-check *Reconnect*)
  reaches only org_admins until the alert routes honour the user audience.
- The refresh lock is per process: multi-process deployments re-read under the lock (a refresh done
  elsewhere is picked up), but two processes refreshing at the same instant can still trip a
  provider's rotation reuse detection.
- DNS is checked before connecting, not pinned (a rebinding window remains for server-fetched
  endpoints); private-network authorization servers are refused outright (no allowlist yet).
- Alerts live in the in-memory Domain 13 store: an expired connection re-alerts after a restart (the
  startup refresh re-detects it), but alert history doesn't survive one.
- `ToolRegistry.invoke_tool` raises for an `UNAVAILABLE` tool; if an agent refreshes a server into
  `needs_sign_in` and then calls one of its tools in the same run, that call aborts the run rather
  than returning the sign-in message.
- Claude Desktop configs that wrap a hosted server in `npx mcp-remote <url>` are imported as stdio;
  translating them into an http + OAuth server would let those sign in here too.

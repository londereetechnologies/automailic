# Container & cloud deployment (Docker, Azure)

**Status:** Live · **Companion to:** [deployment-runbook.md](deployment-runbook.md) (the hardening
checklist) · **Verified:** 2026-12-10 on Docker Desktop 28.0.4 (in-app TLS and proxy-TLS shapes).

One container = one workspace (one client). All state lives on the `/data` volume; everything
else about a deployment comes from `AUTOMAILIC_*` environment variables, read on every start and
never written back.

---

## 1. Run it on a Docker host

```bash
cp docker/automailic.env.example .env      # fill it in (gitignored)
docker compose up -d --build
docker compose logs -f
```

The default compose file publishes the port on the host's loopback only
(`127.0.0.1:3000`); set `AUTOMAILIC_PUBLISH` to change that, or put a reverse proxy in front (§3).

What the image does for you:

| Control | How |
|---|---|
| No interactive setup | `serve --init-if-missing` creates the workspace config on first start |
| Sign-in always required | It binds `0.0.0.0`, so every `/api/*` call needs a session; spoofed `X-Actor-Roles` / `X-Tenant-Id` headers are ignored |
| Unprivileged | Runs as uid 10001; code is root-owned; compose adds `read_only`, `cap_drop: [ALL]`, `no-new-privileges` |
| Owner-only files | The entrypoint sets `umask 077`: databases (which hold mail content) and any key file are `0600` |
| Health | Docker `HEALTHCHECK` on `/health`; `/ready` reports persistence + agent runtime |
| Clean shutdown | SIGTERM goes straight to uvicorn: ≈1 s when idle, ≈7 s when a UI holds an event stream open (`/api/alerts/stream` is cancelled after a 5 s grace and uvicorn logs that cancellation as `ERROR`; expected on every stop). Keep the orchestrator's grace period at 30 s. |

### Settings

| Variable | Purpose |
|---|---|
| `AUTOMAILIC_MASTER_KEY` | Encryption root (base64, 32 bytes: `openssl rand -base64 32`). **Set it**, and keep it off the data volume. Without it a `0600` key file is minted on the volume, so a stolen volume carries its own key. |
| `AUTOMAILIC_ENTRA_CLIENT_ID` / `AUTOMAILIC_ENTRA_TENANT_ID` | The Entra app you sign in with (§2). The tenant must be your directory ID, not `common`. |
| `AUTOMAILIC_GOOGLE_CLIENT_ID` | A Google OAuth client you sign in with (§2a), `…apps.googleusercontent.com`. Set this, the Entra IDs, or both. |
| `AUTOMAILIC_GOOGLE_CLIENT_SECRET`, `AUTOMAILIC_ENTRA_CLIENT_SECRET` | The same clients' secrets (optional). Each lets people connect that provider's mailbox by signing in to it (§2b). |
| `AUTOMAILIC_OWNER_EMAIL` | The operator account; must equal the email of the Entra or Google account you sign in with. |
| `AUTOMAILIC_TLS_TERMINATED_BY_PROXY` | `1` when a proxy/ingress terminates TLS (§3). |
| `AUTOMAILIC_FORWARDED_ALLOW_IPS` | The proxy's address(es) or CIDR, so `X-Forwarded-*` and real client IPs are honoured. Never `*`. |
| `AUTOMAILIC_SSL_CERTFILE` / `AUTOMAILIC_SSL_KEYFILE` | A real certificate for in-app TLS (mount it). Default is self-signed. |
| `AUTOMAILIC_AGENT_BASE_URL`, `AUTOMAILIC_AGENT_MODEL`, `AUTOMAILIC_LLM_API_KEY` | Model provider (optional; can be set in the UI). The env key is never stored. |
| `AUTOMAILIC_MAIL_WATCH_NOTIFICATION_URL` | Public HTTPS URL for Microsoft Graph push (`docs/mail-push.md`); unset = polling. |
| `AUTOMAILIC_HOST`, `AUTOMAILIC_PORT` | Listen address (image default `0.0.0.0:3000`). |

Precedence: `serve` flag > environment > `/data/config.json`.

## 2. First sign-in (the Entra app)

A fresh server has no mailbox yet, so it can't borrow a mailbox's app registration to sign you
in. Register one app for operator sign-in:

1. Entra admin center → App registrations → New registration → **Accounts in this
   organizational directory only** (single tenant).
2. Authentication → Add a platform → **Single-page application** → redirect URI = the exact URL
   you open, e.g. `https://automailic.example.com/ui` (or `https://localhost:3000/ui`).
3. API permissions: `User.Read` (delegated) is all sign-in needs.
4. Put the Application (client) ID and Directory (tenant) ID in `AUTOMAILIC_ENTRA_*`, and your
   account's email in `AUTOMAILIC_OWNER_EMAIL`.

**Sign-in is pinned to that app + directory** (`auth.check_microsoft_issuer`). A Graph token is
accepted only if its `tid` is a trusted directory and its `appid` a trusted app. Mailbox app
registrations configured later are trusted the same way, but only when they name a directory
ID. This blocks the "nOAuth" attack, where an admin of any other Entra tenant sets a user's
`mail` to your address and signs in as you. It also blocks a Graph token issued to an unrelated
app from being replayed here.

## 2a. First sign-in with Google instead

You can sign in with a Google account (Gmail or Google Workspace) instead of, or as well as,
Entra. You need a Google OAuth client; it needs no client secret and no Gmail permissions,
because it only proves who you are.

1. [Google Cloud console](https://console.cloud.google.com/) → pick or create a project →
   **Google Auth Platform** (APIs & Services → OAuth consent screen) → set it up as
   **External**. While its publishing status is *Testing*, add your own Google account under
   **Audience → Test users**. Only test users can sign in, which is what you want for a
   personal deployment.
2. **Clients → Create client → Web application.**
   - Authorized JavaScript origins: `https://<host>` (e.g. `https://automailic.tail1234.ts.net`).
   - Authorized redirect URIs: `https://<host>/ui`, exactly.
3. Put the client ID in `AUTOMAILIC_GOOGLE_CLIENT_ID` and your Google address in
   `AUTOMAILIC_OWNER_EMAIL`.

The sign-in screen then shows **Continue with Google**. The browser goes to Google and comes back
to `/ui` with an OpenID Connect **ID token**. The server asks Google to check the token
(`oauth2.googleapis.com/tokeninfo`) and accepts it only if its audience is *your* client ID, its
issuer is Google, it hasn't expired, and the email is verified (`auth.GoogleSignInVerifier`). The desktop app's Google client
(`AUTOMAILIC_DESKTOP_GOOGLE_CLIENT_ID`) is trusted the same way, for the access tokens it sends.
This is the Google counterpart of the Entra pin above: a Google token issued to any other app
can't be replayed here. As with Entra, the verified address must also belong to a user or
mailbox in the workspace, so any other Google account is refused even if it reaches the page.
With neither client ID set, Google sign-in is refused.

## 2b. Connect mailboxes by signing in to them

With a client secret set, **Connections → Mailboxes** offers **Add Gmail** / **Add Outlook**. You
approve access at Google or Microsoft, and the server keeps a refresh token, so there is no app
password to create. One account can hold several mailboxes, for example a work Microsoft 365
mailbox and a personal Gmail one. Either login then opens that same account.

**Setup**, on the clients from §2 and §2a:

| | Google client | Entra app |
|---|---|---|
| Redirect URI | add `https://<host>/auth/mailbox/callback` | add the same URI under the **Web** platform (keep the single-page one for sign-in) |
| Permissions | enable the **Gmail API**; add the scope `https://www.googleapis.com/auth/gmail.modify` | delegated Graph `User.Read`, `Mail.ReadWrite`, `Mail.ReadWrite.Shared`, `Mail.Send`, `Mail.Send.Shared`, `MailboxFolder.Read`, `MailboxFolder.ReadWrite`, `offline_access` |
| Secret | `AUTOMAILIC_GOOGLE_CLIENT_SECRET` | `AUTOMAILIC_ENTRA_CLIENT_SECRET` |

- **Google's Testing status ends Gmail access after 7 days.** Refresh tokens of an External app in
  *Testing* [expire after 7 days](https://developers.google.com/identity/protocols/oauth2#expiration).
  Set the app to **In production** for lasting access, then connect the mailbox again. Unverified,
  it shows a warning page and is
  [capped at 100 users](https://developers.google.com/identity/protocols/oauth2/production-readiness/overview).
  Offering Gmail to the public needs Google's verification.
- **Entra** covers mailboxes in your own directory only (the app is single-tenant).
- **Changing or renewing a client secret** (Entra secrets expire) means signing in to each
  mailbox again: the secret is stored, encrypted, with the mailbox's credential.

**Who may connect a mailbox.** The host decides how many each person may have. The default is one
for a workspace manager and none for anyone else. Managers change their own with **−** / **+** next to
the buttons, or anyone's with `PUT /api/mailbox-connect/allowance` `{"allowance": 2, "user_id": "…"}`.
The limit covers every way of adding a mailbox, including asking the assistant. Reconnecting one
doesn't count. A new account that may have a mailbox goes straight from its first sign-in to
connecting the login it used.

**What protects it** (`automailic.mailbox_connect`): the address is the one the provider verified;
each attempt works once, for ten minutes, only for the person who started it; PKCE plus the client
secret; a mailbox someone else connected, or one connected another way (such as an app password),
is never taken over. Accounts are still created by the host: there is no public sign-up.

## 3. TLS shapes

**A. In-app TLS (default).** The container serves HTTPS on 3000 itself, with a self-signed
certificate unless you mount a real one. Use this on a plain Docker host or VM.

**B. Proxy / ingress terminates TLS.** Set `AUTOMAILIC_TLS_TERMINATED_BY_PROXY=1` and
`AUTOMAILIC_FORWARDED_ALLOW_IPS=<proxy address or subnet>`. The container then serves plain HTTP,
and **always** enforces sessions + rate limits and marks cookies `Secure`, *whatever the bind
address*. That includes `127.0.0.1` behind nginx, which used to fall back to the trusted-localhost
posture. Required on Azure Container Apps / App Service, whose ingress forwards plain HTTP.

## 4. Moving an existing workspace into a container

**Recommended: a migration bundle** ([migration.md](migration.md)). Stop the local server, run
`automailic migrate export -o move.acbak`, copy the file into the volume, then run
`docker compose exec automailic automailic migrate import /data/move.acbak` and
`docker compose restart`. The bundle carries the mail-watch cursors and, encrypted under your
passphrase, the stored credentials. The container encrypts those under its own root, so you
never move the local encryption root, and the local deployment hands its mail off so the two
never both act on a message. Secrets the local deployment took from environment variables are
listed by name at export: set them in the container's environment too.

**Alternative: copy the workspace directory as is.** Use this when you want the database itself
to move unchanged:

1. Stop the local server. Copy the whole workspace directory (default `~/.automailic`: `data/`
   and `config.json`) into the volume. Everything moves as one unit, because the mail-watch
   cursors (`mail_watch_state`) live in the same database; without them the watcher starts
   fresh, and mail that arrived during the cutover is backfilled without automation.
2. Rewrite the paths in `config.json` to `/data/...` (they are absolute), or delete
   `config.json` and let `--init-if-missing` recreate it. Settings like the model come back from
   the database.
3. **Carry the encryption root.** A file-key workspace keeps its root in
   `data/automailic.db.key`, in the same base64 format as `AUTOMAILIC_MASTER_KEY`. Put that value
   in your secret store as `AUTOMAILIC_MASTER_KEY`, start the container, confirm `/ready` shows
   `agent_runtime: ok`, **then delete the key file from the volume**. A keychain-backed workspace
   (`AUTOMAILIC_KEY_PROVIDER=keychain`) must export the root from the keychain first.
4. A wrong or missing root **fails closed**: the server refuses to start (`InvalidTag` from
   `security/vault.py`) rather than overwrite or drop secrets. Two known rough edges (follow-ups):
   the message doesn't say "wrong master key"; and with *no* key set, a new useless key file is
   minted on the volume before the failure (delete it).

## 5. Azure assessment

**Verdict:** the container is cloud-ready on security: authenticated front door, pinned
sign-in, encryption root injectable from Key Vault, owner-only data, non-root, no secret
leakage to subprocesses. **Storage and replica constraints decide which Azure service fits.**

### Constraints that come from the app

| Constraint | Why | Consequence |
|---|---|---|
| **Exactly one running instance** per workspace | SQLite, an in-process mail-watch poll lock, in-process schedulers | No autoscale; no rolling deploy that briefly runs two instances on one volume |
| **SQLite (WAL) on a local block disk** | WAL relies on shared memory/locking that network filesystems (SMB/NFS) don't provide reliably | Avoid Azure Files for `/data` |
| Postgres isn't selectable yet | `PostgresAsyncPersistenceDriver` + at-rest encryption exist, but `serve` always builds SQLite (`cli.ensure_local_runtime`) | Managed Postgres needs a small wiring change first |
| Public HTTPS URL for Graph push | Optional; polling works without | Set `AUTOMAILIC_MAIL_WATCH_NOTIFICATION_URL` once you have a hostname |

### Recommended targets

| Option | Fit | Notes |
|---|---|---|
| **Azure VM + Docker (this compose file)** | ✅ Best today | Managed disk for `/data`, in-app TLS with a real cert (or Caddy in front, proxy mode). Identical to the local Docker setup that was verified. |
| **AKS, 1 replica, Azure Disk PVC** | ✅ | A `StatefulSet` with `replicas: 1`, or a Deployment with `strategy: Recreate` (never two pods on the disk); `ReadWriteOnce` volume; `runAsUser`/`fsGroup` 10001; Key Vault CSI driver for `AUTOMAILIC_MASTER_KEY`. Ingress in proxy mode. |
| **Azure Container Apps** | ⚠️ Not until Postgres is wired | Ingress handles TLS (use proxy mode, `min=max=1` replica), Key Vault secret refs + managed identity are a good fit. But persistent volumes are Azure Files (network FS → SQLite risk), and a revision change briefly overlaps two replicas. |
| **App Service for Containers** | ⚠️ Same as ACA | Persistent `/home` is network storage. |

Other clouds follow the same rule. **GKE or EKS** with one replica on a block-storage `ReadWriteOnce`
volume (Persistent Disk, EBS) fits exactly as AKS does. **Cloud Run** and **ECS Fargate with EFS**
have the Container Apps problem: their persistent storage is a network file share.

### Secrets on Azure

- `AUTOMAILIC_MASTER_KEY`, `AUTOMAILIC_LLM_API_KEY` and the Entra IDs go in **Key Vault**,
  referenced by the platform through a **managed identity**. They never go in an image,
  compose file or repo.
- Keep key loading behind `KeyProvider` (`security/keyprovider.py`). A future provider (e.g.
  Key Vault Secure Key Release on confidential containers) can replace the env-injected root
  without touching the rest.
- Subprocesses can't reach the host's cloud identity: spawned Claude Code bridge workers get an
  environment without `AUTOMAILIC_MASTER_KEY`, `AUTOMAILIC_*` keys, or the cloud credentials:
  Azure `IDENTITY_*`/`MSI_*`/`AZURE_CLIENT_*`, AWS access keys and `AWS_CONTAINER_*`/web-identity
  tokens, Google `GOOGLE_APPLICATION_CREDENTIALS`/`CLOUDSDK_*` (`bridge/spawn.py`). The only
  exception is a worker the operator points at that cloud's model endpoint
  (`CLAUDE_CODE_USE_BEDROCK`, `_VERTEX` or `_FOUNDRY`), which keeps that one cloud's credentials. MCP stdio servers get a minimal environment
  (`mcp_sandbox.safe_env`). Outbound fetches driven by mail content block loopback and
  link-local addresses, which covers the instance metadata endpoint (`net_guard.py`).

### Before go-live on Azure (still open)

- [ ] Choose VM or AKS (or wire Postgres first for ACA). Restrict inbound to 443 and the proxy.
- [ ] Image from a private registry (ACR), referenced **by digest**. Python dependencies are
      ranges in `pyproject.toml` with no lock file, so two builds can differ; add a lock or
      constraints file for reproducible images.
- [ ] Backups: snapshot the managed disk, and/or the app's encrypted backup. Rehearse a restore
      with the key from Key Vault.
- [ ] Ship container logs + `GET /api/audit` to Log Analytics.
- [ ] Run the live-credential checks in [deployment-runbook.md §8](deployment-runbook.md) against
      real Graph/Gmail.
- [ ] Gmail add-on **plugin** sessions (`/api/plugin/session` with `provider=google`) still take a
      Google access token that isn't pinned to a client ID. Web sign-in is pinned (§2a). Don't
      install the Gmail add-on against an internet-facing instance until plugin sessions are
      pinned too.

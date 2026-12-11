# Hosted Automailic: deploy plan

> **Status: PLAN (2026-12-11).** How we run Automailic as a hosted service. Each customer gets a
> durable server, and phone, desktop, web and CLI apps connect to it as clients.
> Builds on [container-deployment.md](container-deployment.md) (the image, on
> `claude/containerized-cloud-deployment-66dafb`),
> [hosted-zero-operator-access.md](hosted-zero-operator-access.md) (the threat model and the "cell"
> shape, on `claude/multi-tenant-cloud-deploy-6581c3`),
> [deployment-runbook.md](deployment-runbook.md) and the Domain 14 gate in
> [`tasks/roadmap/14-deployment-readiness.md`](../tasks/roadmap/14-deployment-readiness.md).

## 1. Target shape

```
                               ┌──────────────────────── control plane (ours) ─────────────────────────┐
  sign up / "where is my       │  accounts + billing · cell directory · provisioner · release rings    │
  server?" ───────────────────▶│  status page · desktop update feed · (later) native push relay        │
                               │  Never holds tenant data, mail, tokens or keys.                       │
                               └───────────────┬───────────────────────────────────────────────────────┘
                                               │ creates / upgrades / snapshots (k8s API only)
                                               ▼
   phone (PWA)  ─┐                ┌─ cell: acme.<cell-domain> ─────────────────────────────┐
   desktop app  ─┤   HTTPS        │  automailic container (1 replica) · /data disk · key   │──▶ Graph / Gmail
   web browser  ─┼──────────────▶ │  UI + API + agent + mail watcher + schedulers          │──▶ model provider
   Claude Code  ─┤  (session or   │  Web Push sender · audit log · backups                 │
   (CLI / MCP)  ─┤   device token)└────────────────────────────────────────────────────────┘
   Outlook/Gmail ┘                ┌─ cell: globex.<cell-domain> ─ … one per customer ──────┐
     add-ins                      └────────────────────────────────────────────────────────┘
```

- **Cell = the durable server.** One customer workspace: one container, one disk, one encryption
  root. This is the image the containerized session already hardened, unchanged. Cells are
  always on, because the mail watcher, rules and schedulers run inside them.
- **Control plane = our business.** It handles signup, billing, creating cells, upgrades and
  telling a client which cell is theirs. It has no route into a cell's data, which keeps the
  hosted-zero-operator-access path open.
- **Clients are thin.** Every client talks to its cell's existing HTTP API. None of them hold mail
  or secrets beyond their own device token.

## 2. Where we are

| Piece | State | Where |
|---|---|---|
| Hardened container (non-root, read-only FS, umask 077, health/ready, fast SIGTERM) | Built, verified on Docker | `containerized-cloud-deployment` branch |
| Proxy TLS mode, sign-in pinned to one Entra app and directory | Built | same |
| Sessions required on every non-loopback request, rate limits, audit (G1–G6) | Done | main |
| Live-credential runs (G7) | **Open** (needs your accounts) | runbook §8 |
| Google sign-in pinned to a client ID | **Open** | container-deployment.md §5 |
| Installable phone app (PWA), offline page, shared `notify()` hook | Built | `mobile-app-exploration` branch |
| Desktop shell (Tauri), MCP sign-in in system browser | In progress | Local app desktop conversion session |
| Claude Code bridge: MCP server, plugin, delegated tasks | Built (stdio; talks to a server URL) | `docs/claude-code-bridge.md` |
| Device-code pairing for remote CLI | In progress | CLI client for remote service access session |
| Mail caught up after downtime from per-mailbox cursors | In progress | Mail processing during server downtime session |
| Customer-hosted (BYOC) packaging | Starting | Customer-hosted offering session |
| Confidential cells, attested key release | Starting | Confidential cells session |
| Schema migrations | **Missing.** Schema is `CREATE … IF NOT EXISTS`, `SCHEMA_VERSION = 1`, no upgrade steps | `persistence/sqlite.py` |
| Long-lived per-device sessions, device list, revoke | **Missing.** Sessions are 12 h, one kind | `auth.py` |
| Web Push channel | **Missing** | Mobile session, phase 2 |
| Control plane | **Missing** | Unassigned |
| Reproducible image (dependency lock), signing, registry | **Missing** | container-deployment.md §5 |

## 3. Decisions this plan makes

Each one can be reversed, but the rest of the plan assumes it.

1. **One cell per customer, SQLite on a block disk, one replica.** The app needs exactly one
   process per workspace, and per-tenant cells are also the isolation story. No Postgres for
   hosting; the cell shape doesn't need it.
2. **Azure.** It's where the container work, Entra sign-in, Key Vault and (later) confidential
   containers with Secure Key Release already point.
3. **AKS for cells, not Container Apps or App Service.** Those two put volumes on network file
   shares (unsafe for SQLite WAL) and briefly overlap two replicas on deploy. Each cell is a
   `StatefulSet` with `replicas: 1` and an Azure Disk `ReadWriteOnce` volume. A StatefulSet never
   runs two pods for one ordinal, so an upgrade can't put two writers on one disk.
4. **Each cell gets its own origin:** `https://<slug>.<cell-domain>`. Cookies, the PWA's install
   scope, Origin checks, Graph push URLs and per-cell certificates all work per origin with no
   path tricks. The control plane lives on a separate domain, so it can never read cell cookies.
5. **The UI ships inside the cell.** The web UI and the PWA are always the same version as their
   server. The service worker is network-first and caches only the offline page, so a phone
   never runs a stale UI against a new API. Only the desktop shell, the CLI and the add-ins ship
   on their own.
6. **Sign-in happens at the cell.** The control plane only answers "which cell is yours". We use
   one Entra app (multi-tenant registration), and each cell is pinned at provisioning to its
   customer's directory ID. That keeps the nOAuth protection the container work added.
7. **Launch claim: "encrypted and isolated", not "we cannot read your data".** At launch, TLS ends
   at our ingress and the master key comes from our Key Vault. The verifiable claim waits for
   confidential cells (phase 4). Marketing must say so.

## 4. The pieces

### 4.1 Cells

- **Image:** the containerized branch's image, built and signed **once** by the release workflow
  (`.github/workflows/release.yml`, from the customer-hosted session). It is built from a `v*`
  tag, signed keyless with cosign, and carries an SBOM and build-provenance record. It's
  published to GHCR and copied to Azure Container Registry with `cosign copy`, which keeps the
  signatures. Hosted cells and customer-hosted installs run the same signed image and verify
  the same signer, and are deployed **by digest**. A Python lock file is still needed for
  builds to be fully reproducible (containerized session: Dockerfile and `pyproject.toml`).
- **Per cell:** namespace `cell-<slug>`, StatefulSet (1 replica), 8 GiB Premium SSD disk (grows),
  NetworkPolicy (ingress only from the ingress controller; egress to the internet, but not to
  other cells, the control plane, or the instance metadata endpoint), and a workload identity
  that can read only its own Key Vault secret (`cell-<slug>-master-key`).
- **Config:** `AUTOMAILIC_TLS_TERMINATED_BY_PROXY=1`, `AUTOMAILIC_FORWARDED_ALLOW_IPS=<ingress
  CIDR>`, Entra client ID plus the customer's directory ID, `AUTOMAILIC_OWNER_EMAIL`,
  `AUTOMAILIC_MAIL_WATCH_NOTIFICATION_URL=https://<slug>.<cell-domain>/…`. The model key comes
  from the customer (set in the UI, stored in the vault) or from a platform key in Key Vault
  (decision 5 in §7).
- **Size (estimate, to measure in phase 1):** 0.25–0.5 vCPU, 512 MiB–1 GiB per cell, so about
  10–15 cells per 4 vCPU / 16 GiB node. Mail volume and RAG indexing decide the real number.
- **Claude Code spawn mode** (the server launching `claude -p` workers) is **off in hosted
  cells** at launch. Queue mode works: the customer's own Claude Code claims tasks over the API.
  Spawn mode comes back later as a separate sandboxed job with the customer's own credential.

### 4.2 Network and TLS

- An ingress controller with a wildcard certificate for `*.<cell-domain>`, routing by host name to
  the cell's service. It is a plain HTTP(S) proxy, so long-lived event streams need
  `proxy-read-timeout` ≥ 1 h and buffering off.
- WAF and rate limits at the edge, on top of the app's own per-IP and per-principal limits.
- **Phase 4:** switch to TLS passthrough (route by SNI) with certificates whose private keys exist
  only in the cell. The client-facing URL doesn't change.

### 4.3 Control plane

A small, separate service with its own Postgres. It holds no tenant data.

- **Accounts and billing:** signup, plan, Stripe customer. These are our customers' billing
  identities, not their workspace users.
- **Cell directory:** `email domain or account → cell URL`. `GET /where?email=…` returns only a
  URL. This is what the desktop app, the CLI and the PWA's "find my server" screen call.
- **Provisioner:** creates the namespace, Key Vault secret (a freshly generated master key; the
  provisioner's custom role can set secrets but not read them), DNS record and
  StatefulSet, then waits for `/ready`. Destroying a cell takes a final encrypted backup, then
  deletes the disk and the key.
- **Release rings:** which image digest each cell runs (§4.6).
- **Later:** the desktop auto-update feed (static, signed), a status page, and the native push
  relay (§4.5).

Phase 1 doesn't need this service: a Helm chart plus a provisioning script covers the first
customers.

### 4.4 Identity and devices

| Client | How it signs in | What it holds |
|---|---|---|
| Web browser | Entra/Google sign-in at the cell | 12 h session cookie (as today) |
| Phone (PWA) | The same sign-in, inside the installed app. iOS keeps a separate cookie jar for installed apps, so this is a second sign-in. | A **device session**: long-lived, renewed on use |
| Desktop app | Sign-in in the system browser, then the app gets a device session (desktop session's flow) | Device session in the OS keychain |
| CLI / Claude Code | `automailic login <url>`: device-code pairing (RFC 8628) per cell. The CLI shows a code, and the user types it at `<cell>/device` while signed in. (CLI session; being built.) | A bridge app token with scopes, minted with spawn disabled |
| Outlook / Gmail add-ins | The existing plugin session handshake | Plugin session |

**Device pairing (CLI session).**
- `POST /api/auth/device/start` returns a `user_code` and `verification_uri` (`<cell>/device`).
- `POST /api/auth/device/token` is polled and returns the standard RFC 8628 errors until the user
  approves the code.
- Pending requests live in the cell's own config store, so the control plane never takes part.
- To support "log in with your email", `automailic login <email>` asks the control plane's
  `/where` for the cell URL first, then runs the same flow.

**To build: device sessions** for the phone and the desktop app. These are records with name,
platform, created and last-seen time, renewed on use (30 days idle, 90 days at most, then sign in
again). This lands in `auth.py`, which the containerized session has touched, so we coordinate
before editing.

**One device list.** Settings shows device sessions next to bridge apps, so one screen answers
"what can reach my mail":
- Bridge apps are listed by `GET /api/bridge/apps`, which returns `name`, `client_kind`,
  `last_seen_at`, `token_hint` and `status`. They are revoked with
  `POST /api/bridge/apps/{id}/revoke`, which kills the token at once.
- Both routes need the cookie session. An app token can't list or revoke tokens.

### 4.5 Notifications

- **Web Push from the cell** (phase 2). Each cell gets its own VAPID key pair (private key in the
  vault). Devices register their push subscription with the cell. Alerts go straight from the
  cell to the browser's push service, encrypted end to end by the Web Push protocol. This covers
  Android, desktop browsers and installed iOS apps (16.4+). The phone's service worker already
  has the `push` and `notificationclick` handlers. A per-device setting controls detail: "a reply
  is waiting for approval" or the subject line.
- **Desktop app:** native notifications from the open event stream, through the same `notify()`
  interface.
- **Native phone apps (phase 4, only if needed):** APNs/FCM need credentials we hold, so they go
  through a control-plane relay that forwards **opaque, already-encrypted** payloads. It's the
  only reason for the control plane to touch the alert path.

### 4.6 Releases

One image serves every cell. One pipeline:

1. CI (as today): tests, type check, frontend build, plus a check that the committed bundle is
   current.
2. On a `v*` tag: `release.yml` builds, signs and publishes the image. We copy that digest into
   ACR with `cosign copy` and record it as the **release candidate**. There is no second signing
   pipeline: a build from `main` would carry a different signer identity, and customer-hosted
   verification would reject it.
3. **Ring 0 (our own cell):** deploy at once and run a smoke test: sign-in, mailbox sync, one rule,
   one agent run, a push notification.
4. **Ring 1 (early-access customers), after 24 h clean in ring 0. Ring 2 (everyone), after 72 h.**
5. **Per-cell upgrade:** take a disk snapshot, change the digest, wait for `/ready`, run the smoke
   checks. If they fail, roll back to the previous digest and restore the snapshot. Each upgrade
   is roughly 10–30 s of downtime. Mail that arrives meanwhile waits at the provider and is caught
   up from the cursors (mail-downtime session). Upgrades run in the customer's quiet hours.

**Before the second release, three things must exist:**

- **A migration runner.** Numbered, forward-only steps that run at startup, before the server
  accepts traffic, in place of the single `SCHEMA_VERSION = 1`. Changes follow expand and
  contract: a release adds columns, and a later release removes old ones. Then rolling back the
  code never needs rolling back the schema; the snapshot is only for a failed migration.
- **Version negotiation for separately shipped clients.** `/health` already returns `version`.
  Add `api_version` and `min_client_versions`. The desktop app, the CLI and the add-ins send
  `X-Automailic-Client: desktop/1.4.0` and show "update needed" below the minimum. The API stays
  compatible with the previous release (N−1), because rings mean cells run different versions
  for up to a few days.
- **Fast shutdown with the UI open.** Stopping the server hung on open alert streams. The
  containerized branch says SIGTERM now ends in about 1 s; confirm that with a browser tab
  connected, because every upgrade depends on it.

### 4.7 Distributing the clients

| Client | Ships as | Updates |
|---|---|---|
| Web + phone (PWA) | Served by the cell | With the cell; nothing to install |
| Desktop | Tauri app, signed and notarized (Apple Developer ID; Windows code signing) | Tauri updater from the control plane's signed feed. It's a shell around the cell's UI, so most changes arrive with the server. |
| CLI / Claude Code | `pipx install automailic` for `automailic login` and `mcp-serve`; the Claude Code plugin from our marketplace, with the cell URL as a plugin option. A slim client-only package is worth splitting out: `bridge/client.py` needs only httpx, so it can wrap the client, the `remote` commands and `mcp-serve` (unassigned). | pipx / plugin marketplace |
| Outlook add-in | Manifest pointing at the cell URL; admin-deployed (`docs/outlook-add-in-deployment.md`) | With the cell |
| Gmail extension | Chrome Web Store (G9 still open) | Store |
| Native phone apps | Capacitor wrapper, only if the PWA falls short (iOS push reliability, store presence) | App stores |

### 4.8 Data safety

- **Disk snapshots** every day and before every upgrade, kept 14 days, encrypted with Azure
  customer-managed keys. Note: only secrets are app-encrypted today; mail rows are plaintext in
  SQLite. Encrypting the whole store per cell is phase 4 work.
- **Customer-held backups:** the existing recovery-passphrase backup, offered in Settings, which
  we can never open.
- **Restore rehearsal** each quarter, and before phase 1 opens: restore a cell from a snapshot
  into a fresh namespace, using the key from Key Vault, and confirm `/ready` and the mail cursors.
- **Mail-provider pushes:** Graph webhooks go straight to the cell's URL. Gmail push needs a
  Pub/Sub topic in a Google project we own, pushing to the cell.

### 4.9 Observability

- Container logs and metrics go to Log Analytics through an **allowlist** exporter: status codes,
  timings, queue depth, watcher lag, error *types*. No subjects, addresses, bodies or prompts.
  The audit log stays in the cell, exportable by the customer.
- Alerts: cell not ready for over 5 min, mail watcher lag over 15 min, disk over 80 %, certificate
  expiry, a failed upgrade.

## 5. Phases

### Phase 0: our own cell (about 1 week)

Run one cell for us, for real, on a small Azure VM with the containerized branch's compose file.
Caddy in front, proxy mode, a real host name.

- [ ] Merge `fix/ci-green`, the containerized branch and the mobile branch.
- [ ] VM, managed disk, DNS name, Key Vault master key; Entra app pinned to our directory.
- [ ] Move the local workspace into it (container-deployment.md §4).
- [ ] Run G7, the live Graph and Gmail checks (runbook §8). **Needs you.**
- [ ] Install the PWA on a phone; point the desktop shell and Claude Code (bridge token) at it.
- [ ] Rehearse a restore.
- **Exit:** a week of real use from the phone and the desktop with no data loss or lockout.

### Phase 1: first customers, provisioned by hand (2–3 weeks)

- [ ] AKS cluster (system plus cell node pool), ACR, ingress plus wildcard certificate, Log Analytics.
- [ ] Helm chart for one cell, and a `provision-cell` script (namespace, key, DNS, chart, wait
      for ready).
- [ ] Dependency lock; copy `release.yml`'s signed image into ACR; deploy by digest and verify the signature.
- [ ] Migration runner, version negotiation, and the shutdown check (§4.6).
- [ ] Pin Google sign-in to our client ID.
- [ ] Ring 0 and ring 1 upgrades, run by a script.
- [ ] Move our cell from the VM to AKS (proves the migration path).
- **Exit:** 3 customer cells live; one upgrade and one restore done on real cells.

### Phase 2: phones and devices first-class (overlaps phase 1)

- [ ] Device sessions with a device list and revoke (§4.4).
- [ ] Web Push from the cell, wired into alerts through `notify()`; open the conversation from a
      notification.
- [ ] Desktop app signed, notarized, auto-updating, pointing at a cell.
- [ ] `automailic login` device pairing and the slim CLI package.
- **Exit:** a customer installs the phone app and the desktop app and connects Claude Code with no
  help from us.

### Phase 3: self-serve (4–6 weeks)

- [ ] Control plane: signup, Stripe, the cell directory, the provisioner, the rings, a status page.
- [ ] The "find my server" flow in every client.
- [ ] Onboarding in the cell: connect a mailbox and pick a model key, without us.
- **Exit:** a stranger signs up, gets a cell and connects mail in under 15 minutes.

### Phase 4: the stronger promise

- [ ] Confidential cells: confidential node pool (SEV-SNP), Secure Key Release bound to signed
      image digests, a public release log, TLS passthrough, the whole store encrypted per cell
      (Confidential cells session).
- [ ] Customer-hosted (BYOC): Bicep for one VM in the customer's subscription. It has a managed
      disk, Key Vault, Caddy for TLS, and a start script that refuses an unsigned image. Built
      by the Customer-hosted offering session, on `claude/zealous-ellis-ebd179`. A BYOC option
      on AKS can later reuse the phase 1 cell chart with different values.
- [ ] Native phone apps and the push relay, if the PWA isn't enough.

## 6. Who owns what

| Area | Session |
|---|---|
| Image, compose, proxy mode, `cli.py`, `auth.py` changes, Azure notes | Containerized deployment and cloud migration |
| Cells on confidential compute, key release, store encryption | Confidential cells (hosted, no operator access) |
| Release workflow (signed image, SBOM, provenance); BYOC Bicep for a VM | Customer-hosted offering (BYOC) |
| Desktop shell, system-browser sign-in, auto-update | Local app desktop conversion |
| `automailic login`, device-code pairing, bridge tokens | CLI client for remote service access |
| PWA, device sessions, Web Push, `notify()`, this plan | Mobile app exploration |
| Catch-up after downtime | Mail processing during server downtime |
| Control plane, AKS and Helm, release pipeline, migrations | **Unassigned:** start a session when phase 1 begins |

## 7. Decisions for you

1. **Azure.** Confirm, or name another cloud. GCP Confidential Space is the simplest route to
   phase 4's "key only for this image"; everything before phase 4 is portable.
2. **Domains.** One for the control plane and one for cells (e.g. `automailic.com` and
   `automailic.app`).
3. **The launch claim.** Is "encrypted and isolated" enough to take paying customers, or does
   hosting wait for confidential cells?
4. **Phase order.** Do phases 1 and 2 run in parallel, or devices first for our own use?
5. **Model keys.** Do customers bring their own model key, or do we supply one (billed, with a
   zero-retention provider)?

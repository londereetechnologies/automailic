# Hosted Automailic: deploy plan

> **Status: PLAN (2026-12-11).** How we run Automailic as a hosted service. Each customer gets a
> durable server, and phone, desktop, web and CLI apps connect to it as clients. **It is
> provider-neutral:** it runs on Azure, GCP, AWS or a plain VM, with everything specific to one
> cloud kept in one swappable layer (§4.0).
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
| Desktop shell (Tauri): finds or starts the local server, native window, tray | Spike working, local mode only, not committed | Local app desktop conversion session |
| Claude Code bridge: MCP server, plugin, delegated tasks | Built (stdio; talks to a server URL) | `docs/claude-code-bridge.md` |
| Device-code pairing for remote CLI, `/device` approval page, self sign-out | Built, not committed yet | `claude/cli-remote-service-access-7d4de0` |
| Mail caught up after downtime from per-mailbox cursors | In progress | Mail processing during server downtime session |
| Customer-hosted (BYOC) packaging | Starting | Customer-hosted offering session |
| Confidential cells, attested key release | Starting | Confidential cells session |
| Schema migrations | **Missing.** Schema is `CREATE … IF NOT EXISTS`, `SCHEMA_VERSION = 1`, no upgrade steps | `persistence/sqlite.py` |
| Long-lived per-device sessions, device list, revoke | Built (`src/automailic/devices.py`), with the desktop sign-in handoff | Device sessions session |
| Web Push channel | Built (`src/automailic/push/`); signed-out devices stop getting pushes | Mobile session, phase 2 |
| Control plane | **Missing** | Unassigned |
| Signed release image (cosign, SBOM, provenance) | In progress | Customer-hosted session, `release.yml` |
| Dependency lock for reproducible builds | **Missing** | container-deployment.md §5 |
| Provider-neutral platform layer (§4.0) | **Missing**; the app itself has no cloud SDK | Unassigned |
| Worker environment strips cloud credentials | Azure, AWS and GCP done, not pushed | `bridge/spawn.py` (containerized session, for PR #5) |

## 3. Decisions this plan makes

Each one can be reversed, but the rest of the plan assumes it.

1. **One cell per customer, SQLite on a block disk, one replica.** The app needs exactly one
   process per workspace, and per-tenant cells are also the isolation story. No Postgres for
   hosting; the cell shape doesn't need it.
2. **No lock-in to one cloud provider.** The app stays cloud-agnostic. It reads settings from
   environment variables and contains no cloud SDK. The only cloud-specific code is a thin
   **platform layer** of infrastructure code plus Kubernetes add-ons (§4.0), with one version
   per cloud. Each version provides the same small set of named building blocks. We choose a
   **first** provider to launch on, but nothing above the platform layer may depend on that
   choice.
3. **Kubernetes is where portability comes from, so cells run on managed Kubernetes** (AKS, GKE
   or EKS), not on serverless container services. Azure Container Apps, App Service, Cloud Run
   and Fargate with EFS all either keep volumes on network file shares (unsafe for SQLite WAL)
   or briefly run two copies during a deploy.
   - Each cell is a `StatefulSet` with `replicas: 1` and a `ReadWriteOnce` block volume.
   - A StatefulSet never runs two pods for one ordinal, so an upgrade can't put two writers on
     one disk.
   - A plain VM running Docker Compose is the other supported shape: our phase 0 and
     customer-hosted installs.
4. **Each cell gets its own origin:** `https://<slug>.<cell-domain>`. Cookies, the PWA's install
   scope, Origin checks, Graph push URLs and per-cell certificates all work per origin with no
   path tricks. The control plane lives on a separate domain, so it can never read cell cookies.
5. **The UI ships inside the cell.** The web UI and the PWA are always the same version as their
   server. The service worker is network-first and caches only the offline page, so a phone
   never runs a stale UI against a new API. Only the desktop shell, the CLI and the add-ins ship
   on their own.
6. **Sign-in happens at the cell.** The control plane only answers "which cell is yours".
   - Each cell sets `AUTOMAILIC_ENTRA_CLIENT_ID` to a shared, multi-tenant Entra app and
     `AUTOMAILIC_ENTRA_TENANT_ID` to its customer's directory. That keeps the nOAuth protection
     the container work added.
   - Each customer's admin consents to the app in their own directory.
   - **Entra caps an app at 256 redirect URIs and won't raise it.** Each cell's exact
     `https://<slug>.<cell-domain>/ui` must be registered on the app, and wildcards are
     discouraged and not confirmed for multi-tenant single-page apps. So one app serves at most
     256 cells: the provisioner assigns each cell to an app with room and registers its URI
     there.
   - We won't use a shared sign-in origin. It's Microsoft's suggested workaround, but sign-in
     codes would pass through a host we run, which phase 4 rules out.
   - Customers who want the stronger setup can bring their own app registration (§7, decision 6).
   - Google OAuth clients need the same check before Google sign-in is offered on hosted cells.
7. **Launch claim: "encrypted and isolated", not "we cannot read your data".** At launch, TLS ends
   at our ingress and the master key comes from our secret store. The verifiable claim waits for
   confidential cells (phase 4). Marketing must say so.

## 4. The pieces

### 4.0 Provider-neutral layers

Everything above the platform layer uses only the neutral names in the second column. Each cloud
module supplies them under those names.

| Concern | Neutral interface the cell chart and the app use | Azure | GCP | AWS | Plain VM (phase 0, BYOC) |
|---|---|---|---|---|---|
| Image | OCI image by digest, cosign signature from `release.yml` (canonical copy in GHCR) | ACR via `cosign copy` | Artifact Registry | ECR | Pull from GHCR |
| Compute | Kubernetes `StatefulSet`, 1 replica | AKS | GKE | EKS | Docker Compose |
| Cell disk | StorageClass **`cell-disk`**: block, `ReadWriteOnce`, expandable | Azure Disk Premium SSD | PD balanced | EBS gp3 | Local or managed disk |
| Snapshots | CSI `VolumeSnapshotClass` **`cell-snap`** | Azure Disk snapshots | PD snapshots | EBS snapshots | Disk snapshot or encrypted app backup |
| Secrets | External Secrets Operator `ClusterSecretStore` **`cell-secrets`**, synced to a Kubernetes Secret and delivered as an environment variable. That copy sits in etcd and `/proc/<pid>/environ`, so the cluster's etcd must be KMS-encrypted (AKS KMS etcd encryption, GKE application-layer secrets encryption, EKS envelope encryption). | Key Vault | Secret Manager | Secrets Manager | `.env` file, or the BYOC vault |
| Workload identity | A ServiceAccount per cell, mapped to a cloud identity that can read only its own secret | Entra Workload ID | GKE Workload Identity | EKS Pod Identity | none |
| Ingress and TLS | Gateway API or ingress-nginx, plus cert-manager (wildcard certificate via DNS-01) | any load balancer | any | any | Caddy |
| DNS | external-dns | Azure DNS | Cloud DNS | Route 53 | any (or Cloudflare everywhere) |
| Logs and metrics | OpenTelemetry Collector with the allowlist (§4.9) | Azure Monitor | Cloud Logging | CloudWatch | any backend |
| Control-plane database | Postgres connection string | Azure Database for PostgreSQL | Cloud SQL | RDS | any |
| Cell root key | A KMS key the provider generates, unwrapped by the cell through a `KeyProvider` (one per cloud). Phase 1: the cell's workload identity may unwrap. Phase 4: only an attested cell may. | Managed HSM (exportable key with a release policy) | Cloud KMS | KMS | `AUTOMAILIC_MASTER_KEY` from the environment |
| Confidential runtime (phase 4) | **One confidential VM per pod**, with exec and log reads disabled by a measured policy. Node-level confidential VMs are not enough, because the cluster admin can still exec into the pod. | AKS Confidential Containers (Kata/CoCo); ACI confidential containers as the fallback | Confidential Space, one VM per cell (Confidential GKE Nodes are node-level only) | Nitro Enclaves: no disk and no network, so the whole app runs behind vsock proxies. A much bigger port than the other two, which run an ordinary container. | not offered |

Rules that keep it portable:

- **No cloud SDK in `src/`.** Cloud services reach the app only as environment variables and
  mounted files.
  - The one exception is the KMS `KeyProvider`, which arrives in phase 1 (see §4.3) behind an
    interface that already exists (`security/keyprovider.py`).
  - Phase 4 changes only the key's release policy, not the code path.
  - It fails closed and never falls back to another key source.
  - Phase 4 uses the attested interface in `security/key_release.py` (Confidential cells
    session). Each cloud registers a backend and is selected with `AUTOMAILIC_KEY_PROVIDER`:
    - `azure-skr` (Secure Key Release) is the first backend.
    - GCP and AWS keep a KMS-wrapped root on the cell's volume and decrypt it under
      attestation: GCP through Workload Identity Federation and Cloud KMS, AWS through KMS
      `CiphertextForRecipient`.
    - All three fit the same `release_root_key(evidence)` call.
- **Phase 4 may move cells off Kubernetes on some clouds** (GCP Confidential Space, AWS Nitro).
  The platform module contract includes the confidential runtime, and the cell image stays the
  same.
- **The cell Helm chart names only the neutral building blocks above.** Each cloud has a platform
  module (OpenTofu/Terraform) that creates the cluster and outputs those names. Adding a cloud
  means writing one module, with no change to the chart or the app.
- **Some services don't depend on where we host.** Sign-in (Entra, Google), mail push (Graph
  webhooks; Gmail needs a Google Cloud Pub/Sub topic), Web Push and the model provider work the
  same on any cloud.
- **Strip every cloud's credentials from worker processes, and block metadata endpoints in every
  cell.**
  - `bridge/spawn.py` strips Azure, AWS and GCP credentials (containerized session).
    - The one exception: a worker the operator points at that cloud's model endpoint
      (`CLAUDE_CODE_USE_BEDROCK`/`_VERTEX`/`_FOUNDRY`) keeps that cloud's credentials. Spawn
      mode on Bedrock or Vertex needs them.
    - Spawn mode is off in hosted cells anyway (§4.1).
  - The chart sets `automountServiceAccountToken: false`.
  - Every cell's NetworkPolicy blocks `169.254.0.0/16`, which covers the metadata endpoints on
    all three clouds.
- **Cells can move between clouds.** Moving one is a restore from the app's encrypted backup into
  a fresh cell elsewhere. We rehearse it once, from phase 0's VM to the first cluster.
- **A conformance test proves it.** CI installs the chart on kind, a throwaway Kubernetes cluster,
  and runs the smoke test from §4.6. A cloud counts as supported only after the same chart and
  smoke test pass on it.

### 4.1 Cells

- **Image:** the containerized branch's image, built and signed **once** by the release workflow
  (`.github/workflows/release.yml`, from the customer-hosted session). It is built from a `v*`
  tag, signed keyless with cosign, and carries an SBOM and build-provenance record. It's
  published to GHCR and copied to the provider's registry with `cosign copy`, which keeps the
  signatures. Hosted cells and customer-hosted installs run the same signed image and verify
  the same signer, and are deployed **by digest**. A Python lock file is still needed for
  builds to be fully reproducible (containerized session: Dockerfile and `pyproject.toml`).
- **Per cell:**
  - namespace `cell-<slug>` and a StatefulSet with 1 replica;
  - pod security: `runAsUser`, `runAsGroup` and `fsGroup` all 10001, `readOnlyRootFilesystem`,
    and an `emptyDir` on `/tmp`;
  - probes: readiness on `/ready` (503 when storage is down), liveness on `/health`; both are
    outside the session gate;
  - `terminationGracePeriodSeconds` of 15–30 (§4.6);
  - an 8 GiB `cell-disk` volume, which can grow;
  - a NetworkPolicy: ingress only from the ingress controller; egress to the internet but not
    to other cells, the control plane, or `169.254.0.0/16`;
  - a workload identity that can read only its own secret, `cell-<slug>-master-key`, through
    `cell-secrets`.
- **Config:** `AUTOMAILIC_LOG_EXPORT=scrubbed`, `AUTOMAILIC_TLS_TERMINATED_BY_PROXY=1`, Entra
  client ID plus the customer's directory ID, `AUTOMAILIC_OWNER_EMAIL`,
  `AUTOMAILIC_MAIL_WATCH_NOTIFICATION_URL=https://<slug>.<cell-domain>/…`. The model key comes
  from the customer (set in the UI, stored in the vault) or from a platform key in `cell-secrets`
  (decision 5 in §7).
  - `AUTOMAILIC_FORWARDED_ALLOW_IPS` must be the **ingress controller's pod CIDR**: the source
    address the cell actually sees, not the node or load balancer range. If it's wrong, the
    forwarded client address is ignored, and every user shares one rate-limit bucket.
  - **Until the KMS `KeyProvider` lands, the app reads its root only from
    `AUTOMAILIC_MASTER_KEY`.** The app has no secret-store client. Reading it from a mounted
    file (a `_FILE` variant) would keep it out of `/proc`. The customer-hosted session asked
    for one too; it belongs to the confidential-cells session, which owns `keyprovider.py`.
- **Size (estimate, to measure in phase 1):** 0.25–0.5 vCPU, 512 MiB–1 GiB per cell, so about
  10–15 cells per 4 vCPU / 16 GiB node. Mail volume and RAG indexing decide the real number.
- **Operate cells without reaching inside them.** Day-2 tasks must not use `kubectl exec`, a
  debugger, or reads of the pod's files or memory. Phase 4 forbids all three. Diagnose from
  `/health`, `/ready`, the scrubbed logs and the customer's exported audit log, and fix by
  restarting or restoring.
- **Claude Code spawn mode** (the server launching `claude -p` workers) is **off in hosted
  cells** at launch. Queue mode works: the customer's own Claude Code claims tasks over the API.
  Spawn mode comes back later as a separate sandboxed job with the customer's own credential.

### 4.2 Network and TLS

- An ingress controller with a wildcard certificate for `*.<cell-domain>`, routing by host name to
  the cell's service. It is a plain HTTP(S) proxy, so long-lived event streams need
  `proxy-read-timeout` ≥ 1 h and buffering off.
- **The app's own rate limits are the real ones.** An edge WAF and edge limits are optional
  extras, and nothing may depend on them. In phase 4 the edge can no longer see requests.
- **Phase 4: TLS passthrough.** The ingress routes by SNI and never decrypts.
  - Each cell gets its own ACME certificate, with the private key generated inside the cell
    (TLS-ALPN-01 works through passthrough). Per-cell origins make this easy.
  - The wildcard certificate is retired, because whoever holds its key can intercept any cell.
  - Client IPs reach the app through the PROXY protocol, replacing `X-Forwarded-For` and
    `AUTOMAILIC_TLS_TERMINATED_BY_PROXY`.
  - Clients verify the cell's attestation, bound to its TLS public key, using
    `GET /api/attestation?nonce=…` (Confidential cells session).
  - The client-facing URL doesn't change.

### 4.3 Control plane

A small, separate service with its own Postgres. It holds no tenant data.

- **Accounts and billing:** signup, plan, Stripe customer. These are our customers' billing
  identities, not their workspace users.
- **Cell directory:** `email domain or account → cell URL`. `GET /where?email=…` returns only a
  URL. This is what the desktop app, the CLI and the PWA's "find my server" screen call.
  - Hits and misses get the same response shape and timing, and the same rate limit, so it can't
    be used to list our customers.
- **Provisioner:** creates the namespace, the DNS record, the StatefulSet and the cell's **root
  key**, then waits for `/ready`.
  - The root key is created inside the provider's KMS or HSM. It is never generated as bytes by
    our code or written as a secret.
  - The cell unwraps it at startup through the KMS `KeyProvider`.
  - In phases 1–3 the cell's workload identity holds the unwrap permission. In phase 4 nothing
    does: the key's release policy admits only an attested cell, so the change is to the policy
    alone.
- **Destroying a cell:** take a final backup encrypted to the customer's recovery passphrase,
  never to a key we hold. Then delete the disk and schedule the key for deletion.
- **Release rings:** which image digest each cell runs, and (phase 4) which image/policy hashes
  the key release policy allows (§4.6).
- **Later:** the desktop auto-update feed (static, signed), a status page, and the native push
  relay (§4.5).

Phase 1 doesn't need this service: a Helm chart plus a provisioning script covers the first
customers.

### 4.4 Identity and devices

| Client | How it signs in | What it holds |
|---|---|---|
| Web browser | Entra/Google sign-in at the cell | 12 h session cookie (as today) |
| Phone (PWA) | The same sign-in, inside the installed app. iOS keeps a separate cookie jar for installed apps, so this is a second sign-in. | A **device session**: long-lived, renewed on use |
| Desktop app | Sign-in in the system browser, then the app gets a device session (desktop session's flow). The window's page has its own cookies, so the shell hands the session to it through a **one-time exchange** (below). | Device session in the OS keychain; the page holds an ordinary session cookie |
| CLI / Claude Code | `automailic login <url>`: device-code pairing (RFC 8628) per cell. The CLI shows a code, and the user types it at `<cell>/device` while signed in. (CLI session; being built.) | A bridge app token with scopes, minted with spawn disabled |
| Outlook / Gmail add-ins | The existing plugin session handshake | Plugin session |

**Device pairing (CLI session).**
- `POST /api/auth/device/start` returns a `user_code` and `verification_uri` (`<cell>/device`).
- `POST /api/auth/device/token` is polled and returns the standard RFC 8628 errors until the user
  approves the code.
- Pending requests live in the cell's own config store, so the control plane never takes part.
- To support "log in with your email", `automailic login <email>` asks the control plane's
  `/where` for the cell URL first, then runs the same flow.

**Built: device sessions** (`src/automailic/devices.py`) for the phone and the desktop app. These are records with name,
platform, created and last-seen time, renewed on use (30 days idle, 90 days at most, then sign in
again).

**Desktop sign-in handoff (built, with device sessions).** The desktop window shows a web page
from the cell, and that page authenticates with its own cookies. A token held by the shell in
the OS keychain can't be attached to the page's requests. Without a handoff, the user signs in
twice: once in the system browser and again in the window.
- The shell asks the cell for a one-time code, authenticating with its device token.
- The shell opens `/auth/device-exchange?code=<code>` in the window. The cell checks the code,
  sets a session cookie for the page, and redirects to `/ui`.
- Codes are single-use, short-lived (60 s) and bound to the device record, so revoking the
  device also ends the page's sessions.

**One device list.** Settings shows device sessions next to bridge apps, so one screen answers
"what can reach my mail":
- Bridge apps are listed by `GET /api/bridge/apps`, which returns `name`, `client_kind`,
  `last_seen_at`, `token_hint` and `status`. They are revoked with
  `POST /api/bridge/apps/{id}/revoke`, which kills the token at once.
- Both routes need the cookie session. An app token can't list or revoke tokens.
- One exception: a token can sign itself out with `POST /api/bridge/whoami/revoke`.
  `automailic remote logout` uses it, and the desktop and native apps should use the same
  pattern for their own sign-out.

### 4.5 Notifications

- **Web Push from the cell** (phase 2, **built**: `src/automailic/push/`). The cell sends alerts
  straight to the browser's push service, with no extra dependency (RFC 8291 encryption and
  RFC 8292 VAPID on `cryptography`). Covers Android, desktop browsers and installed iOS apps (16.4+).
  - **Keys:** one VAPID key pair per tenant, made on first use. The private key is in the cell's
    vault (`push.secret.vapid`). It never goes near the control plane. The payload is encrypted to
    the device, so the push service relays only ciphertext.
  - **Subscribing:** the Attention view's notification switch subscribes the device
    (`GET /api/push/key`, `POST /api/push/subscriptions`, `.../remove`, `POST /api/push/test`).
    Endpoints must be https URLs at a known browser push service (FCM, Mozilla, WNS, Apple). That
    keeps a subscription from making the cell call arbitrary or internal hosts.
  - **What is pushed:** an alert that needs someone (warning or critical, open, not snoozed),
    once per firing. It goes only to subscribers who could see it in the app, checked against
    live data at send time, so a removed user or a lost role stops pushes. 404/410 from the push
    service removes the subscription. The service worker skips a push the open page has already
    shown, so nothing sounds twice.
  - **Operator setting:** `AUTOMAILIC_PUSH_CONTACT` (`mailto:` or `https:`) is the VAPID contact.
    Without it, the cell's https origin is used. Never use a reserved name such as `.invalid`:
    FCM answers it with a misleading 410, which would delete good subscriptions (found while
    testing against real FCM).
  - **Devices:** a subscription made from a remembered device records its `device_id`; one from
    a plain 12 h web session stays unlinked. `PushService.remove_for_device(tenant, device_id)`
    forgets a device's subscriptions, and each send also drops subscriptions whose device record
    (`device.<id>`) is revoked or gone.
  - **Signing out:** device revoke and logout both go through `DeviceService.revoke`, whose
    `on_revoke` hook (wired in `api/app.py`) forgets that device's subscriptions. `PushService`
    is also given `device_is_live=deps.device_service.is_live`, so a device whose sessions merely
    expired (30 days idle, 90-day cap) stops getting pushes too.
  - **Still to do:** a per-device detail setting ("a reply is waiting for approval" vs the subject).
    Today the body is the alert's one-line reason. The alert store is in memory, so after a
    restart a re-raised approval pushes once more.
- **Desktop app:** native notifications from the open event stream, through the same `notify()`
  interface.
  - The shell supplies `window.automailicNotifier`, and a click calls `requestOpen(url)`.
  - The page comes from the server's origin, so the shell grants it **only** the notification
    permission. It's granted only to the configured origin (the local loopback server, or the
    one cell URL); no other native access goes to the page.
- **Native phone apps (phase 4, only if needed):** APNs/FCM need credentials we hold, so they go
  through a control-plane relay that forwards **opaque, already-encrypted** payloads.
  - The device generates its own key pair and registers the public key with the cell.
  - A notification service extension on the device decrypts the payload.
  - The relay sees only ciphertext. It's the only reason for the control plane to touch the alert
    path.

### 4.6 Releases

One image serves every cell. One pipeline:

1. CI (as today): tests, type check, frontend build, plus a check that the committed bundle is
   current.
2. On a `v*` tag: `release.yml` builds, signs and publishes the image. We copy that digest into
   the provider's registry with `cosign copy` and record it as the **release candidate**. There is no second signing
   pipeline: a build from `main` would carry a different signer identity, and customer-hosted
   verification would reject it.
3. **Ring 0 (our own cell):** deploy at once and run a smoke test: sign-in, mailbox sync, one rule,
   one agent run, a push notification.
4. **Ring 1 (early-access customers), after 24 h clean in ring 0. Ring 2 (everyone), after 72 h.**
   The ring automation has a **key-policy step** before each ring, empty until phase 4. In phase 4
   it publishes the release to the public log, then adds the image/policy hash to the key release
   policy. Every policy change is logged publicly too: if we could change the policy quietly,
   the log would mean nothing.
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
  Add `api_version` and `min_client_versions`.
  - The CLI and the add-ins send `X-Automailic-Client: cli/1.4.0` and show "update needed" below
    the minimum.
  - The desktop shell can't add headers to its page's requests. Instead it sets a user-agent
    suffix, `AutomailicDesktop/<version>`, and the server reads that.
  - The UI itself comes from the cell, so the desktop minimum only matters for shell features:
    the notifier and the sign-in handoff. The API stays
  compatible with the previous release (N−1), because rings mean cells run different versions
  for up to a few days.
- **Fast shutdown with the UI open.** Stopping the server hung until it was killed (exit 137 after
  30 s) while any alert stream was open.
  - The fix: the server now waits at most 5 s for open connections to close
    (`timeout_graceful_shutdown=5`, containerized session, going into PR #5).
  - Tested with two streams open: it stopped in 7 s, exit 0.
  - An upgrade is therefore about 7 s to stop plus about 6 s to start. Keep
    `terminationGracePeriodSeconds` at 15 or more.
  - Every stop with a UI open logs "Cancel N running task(s)" and a `CancelledError`. That is
    expected, and alerts must ignore it.

### 4.7 Distributing the clients

| Client | Ships as | Updates |
|---|---|---|
| Web + phone (PWA) | Served by the cell. The Attention view offers "Install" (Chrome and Edge on Android and desktop) or explains Add to Home Screen (iPhone and iPad Safari, where push needs it). The installed app shows the needs-you count on its icon. | With the cell; nothing to install |
| Desktop | Tauri app, signed and notarized (Apple Developer ID; Windows code signing) | Tauri updater from the control plane's signed feed, one per OS and architecture. It's a shell around the cell's UI, so most changes arrive with the server. |
| CLI / Claude Code | `pipx install automailic` for `automailic login` and `mcp-serve`; the Claude Code plugin from our marketplace, with the cell URL as a plugin option. A slim client-only package is worth splitting out: `bridge/client.py` needs only httpx, so it can wrap the client, the `remote` commands and `mcp-serve` (unassigned). | pipx / plugin marketplace |
| Outlook add-in | Manifest pointing at the cell URL; admin-deployed (`docs/outlook-add-in-deployment.md`) | With the cell |
| Gmail extension | Chrome Web Store (G9 still open) | Store |
| Native phone apps | Capacitor wrapper, only if the PWA falls short (iOS push reliability, store presence) | App stores |

**Android app (Trusted Web Activity) for our own cell.** A thin Android app that opens the cell's
`/ui` full-screen in Chrome; Web Push and device sessions work in it unchanged. Android drops the
address bar only if the cell vouches for the app at `/.well-known/assetlinks.json`, which the cell
serves from `AUTOMAILIC_ANDROID_APP_PACKAGE` and `AUTOMAILIC_ANDROID_CERT_SHA256` (comma-separated
SHA-256 fingerprints: the upload key's and, with Play App Signing, Google's). The app's list of
trusted origins is fixed when it's built, so one TWA build fits one cell, or a fixed set; store
apps for many customer cells are the Capacitor row above.

### 4.8 Data safety

- **Disk snapshots** (`cell-snap`) every day and before every upgrade, kept 14 days, encrypted
  with the provider's customer-managed disk keys.
  - Only secrets are app-encrypted today; mail rows are plaintext in SQLite.
  - Encrypting the whole store per cell is phase 4 work. Snapshots taken in phases 1–3 are
    deleted at the phase 4 cutover.
- **Customer-held backups:** the existing recovery-passphrase backup, offered in Settings, which
  we can never open.
- **Restore rehearsal** each quarter, and before phase 1 opens: **boot a fresh cell from the
  snapshot and let it unlock itself** through its own `KeyProvider`. Then confirm `/ready` and the
  mail cursors. Never mount a snapshot on an operator machine with the key; phase 4 rules that
  out, so the procedure must not depend on it.
- **Mail-provider pushes:** Graph webhooks go straight to the cell's URL. Gmail push needs a
  Pub/Sub topic in a Google project we own, pushing to the cell. That shows us mailbox addresses
  and history IDs (metadata, not content). It goes in the launch disclosures.

### 4.9 Observability

- **The cell's stdout is already scrubbed.** The cluster captures stdout from every pod, so the
  filtering has to happen in the app. The allowlist exporter in `logging_config.py` (being
  built by the Confidential cells session) emits only status codes, timings, queue depth,
  watcher lag and error *types*. No subjects, addresses, bodies or prompts. There is one
  exporter, not a second one at the collector.
  - Every hosted cell sets `AUTOMAILIC_LOG_EXPORT=scrubbed`. Output is JSON lines on stderr:
    - an `event` template with its arguments dropped;
    - only allowlisted `fields`;
    - for exceptions, the type and file:function:line frames, never the message.
  - Metrics pass through `scrub_metrics` with an allowlist of names and labels.
  - The launcher must hand uvicorn the scrubbed log config. Otherwise access lines print full
    URLs and query strings. That's a `cli.py` change for the containerized session, and it's
    required before phase 1.
  - **Rule for all code:** log with %-style arguments and `extra={...}`, never f-strings. An
    f-string message is reduced to a hash.
- The OpenTelemetry Collector ships that stream to the provider's log service or any backend.
  The audit log stays in the cell, exportable by the customer.
- Alerts: cell not ready for over 5 min, mail watcher lag over 15 min, disk over 80 %, certificate
  expiry, a failed upgrade. Never alert on the `CancelledError` logged during a normal stop
  (§4.6).

## 5. Phases

### Phase 0: our own cell (about 1 week)

Run one cell for us, for real, on a small VM on the first provider. It uses the containerized
branch's compose file, with Caddy in front, proxy mode and a real host name. Nothing here is
specific to one cloud.

- [ ] Merge `fix/ci-green`, the containerized branch and the mobile branch.
- [ ] VM, managed disk, DNS name, master key in the provider's secret store; Entra app pinned to
      our directory.
- [ ] Move the local workspace into it (container-deployment.md §4).
- [ ] Run G7, the live Graph and Gmail checks (runbook §8). **Needs you.**
- [ ] Install the PWA on a phone; point the desktop shell and Claude Code (bridge token) at it.
- [ ] Rehearse a restore.
- **Exit:** a week of real use from the phone and the desktop with no data loss or lockout.

### Phase 1: first customers, provisioned by hand (2–3 weeks)

- [ ] Platform module for the first provider, built to the §4.0 contract: a managed Kubernetes
      cluster (system plus cell node pool), a registry, `cell-disk`, `cell-snap`,
      `cell-secrets`, workload identity, ingress, cert-manager, external-dns and the
      OpenTelemetry Collector.
- [ ] A provider-neutral Helm chart for one cell, and a `provision-cell` script (namespace, KMS
      root key, DNS, chart, wait for ready).
- [ ] KMS `KeyProvider` for the first provider: the cell unwraps a KMS-generated root through its
      workload identity, and fails closed (§4.3).
- [ ] Run the chart's conformance test on kind in CI.
- [ ] Merge PR #5: worker credential stripping, the 5 s shutdown, and sign-in pinning.
- [ ] Block the metadata range in the NetworkPolicy (§4.0), and turn on etcd KMS encryption.
- [ ] Entra app pool: the provisioner assigns each cell to an app with fewer than 256 redirect
      URIs and registers the cell's URI there (§3, decision 6).
- [ ] Dependency lock; copy `release.yml`'s signed image into the registry; deploy by digest and
      verify the signature.
- [ ] Migration runner, version negotiation, and the shutdown check (§4.6).
- [ ] Pin Google sign-in to our client ID.
- [ ] Ring 0 and ring 1 upgrades, run by a script.
- [ ] Move our cell from the VM to the cluster by backup and restore. This rehearses moving a cell
      between hosts.
- **Exit:** 3 customer cells live; one upgrade and one restore done on real cells.

### Phase 2: phones and devices first-class (overlaps phase 1)

- [x] Device sessions with a device list and revoke (§4.4).
- [x] Web Push from the cell, wired into alerts through `notify()`; open the conversation from a
      notification. Signed-out devices stop getting pushes.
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

- [ ] Confidential cells (Confidential cells session):
      - a pod-level confidential runtime (§4.0); check the provider's GA status before committing;
      - key release bound to the measured policy hash, not just the image digest;
      - a public release log;
      - TLS passthrough with per-cell certificates (§4.2);
      - the whole store encrypted per cell.
- [ ] **Cutover rotates keys; re-wrapping is not enough.** In phases 1–3 we could have unwrapped
      any tenant's data key, so each cell, inside its attested runtime:
      - mints a fresh data key and re-encrypts the store under a new store key;
      - deletes every phase 1–3 snapshot and the old root key.

      Customers are told that data from before phase 4 was within our reach, and are asked to
      rotate their mail and model credentials.
- [ ] Customer-hosted (BYOC): Bicep for one VM in the customer's subscription. It has a managed
      disk, Key Vault, Caddy for TLS, and a start script that refuses an unsigned image. Built
      by the Customer-hosted offering session, on `claude/zealous-ellis-ebd179`. Templates for
      other clouds come when a customer needs one. Since it's one VM running Compose, each
      port is small. A BYOC option on Kubernetes can reuse the cell chart with different
      values.
- [ ] A second provider's platform module, passing the conformance test, when a customer or a
      price difference calls for it.
- [ ] Native phone apps and the push relay, if the PWA isn't enough.

## 6. Who owns what

| Area | Session |
|---|---|
| Image, compose, proxy mode, `cli.py`, `auth.py` changes, worker env stripping | Containerized deployment and cloud migration |
| Cells on confidential compute, key release, store encryption, `/api/attestation`, the log allowlist exporter in `logging_config.py` | Confidential cells (hosted, no operator access) |
| Release workflow (signed image, SBOM, provenance); BYOC Bicep for a VM | Customer-hosted offering (BYOC) |
| Desktop shell, system-browser sign-in, auto-update | Local app desktop conversion |
| `automailic login`, device-code pairing, bridge tokens | CLI client for remote service access |
| PWA, device sessions, Web Push, `notify()`, this plan | Mobile app exploration |
| Catch-up after downtime | Mail processing during server downtime |
| Control plane, platform modules, cell Helm chart and conformance test, rings, migrations | **Unassigned:** start a session when phase 1 begins |

## 7. Decisions for you

1. **First provider.** Everything else stays portable, so this is about launch convenience:
   - **Azure:** the container docs and BYOC Bicep already target it, and Microsoft 365 customers
     may prefer it.
   - **GCP:** Confidential Space is the shortest path to phase 4, and Gmail push already needs a
     Google project.
   - **AWS:** the widest choice of regions and services. But sealed servers there (Nitro
     Enclaves) have no disk or network, so phase 4 on AWS is a large port.
   - We could also start on a plain VM anywhere and decide at phase 1.
2. **Domains.** One for the control plane and one for cells (e.g. `automailic.com` and
   `automailic.app`).
3. **The launch claim.** Is "encrypted and isolated" enough to take paying customers, or does
   hosting wait for confidential cells?
4. **Phase order.** Do phases 1 and 2 run in parallel, or devices first for our own use?
5. **Model keys.** Do customers bring their own model key, or do we supply one (billed)?
   - If we supply it, prompts are processed under our provider account, and some provider
     consoles show request logs. That is a back door to customer content.
   - So a platform key needs an organization with zero data retention and request logging
     turned off. Otherwise customers bring their own key.
6. **Sign-in app per customer?** The plan uses a pool of shared Entra apps, up to 256 cells each.
   - Customers who want it can bring their own app registration in their own directory. That
     removes our app from their sign-in path, and the cell is pinned to it the same way.
   - Should that be offered at launch, or only as a later upgrade?

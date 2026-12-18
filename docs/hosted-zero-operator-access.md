# Hosted multi-tenant Automailic with no operator access

> **Status: EXPLORATION (2026-12-10). The application-side foundation for option C is built
> (§10, 2026-12-11).** This is a design exploration, not a plan of record. It builds on
> [secret-security.md](secret-security.md), [deployment-sketch.md](deployment-sketch.md) and the
> Domain 14 gate in [`tasks/roadmap/14-deployment-readiness.md`](../tasks/roadmap/14-deployment-readiness.md).

## 1. The goal, stated as a threat model

Sell Automailic as a hosted service to customers the maintainer does not know, so that **the
maintainer (and anyone who compromises the maintainer's cloud account) cannot read a customer's
mail, agent history, program, or credentials.**

That adds an adversary the current design explicitly leaves out. In
[secret-security.md §2](secret-security.md), threats T5 (live host compromise) and T7 (modified
trusted code) are "not defeatable by at-rest encryption". In a hosted service, **the maintainer
*is* T5 and T7**: they own the host, the deploy pipeline, the key root and the database.

| Adversary | What they can do today on a hosted deploy |
|---|---|
| Maintainer / operator | Read the master key, unwrap every tenant's DEK, read all mail rows in plaintext, push code that exfiltrates. |
| Cloud-account attacker (stolen maintainer creds) | Same as above. |
| Another tenant | Blocked by session-pinned tenant (Domain 14 Lane A/V), but shares the process, memory and MCP subprocess host. |
| Subpoena / legal request to the maintainer | Maintainer can comply in full, because they hold everything. |
| LLM provider | Sees prompt content. Unavoidable while the agent uses a hosted model (see §6). |

## 2. What the code does today (verified)

- **One key root for all tenants.** `security/keyprovider.py:resolve_key_provider` returns a single
  process-wide provider (env `AUTOMAILIC_MASTER_KEY`, keychain, `0600` file, or memory). Per-tenant
  DEKs exist (`security/vault.py`), but every one is wrapped by that one root.
- **Only secrets are encrypted.** `security/classification.py:is_secret_key` covers
  `email.credentials.*`, `secure_input.bundle.*`, `mcp.secret.*` and `*.secret*`. The `messages`,
  `conversations`, `events`, `blobs`, `files`, `rules`, `agent_runs` tables
  (`persistence/postgres_async.py` schema) and the RAG index hold **plaintext content**.
- **Tenant isolation is logical, inside one process.** Session-pinned tenancy (`api/app.py`
  `get_tenant_id`, `require_principal`) stops tenant A asking for tenant B's rows over HTTP. It
  does nothing about the operator, and all tenants share one Python process and its memory.
- **`org_admin` is a config superuser** (`authz.py`). In a hosted service there must be no role
  the maintainer holds that reads tenant data.
- **The design already has two good seams:** the user-held recovery passphrase for backups
  (secret-security.md §4), which the operator never sees, and env-first secret resolution.

## 3. The hard truth

Any server that runs an LLM agent over mail must hold that mail in plaintext while it works. Whoever
controls **what code runs there** can make it read the mail. Encryption at rest, per-tenant keys
and RBAC cannot change that by themselves. There are only three ways to give a real guarantee:

1. **Don't run it.** The customer hosts it (their cloud, or their desktop).
2. **Run it where the maintainer can't see in, and prove what's running.** Confidential computing
   (hardware memory encryption) plus remote attestation, so a key is released only to a known,
   publicly logged build.
3. **Give the customer the key and the kill switch.** Customer-managed keys (BYOK/HYOK) the
   customer can revoke. This limits *at-rest* and *after-the-fact* access, but the running service
   still sees plaintext, so on its own it's a weaker promise.

The serious "we can't read your data" products combine 2 and 3. Anything less should be marketed
as "encrypted and isolated", not "we cannot access it".

## 4. Options

### A. Customer-hosted ("bring your own cloud")
Ship signed images plus a Terraform/Helm module; each customer runs it in their own cloud account.
The maintainer never has credentials. **Strongest and simplest guarantee**, close to today's
single-operator design. Downsides: customers need some ops skill; billing is licensing, not SaaS;
upgrades are pulled by the customer.

### B. Local-first desktop plus thin relay
The desktop app keeps everything on the user's machine with the OS keychain as root. A cloud relay
only does what needs a public address (OAuth redirect, push-notification wake-ups) and sees
metadata, never content. Downside: automations run only while the machine is on, unless paired with
A or C for always-on.

### C. Hosted, one cell per tenant, on confidential compute (recommended target)
Each tenant gets its own **cell**: one container, its own encrypted SQLite file (matching the
SQLite-first codebase), its own key. Cells run on confidential VMs (AMD SEV-SNP / Intel TDX; e.g.
GCP Confidential Space, Azure confidential containers, AWS Nitro-backed instances).

- **Attestation-gated key release.** The tenant's key-encryption key lives in a KMS whose policy
  releases it only to a workload whose attested image digest is on an allowlist. The maintainer
  can't get the key by logging in, only by running an approved image.
- **Customer-controlled policy (optional, premium).** The KMS key lives in the *customer's* cloud
  project; they grant decrypt to the attested workload identity and can revoke it at any time.
- **Reproducible builds plus a public release log.** Every image digest that could ever receive a
  key is published (e.g. Sigstore/Rekor). A malicious build would have to appear in that log, so
  the maintainer can't ship one silently. This is what closes T7.
- **TLS terminates inside the cell.** A maintainer-run load balancer that decrypts TLS would see
  everything; use TCP/SNI passthrough and certificates whose private keys exist only in the cell.
- **Clients verify before sending secrets.** The web UI, plugin and CLI check the attestation
  report (or a pinned key bound to it) before the secure-input form sends credentials.

### D. Hosted, shared multi-tenant process with per-tenant keys
One Postgres, one app tier, per-tenant KEKs in KMS, content encrypted per tenant. This blocks
DB-dump and backup theft and makes tenant-to-tenant leaks harder, but **the maintainer still
controls the process**, so it does not meet the goal. Postgres full-text and vector search over
ciphertext also stop working. Reasonable as a cheaper tier only if marketed honestly.

| | A. Customer-hosted | B. Desktop + relay | C. Confidential cells | D. Shared + KMS |
|---|---|---|---|---|
| Maintainer can't read data | Yes | Yes | Yes, verifiably | No |
| Always-on automations | Yes | Only while machine is on | Yes | Yes |
| Fits current codebase | Very well | Well (sidecar) | Well (one tenant per process) | Poorly (search over ciphertext) |
| Ops burden on maintainer | Low | Low | High | Medium |
| Real SaaS billing | No (license) | Partly | Yes | Yes |

## 5. Code gaps for option C

1. **Per-tenant key provider.** Make `resolve_key_provider` able to unwrap the tenant KEK via an
   attested KMS call. In a one-tenant-per-cell model this is mostly configuration, since each
   process serves one tenant.
2. **Encrypt the whole tenant store, not just secrets.** With one SQLite file per cell, encrypt the
   file so disks, snapshots and the maintainer's backups are ciphertext. Search and the vector
   index keep working inside the cell.
3. **No cross-tenant role.** Add a *platform operator* identity that can see billing, health and
   cell metadata only. No support "log in as user". Support access is a tenant-granted,
   time-limited, audited grant that the tenant can see and revoke.
4. **Logs and telemetry leave the cell scrubbed.** Audit records go to the tenant's own log first.
   Anything exported to the maintainer (metrics, error reports) carries no subjects, bodies,
   addresses or prompts. `logging_config.py` needs an allowlist exporter, and error trackers must
   not capture request payloads.
5. **Ingress that never decrypts.** Mail push webhooks (Graph, Gmail Pub/Sub) and wake-up for idle
   cells go through a shared router that forwards by tenant without terminating content TLS.
6. **Attestation in the clients.** Add an attestation endpoint to the API; have the frontend,
   Outlook/Gmail plugins and remote CLI verify it before secure input.
7. **Tenant-supplied code inside the cell.** MCP servers and custom tools run inside the tenant's
   own cell, so they can only reach that tenant's data. Keep `net_guard` egress rules.
8. **Backups stay customer-keyed.** Keep the recovery-passphrase backup as the only portable
   export. Maintainer-side disaster recovery stores ciphertext only.

## 6. Things no design removes (tell customers)

- **The model provider sees prompt content.** Offer bring-your-own model key, or a provider with
  zero data retention, or a self-hosted model inside the cell.
- **The mail provider and OAuth app.** If the maintainer owns the Google/Microsoft OAuth client,
  customers authorize the maintainer's app. Refresh tokens stay in the cell, but the app
  registration and its verification are the maintainer's. Larger customers may want to bring their
  own OAuth client.
- **Metadata.** The maintainer sees that a tenant exists, its size, traffic volume and timing.
- **Availability.** The maintainer can always turn the service off. They just can't read it.

## 7. Suggested sequence

1. **Finish the Domain 14 gate** (G7 live-credential runs are the only open item) before any paid
   hosting.
2. **Offer A first** (customer-hosted image plus Terraform). It's honest today and reuses the
   single-tenant design almost unchanged.
3. **Restructure hosting around cells** (one tenant per process, per-tenant encrypted SQLite,
   per-tenant KMS key). This also gives tenant-to-tenant isolation.
4. **Move cells to confidential compute** with attestation-gated key release, in-cell TLS,
   reproducible builds and a public release log. Only at this step does "we cannot access your data"
   become a claim that can be checked.
5. **Optional premium:** customer-owned KMS keys and customer-owned OAuth clients.

## 8. How this fits the other work in flight (checked 2026-12-10)

- **Containerized deployment session:** one container per client, SQLite on the volume (the
  Postgres driver exists but `cli.ensure_local_runtime` never wires it), Azure next, with
  `AUTOMAILIC_MASTER_KEY` from Key Vault through managed identity. It runs non-root with umask 077
  and strips secrets from worker env. **This is already the cell shape in §4 C**, minus
  confidential compute. On Azure, step 4 maps to *confidential containers* (SEV-SNP) plus Key
  Vault **Secure Key Release**: a Managed HSM key whose release policy requires a Microsoft Azure
  Attestation token for an approved image. Moving from today's env-injected key to SKR is a
  `KeyProvider` change, not a re-architecture. The SQLite-per-cell recommendation here also means
  the unwired Postgres path doesn't block hosting.
- **Remote CLI session:** device-code login that mints per-user, per-tenant bridge tokens (stored
  as a hash), approved in the user's own browser session. The CLI never sends tenant or role
  headers and never handles secrets. That fits: in a cell the approval page and the token store
  live inside the cell. A future step is for the CLI to check attestation before trusting the host.
- **Mail-downtime session:** no shared queue or relay. Mail stays at the provider while the server
  is down and is caught up from per-mailbox cursors. It adds `arrival_pending:*` rows (Message-ID,
  folder names, pending effects, no bodies) to the tenant's config table. **These are tenant data
  but not secret-classified**, which is one more reason §5.2 encrypts the whole tenant store rather
  than extending `is_secret_key`. The Graph webhook receives only ids.
- **Desktop conversion session:** option B.
- **Customer-hosted session:** builds option A (signed images, Azure module, install guide) in
  parallel with this track.

## 9. Open questions for the maintainer

- Which cloud? The containerized work points at Azure, where confidential containers plus Key
  Vault Secure Key Release do this. GCP Confidential Space has the most direct "release the key
  only to this image digest" flow. AWS Nitro takes more assembly.
- Is "always-on" required for launch, or is a desktop-first product with optional cloud acceptable?
- Is customer-hosted (A) acceptable as the first paid offering?
- Model provider policy: bring-your-own key only, or a maintainer-supplied model with zero retention?

## 10. Option C foundation: decisions and status

Application-side foundation for confidential cells, built 2026-12-11. Everything is opt-in; with
no new env vars set, behaviour is unchanged. No live cloud calls: cloud code sits behind
interfaces and is tested with fakes.

### 10.1 Attested key release (`security/key_release.py`)

- **Interface, one backend per cloud.** `AttestationSource.attest(runtime_data) → evidence` and
  `KeyReleaseClient.release_root_key(evidence) → 32-byte root`. `RemoteKeyReleaseProvider`
  combines the two as a `KeyProvider`. A backend registers with
  `register_key_release_backend(name, factory)` and is selected with
  `AUTOMAILIC_KEY_PROVIDER=<name>`.
- **First backend: `azure-skr`.** It uses the Azure confidential-containers Secure Key Release
  sidecar (`/attest/maa`, `/key/release`) over the standard library only, so no new dependency.
  The root must be a 256-bit exportable **oct-HSM** key in Managed HSM, whose release policy
  requires the cell's attested policy hash. Config: `AUTOMAILIC_SKR_MAA_ENDPOINT`,
  `AUTOMAILIC_SKR_AKV_ENDPOINT`, `AUTOMAILIC_SKR_KEY_ID`, and optionally `AUTOMAILIC_SKR_URL`.
  The sidecar's release response shape varies by version, and both known shapes are accepted.
  **Verify against the deployed sidecar before go-live.**
- **Other clouds map onto the same call.** GCP Confidential Space and AWS Nitro "unwrap" rather
  than "release". The cell keeps a KMS-wrapped root blob on its volume, and `release_root_key`
  decrypts it under attestation:
  - GCP: the Confidential Space token goes through Workload Identity Federation, then Cloud KMS
    decrypt.
  - AWS: KMS Decrypt with the Nitro attestation document returns `CiphertextForRecipient`, which
    the enclave decrypts.
  - Nitro Enclaves have no disk or network, so running Automailic there is a much bigger port.
- **Fails closed.** Any of these raises `KeyReleaseError` and leaves the vault locked:
  - attestation fails;
  - release is refused;
  - the key has the wrong type or length;
  - the sidecar can't be reached;
  - config is missing;
  - `AUTOMAILIC_MASTER_KEY` is also set (an attested root must not be shadowed).
  - `AUTOMAILIC_KEY_PROVIDER` names no known provider (a typo such as `azure_skr` would
    otherwise fall through to a key file beside the database). Surrounding whitespace is ignored.
  Nothing falls back to the env, keychain, file or memory tiers.
- **One release per process.** The provider is cached process-wide, so the vault and the store
  layer share a single release. The root lives only in memory. `rotate()` is refused in-process:
  rotate in the key service, then re-wrap.

### 10.2 Whole-store encryption (`persistence/connect.py`)

**Decision: SQLCipher, opt-in, not application-level encryption.**

| | SQLCipher (chosen) | Application-level (per value) |
|---|---|---|
| Coverage | Every page: tables, indexes, FTS5, WAL and journal files, free pages | Only the columns we remember to wrap; indexes, FTS and the WAL still leak |
| Search | FTS5 and the RAG index work unchanged inside the cell | Full-text search, `LIKE` and vector scoring over ciphertext all break |
| Code change | One connection helper, used by all five SQLite stores | Rewrites most of the 1,700-line driver plus the RAG, catalog and audit stores |
| Dependency | `sqlcipher3-wheels` (zlib licence; bundles SQLCipher Community, BSD-style), as the optional `cell` extra | None |
| Cost | Roughly 5–15 % I/O overhead | Per-value crypto on every read and write |

- **Switch:** `AUTOMAILIC_STORE_ENCRYPTION=sqlcipher`. Every file-backed store opens through
  `connect_sqlite`:
  - the persistence driver;
  - the RAG vector index;
  - the mail catalog;
  - delayed actions;
  - the audit store.

  `:memory:` databases stay on `sqlite3`.
- **Key:** `HKDF-SHA256(root, info="automailic.store.v1")`, so the store is exactly as protected as
  the root. Only off-volume roots qualify (attested release, env master key, keychain). An
  in-memory root is refused, because the store would be unreadable after a restart. The `0600`
  key file is never used here, because a key beside the database defeats the purpose.
- **Fails closed:** any of these raises `StoreEncryptionError`, and nothing opens as plaintext:
  - an unknown mode;
  - the `sqlcipher3` module is missing;
  - the root is refused or would not survive a restart;
  - the wrong root;
  - a file that is still plaintext.
- **Migration:** `encrypt_existing_store(path)` converts a plaintext file in place (stop the
  service first). Treat any pre-conversion disk or snapshot as plaintext and destroy it, because
  SSD blocks and snapshots outlive the unlink.
- **Not a dependency change for anyone else.** `sqlcipher3-wheels` is an optional extra
  (`pip install 'automailic[cell]'`). Without it, nothing changes.
- **Out of scope here.** Other files the app writes outside SQLite are cell-volume plaintext.
  Mostly they're local-only, but each needs checking before a cell ships:
  - the CLI's `sensitive_config_file`;
  - TLS keys;
  - bridge local files;
  - the local mail driver.
  The recovery-passphrase backups are already encrypted.

### 10.3 Platform operator (`authz.py`, `api/routes/platform.py`)

- **`ROLE_PLATFORM_OPERATOR`** is never a tenant role. Its presence makes `can_write_scope` and
  `permission_granted` deny everything, even when combined with `org_admin`.
- **Credential:** a bearer secret sent in `X-Platform-Operator-Token`. The cell stores only its
  SHA-256, in `AUTOMAILIC_PLATFORM_OPERATOR_TOKEN_SHA256`. With that unset, the platform routes
  return 404.
- **Surface:**
  - `GET /api/platform/health`: readiness, version, key-provider class, unlocked flag, store
    encryption mode.
  - `GET /api/platform/cell`: opaque tenant ids with mailbox and user counts. No names,
    addresses or content.
- **Confinement middleware** (pure ASGI, so event streams pass straight through). A request that presents the operator header gets 403 on anything
  outside `/api/platform/*`, `/api/attestation`, `/health` and `/ready`. This holds in both the
  trusted and enforced auth modes, and even when the request also carries a valid tenant session.
- **Support access: designed here, not built.** A support grant is created by a tenant
  `org_admin` from inside the cell. It names a scope (one conversation, or read-only config),
  carries an expiry (at most 24 h) and is revocable. It mints a short-lived token bound to that
  scope, and every use writes an audit record the tenant can see. The operator never holds a
  standing credential to tenant data. The grant lives in the cell's own (encrypted) store.

### 10.4 Telemetry scrubbing (`logging_config.py`)

- **Switch:** `AUTOMAILIC_LOG_EXPORT=scrubbed`. It turns every handler (automailic, root, and
  uvicorn/httpx via propagation) into one JSON-lines stream built from an allowlist.
- **What each line keeps:**
  - the %-template, with its arguments dropped;
  - for messages with no args (e.g. f-strings), a 12-character hash instead of the text;
  - only allowlisted `extra=` fields, whose values must be numbers, bools or safe tokens;
  - for exceptions, the type and up to 8 frame locations, never the message.
- **Metrics:** `scrub_metrics` applies the same allowlist rule to metric names and labels.
- **uvicorn:** it re-applies its own logging config at start-up, so `cli.launch_server` passes
  `uvicorn_launch_log_config(level)`. That returns the scrubbed config in scrubbed mode and
  uvicorn's default otherwise. uvicorn's forced-shutdown event ("Cancel N running
  task(s)…") survives as its template, so an upgrade's forced cancel still shows up.
- **Rule for contributors:** log with %-style args and `extra=`, never f-strings.

### 10.5 Attestation for clients (`GET /api/attestation`)

- **Public** (exempt from the session gate) and rate-limited like any other route.
- **Nonce:** an optional `nonce` (base64url, 1–64 bytes) is bound into the hardware report.
- **Responses:**
  - In a TEE: `{attested: true, provider, format: "jwt", token, runtime_data, claims_hint}`.
  - Outside a TEE: `{attested: false, provider: null}`.
  - On failure: 503, with no TEE detail in the body.
  - `AUTOMAILIC_ATTESTATION=mock` serves clearly labelled fake evidence (`attested: false`) for
    developing clients.
- **Client verification (designed, not built):**
  1. The client generates a nonce and calls `/api/attestation?nonce=…` over the TLS connection it
     will use.
  2. It verifies the token's signature against the attestation service's published keys (MAA's
     JWKS on Azure).
  3. It checks four things: `x-ms-sevsnpvm-hostdata` (the policy hash) is on the public release
     log; debug is disabled; the token is fresh; and `runtime_data` equals `H(nonce ‖ TLS public
     key)`. This last check needs the cell to fold its TLS key into `runtime_data`, which is a
     follow-up once in-cell TLS lands.
  4. It pins the result to the TLS key for the session, and only then opens secure-input forms.
  - The web UI, PWA, desktop shell, plugins and CLI should share one verifier library.

### 10.6 Edits outside the owned files (for whoever merges)

- `api/app.py`: one additive block, `register_platform(app, deps)`, after the connections block.
- `api/_constants.py`: `/api/platform/` and `/api/attestation` added to `_AUTH_EXEMPT_PREFIXES`.
- `rag/index.py`, `delayed_actions.py`, `mail_catalog.py`: each swaps `sqlite3.connect(...)` plus
  the `row_factory` line for `connect_sqlite(...)`, a one-line change. These are unowned files.
- `cli.py`: two lines, made with the containerized session's OK, which has also been sent the
  exact hunk. One is the import of `uvicorn_launch_log_config`; the other is
  `log_config=uvicorn_launch_log_config(log_level)` on the one `uvicorn.run` call. When rebasing onto PR #5, keep both its `timeout_graceful_shutdown` argument and this
  one.
- `pyproject.toml`: the optional `cell` extra.

### 10.7 Open questions

- **Which cloud first?** The code is neutral. `azure-skr` exists, and GCP and AWS backends are
  each one more `KeyReleaseClient`.
- **SQLCipher: approved (2026-12-18)** as the optional `cell` extra. CI installs `.[dev,cell]`,
  so the "no plaintext on disk" tests run there; locally they skip unless the extra is installed.
  A guard test fails if any module opens SQLite without `connect_sqlite`.
- **Support access.** Is the §10.3 grant design right, and should it be built before phase 4?

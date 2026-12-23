# Secret security & recovery model

> Status: **largely built** on branch `domain-03-secret-security` (roadmap Domain 03 task group E —
> T03.E1/E2/E3/E5 landed; T03.E4 rotation pending). Sibling to [persistence.md](persistence.md) and
> the L0 governance zone in [rag-and-memory.md](rag-and-memory.md) §5. Per-section status markers
> below reflect what is implemented vs. designed. **§9 (trust boundary) is a load-bearing part of
> the model, not an appendix** — the crypto is only as strong as the deployment controls there.

## 0. Problem & principle

Every secret today is **plaintext JSON in the `config_entries` table** — mail credentials
(`email.credentials.<mailbox_id>`), LLM/embedding API keys (`*.secret.*`), MCP env secrets
(`mcp.secret.*`), and even the in-flight secure-input bundles (`secure_input.bundle.*`).
`secret_resolver` is a plain `get_config`. A stolen DB, a leaked backup, or a synced laptop
is therefore a total credential disclosure. This document closes that vector **and** gives the
one thing we actually can't afford to lose — the honed automation program — a portable recovery
path.

**Two principles, kept separate** (conflating them is what makes this hard):

1. **Confidentiality.** At rest, every secret is encrypted under a root the database alone cannot
   yield. Plaintext lives only in process memory, only while in use.
2. **Durability.** The *program* — the rules/skills/config/memory honed through experience — must
   be backed up and restorable onto fresh infrastructure, surviving loss of the machine and its
   keys. Secrets need **not** survive that; re-entering an API key or mail credential is an
   acceptable disaster cost. Discarding secrets *in normal operation* is **not** acceptable —
   they persist and auto-unlock on every reboot.
3. **Deployment ownership.** A secret supplied via **environment variable wins** over the DB and is
   never persisted (§3.4). Server/container deployments keep secrets in env (12-factor), so the
   orchestrator owns rotation and those secrets never enter the at-rest store or a backup at all.

**Non-goal.** Defeating a fully-compromised host on which the daemon is currently running and
unlocked. We minimize the window and blast radius; we do not claim to beat root on a live box.

## 1. Data taxonomy — sort by recoverability, not just sensitivity

The whole design follows from classifying persisted data on two independent axes: how secret it
is (drives encryption) and how recoverable it is (drives backup).

| Class | Examples | Persist at rest (survive reboot) | In portable emergency backup | On total loss |
|---|---|---|---|---|
| **Transient secrets** | LLM key, embedding key, mail creds | **yes — encrypted, auto-unlock** | **no** (stripped) | re-obtain / re-enter |
| **The program** | rules, skills, prompt templates, automation config, **agent memory**, agent-turn history | yes | **yes — must** | restore from backup |
| **Ingested content** | messages, threads, events | yes | **yes — preferred** | restore from backup, else re-fetch from server |
| **Derived cache** | vector index over mail (`kind=mail`/`entity`), rendered bodies | yes | no | `rag.reindex` |

Two mechanisms fall straight out, each with its **own** key root:

- **Operational root** — encrypts *everything* at rest, **auto-unlocks on restart** (§3).
- **Recovery root** — a user-held passphrase encrypting *only the portable backup* (§4).

Neither has a chicken-and-egg problem: the operational root is independent of the data it
protects (it's an OS keystore / KMS / host key, not the mail credential — see §3.1), and the
backup contains no secrets and so no key to itself.

## 2. Threat model

| # | Threat | In scope | Defended by |
|---|--------|----------|-------------|
| T1 | DB / backup / disk theft *alone* | **yes — primary** | envelope encryption; DEK never on disk usable |
| T2 | Total loss of machine + keys | **yes** | portable program+content backup under recovery root (§4) |
| T3 | Plaintext leaking via logs / events / tracebacks | yes | redaction at the vault boundary |
| T4 | Cross-tenant ciphertext replay / blob swap | yes | AEAD AAD binds ciphertext to `tenant_id‖secret_ref` |
| T5 | Full compromise of the live unlocked host | no (operational) | not crypto — OS/deployment/hardware controls (§9) |
| T6 | Memory scraping of the running process | partial | minimize copies; never log plaintext; (§9) |
| T7 | Modified / malicious *trusted* code (edited app, supply chain) | no (operational) | not crypto — runtime ≠ code owner, immutable delivery, TPM/KMS, audit (§9) |

The hard line: **T1–T4 are what application crypto closes** (offline theft, replay, log leakage).
**T5–T7 are not defeatable by at-rest encryption** — code running *as the service* inherits whatever
the service can decrypt. They are addressed at a lower layer (§9), which is why that section is part
of the model rather than an appendix.

## 3. Confidentiality — envelope encryption at rest

A new in-process **`SecretVault`** becomes the **only** component that ever holds plaintext. It
holds a Data Encryption Key in memory after unlock and encrypts/decrypts at the
`get_config`/`set_config` boundary for secret- and content-classified keys; non-secret config
stays plaintext.

### 3.1 The operational root: a pluggable `KeyProvider` (what real clients do)

We don't invent a root — we delegate to an external one the DB doesn't contain, exactly as
mature clients do (macOS Keychain, Windows DPAPI, Linux libsecret; KMS/Vault for servers). A
tiered `KeyProvider` releases the KEK that wraps the DEK, and **auto-unlocks on restart** so the
daemon resumes unattended (good UX — secrets are never re-entered on a normal reboot):

*As built* (`resolve_key_provider`), the tiers resolve in this order:

1. **Env-injected master key** (`AUTOMAILIC_MASTER_KEY`, base64 32-byte root from the orchestrator /
   KMS) — off the data volume; the server mitigation for whole-disk theft (US-SEC-02). ✅
2. **OS keychain**, opt-in via `AUTOMAILIC_KEY_PROVIDER=keychain` (macOS Keychain / Windows
   Credential Locker / Linux libsecret through the optional `keyring` dep). ✅ — opt-in so a
   headless box is never surprised by a keychain prompt.
3. **`0600` key file** — dependency-free default, auto-minted beside the store. ✅
4. **In-memory** — ephemeral, for `:memory:` / tests. ✅
5. (**KMS/TPM beyond env-injection**, and an **operator passphrase** root for an explicit
   operator-unlock posture, remain future tiers — the passphrase is otherwise reserved for the
   *recovery* root in §4, never the operational one, since it would break unattended restart.)

The **mail credential is not special** — it is just one more secret in the envelope, protected by
the operational root like everything else. This resolves the circularity: we never sign secrets
with a key derived from the secret being protected.

### 3.2 DEK + wrapping

- One random 256-bit **DEK** per tenant. Encrypts every secret/content value:
  `AES-256-GCM(DEK).encrypt(nonce_96b, plaintext, aad = tenant_id ‖ ref)`. AAD defeats T4;
  per-write random nonce. DEK never written to disk in plaintext.
- *As built:* the ciphertext is stored **in place as an envelope marker** (`{"__enc__": 1, nonce,
  ct, key_id}`) in the existing `config_entries` value — **no schema change**, so every existing
  reader/writer is transparently covered by the wrapping layer (§6). The DEK is **wrapped** by the
  `KeyProvider` KEK and stored at `security.dek.wrapped` (which is deliberately *not*
  secret-classified, so it never recurses). **No recovery slot, no rotation-for-recovery** — losing
  the operational root is not a data-loss event (secrets re-provision; program+content come from the
  §4 backup).
- **Rotation for hygiene** (departed admin with host access, suspected exposure): re-wrap the DEK
  under a fresh KEK (O(1)); or full DEK rotation re-encrypts once (O(n), rare). `key_id`
  versioning lets readers tell old from new mid-migration.

### 3.3 Crypto primitives (no new dependency)

`cryptography` is already a core dep. `AESGCM` for encryption + DEK-wrapping; `Scrypt`
(`n=2^15, r=8, p=1`) for passphrase/credential KDFs; `os.urandom` for keys/nonces/salts. No
hand-rolled crypto; no `Fernet` on the bulk path (no AAD).

### 3.4 Secret resolution order — env vars win

`secret_resolver` resolves a `secret_ref` in strict precedence:

1. **Environment variable** — highest. Deployed rotation lives here; an env-supplied secret is
   used as-is and **never written to the DB**, so it stays out of the at-rest store and out of
   every backup. Mapping: a `secret_ref` maps to an env name by uppercasing and replacing `.` with
   `__`, prefixed `AUTOMAILIC_SECRET__` (e.g. `embedding.runtime.secret` →
   `AUTOMAILIC_SECRET__EMBEDDING__RUNTIME__SECRET`); well-known bootstrap keys also accept canonical
   aliases (`AUTOMAILIC_LLM_API_KEY`, `AUTOMAILIC_EMBEDDING_API_KEY`).
2. **In-memory pending** — *(not built; operator-unlock posture only — see §7 P2 descope.)* under
   the default auto-unlock root, secrets are enveloped on first write, so there is no pending tier.
3. **Vault-decrypted DB value** — encrypted at rest under the operational root.
4. **None.**

Env override is process-wide, so it is naturally a single-tenant / deployment-wide convenience;
multi-tenant deployments either scope the env name by tenant or treat env as a global default.
Because env-supplied secrets bypass persistence entirely, the Vault/KeyProvider machinery (§3.1–3.3)
matters chiefly for the interactive / self-hosted case where secrets are entered and stored.

## 4. Durability — the portable emergency backup

The crown jewel is the **program**: a thing honed through experience. It gets a real export that
survives loss of the machine and its operational root.

- **Contents:** rules + skills + prompt templates + automation/branding config (secrets
  **stripped**) + **agent memory** (`kind=memory`, see §5) + agent-turn history + **ingested
  content** (messages/threads/events — preferred, so recovery is self-contained and not dependent
  on the mailserver still holding everything).
- **Excluded:** secret-classified keys (re-provisioned on restore) and the derived vector index
  (`rag.reindex` rebuilds it from restored content).
- **Recovery root:** a **user-held recovery passphrase**, generated/chosen at setup. The backup is
  a versioned, manifested archive encrypted `AES-256-GCM` under `Scrypt(passphrase)`. This is the
  *one* legitimate passphrase — it protects **durability of non-secret-but-sensitive state**, not
  secret recovery, so there is no circularity.
- **Restore flow (fresh install):** decrypt backup with recovery passphrase → import program +
  content → re-provision the few transient secrets (re-enter API keys / mail creds) →
  `rag.reindex`. Fully recovered, minus a brief key re-entry.

**Migration bundle (opt-out secrets).** Moving a live workspace to another deployment
([migration.md](migration.md)) is a different job from disaster recovery: the source is still
alive, and making the user re-enter every credential is the friction that keeps them on a laptop
that sleeps. So the `kind=migration` archive *does* carry stored secrets by default, inside the
same passphrase-encrypted container (`--no-secrets` leaves them out). The trade-off is explicit:
the bundle is as sensitive as a password-manager export, so export requires a passphrase of at
least 12 characters and writes the file owner-only. Three things still never travel: the
wrapped DEK, since the target re-encrypts under its own root; env-sourced secrets (§3.4), which
are listed by name only; and the program/full backups, which stay secret-free as above.

## 5. Correction: agent memory is **not** cache

"Intermediate artifacts are reindexable" holds for `kind=mail`/`kind=entity` (derived from
messages) but **not** for `kind=memory` — agent-authored memory is original state that reindexing
cannot reconstruct, yet it currently lives *inside* the vector index next to the cache (per
[rag-and-memory.md](rag-and-memory.md)). The backup must therefore **extract `kind=memory` into
the durable program tier** while leaving `kind=mail`/`entity` as disposable cache. Getting this
boundary right is what stops us treating the precious part as throwaway.

## 6. Code surfaces (as built)

The whole `security/` package plus thin wiring. Interception at the **persistence boundary** (not at
each call site) is what makes coverage total — every writer of a secret-classified key is enveloped
without being individually aware of it.

- **`security/vault.py`** — `SecretVault`: per-tenant DEK, `encrypt`/`decrypt`, `migrate_tenant`
  (encrypts legacy plaintext in place). *(In-memory pending area / `unlock()` for an operator-unlock
  posture: deferred — see §3.4. `rotate_kek`/`rotate_dek`: T03.E4, pending.)*
- **`security/keyprovider.py`** — `EnvKeyProvider` / `KeychainKeyProvider` / `FileKeyProvider` /
  `InMemoryKeyProvider` + `resolve_key_provider` (§3.1).
- **`security/classification.py`** — `is_secret_key` (the four families: `email.credentials.*`,
  `secure_input.bundle.*`, `mcp.secret.*`, `*.secret*`) + the `AUTOMAILIC_SECRET__*` env mapping.
- **`security/encrypting_persistence.py`** — `EncryptingPersistenceDriver` wraps the raw sync
  driver and envelopes/decrypts secret-classified config at the `get`/`set` boundary, **env-first**.
  `bootstrap.build_encrypting_persistence` (idempotent) wraps *before* the async layer and before
  any pre-built `driver_manager`. Envelope-in-config, no schema change (§3.2).
- **`security/backup.py`** — `BackupService` (program + full export/import under the recovery
  passphrase) + `RateLimitedSnapshotter` (local snapshot on every program change); `backup_tools.py`
  + `FILE_DROP_*` events for the agentic import flow (T03.E5).
- **Postgres at-rest:** the wrapper is on the **sync** driver path; wiring the async Postgres driver
  through the same envelope layer is **not yet done** (open, §10).
- **Redaction:** ensure no plaintext reaches events/logs/tracebacks — partial; harden alongside
  T03.E4.

## 7. Phasing

1. **P1 — Vault + envelope at rest + `0600` KeyProvider.** ✅ **Built (T03.E1).** Encrypt secrets at
   rest, migrate existing plaintext at bootstrap, auto-unlock on restart, env-first resolution.
   Closes T1 with the smallest surface.
2. **P2 — KeyProvider tiers.** ✅ **Built (T03.E2).** Env-injected master key
   (`AUTOMAILIC_MASTER_KEY`) + opt-in OS keychain (`AUTOMAILIC_KEY_PROVIDER=keychain`) resolved ahead
   of the file floor, getting the root off the data volume (US-SEC-02). **The bootstrap
   quarantine/promotion lifecycle (§4 sketch) is descoped:** P1 encrypts on the first write under
   the auto-unlocking root, so there is no plaintext-at-rest window to quarantine — that machinery
   is only meaningful under an *operator-unlock* posture (root not auto-available), deferred
   until/unless that posture is added. KMS/TPM beyond env-injection also deferred.
3. **P3 — Backup/restore.** ✅ **Built (T03.E3 + T03.E5.1).** Program tier (E3): program
   export/import (passphrase) + a rate-limited local snapshot on every program change
   (operational-root-encrypted, in the data dir), wired to `RulesEngine`. Full archive (E5.1):
   `build_full`/`restore_full` add ingested content (users/mailboxes/conversations/messages/events);
   `export_archive`/`import_archive` dispatch on `program|full`; `POST /api/backups/export|import`
   + `GET /api/backups/requests`. Closes T2. *Remaining: `kind=memory` extraction (no writers yet),
   nag ergonomics.*
4. **P4 — Agentic file import + ingestion (T03.E5).** ✅ **Built.** The import side of restore as an
   agentic file-drop (mirrors secure-input: tool opens a request → drop widget in the timeline →
   upload runs the import → agent woken with the result), plus general file ingestion into messages
   (images → multimodal input item + VFS; other files → VFS + an upload reference, tool-readable).
5. **P5 — Rotation tooling.** ✅ **Built (T03.E4).** `rotate_kek` (departed admin / host key — O(1)
   re-wrap of every tenant DEK under a fresh root) and `rotate_dek` (suspected exposure — re-encrypt
   a tenant's secrets under a fresh DEK, generation-bumped), as admin-gated tools
   (`security.rotate_dek`/`security.rotate_kek`) + ops helpers + the insider-departure runbook (§9).
   *Remaining: redaction hardening (no plaintext in logs/tracebacks).*

## 8. Setup & launch UX — does it change "launch and go"?

The launch path today ([setup-ux.md](setup-ux.md) §Local): run `automailic` → web UI if a server is
up, else a thin terminal prompt for *only* the model base URL + key (the bootstrap-paradox LLM
secret, entered outside any agent context); everything else is agentic. **The model preserves
this**, and the only secret-related changes are invisible:

- **Operational root is auto-provisioned, never prompted.** On the first persisted secret (the CLI
  LLM key, or the first mailbox connect), the `KeyProvider` lazily mints the root — on supported
  OSes it prefers the **OS keychain** (one possible OS-native "allow" dialog, once), else silently
  writes the `0600` file in the data dir. The DEK is minted at the same moment. No new questions at
  the prompt; the LLM key is simply stored *enveloped* instead of plaintext.
- **Deployed gets simpler, not harder.** With `AUTOMAILIC_LLM_API_KEY` (and mail/embedding) in env,
  env-first resolution means the terminal prompt is **skipped entirely** — set env, launch, go —
  and those secrets never persist. This is strictly less friction than today.
- **The recovery passphrase is OFF the launch path.** You can launch, connect a mailbox, build
  rules, and run indefinitely without ever setting one. It is a *durability* concern, surfaced
  **after** there is a program worth losing. **Recommendation: nag, don't gate** — forcing a
  passphrase at first launch (before anything has value) trains people to fluff and lose it, which
  is precisely the US-SEC-05 lockout. Surface it as a persistent, escalating prompt ("you have N
  rules and no backup — set a recovery passphrase") with visible "last backup" staleness, and make
  it a *recommended* setup-completion step, not a blocking one.

Net: the default self-hosted experience is unchanged at the prompt; deployed is lighter; the new
durability step is deferred and non-blocking. See `tasks/user-stories/secret-security-attack-vectors.md`
US-SEC-05 for why backup ergonomics are the security control that pays for this.

## 9. Trust boundary & deployment hardening

At-rest encryption is a **confidentiality control for data separated from the running, trusted
process** — it defeats *offline* theft (T1/T2). It is **not** an access-control boundary against
code running *as the service itself*. If an attacker can edit automailic's code, or execute as the
service user, they inherit everything the process can reach: they call `KeyProvider.get_root_key()`,
read the key file / env var / keychain entry, unwrap the DEK, and decrypt everything — and can
capture the recovery passphrase or a credential as it is typed. This is **T5/T6/T7**, and it is
universal to every at-rest scheme (DPAPI, Keychain, KMS-with-app-access, LUKS on a running host).
Pretending otherwise would be the dangerous part.

So the trust boundary for *modified or malicious code* is **the OS, the deployment, and the
hardware — not Python**. Those controls are therefore part of this design, not an afterthought:

1. **Runtime ≠ code owner.** Run the daemon as a low-privilege account that does **not** own (cannot
   write) its own code — code owned by root/deploy, world-non-writable. Editing the code then needs
   privilege escalation, not just the service account.
2. **Immutable / read-only delivery.** Ship as a read-only container image or signed package on a
   read-only mount (`dm-verity` / verified boot where available). Changing code means a rebuild
   through the pipeline — auditable, not silent.
3. **Prefer a hardware/KMS-held root over the `0600` file in production.** The file tier is the
   out-of-the-box floor. TPM / HSM / Secure Enclave / cloud KMS keep the key in a secure element: it
   can't be extracted for *offline / elsewhere* use, **every decrypt is logged** (bulk exfiltration
   becomes visible), and TPM **sealing to measured boot** can refuse to release the key if the
   code/boot state changed — the one mechanism that resists code edits *at unlock* (cost: legitimate
   upgrades require re-sealing). Note this still can't stop an *already-running* compromised process
   from asking the element to decrypt — it bounds extraction and gives an audit trail, not
   prevention of live exfiltration.
4. **Least privilege + audit.** Scope the service account tightly; log secret/decrypt access; wire
   anomaly detection / EDR. These bound blast radius and surface compromise rather than prevent it.

**For automailic, concretely:** choose the **keychain/KMS/TPM `KeyProvider` tier over the file** for
any real deployment, run the daemon as a non-owner of its code, keep the operational key file out of
the backup set, and enable decrypt audit logging. None of this lives in application code — it lives
in how the app is packaged and run — which is exactly why it is written down here as part of the
model. These four are restated as **production deployment requirements** in
[deployment-sketch.md](deployment-sketch.md) § *Secret confidentiality & the trust boundary*.

### Rotation runbook (T03.E4 — ✅ built)

Two break-glass operations — admin-gated tools `security.rotate_dek` / `security.rotate_kek`, or the
ops helpers `bootstrap.rotate_tenant_dek` / `rotate_operational_root`:

- **A departed admin had host access (could have copied the key file)** → run **`rotate_kek`**: it
  mints a fresh operational root and re-wraps every tenant DEK under it, so the old key file and any
  copy are now inert. O(1) per tenant; no secret value is touched. *(If the root is env/KMS-injected,
  `rotate_kek` raises — rotate it at the source and restart instead.)*
- **A tenant's data key may be exposed** → run **`rotate_dek`** for that tenant: it mints a fresh DEK
  and re-encrypts that tenant's secrets under it; the old DEK can no longer read them.
- **For either, rotation protects *forward* only.** It **cannot un-leak** a secret an attacker
  already copied, so also rotate the upstream credentials **at the source** (mailbox password,
  LLM/embedding API keys, MCP secrets) — US-SEC-06. Treat insider departure as a rotate-everything
  checklist, not just a key re-wrap.
- **Caveat:** `rotate_kek` changes the root (file) and the wrapped-DEK rows (DB) across two stores —
  run it on a healthy process (the running vault keeps serving from its in-memory DEK cache) and
  verify success; a crash mid-rotation may require restore-from-backup.

## 10. Open decisions

- **Postgres at-rest** — the envelope wrapper is on the sync-driver path; wiring the async Postgres
  driver through it (envelope-in-config there too, vs `pgcrypto`) is the main **open build item**.
  Lean envelope-in-config for parity with sqlite.
- **`kind=memory` extraction into the backup** — deferred until the memory layer has writers (none
  today); the hook in `build_full` is the seam.
- **Operator-unlock posture** — the in-memory-pending tier + bootstrap quarantine/promotion (§3.4,
  §7 P2 note) only materialize if/when a non-auto-unlock posture is wanted. Not now.
- **Backup nag ergonomics** (US-SEC-05) — first-backup-at-setup nudge + "last backup" staleness;
  designed (§8), not yet wired.

*Decided & built:* keychain/env/file/memory tier order (§3.1); **Scrypt** for KDFs (no Argon2id dep);
**per-tenant** DEK (per-secret deferred — shrinks blast radius at real complexity cost); backup
cadence = rate-limited local snapshot on every program change + on-request passphrase export, with
ingested content in the full export only.

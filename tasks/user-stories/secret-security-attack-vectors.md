# Secret Security — Attack Vectors & Recovery Stories

**Primary phase alignment:** cross-cutting (security/recovery substrate)
**Related design:** `docs/secret-security.md` (the model under test), `docs/rag-and-memory.md` §5 (recallable-secret governance)
**Related stories:** tasks/user-stories/skill-authoring-and-approval-gating.md (admin gating), tasks/user-stories/cross-conversation-record-lineage.md (RAG retrieval)

Each story stress-tests the model in `docs/secret-security.md` against a concrete adversary or
disaster, answered on four axes:

- **Lockout** — can the user lose *access* to a working system?
- **Lost** — what data is *gone* (unrecoverable)?
- **Leaked** — what plaintext does the adversary *obtain*?
- **Sensitive mail** — what happens to ingested email content specifically?

The model under test, in one paragraph: secrets resolve **env → in-memory pending → Vault**.
At rest, a per-tenant DEK (AES-256-GCM, AAD-bound) encrypts secrets *and* mail content; the DEK is
wrapped by an **operational root** from a tiered `KeyProvider` (OS keychain / KMS / TPM / `0600`
file) that **auto-unlocks**. There is **no recovery slot for secrets**. A separate **portable
backup** (program + ingested content, secrets stripped) is encrypted under a **user recovery
passphrase**. `kind=memory` is extracted into the program tier; `kind=mail` is disposable cache.

---

## US-SEC-01 — Leaked DB dump / stray backup (no operational root)

**Adversary:** obtains a copy of the SQLite/Postgres data (committed by accident, a stale backup
file, a misconfigured bucket) but **not** the host's key file / keychain / KMS grant.

- **Lockout:** none — the legitimate host still has its root.
- **Lost:** nothing.
- **Leaked:** nothing usable. Every secret and every mail-content value is envelope ciphertext;
  without the operational root the DEK can't be unwrapped. AAD binding means blobs can't even be
  replayed into another tenant's instance.
- **Sensitive mail:** protected at rest — the indexed/ingested content is enveloped too.

**Verdict:** the primary win (T1). **Caveat:** only holds if the operational root is *not* in the
dump. Keep the `0600` key file outside the backup set; the keychain/KMS/TPM tiers make this
automatic because the root was never a file on the data volume.

## US-SEC-02 — Whole-disk / laptop theft (file provider — root travels with the data)

**Adversary:** steals the entire machine or a full-disk image of a self-hosted box using the
`0600` key-file tier, so they have the DB **and** the key file together.

- **Lockout:** none for the user (they restore elsewhere from backup).
- **Lost:** nothing.
- **Leaked:** **everything at rest** — the key file unwraps the DEK, which decrypts all secrets
  and all mail content. This is the honest limit of the file tier.
- **Sensitive mail:** fully exposed.

**Verdict:** the file tier defends *dumps*, not *whole-disk theft*. This is exactly why the
`KeyProvider` is tiered: **OS keychain (login/Secure-Enclave-bound), TPM-sealed, or KMS** make a
raw disk copy insufficient — the root won't release the key off the original hardware/session.
Recommend keychain/TPM as the default for laptops, KMS for servers; the file tier is the
out-of-the-box floor, not the recommended posture for portable devices.

## US-SEC-03 — Deployed instance, secrets in env (exposure & rotation)

**Adversary / event:** a container's environment is exposed (a log that prints env, a debug
endpoint, a leaked manifest), or the operator simply needs to rotate a key.

- **Lockout:** none. Rotation is an orchestrator var-swap + reload; nothing in the DB to migrate.
  If a var is *removed* with no DB fallback, that one capability degrades gracefully (e.g. embedding
  disabled) — not a hard lockout of the program.
- **Lost:** nothing — env secrets were never the source of truth for durable state.
- **Leaked:** whatever env held (that's the orchestrator's blast radius, not ours). Crucially the
  DB and every backup **never contained these secrets** (env-first resolution, never persisted),
  so the leak doesn't widen through our storage.
- **Sensitive mail:** unaffected; still enveloped at rest.

**Verdict:** 12-factor rotation works, and env-first resolution *shrinks* our exposure — deployed
secrets bypass persistence entirely.

## US-SEC-04 — Operational root lost, machine dies → restore on fresh infra

**Event:** the box is gone / the key file deleted / the keychain reset. The enveloped secrets in
the old DB are now undecryptable.

- **Lockout:** **temporary, recoverable.** Restore the portable backup with the recovery
  passphrase onto a clean install → program + ingested content come back → re-provision the few
  transient secrets (re-enter API keys, reconnect mail) → `rag.reindex` rebuilds the cache.
- **Lost:** the *cache* (rebuilt) and the convenience of not re-entering keys. The honed program is
  **not** lost.
- **Leaked:** nothing (no adversary here).
- **Sensitive mail:** preserved if it rode in the backup (preferred); otherwise re-fetched from the
  server and reindexed.

**Verdict:** the durability mechanism does its job — losing the operational root costs minutes, not
the program. **Precondition:** a backup exists (see US-SEC-05).

## US-SEC-05 — No backup ever taken, or recovery passphrase lost (the real lockout)

**Event:** the operational root is lost *and* either no portable backup was ever produced, or the
user has forgotten/lost the recovery passphrase that decrypts it.

- **Lockout:** **permanent for the program.** This is the one self-inflicted, unrecoverable
  lockout in the model. The recovery passphrase has no escrow by design (no second slot), so losing
  it = losing the backup.
- **Lost:** the entire honed program (rules, skills, prompts, agent memory, agent-turn history) and
  any ingested content not still on the mailserver.
- **Leaked:** nothing.
- **Sensitive mail:** only what the server still holds is recoverable; agent-side state is gone.

**Verdict:** the sharpest residual, and it's a **UX problem, not a crypto problem.** Mitigations the
build must include: (a) make a first backup part of setup completion; (b) scheduled/auto backups;
(c) make the recovery passphrase generation a deliberate, "store this offline" moment with
confirmation; (d) surface "last backup: N days ago" prominently. We accept "no recovery slot" for
strength, so we must compensate with relentless backup ergonomics.

## US-SEC-06 — Departing admin / malicious insider with prior access

**Adversary:** an admin who legitimately had host access (key file / keychain / KMS grant), maybe a
DB copy, and possibly knew the recovery passphrase.

- **Lockout:** none for the org — roots are org-owned; revoke their access and rotate.
- **Lost:** nothing.
- **Leaked:** **anything they copied while authorized.** Rotation (`rotate_kek` re-wraps the DEK so
  their key-file copy is inert; new recovery passphrase + re-export; revoke their KMS grant)
  protects **future** at-rest — it **cannot un-leak** plaintext they already exfiltrated.
- **Sensitive mail:** any mail they already read or copied is already compromised.

**Verdict:** the model handles *forward* revocation cleanly and cheaply (O(1) re-wrap). The honest
limit: **secrets/mail an insider already took must be rotated at the source** (change the mailbox
password, roll the API keys at the provider). Treat insider departure as a rotate-everything
runbook, not just a key re-wrap.

## US-SEC-07 — Compromised live host (code execution as the service)

**Adversary:** runs code as the daemon's user on the running box — the process is unlocked, the DEK
is in memory, the keychain/KMS will answer its calls.

- **Lockout:** none (it's an exfiltration, not a denial).
- **Lost:** nothing.
- **Leaked:** **everything the process can read** — live secrets, the DEK, decrypted mail. No
  encryption-at-rest scheme defends a compromised live process; this is T5/T6, explicitly out of
  scope.
- **Sensitive mail:** fully exposed.

**Verdict:** stated plainly so the model isn't oversold. Defense is operational, not cryptographic:
least-privilege service account, no plaintext in logs/tracebacks (the redaction requirement),
scope env secrets tightly, and prefer KMS/TPM so at least the *root* isn't a static file the
attacker can also copy for later/offline use.

## US-SEC-08 — Sensitive mail via RAG: cross-tenant retrieval, recallable secrets, bootstrap window

Three sensitive-mail-specific sub-vectors:

1. **Cross-tenant / wrong-user retrieval.** An agent query or search must never surface another
   tenant's mail. Defended by tenant-scoped filters at query time **and** AEAD AAD at rest (a blob
   can't be decrypted or replayed under the wrong `tenant_id`). Verdict: contained.
2. **Recallable secrets leaking through search.** A secret typed into config must never become a
   searchable chunk an agent can retrieve ("show me the API key in my settings"). Defended by the
   L0 never-indexed governance zone (`docs/rag-and-memory.md` §5): config/secret stores are encrypted
   and **never embedded** into the `kind=mail/entity` corpus. Verdict: contained **iff** the
   classifier that decides "this is L0, don't index" is correct — a misclassification would embed a
   secret into the searchable index. This is the seam to test hardest.
3. **Bootstrap-window quarantine.** Before the healthcheck promotion, the mail credential sits in a
   flagged **plaintext quarantine** key and other pending secrets live in process memory. An
   adversary reading the DB *during this window* gets only the one quarantined credential (the
   in-memory pending secrets aren't on disk), and only until promotion scrubs it.
   - **Lockout:** none. **Lost:** none. **Leaked:** one bootstrapping mail credential, window-bounded.
   - **Sensitive mail:** none ingested yet at that point.

**Verdict:** the index inherits envelope-at-rest, so disk theft of the `.rag.db` is covered by
US-SEC-01/02. The live retrieval risks are governance/classification problems — the **L0
classification correctness** is the highest-value thing to test, because a wrong call there turns
the search engine into a secret-disclosure channel.

---

## Summary matrix

| # | Scenario | Lockout | Lost | Leaked | Sensitive mail |
|---|----------|---------|------|--------|----------------|
| 01 | DB dump, no root | none | none | nothing usable | protected |
| 02 | Whole-disk theft (file tier) | none | none | **everything at rest** | exposed |
| 03 | Env-secret deploy / rotation | none | none | env only (not via our store) | protected |
| 04 | Op-root lost, restore from backup | temporary | cache only | none | preserved/re-fetched |
| 05 | No backup / lost passphrase | **permanent (program)** | **the program** | none | server-only survives |
| 06 | Departing admin / insider | none | none | what they pre-copied | pre-read exposed |
| 07 | Live-host compromise | none | none | **everything (live)** | exposed |
| 08 | RAG: cross-tenant / recallable / bootstrap | none | none | bounded (window) / governance-gated | governance-gated |

## What these stories tell the build

1. **Default to keychain/TPM/KMS, not the file tier**, on anything portable or production (US-SEC-02,
   07). The file tier is the floor, not the posture.
2. **Backup ergonomics are a security control**, not a nicety (US-SEC-05): first-backup-at-setup,
   scheduled snapshots, deliberate passphrase custody, visible staleness.
3. **Insider departure is a source-rotation runbook**, not just a key re-wrap (US-SEC-06).
4. **L0 classification correctness is the highest-leverage test** in the whole RAG/secret seam
   (US-SEC-08.2) — get it wrong and search leaks secrets.
5. **Never log plaintext** (US-SEC-07) — the redaction requirement is load-bearing.

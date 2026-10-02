# Domain 03 — Platform Extensibility & Security

**Status:** Draft · **Priority:** P0 for security (task group S), P2 for the rest · **Parallel-safe with:** 01, 02, 05, 06

This domain hardens and completes the three extensibility pillars the product is sold on:
**MCP servers, skills, and widget plugins**. The security tasks (group S) gate everything else —
do them before any untrusted third-party server, skill, or plugin is registered.

---

## Aggregated findings

| Severity | Finding | Evidence |
|----------|---------|----------|
| **CRITICAL (sec)** | MCP stdio servers run **arbitrary OS commands** — `manifest.command` is passed straight to `MCPServerStdio(command=...)` with no allowlist, path validation, or sandbox. A setup-agent-capable user can register `command="rm", args=["-rf","/"]`. | `setup_tools.py` (~2193-2230), `mcp_runtime.py:137` |
| **CRITICAL (sec)** | MCP-discovered `input_schema` is registered verbatim as tool parameters — no sanitization (e.g. `$ref` cycles can exhaust memory during schema traversal). | `setup_tools.py:2226` |
| High (sec) | Plugin session token is `{tenant_id}.{token_urlsafe(24)}`; `_tenant_id_from_token` derives tenant from the prefix — **not timing-safe**, enables tenant enumeration. | `plugin_api.py:149-151,373` |
| significant | MCP stdio servers spawn and tear down a **subprocess per tool call** — no pooling/session reuse; very expensive for node/python servers. | `setup_tools.py:2209-2211` |
| significant | Skills contain **no executable code** — `SkillDefinition.steps` is always `[]`; a skill is purely an instructions blob + tool-name globs. Third parties cannot ship logic. | `skill_import.py:269` |
| significant | Skill `triggers` parsed but never auto-materialized into rules; `resources` (refs/ files) collected but never loaded/injected at runtime. | `skill_import.py:268`, `import_skill_dir` |
| significant | "Widget plugins" as a concept **do not exist** — `plugin_api.py` is a sidebar **session** service (Outlook-add-in style), not a UI-widget extension surface. The frontend has no plugin slot. | `plugin_api.py`, `WorkspacePage.tsx` |
| significant | No REST CRUD for skills/MCP servers; managed only via setup-agent tools. | `api/app.py` |
| low | pydantic-ai `MCPServerStdio`/`MCPServerStreamableHTTP` deprecated (removed in v2); migrate to `MCPToolset`. | `mcp_runtime.py:23-31` |
| low | `activates` skill field stored via metadata workaround pending WS-T4/WS-T5. | `skill_import.py:307-312` |

---

## Current state & maturity

- **MCP: Partial** — functionally works end-to-end (build server, discover tools, invoke through
  the approval pipeline), but is **unsandboxed**, per-call subprocess, and on deprecated APIs.
- **Skills: Scaffold** — activation/instruction injection works; no code execution, no
  trigger→rule materialization, no resource loading.
- **Widget plugins: Absent** — the name exists, the surface does not.

---

## Key files

- `src/automailic/mcp_runtime.py` — MCP server construction + tool listing/calling
- `src/automailic/setup_tools.py` — MCP registration, executor, refresh
- `src/automailic/skill_import.py`, `src/automailic/builtin_skills.py` — skill parsing/registration
- `src/automailic/plugin_api.py` — plugin session service (and future widget surface)
- `src/automailic/custom_tools.py` — template/constant tools
- `src/automailic/tool_framework.py` — registry, validation, approval gate
- `src/automailic/api/app.py` — would host skill/MCP CRUD routes

---

## Tasks

### Task group S — Security (P0, do first)

#### T03.S1 — Sandbox & gate MCP stdio execution
**Spec:** Before launching a stdio MCP server: validate `command` against an allowlist (or require
an absolute path to an approved binary), reject shell metacharacters, and run under least-privilege
(separate process group, dropped env, optional working-dir confinement / container). Make stdio
registration require an explicit elevated approval (admin-mode gated). Document the threat model.
**Motivation:** Today this is arbitrary RCE behind a setup tool. Must be fenced before any
third-party MCP server is allowed.
**Key files:** `setup_tools.py`, `mcp_runtime.py`, `risk.py`.
**Success criteria:** Registering a stdio server with a non-allowlisted command or shell injection
is rejected with a clear error; an approved server still works; the elevated approval is enforced.
**Test plan:** `tests/test_mcp_runtime.py` — injection/allowlist rejection cases + happy path.
**Size:** M.

#### T03.S2 — Sanitize/bound MCP-discovered schemas
**Spec:** Validate discovered `input_schema` before registration: reject/limit `$ref` recursion,
cap depth/size, and fail closed on malformed schemas. Wrap registration in a guard that never lets
a malicious schema crash or hang the registry.
**Motivation:** A hostile or buggy server can DoS the schema traversal.
**Key files:** `setup_tools.py:2226`, `tool_framework.py` (validator), `tool_schema.py`.
**Success criteria:** A pathological schema (deep nesting, `$ref` cycle, oversized) is rejected
within bounded time/memory; valid schemas register unchanged.
**Test plan:** `tests/test_tool_schemas.py` / `tests/test_mcp_runtime.py` adversarial schemas.
**Size:** S.

#### T03.S3 — Timing-safe plugin token verification
**Spec:** Verify the full plugin session token with a constant-time compare against the stored hash;
do not branch on the tenant prefix before validating. Avoid leaking tenant validity via timing.
**Motivation:** Prevents tenant enumeration on the plugin auth surface.
**Key files:** `plugin_api.py:149-151,373`.
**Success criteria:** Verification path is constant-time w.r.t. tenant existence; existing plugin
auth tests pass; an enumeration test shows no timing/branch signal.
**Test plan:** unit test asserting verification doesn't short-circuit on unknown tenant.
**Size:** S.

### Task group E — Secret encryption at rest & recovery (P0)

Closes the largest open security gap: **every secret is plaintext in `config_entries` today**
(mail creds, LLM/embedding keys, MCP env, in-flight secure-input bundles). Design:
`docs/secret-security.md`; attack-vector analysis: `tasks/user-stories/secret-security-attack-vectors.md`
(US-SEC-01..08). Two separated mechanisms — *confidentiality* (envelope-at-rest) and *durability*
(portable backup) — with two independent roots and no chicken-and-egg.

#### T03.E1 — Vault + envelope at rest + env-first resolution (P1)
**Spec:** Add a `SecretVault` (the only holder of plaintext) + per-tenant DEK (AES-256-GCM, AAD =
`tenant_id‖ref`) encrypting secret-classified config values, stored as an envelope marker in
`config_entries` (no schema migration). Wrap the DEK under a file-tier `KeyProvider` (auto-mint
`0600` root in the data dir, auto-unlock on restart; DEK minted lazily on first persisted secret).
Resolve secrets **env → in-memory pending → Vault** with the `AUTOMAILIC_SECRET__*` mapping + the
canonical aliases. Migrate existing plaintext in place on first unlock. Encrypt at the persistence
boundary (keyed by `is_secret_key`) so every writer is covered. Never log plaintext (redaction).
**Motivation:** A leaked DB/backup is total credential + sensitive-mail disclosure today
(US-SEC-01). Launch-and-go is preserved (`docs/secret-security.md` §8).
**Key files:** new `security/vault.py`, `security/keyprovider.py`; `persistence/sqlite.py` +
`persistence/postgres_async.py` (envelope at the config boundary); `bootstrap.py` (resolver order);
`setup_tools.py` (classification of secret refs).
**Success criteria:** stored secrets are ciphertext at rest; a DB dump without the root yields
nothing usable; AAD rejects cross-tenant blobs; env var overrides the DB and is never persisted;
pre-existing plaintext migrates transparently; full suite green incl. the LLM/embedding bootstrap
flows.
**Test plan:** new `tests/test_secret_vault.py` (round-trip, AAD cross-tenant rejection,
classification, env precedence, plaintext migration, resolver order); existing
`test_embedding_bootstrap.py` / setup tests stay green.
**Size:** L.

#### T03.E2 — KeyProvider tiers (P2)
**Spec:** Beyond the file tier — an **env-injected master key** (`AUTOMAILIC_MASTER_KEY`, base64
32-byte root from the orchestrator/KMS, off the data volume) and an **opt-in OS keychain** tier
(`AUTOMAILIC_KEY_PROVIDER=keychain` via the optional `keyring` dep: macOS Keychain / Windows
Credential Locker / Linux libsecret), resolved ahead of the `0600` file floor and in-memory.
**Motivation:** Whole-disk theft defeats the file tier (US-SEC-02) — an env/KMS-injected or
keychain root binds the operational root off the data volume so a DB/disk copy alone can't unwrap.
**Key files:** `security/keyprovider.py` (`EnvKeyProvider`, `KeychainKeyProvider`,
`resolve_key_provider`), `bootstrap.py` (`_build_key_provider` delegates to the resolver).
**Success criteria:** an env master key decrypts while a DB dump without it cannot; keychain opt-in
mints/reuses a root and falls back to the file floor when no backend is present; resolver precedence
env → keychain → file → memory.
**Test plan:** `tests/test_key_provider.py` (env precedence + DB-dump-can't-decrypt, keychain
mint/reuse against a fake backend, opt-in fallback).
**Size:** M.
**Note — bootstrap quarantine/promotion descoped:** T03.E1's encrypt-on-write means secrets are
enveloped from the first write under the auto-unlocking root, so there is **no plaintext-at-rest
window** to quarantine. The in-memory-pending / healthcheck-promotion / scrub machinery is only
meaningful under an *operator-unlock* posture (root not auto-available); deferred until/unless that
posture is added. KMS/TPM beyond env-injection also deferred (env covers the KMS-root case today).

#### T03.E3 — Portable program backup & restore (P3)
**Spec:** Versioned, manifested export of the **program** (rules, skills, prompt templates,
automation/branding config, **agent memory `kind=memory` extracted from the index**, agent-turn
history) + **ingested content**, **secrets stripped**, encrypted under a user **recovery
passphrase** (Scrypt). Restore on fresh infra → import → re-provision secrets → `rag.reindex`.
**Backup ergonomics are the security control** (US-SEC-05): first-backup recommended at
setup-complete (nag, not gate — `docs/secret-security.md` §8), scheduled snapshots, deliberate
"store this offline" passphrase custody, visible "last backup" staleness.
**Motivation:** The only permanent lockout is a lost program with no backup (US-SEC-05); this is
the durability half of the model.
**Key files:** new `security/backup.py`; `rag/` (memory extraction); admin/CLI surface.
**Success criteria:** export→wipe→restore reconstructs the program + content (minus secrets);
wrong passphrase fails closed; `kind=memory` survives; `kind=mail` is rebuilt by reindex.
**Size:** L.
**Built so far (program tier + auto-snapshot):** `security/backup.py` — `BackupService` serializes
the program (rules table + non-secret config prefixes `skill.definition.`/`prompt.template.`/
`automation.`/`branding.`; secrets excluded by construction), `export_program`/`import_program`
(passphrase, Scrypt+AES-GCM portable container, fails closed on wrong passphrase), and a local
operational-root-encrypted `write_snapshot`/`read_snapshot` to `<data dir>/backups/`.
`RateLimitedSnapshotter` (coalescing trailing debounce) is wired to `RulesEngine` structural changes
via `set_change_hook` — "backup the rules engine rate-limited after every change." Tests:
`test_backup.py` (8). **Remaining for E3:** ingested-content in the full export (conversations /
messages / events) + `kind=memory` extraction (memory layer has no writers yet) + the
download/export/restore **API endpoints** ("download/save a backup") + nag ergonomics. Splitting the
content+endpoints into a follow-on commit.

#### T03.E5 — Agentic file import + file ingestion UX (P3.5)
**Spec:** Close the backup loop with **import**, and make file ingestion a first-class agentic
interaction. Mirror the **secure-input pattern** (a tool opens a *request* → a widget renders in the
timeline → the user fulfils it → the agent is woken with the result):

- **Backend — file-drop request mechanism (sibling to secure-input):** a `FileDropRequestRecord`
  (stored `file_drop.request.<id>`) + `FILE_DROP_REQUESTED` event (widget renders) + a fulfilment
  path that appends `FILE_DROP_FULFILLED` with `dispatch_wake=True` so the agent resumes and sees
  the import result. Agent tools `backup.import` (opens the request → returns "awaiting upload") and
  `backup.export` (returns a download handle). Endpoints: `POST /api/backups/import`
  (base64-in-JSON, matching the existing attachment convention — request_id + passphrase + bytes →
  `BackupService.import_*` → fulfil + wake) and `GET /api/backups/export` (download). Also extend
  `BackupService` with the **full export/import** (program + ingested content) so the export is a
  real migration artifact.
- **Frontend — the tool-call file-drop widget:** the `FILE_DROP_REQUESTED` event renders a drop
  zone in the timeline (drag/drop + browse-button + paste); on drop it base64-uploads to
  `/api/backups/import` and the agent continues. Flow: *user requests an import → agent calls
  `backup.import` → drop widget appears → user drops file → import runs → agent sees result →
  conversation continues.*
- **Frontend — general file-into-message ingestion:** paste, drag/drop, and a browse button on the
  agent message composer, so files can be attached to any agentic message (not only the import
  widget). Reuse the base64 upload path.

**Motivation:** import completes the durability story (US-SEC-04 restore); the file-drop widget +
composer ingestion are the agent's hands for any file-bearing task, not just backups.
**Key files:** `security/backup.py` (full export/import), new `backup_tools.py`, `events.py`
(file-drop event types), `api/app.py` (import/export endpoints), `frontend/src/timeline/` (widget),
`frontend/src/components/` (composer drop/paste/browse).
**Success criteria:** agent `backup.import` opens a drop widget; a dropped export restores the
program (and content) and wakes the agent with the result; export downloads and re-imports cleanly;
files paste/drag/drop/browse into a message.
**Slices:** (1) backend file-drop mechanism + import/export tools + endpoints + full content
export/import; (2) frontend drop widget; (3) composer paste/drag-drop/browse.
**Size:** L (frontend-heavy).

#### T03.E4 — Rotation tooling (P4)
**Spec:** `rotate_kek` (re-wrap DEK under a fresh root — O(1), for a departed admin who had host
access) and `rotate_dek` (re-encrypt the corpus once — O(n), for suspected exposure), with
`key_id` versioning so readers tell old from new mid-migration. Document the **insider-departure
runbook**: rotation protects *forward*; secrets/mail already exfiltrated must be rotated **at the
source** (US-SEC-06).
**Motivation:** Forward revocation must be cheap and the residual must be stated honestly.
**Key files:** `security/vault.py`, `security/keyprovider.py`, admin/CLI surface.
**Success criteria:** re-wrap makes an old root copy inert; DEK rotation re-encrypts all secrets and
retires the old key; both leave the running system functional.
**Size:** M.

### Task group M — MCP completeness

#### T03.M1 — MCP connection pooling / session reuse
**Spec:** Keep stdio/HTTP MCP sessions warm across tool calls (pool keyed by server id with idle
eviction) instead of spawning a subprocess per invocation.
**Motivation:** Per-call subprocess spawn is a major latency/cost sink.
**Key files:** `setup_tools.py:2193-2211`, `mcp_runtime.py`.
**Success criteria:** N sequential calls to one stdio server spawn the process once; idle servers
are reaped; no leaked processes on shutdown.
**Test plan:** `tests/test_mcp_runtime.py` — assert single spawn across repeated calls.
**Size:** M.

#### T03.M2 — Migrate to pydantic-ai `MCPToolset`
**Spec:** Replace deprecated `MCPServerStdio`/`MCPServerStreamableHTTP` usage with the supported
`MCPToolset` API; keep behavior identical.
**Motivation:** Forward-compat; the current API is removed in pydantic-ai v2.
**Key files:** `mcp_runtime.py:23-31`.
**Success criteria:** No deprecation warnings; all MCP tests green.
**Size:** S.

### Task group K — Skills

#### T03.K1 — Materialize skill `triggers` into rules
**Spec:** When a skill declares `triggers`, synthesize (or offer to synthesize) the corresponding
activation rule(s) so a skill self-activates on matching mail, instead of relying on a separate
manual `skills.synthesize` step.
**Motivation:** Skills are inert until a human wires a rule; closes the authoring loop.
**Key files:** `skill_import.py`, `rules.py`, `setup_tools.py`.
**Success criteria:** Importing a skill with triggers produces working activation rules; a matching
message activates the skill's tools without manual rule authoring.
**Test plan:** `tests/test_skill_import.py` + a rules integration test.
**Size:** M.

#### T03.K2 — Load skill `resources` (refs/) at runtime
**Spec:** Load the files collected into `parsed.resources` and make them available to the model when
the skill is active (e.g. injected/attached or fetchable via a tool), per the skill-authoring design.
**Motivation:** Resources are parsed but never used; skills can't ship reference material.
**Key files:** `skill_import.py`, `prompt_assembly.py`.
**Success criteria:** An active skill's referenced resource content is reachable by the model.
**Test plan:** `tests/test_skill_import.py` extension.
**Size:** M.

#### T03.K3 — Skill & MCP REST CRUD
**Spec:** Add `GET/POST/DELETE /api/skills` and `GET/POST/DELETE /api/mcp/servers` so operators (and
Domain 07 UI) can manage these without the setup agent.
**Motivation:** No external management surface today.
**Key files:** `api/app.py`, `setup_tools.py` (reuse service logic).
**Success criteria:** Full CRUD round-trips with auth; mirrors the setup-tool behavior.
**Test plan:** `tests/test_api_app.py`.
**Size:** M.

#### T03.K4 — (Design spike) Skill code execution model
**Spec:** Decide and document whether skills get an execution mechanism (e.g. skills *are* MCP
servers / bundled tools) vs staying prompt-only. Output: a short ADR; implement only if chosen.
**Motivation:** `steps` is always `[]`; product needs a clear stance on executable skills vs the
"integrate-don't-reimplement" scope boundary.
**Key files:** ADR in `docs/`, `skill_import.py`.
**Success criteria:** A decision doc others can build against.
**Size:** S (spike). *(Release 3.)*

### Task group W — Widget plugins

#### T03.W1 — (Design spike) Widget plugin surface
**Spec:** Specify how third-party UI widgets register and render (sandboxed iframe slot in the
timeline/thread, a manifest, a message channel to the backend, capability scoping). Reconcile the
"widget plugin" name with the existing `plugin_api.py` sidebar-session service. Output: a design
doc + a minimal proof-of-concept slot in the frontend.
**Motivation:** A headline capability that currently has no implementation.
**Key files:** new `docs/widget-plugins.md`, `plugin_api.py`, `frontend/`.
**Success criteria:** A documented contract + a hello-world widget rendering in a sandboxed slot.
**Size:** L. *(Release 3; coordinate heavily with Domain 07.)*

---

## Cross-domain coordination

- **Domain 07 (Frontend):** T03.K3 (CRUD) and T03.W1 (widget slot) need UI; freeze the CRUD
  contract before 07 builds management screens.
- **Domain 05 (Mail features):** new domain tools may be surfaced via MCP — keep the registration
  path consistent.
- **Domain 08 (Docs):** `tooling-skills-mcp-architecture.md` is partly stale (claims "MCP
  non-functional"); update after group S/M land.
- **Scope boundary memo:** respect the project's "integrate, don't reimplement vertical tools"
  rule (see project memory) when deciding T03.K4 / what skills may execute.

---

## Swarm fan-out plan

Run as **one chat, three agents** (low overlap across groups):
- **Agent A (security):** T03.S1, T03.S2, T03.S3 — highest priority, ship first.
- **Agent B (MCP runtime):** T03.M1, T03.M2 — `mcp_runtime.py`/`setup_tools.py` MCP path.
- **Agent C (skills + CRUD):** T03.K1, T03.K2, T03.K3 — skills + REST.

Design spikes T03.K4 / T03.W1 are separate, later, and pair with Domain 07. Agents A and B both
touch `setup_tools.py`/`mcp_runtime.py` — **worktree isolation**, integrate A (security) first.

**Verification:** `PYTHONPATH=src python -m pytest tests/test_mcp_runtime.py tests/test_skill_import.py tests/test_tool_schemas.py tests/test_api_app.py`.

---

## Checklist

- [x] T03.S1 Sandbox/gate MCP stdio
- [x] T03.S2 Sanitize MCP schemas
- [x] T03.S3 Timing-safe plugin token
- [x] T03.E1 Vault + envelope at rest + env-first resolution (P1) — `security/` package (`vault.py`, `keyprovider.py`, `classification.py`, `encrypting_persistence.py`); per-tenant DEK (AES-256-GCM, AAD=tenant‖ref) wrapped by a `0600` file root, enveloped transparently at the persistence boundary; env-first resolution (`AUTOMAILIC_SECRET__*` + canonical aliases); idempotent `build_encrypting_persistence` wraps before the async layer; lazy DEK + plaintext migration at `bootstrap_tenant`. Tests: `test_secret_vault.py` (10). Full suite green (1100 passed; only the pre-existing `test_create_and_delete_folder_tools` fails, unrelated). `*.key`/`*.db` gitignored.
- [x] T03.E2 KeyProvider tiers (P2) — env-injected master key (`AUTOMAILIC_MASTER_KEY`) + opt-in OS keychain (`AUTOMAILIC_KEY_PROVIDER=keychain`, optional `keyring`) + `resolve_key_provider` (env → keychain → file → memory); `bootstrap._build_key_provider` delegates. Bootstrap quarantine/promotion **descoped** (E1 encrypt-on-write leaves no plaintext window under auto-unlock — only relevant for an operator-unlock posture). Tests: `test_key_provider.py` (6). Suite green (1105 passed; same pre-existing folder-test failure).
- [~] T03.E3 Portable program backup & restore (P3) — **program tier + rate-limited auto-snapshot built** (`security/backup.py`: `BackupService` program export/import under a passphrase + operational-root-encrypted local snapshot to `<data dir>/backups/`; `RateLimitedSnapshotter` wired to `RulesEngine` changes). Tests: `test_backup.py` (8). Remaining: full-export ingested content + `kind=memory` + download/restore API endpoints + nag ergonomics (follow-on commit).
- [x] T03.E5 Agentic file import + file ingestion UX (P3.5) — slices 1+2+3 built (backend pytested; frontend typecheck+build). **slice 1 (backend):** full export/import (`BackupService.build_full`/`restore_full` + `export_archive`/`import_archive` kind-dispatch over program|full), file-drop mechanism (`backup_tools.py`: `FileDropRequest`, `BackupCoordinator.open_import_request`/`fulfil_import` mirroring secure-input; `FILE_DROP_REQUESTED`/`FILE_DROP_FULFILLED` events + wake gating; `backup.import` agent tool), endpoints (`POST /api/backups/import` + `/export`, `GET /api/backups/requests`). Tests: `test_backup_import.py` (8). **Slice 2 (frontend drop widget) built:** `FileDropWidget.tsx` (drag/drop + browse + paste + passphrase → base64 `POST /api/backups/import`); `file_drop` TimelineItem + `buildTimeline` folds `config.file_drop_requested`/`_fulfilled` into one updating widget; rendered in `ConversationTimeline`. Typechecks + `vite build` clean (served bundle rebuilt). **Slice 3 (general file ingestion) built:** owner policy — *images → multimodal input item + VFS; other files → VFS + an upload reference in the message, readable by tools.* Backend: `POST /api/conversations/{id}/files` writes to `/workspace/uploads/` (`vfs.write`); `UserChatPayload` gains `file_refs` + `content_parts`; `chat_attachments.build_user_chat_content` resolves refs (image→`ContentPart(type=image, data-url)`, other→reference line); the chat endpoint builds them; the assembler projects `content_parts` as a multimodal user turn. Frontend: `conversationActions` (`uploadFile` + `chat` fileRefs), `useChatComposer` (attachments/attachFiles/removeAttachment/uploading), `ChatComposer` (drag/drop + paste + browse + chips), WorkspacePage wiring. Tests: `test_chat_attachments.py` (4). Typecheck + build clean. **E5 complete (pending owner visual verification of the UI).**
- [x] T03.E4 Rotation tooling (P4) — `KeyProvider.rotate()` (File/InMemory/Keychain self-rotate; Env raises `KeyProviderRotationError`); `SecretVault.rotate_kek` (re-wrap every tenant DEK under a fresh root — old key file inert, secrets untouched) + `rotate_dek` (re-encrypt a tenant's secrets under a fresh DEK, generation-bumped); admin-gated tools `security.rotate_dek`/`security.rotate_kek` (`security_tools.py`) + ops helpers `bootstrap.rotate_operational_root`/`rotate_tenant_dek`; insider-departure runbook in `docs/secret-security.md` §9. Tests: `test_rotation.py` (6). Suite green (1131). *Remaining: redaction hardening.*
- [x] T03.M1 MCP connection pooling
- [x] T03.M2 MCPToolset migration
- [x] T03.K1 Skill triggers → rules
- [x] T03.K2 Load skill resources
- [x] T03.K3 Skill & MCP REST CRUD
- [x] T03.K4 (Spike) skill code execution — **Decision: skills stay prompt-only.** ADR at `docs/adr/0001-skill-execution-model.md`: `steps` deprecated (always `[]`); execution belongs to tools (built-in / MCP / generated), never skills; a skill orchestrates via `activates`, tools execute behind the gateway. No implementation change needed.
- [x] T03.W1 (Spike) widget plugin surface — design doc `docs/widget-plugins.md` (manifest, capability scoping, sandboxed-iframe + postMessage contract; reconciled "widget plugin" vs the host-side `plugin_api.py`); working PoC in `frontend/src/widgets/` (`contract.ts`, `WidgetSlot.tsx`, `helloWidget.ts`, dev harness at `widget-dev.html`) — hello-world widget renders in a sandboxed slot, completes the init→call→response handshake, and `tool:invoke` is correctly denied when ungranted (verified live, no console errors).

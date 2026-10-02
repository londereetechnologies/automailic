# Domain 08 — Docs & DevEx — Implementation Plan

**Owner:** Claude (solo, this chat continues on spin-up) · **Source roadmap:** `tasks/roadmap/08-docs-and-devex.md`
**Grounded against code at:** branch `domain-07-frontend` (verify `git log` / re-grep on spin-up — start work *after merge to `main`).
**Mode:** Docs-only edits (+ one new `Dockerfile`/`CONTRIBUTING.md` for T08.8). No source-code changes. Fully parallel-safe with every other domain.

> **Read this first on spin-up.** This plan was written after a live recon of the code, so the
> per-task "Confirmed discrepancies" sections are real (verified file:line). The codebase moves —
> before editing each doc, re-grep the cited source file to confirm the discrepancy still holds and
> catch anything that changed since this plan was written. The event catalog in particular has grown
> well past what the roadmap text describes.

---

## 0. Recon findings (do not re-derive — but re-verify before editing)

**Docs live in `docs/`** (flat). Relevant files:
`event-schema.md`, `email-client-integration.md`, `peristence.md` (typo), `agentic-search.md`,
`rules-engine.md`, `email-server-integration.md`, `tooling-skills-mcp-architecture.md`,
`conversation-lifecycle.md`, `setup-ux.md`, `deployment-sketch.md`, `media-tooling.md`,
`agentic-execution.md`, `registering-functionality.md`.

**Phase trackers moved.** The roadmap says `tasks/phase1-9/*`; they now live at
`tasks/completed/phase1` … `tasks/completed/phase9`. All still **0/N checked** (e.g. phase1 0/196,
phase4 0/314 — ~1,937 boxes total). The physical move into `completed/` is itself a status signal.
This reshapes **T08.7** (see below).

**Canonical status tracker:** `tasks/implementation-plan.md` (R1–R19 with test refs) — the model to
emulate; keep it the single source of truth.

**DevEx gaps:** **no `Dockerfile`, no `CONTRIBUTING.md`**; `README.md` and `src/automailic/cli.py` exist.

**Source-of-truth files for reconciliation:**
- Events: `src/automailic/events.py` (EventType enum L18–76; payload classes L86+)
- Plugin API: `src/automailic/api/app.py` (plugin routes at L1320–1343, L3603–3834)
- Persistence: `src/automailic/persistence/base.py` (`PersistenceDriver` Protocol L167+)
- Rules: `src/automailic/rules.py` (`RuleMatchConditions` L343, `RuleEffects` L377)
- Email driver: `src/automailic/email.py` (`EmailDriver` Protocol L257+)

---

## 1. Sequencing & coordination

All Domain 08 work is doc-only and parallel-safe. The only ordering rule from the roadmap: a doc that
describes a **contract another domain is actively changing** must land *after* that domain freezes it.
At plan-writing time Domains 01–06, 10 are complete and 07 is the active branch. So:

- **T08.2** (plugin/API surface) touches routes that Domain 02/07 added — land it against `app.py` as
  merged to `main`, after 07 merges. ✅ Safe once you're spun up post-merge.
- **T08.1** (event schema) — event types are added by 02/04, both complete. Safe.
- **T08.5 / T08.6** (rules, driver) — Domains 04/05 complete. Safe.
- Everything else (status headers, persistence rename, phase tracker, devex) — anytime.

**Suggested order of execution (solo):**
1. T08.3 (persistence rename) — quick, unblocks nothing but removes a broken-link/typo footgun.
2. T08.4 (status headers) — fast, mechanical, high signal-to-noise.
3. T08.1 (event schema) — the highest-risk-if-wrong doc.
4. T08.2 (plugin API surface).
5. T08.6 (driver/MCP/lifecycle reconcile).
6. T08.5 (rules-engine reconcile) — largest reconciliation.
7. T08.7 (phase-tracker truth pass) — decision + execution.
8. T08.8 (Dockerfile + CONTRIBUTING) — optional/Release 3; do last.

After each task: check its box in `tasks/roadmap/08-docs-and-devex.md` **and** reflect the doc-truth
status in `tasks/implementation-plan.md` if appropriate. Commit per-task or in small batches.

---

## 2. Tasks

### T08.1 — Fix `event-schema.md` to match `events.py`  · size M
**Confirmed discrepancies (code is right, doc is wrong):**
| Doc says | Code actually has (events.py) |
|---|---|
| `token_usage: dict` (L277) | `AgentResponsePayload.token_usage: int \| None` (L236) |
| `tokens_used: dict` (L426) | `AgentRunCompletedPayload.tokens_used: int` (L341) |
| `tokens_so_far: dict` (L454) | `AgentCheckpointPayload.tokens_so_far: int \| None` (L366) |
| `effects_applied: dict` (L493) | `RuleFiredPayload.effects_applied: list[str]` (L387) |
| `EmailReceivedPayload` has `has_attachments`/`attachment_count`/`content_type`/`size_bytes` | only `attachments: list[str]` (+ flags/labels/references/in_reply_to/from_name) (L90–103) |
| `AgentReasoningPayload.plan: list[str]` (L466) | `plan: str \| None` (L372) |
| `reply_to_message_id` (L175) | `EmailDraftCreatedPayload.reply_to` (L133) |

**Also (bigger than roadmap states):** the EventType enum now has ~60 members (events.py L18–76). The
doc catalogs only a few. Don't hand-author all 60 — instead:
- Fix the wrong shapes above field-for-field.
- Add the previously-flagged missing four: `EMAIL_LABELED` (`email.labeled`), `EMAIL_UNSUBSCRIBED`
  (`email.unsubscribed`), `CONVERSATION_VIEWED` (`system.conversation_viewed`),
  `AUTOMATION_START_REQUESTED` (`automation.start_requested`).
- Do a full enum sweep: list every `EventType` member with its string value and one-line purpose, and
  for each documented payload, diff fields against the dataclass. Add a coverage table so future drift
  is visible. Newer types to confirm/add: the `EMAIL_FLAGGED/MOVED/ARCHIVED/DELETED` family,
  `AGENT_RESPONSE_DELTA`, `AGENT_RUN_CANCELLED`, `RULE_DRY_RUN/CREATED/UPDATED/DELETED`,
  `SECURE_INPUT_*`, `TOOL_REGISTERED/UNREGISTERED/ENABLED/DISABLED`, `MAILBOX_CONNECTED`.
- Add header note: `Verified against src/automailic/events.py at commit <SHA>` (fill SHA at edit time).

**Success:** every documented payload matches its Pydantic class field-for-field; enum fully catalogued.

---

### T08.2 — Fix `email-client-integration.md` API surface · size S
**Ghost routes to remove or mark PLANNED** (`docs/email-client-integration.md` L211–218):
- `WS /api/plugin/conversations/{id}/stream` — **does not exist**. Real-time uses the SSE conversation
  stream; cross-link to the actual mechanism (see `event-schema.md` / `app.py` events route).
- `GET /api/plugin/conversations/{id}/drafts` — **does not exist**.
- `GET /api/plugin/status` — **does not exist**.

**Real plugin routes (app.py — document these):**
`GET /api/plugin/info` (L1320), `GET /api/plugin/auth/start` (L1324), `POST /api/plugin/session`
(L1339), `GET /api/plugin/session/validate` (L1343), `GET /api/plugin/context` (L3603),
`POST /api/plugin/context/create` (L3621), `GET /api/plugin/badge` (L3630),
`GET /api/plugin/recent` (L3638), `GET /api/plugin/conversations/{id}` (L3648),
`GET /api/plugin/conversations/{id}/events` (L3658), `POST .../chat` (L3676),
`POST .../start` (L3699), `POST .../view` (L3717), `POST .../approve` (L3734),
`POST .../deny` (L3775), `POST /api/plugin/quick-action` (L3834).
**Success:** every listed route exists in `app.py` or is clearly tagged PLANNED.

---

### T08.3 — Rename & fix `peristence.md` → `persistence.md` · size S
- `git mv docs/peristence.md docs/persistence.md`. Grep the repo for inbound links to the old name
  (`rg -n 'peristence' docs/ tasks/ README.md`) and fix them; only add a redirect stub if an external
  link can't be updated.
- **Replace the namespaced pseudo-API** (`tenants.get/list/upsert`, `config.get/set/delete/listKeys`,
  `messages.listByConversation`, `conversations.get`, `policies.*`) with the **flat `PersistenceDriver`
  Protocol** from `persistence/base.py` L167+: e.g. `upsert_tenant`, `get_tenant`, `list_tenants`,
  `delete_tenant`, `upsert_user`/`get_user`/`list_users`/`delete_user`,
  `upsert_mailbox`/`get_mailbox`/`list_mailboxes`/`delete_mailbox`,
  `get_config`/`set_config`/`delete_config` **with `scope_type: str = "tenant"`, `scope_id: str | None`**
  (L196–221), `transaction()`, `close()`.
- **Remove `policies.*`** — no such interface exists.
- **Fix the lock signature:** doc uses `conversationId`; code uses `key`. Document `scope_type`/`scope_id`.
- Note the exception hierarchy (`PersistenceError` → `NotFound`/`Conflict`/`LockContention`/`Timeout`/
  `InvalidState`, base.py L142–162) since callers catch these.
**Success:** filename fixed; documented methods/signatures match `persistence/base.py`.

---

### T08.4 — Status headers on aspirational/design docs · size S
Add a top-of-file banner to each unbuilt-feature doc. Suggested format:

```
> **Status: PLANNED / DESIGN — not yet implemented (as of <date>).**
> This document describes intended/aspirational behavior, not shipped functionality.
```

Apply to: `agentic-search.md` (feature unbuilt — confirm vs `rag/` & search; note agentic *search bar*
shipped but RAG/Domain-09 is not, so scope the banner precisely), `setup-ux.md` (`npx automailic init`,
`brew install`), `deployment-sketch.md` (Dockerfile — soon real via T08.8; word the banner so it isn't
contradicted once T08.8 lands), `media-tooling.md` (`render_to_image`), `agentic-execution.md`
(local-model / multi-tier routing sections), and the CLI sections of `registering-functionality.md`
(`automailic tools install/import`). **Don't delete designs** — just stop them reading as shipped docs.
**Success:** each unbuilt-feature doc states its status up top.

---

### T08.5 — Reconcile `rules-engine.md` with `rules.py` · size M (largest reconcile)
- **Remove ghost agent tools:** `rules.generate`, `rules.explain`, `rules.bulk_create` — none exist in
  `rules.py`. Document the rule tools that *do* exist (grep `app.py`/tool registry for `rules.*` /
  `rule_*` to get the live set before writing).
- **Complete the condition table** from `RuleMatchConditions` (rules.py L343–369). Include the
  conditions the roadmap flagged as missing: `route`, `tag`/`missing_tag`, `skill_active`,
  `tool_has_side_effects` (L363), plus the full live field set (read the class, don't trust this list).
- **Complete the effects table** from `RuleEffects` (rules.py L377+). Reflect the **two-plane split**
  that now exists: `INBOX_PLANE_EFFECTS` (deterministic; L483) vs orchestration-plane (run-shaping/LLM;
  `orchestration_plane_effects_present` L498). Document `restrict_to_inbox_plane` semantics and that
  USER-scope (personal) rules may carry inbox-plane effects only (L537–544) — this is real, enforced
  behavior worth documenting. Include `assign_model`, `tool_argument_defaults`, budgets,
  `signature_policy`, `set_label`/`route`, `tag`, dead-letter/dry_run.
- Reflect Domain-04 post-fix behavior: `custom` condition works, dead-letter effects fire, dry_run is
  enforced, budget min-clamp respected.
**Success:** condition/effect tables match the implemented set; no ghost tools.

---

### T08.6 — Reconcile driver-interface + MCP + lifecycle docs · size S
- **`email-server-integration.md`:** doc uses namespaced `messages.getByClientId` (L48) and
  `drafts.save/update/delete/send` (L87–90). The real protocol (`email.py` `EmailDriver` L257+) is
  **flat**: `create_draft`, `update_draft`, `delete_draft`, `send_draft`, `send_reply`, `create_reply`,
  `create_forward`, `send_message`, `get_message`, `list_messages`, `search_messages`,
  `list_thread_candidates`, etc. Rewrite the method tables to the flat protocol names/signatures.
  - Note for accuracy: most protocol methods are sync (`def`), with `create_reply`/`create_forward`
    recently added (see git `f7295e6`); the project is mid-migration toward async drivers
    (see memory `[[async-drivers-preference]]`). Document the protocol **as it is in code at edit time** —
    re-read `email.py` to get the exact `async def` vs `def` per method; don't assert async if the
    Protocol still says sync.
- **`tooling-skills-mcp-architecture.md`:** remove/replace the "MCP is non-functional" claim — MCP
  works (`mcp_runtime.py`). Set a clear, accurate status header. (Sandboxing caveat from Domain 03 may
  apply — state the real security posture, don't overclaim.)
- **`conversation-lifecycle.md`:** `conversation_type` is documented as a top-level field but is stored
  in `metadata`. Fix the field location.
**Success:** documented methods/claims match `email.py` / `mcp_runtime.py` / the storage model.

---

### T08.7 — Phase-tracker truth pass · size M (decision + execution)
**Updated reality:** the phase files already moved to `tasks/completed/phase1-9/` (still 0/N checked,
~1,937 boxes). Checking ~1,937 boxes by hand is low-value busywork and instantly re-drifts.
**Recommended resolution (confirm with owner before executing — this is the one judgment call):**
1. Declare `tasks/implementation-plan.md` + `tasks/roadmap/` the **single source of truth** for status.
2. Add a short `tasks/completed/README.md` (or a banner atop each phase file) stating: *"Superseded —
   these phase trackers are historical planning artifacts; phases 1–9 shipped. Authoritative status
   lives in `tasks/implementation-plan.md` and `tasks/roadmap/`. Checkboxes here are intentionally
   left as-authored and are not maintained."*
3. Do **not** mass-check boxes. Optionally spot-check a few headline items with their implementing
   module/test as examples of where to look, then point at implementation-plan.md.
**Alternative** (if owner wants live checkboxes): script a pass that checks items whose implementing
module/test can be cited — but flag this as high-effort/low-durability.
**Success:** a reader can trust status; exactly one canonical status source; no doc claims "day zero."

---

### T08.8 — DevEx quick wins · size M · *optional / Release 3*
- **`Dockerfile`** (none exists): multi-stage — (a) build the frontend (`frontend/` → Vite → emits to
  `src/automailic/web/static/ui/`), (b) Python runtime image installing the package, running the API
  (uvicorn/the app entrypoint — confirm from `cli.py`/`api/app.py`). Match `deployment-sketch.md` intent;
  then update that doc's status banner from T08.4 to "implemented" for the Dockerfile portion.
- **`CONTRIBUTING.md`** (none exists): codify the tribal knowledge —
  `PYTHONPATH=src python -m pytest` to test (see memory `[[dev-workflow]]`), frontend build steps
  (`cd frontend && npm install && npm run build`), branch/commit conventions, where the served UI
  bundle lands. Keep it tight and accurate.
- **`cli.py` gaps:** grep docs for referenced CLI commands that don't exist in `cli.py`; either implement
  trivially or mark PLANNED in the doc (no scope creep — docs domain).
- **README:** add a build/run/test quickstart if missing.
**Verification:** `docker build .` succeeds; a clean-clone walkthrough of the dev-setup steps works with
no tribal knowledge.
**Success:** a new dev can build/run/test from the docs alone.

---

## 3. Verification & close-out

- **Per task:** re-grep the cited source file to confirm zero remaining discrepancies; doc reads true.
- **T08.8 only:** `docker build .` + clean-clone dev-setup dry run.
- **Tracking:** check the box in `tasks/roadmap/08-docs-and-devex.md`; keep
  `tasks/implementation-plan.md` authoritative.
- **Commits:** docs-only, small batches (e.g. one commit per task or per related cluster). Branch off
  `main` (e.g. `domain-08-docs`). Co-author trailer per repo convention.
- **No source edits** except the new `Dockerfile`/`CONTRIBUTING.md`/optional `cli.py` stubs in T08.8.

## 4. Optional swarm split (if parallelizing)
Per roadmap, two disjoint doc sets, fully parallel:
- **Agent A (contract truth):** T08.1, T08.2, T08.3, T08.6.
- **Agent B (status/tracker/devex):** T08.4, T08.5, T08.7, T08.8.
No file collisions. Solo execution in the order in §1 is fine too.

# Domain 08 — Docs & Developer Experience

**Status:** Draft · **Priority:** P2 (continuous) · **Parallel-safe with:** all

The docs actively mislead in several places — wrong event-schema shapes that would break a
deserializer, API routes that don't exist, design specs with no DRAFT marker, and ~1,100 unchecked
phase checkboxes for work that shipped. This domain keeps the docs honest. It runs **continuously**:
land a slice with each release so docs track the code instead of drifting from it.

> This domain mostly edits `docs/` and `tasks/` and is safe to run alongside everything. The one
> rule: doc fixes that describe a contract another domain is actively changing should land **after**
> that domain freezes the contract.

---

## Aggregated findings

| Severity | Finding | Evidence |
|----------|---------|----------|
| STALE-MISLEADING | `event-schema.md` payload **shapes are wrong**: `token_usage`/`tokens_used`/`tokens_so_far` doc'd as `dict`, code uses `int`; `effects_applied` doc `dict` vs code `list[str]`; `EmailReceivedPayload` doc fields (`has_attachments`, `attachment_count`, `content_type`, `size_bytes`) don't exist (code: `attachments: list[str]`); `AgentReasoningPayload.plan` doc `list[str]` vs code `str`; `reply_to_message_id` vs code `reply_to`. Plus 4 event types in code missing from the catalog (`EMAIL_LABELED`, `EMAIL_UNSUBSCRIBED`, `CONVERSATION_VIEWED`, `AUTOMATION_START_REQUESTED`). | `docs/event-schema.md` vs `events.py` |
| STALE-MISLEADING | `email-client-integration.md` lists a `WS /api/plugin/conversations/{id}/stream` and `/api/plugin/status`, `/api/plugin/.../drafts` routes that **don't exist**; omits the plugin routes that do. | `docs/email-client-integration.md` vs `api/app.py` |
| STALE-MISLEADING | `peristence.md` — **filename typo** (no `persistence.md`); documents a `policies.*` interface that doesn't exist; namespace-grouped API (`tenants.*`, `config.*`) vs the flat Protocol in code; lock signature uses `conversationId` vs code `key`; undocumented `scope_type`/`scope_id`. | `docs/peristence.md` vs `persistence/base.py` |
| STALE-MISLEADING | `agentic-search.md` reads as a ready-to-build spec with **no DRAFT/PLANNED header**; entire feature unimplemented. | `docs/agentic-search.md` |
| STALE-MISLEADING | `rules-engine.md` lists `rules.generate`/`rules.explain`/`rules.bulk_create` agent tools that **don't exist**; missing ~8 implemented effects and several conditions (`route`, `assign_model`, `tool_argument_defaults`, budgets, `signature_policy`, `tag`/`missing_tag`/`skill_active`, etc.). | `docs/rules-engine.md` vs `rules.py` |
| STALE-MISLEADING | All ~1,100 checkboxes across `tasks/phase1-9/*` are unchecked despite phases 1–5 being substantially shipped — reads like day zero. | `tasks/phase*/` |
| DRIFT | `email-server-integration.md` lists `messages.getByClientId` and `drafts.*` driver methods not in the `EmailDriver` protocol. | vs `email.py` |
| DRIFT | `tooling-skills-mcp-architecture.md` claims "MCP is non-functional" — partly stale (MCP works); its own status header is ambiguous. | vs `mcp_runtime.py` |
| DRIFT | `conversation-lifecycle.md`: `conversation_type` doc'd as a top-level field, stored in `metadata`. | vs code |
| ASPIRATIONAL | `setup-ux.md` (`npx automailic init`, `brew install`), `deployment-sketch.md` (Dockerfile), `registering-functionality.md` (`automailic tools install/import`), `agentic-execution.md` (local models, multi-tier routing), `media-tooling.md` (`render_to_image`) describe unbuilt features without a clear "planned" marker. | various |

> The one well-maintained doc is `tasks/implementation-plan.md` (accurate R1–R19 with test refs) —
> use it as the model for how the rest should read.

---

## Tasks

### T08.1 — Fix `event-schema.md` to match `events.py`
**Spec:** Correct every payload field shape (token usage scalars, `effects_applied: list[str]`,
`EmailReceivedPayload.attachments`, `plan: str`, `reply_to`), and add the four missing event types.
Add a "generated from / verified against `events.py` at commit X" note.
**Motivation:** Wrong shapes will break anyone deserializing against the doc.
**Key files:** `docs/event-schema.md`, cross-check `events.py`.
**Success criteria:** Every documented payload matches the dataclass/Pydantic definition field-for-field.
**Size:** M. **Coordinate with:** Domain 02/04 (which add event types).

### T08.2 — Fix `email-client-integration.md` API surface
**Spec:** Remove the non-existent WS stream + `/status` + `/drafts` routes (or mark them PLANNED if
truly intended), and document the plugin routes that actually exist.
**Motivation:** Devs code against ghost endpoints.
**Key files:** `docs/email-client-integration.md` vs `api/app.py`.
**Success criteria:** Every listed route exists in `api/app.py` (or is clearly tagged PLANNED).
**Size:** S. **Coordinate with:** Domain 02 (real SSE route lands here).

### T08.3 — Rename & fix `peristence.md`
**Spec:** Rename to `persistence.md` (add a redirect/stub if anything links the old name), correct
the API to the flat Protocol, fix the lock signature, document `scope_type`/`scope_id`, and remove
the non-existent `policies.*` interface.
**Motivation:** Hard to find + describes ghost interfaces.
**Key files:** `docs/peristence.md` → `docs/persistence.md`, vs `persistence/base.py`.
**Success criteria:** Filename fixed; documented methods/signatures match `persistence/base.py`.
**Size:** S.

### T08.4 — Add status headers to aspirational/design docs
**Spec:** Add a clear `Status: PLANNED / DRAFT (not yet implemented)` header to `agentic-search.md`,
`setup-ux.md`, `deployment-sketch.md`, `media-tooling.md`, `agentic-execution.md` (local models),
and `registering-functionality.md` CLI sections. Don't delete the design — just stop them reading
as documentation of shipped behavior.
**Motivation:** Design specs masquerading as docs mislead readers about current state.
**Key files:** the listed docs.
**Success criteria:** Each unbuilt feature doc states its status up top.
**Size:** S.

### T08.5 — Reconcile `rules-engine.md` with `rules.py`
**Spec:** Remove the non-existent `rules.generate`/`explain`/`bulk_create` tools; add the missing
effects and conditions to the tables. Coordinate with Domain 04 so the doc reflects post-fix
behavior (e.g. `custom`, dead-letter effects, min-clamp).
**Motivation:** Both stale (ghost tools) and incomplete (missing real effects).
**Key files:** `docs/rules-engine.md` vs `rules.py`.
**Success criteria:** Tables match the implemented condition/effect set; no ghost tools.
**Size:** M. **Coordinate with:** Domain 04.

### T08.6 — Reconcile driver-interface docs
**Spec:** Fix `email-server-integration.md` (`getByClientId`, `drafts.*`) and
`tooling-skills-mcp-architecture.md` ("MCP non-functional") to match `email.py`/`mcp_runtime.py`;
fix `conversation-lifecycle.md` `conversation_type` location.
**Motivation:** Misrepresents the driver protocol + MCP status.
**Key files:** the listed docs.
**Success criteria:** Documented methods/claims match code.
**Size:** S. **Coordinate with:** Domain 01/03/05 (driver changes).

### T08.7 — Phase-tracker truth pass
**Spec:** Update the `tasks/phase1-9/*` checkboxes to reflect reality (check shipped items, cite the
implementing module/test), or consolidate them into `implementation-plan.md` / this roadmap and mark
the phase files superseded. Decide one source of truth for status.
**Motivation:** ~1,100 unchecked boxes claim the project is at day zero.
**Key files:** `tasks/phase*/`, `tasks/implementation-plan.md`.
**Success criteria:** A reader can trust the checkboxes; one canonical status source.
**Size:** M.

### T08.8 — DevEx quick wins
**Spec:** Add a `Dockerfile` (matches `deployment-sketch.md` intent) and a CONTRIBUTING/dev-setup
note (PYTHONPATH=src test invocation, frontend build) if not present; wire the `cli.py` gaps the
docs reference or mark them planned.
**Motivation:** Lowers contributor onboarding friction; closes doc/CLI drift.
**Key files:** `Dockerfile` (new), `docs/deployment-sketch.md`, `cli.py`, `README.md`.
**Success criteria:** A new dev can build/run/test from the docs without tribal knowledge.
**Size:** M. *(Optional / Release 3.)*

---

## Cross-domain coordination

- Doc fixes that touch a **contract another domain is changing** (event schema → 02/04; API routes
  → 02; driver protocol → 01/05; rules → 04; MCP → 03) must land **after** that domain freezes the
  change. Everything else (typos, status headers, phase tracker) can run anytime.
- Keep `tasks/implementation-plan.md` as the canonical status tracker; this roadmap's domain
  checklists feed it.

---

## Swarm fan-out plan

Run as **one chat, two agents** (disjoint doc sets, fully parallel):
- **Agent A (schema/API truth):** T08.1, T08.2, T08.3, T08.6 — the misleading-contract docs.
- **Agent B (status/tracker/devex):** T08.4, T08.5, T08.7, T08.8 — headers, rules doc, phase tracker, devex.

No code collisions (docs only); run truly parallel. Sequence only where a doc waits on another
domain's contract freeze.

**Verification:** doc review; for T08.8, `docker build` and a clean-clone test of the dev-setup steps.

---

## Checklist

- [x] T08.1 Fix event-schema shapes + missing events
- [x] T08.2 Fix email-client-integration API surface
- [x] T08.3 Rename + fix persistence doc
- [x] T08.4 Status headers on aspirational docs
- [x] T08.5 Reconcile rules-engine doc
- [x] T08.6 Reconcile driver-interface docs
- [x] T08.7 Phase-tracker truth pass
- [x] T08.8 DevEx quick wins (Dockerfile, dev setup) — Dockerfile build not verified locally (no Docker daemon)

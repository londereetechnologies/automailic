# Domain 10 — User Management & Multi-Tenant Experience

**Status:** Draft — implementation-ready · **Priority:** P0 (architectural premise) · **Parallel-safe with:** 06, 08 · **Coordinate closely with:** 01, 04, 02, 03, 07

A **net-new architectural pillar**, not an audit of shipped bugs. It resolves a tension baked into
the product's two reasons to exist. Org-scale orchestration is **off by default** (the baseline
product is individual-first); the machinery here switches on when an org enables shared automation.

---

## 1. The tension & the design stance

Two audiences conflict:
1. **The individual** — automate *their own* inbox with HITL guardrails, promoting workflows
   manual → assisted → autonomous. Personalization is the point.
2. **The organization** — automate shared mail infra (`sales@`, `rfq@`) where one message fans out
   across many inboxes.

They collide on one fact: **external entities generally expect one response.** An RFQ to a DL
replicated across 100 inboxes must not trigger 100 ML pipelines and 100 replies. Yet individuals
want personal sort/flag/route on the same mail, and internal mail wants user-scoped automation.

**Stance:** we do **not** hard-enforce "one reply." We design so that if an org wants one reply it
*generally happens* (dedup → one shared conversation → one shared run → a default responder/author).
Orgs needing a strict guarantee build a custom tool. (SYSTEM-echo / reverberation handling is
**deferred** — user-configured rules can blacklist service addresses for now; see §9 Deferred.)

---

## 2. Two planes, divided by capability

The load-bearing distinction is *what an automation can do*, not who owns it.

**Orchestration plane (agentic / LLM).** Classifiers, extraction, forced-LLM tool calls, drafts,
the single external response. One **shared** run per canonical conversation (when org orchestration
is on) plus optional **personal** runs. **Cannot reach into a specific mailbox** to move messages —
it emits tags and *proposed* actions only.

**Inbox plane (rules engine / deterministic).** Runs **per mailbox copy**, token-free: sort, flag,
label, folder, route — keyed on metadata + tags. **Finalizes the actual local action**, and may
**override** the orchestration's proposals (remap a folder that doesn't exist locally, suppress,
etc.). Also the **router**: decides per message — nothing / lightweight action / activate a personal
orchestration / **start a global orchestration** (§4 promotion).

**A rule's effect type decides its plane**, and that decision is the enforcement: personal/inbox
rules physically execute in the inbox pass, which has no capability to call the LLM or emit the org
reply. There is no path for an inbox rule to mutate the shared run.

---

## 3. Message classes — metadata only, run once

Classify from metadata only (owned-domains, group membership, recipient shape) — no content/LLM —
and **cache per `(message, classifier-version)`** so each classifier runs once per message. Classes:
`INTERNAL`, `INBOUND`, `PERSONAL_INBOUND` (INBOUND where the *viewing user* is explicitly a
recipient — viewer-relative), `OUTBOUND`, and `SYSTEM`/`SYSTEM_OUTBOUND`/`SYSTEM_INBOUND` (service
accounts / auto-replies — **suppression deferred**, see §9).

---

## 4. Conversation-scoped orchestration modes

**The unit of automation is the conversation**, deduped across all mailbox copies of a Message-ID.
A canonical conversation carries an **orchestration mode**: `none` / `inbox-only` / `personal` /
`org-shared`, default **off** (no org run). Messages **promote** the mode (sticky): an INTERNAL
message is inbox-only alone but rides along an existing `org-shared` conversation.

**Promotion to global is a rule-controlled effect.** When no global orchestration is running but a
conversation should defer to org behavior, an inbox/USER rule fires `start_global_orchestration`,
which sets the conversation to `org-shared` and launches the one shared run. (Open note: when a
conversation is promoted mid-thread, decide whether inbox automation already applied to earlier
messages is re-resolved or left as-is.)

---

## 5. Runtime execution model (how it actually runs)

Two **separate** executions per canonical conversation — this separation *is* the plane boundary:

### A. Orchestration-scoped execution (once per conversation, LLM)
- Runs when the conversation mode is `org-shared` (the global run) or `personal` (the user's private
  run). Owner of the run determines the rule set: **global run → GLOBAL + MAILBOX** orchestration-
  scoped rules; **personal run → that USER's** rules act as orchestration-scoped (their private run).
- Lives in `AgentRuntime._execute_run`; the metadata classifier + rule re-eval already run at the
  top of the run (extend, don't rebuild). Output: shaping of the run (tools/model/overlays/response
  policy), tags on the canonical message, and **proposed conversation-level actions** (e.g.
  `propose: move_to_folder "Quotes"`). **Never writes to a user's mailbox directly.**

### B. Inbox-scoped execution (per mailbox copy, deterministic)
- A new **token-free** pass `evaluate_inbox(view, message, global_tags_and_proposals)` over each
  `MailboxView`. Rule set: **GLOBAL inbox-defaults + MAILBOX + USER** inbox-scoped rules.
- Runs (1) on ingest of each copy (metadata-only rules) and (2) again when the orchestration emits
  tags/proposals (tag-dependent rules + proposal finalization). Materializes the **actual** local
  action; may override a proposal (remap/suppress).

### Propagation & cost
- One canonical conversation + N `MailboxView` rows. The expensive LLM pass (A) runs **once**; the
  cheap deterministic pass (B) fans out to N views — bounded, no token cost, no N× DB churn.
- **No-global default case:** there is no (A); each copy runs (B) on ingest. If a user activates a
  personal run, *that* becomes (A) for their copy. A USER rule may fire `start_global_orchestration`
  to create (A) for everyone.

### Reading & enforcement
- **Read:** query rules by applicable scope set — (A): `{GLOBAL, MAILBOX:<id>}`; (B) on a user's
  view: `{GLOBAL-inbox, MAILBOX:<id>, USER:<viewer>}`. The existing priority cascade merges within a
  set (scalars highest-priority-wins, additive union); scope is a tiebreak so a USER inbox rule can
  override a GLOBAL **inbox default** in that user's own view.
- **Enforce:** capability ceilings checked at **authoring time** (reject out-of-ceiling effects,
  reusing Domain 04's reject-at-create pattern) **and** structurally at **runtime** (the inbox pass
  cannot call the LLM or send; the global run cannot mutate a mailbox).

---

## 6. Configuration & administration

### 6.1 Scope dimension (the spine)
Add a structured `scope` to `RuleDefinition` and equally to tools/skills/classifiers, replacing the
free-form `created_by`:

```
scope = { kind: GLOBAL | MAILBOX | USER , ref: <mailbox_id | user_id | None> }
```

Persistence partitions by scope; evaluation queries the union of applicable scopes. `SetupService`
(`setup_tools.py`) — today tenant-global — gains a `scope` + `actor` parameter and an authorization
check on every config write. **That one service is the single chokepoint** for all authority.

### 6.2 Boundaries as capability ceilings (per scope)

| Scope | Owner / who writes | May write | Plane ceiling |
|-------|--------------------|-----------|---------------|
| **GLOBAL** | `org_admin` | Org rules, shared-run config, org inbox-defaults, default author/responder | Both planes |
| **MAILBOX:`id`** | `mailbox_admin:id` | Rules for that mailbox's conversations + that mailbox's actions | Both planes, scoped to mailbox |
| **USER:`id`** | the user | Their own view: sort/flag/route + activate/route their personal run + `start_global_orchestration` | **Inbox plane only** — cannot emit the org reply or alter the shared run |

Ceiling violations are rejected loudly at authoring time.

### 6.3 Authority (who may configure what — Q4)
Reuse `User.roles` + the approval gate. Standing roles: `org_admin` (writes GLOBAL),
`mailbox_admin:<id>` (writes that MAILBOX), every user (writes their own USER scope). GLOBAL/MAILBOX
writes go through the existing **`admin.enter`** gate carrying `required_permission =
config.global` or `config.mailbox.<id>`, checked against `User.roles` — apply is **disabled** for an
actor lacking the role (exactly as approval-authorization works today). USER-scope config needs no
admin mode — it's the user's own scope.

### 6.4 User-added tools (Q2) — `allow_user_tools = declarative_only`
A tenant policy in `Tenant.settings`, owned by `org_admin`, default **`declarative_only`**: users
may add **declarative** (template/constant) tools via `generate_simple_tool`, but **not** arbitrary
MCP/OS-exec tools (those tie into Domain 03 sandboxing). User tools register at **USER scope**,
visible only to that user's personal run (its "superset of the user's tools"), never added to the
shared run. Side-effecting tools default `requires_approval=True`.

### 6.5 The config chat — scope context & what the agent sees
The config-aware agent is **parameterized by a `config_scope`**, established by entry point and
switchable explicitly. It sees a **scope-scoped projection**: writable artifacts in that scope, a
**read-only** view of inherited scopes (for "what applies here" context), the capability ceiling,
and the gate status (can-apply vs propose-only). The mechanics (`changeset.practice` preview,
`rules.test` side-effect-free replay with trace, apply) are unchanged — only the scope, ceiling, and
gate differ. The four scenarios:

- **User customizes personal rules.** Entry = their own inbox → `config_scope = USER:self`, no admin
  mode. Agent sees their USER rules (writable) + GLOBAL/MAILBOX rules (read-only context) + ceiling
  (inbox plane + personal-run activation). Flow: intent → drafted USER rule → preview → `rules.test`
  → apply. Banner: *"Editing your personal rules."*
- **Mailbox-admin customizes a shared mailbox.** Entry = the shared mailbox they admin →
  `config_scope = MAILBOX:id`, gated via `admin.enter` (`config.mailbox.id`). Agent sees MAILBOX
  rules (writable) + GLOBAL (read-only) + both-plane ceiling scoped to the mailbox. Banner: *"Editing
  sales@ — changes affect everyone viewing this mailbox."*
- **Admin customizes global rules.** Entry = org settings / global `admin.enter` (`config.global`) →
  `config_scope = GLOBAL`. Agent sees GLOBAL rules/tools/classifiers + shared-run config + default
  author/responder + both-plane ceiling. Banner: *"Editing organization-wide automation."*
- **Admin customizes their OWN inbox.** Same person, entry = their own inbox → `config_scope =
  USER:self`, **dropping to USER scope despite being org_admin**. Scope follows *intent/entry*, not
  max privilege; the banner reads "your personal rules," blast radius is their inbox. They switch
  scope explicitly if they actually meant global.

**Unifying principle:** one config agent, parameterized by scope. Scope is chosen by context and
gated by authority; only the visible rule set, the ceiling, and the gate change.

### 6.6 Clarity — what am I customizing? (Q5)
Scope banner on every surface; per-rule **scope shown in the `rules.test` trace** (why it fired,
what to change); a **"what applies here"** panel (merged effective result + sources by scope);
**ceiling feedback** ("personal rules sort and route; sending the org reply is a global
automation"); and **progressive disclosure** — a solo tenant (one user, org orchestration off) owns
every scope, so hide the scope machinery entirely until there's >1 user or org orchestration is on.

---

## 7. Architectural gap analysis (current state)

| Severity | Gap | Evidence |
|----------|-----|----------|
| **Critical** | Conversations are mailbox-scoped (`mailbox_id` + `root_message_id`); a DL fan-out → N conversations. | `domain.py:147-152`; `identity.py` never dedups across mailboxes |
| **Critical** | No orchestration-mode on a conversation, no promotion, no "org off by default." | `domain.py` `ConversationRecord` |
| **Critical** | No two-execution split, no inbox-scoped pass, no `MailboxView` — nothing to fan global tags into or to override proposals. | `rules.py` (single `evaluate`); `agent_runtime.py` |
| **High** | Everything is tenant-global: rules/tools/skills/classifiers keyed only by `tenant_id`, `created_by` a free string — no scope, no owner, no authority partition. | `rules.py:470-480`; `setup_tools.py:356` |
| **High** | No metadata class classifier; classifier caching exists only as a per-message marker. | `classifier.py`; `MessageRecord.tags` |
| **High** | No groups/DL/shared-mailbox/roles; `Mailbox` is 1:1 with a `User`; no `org_admin`/`mailbox_admin`. | `domain.py:62-72`, `:54-56` |
| **Medium** | No `author` parameter on response tools; no `allow_user_tools` policy; tenant isolation unaudited. | `email_tools.py`; `Tenant.settings`; `persistence/` |

---

## 8. Tasks (implementation-ready)

> Conventions: tests in `tests/`, `PYTHONPATH=src python -m pytest`. Each task ships tests and leaves
> the suite green. Sizes: S/M/L.

### Lane 0 — Foundation contracts (must freeze before any fan-out) — ✅ COMPLETE & FROZEN

> Lane 0 landed on branch `domain-10-multitenancy` (commits `850a9b2`, `cee7f47`, `ead5404`,
> `b592d82`, `8da9b6b`), full suite green (671 passed). The frozen contracts Lanes A–E build on:
> `MailboxView`, `OrchestrationMode` + `MessageClass` + `resolve_orchestration_mode`, `RuleScope` +
> the `authz` role/permission vocabulary, and the two-execution surface
> (`evaluate_orchestration`/`evaluate_inbox` + `OrchestrationHandoff` + `validate_scope_ceiling`).

**T0.1 — Canonical, conversation-scoped dedup. ✅ DONE.** Key conversations on `(tenant_id, canonical
Message-ID)`; dedup N mailbox copies into one `ConversationRecord`; retain per-mailbox provider
refs. *Success:* 1 Msg-ID → 5 mailboxes → one conversation, 5 refs, one run eligible. *Files:*
`domain.py`, `conversation_manager.py`, `persistence/`.
  - *Built unified, no flag:* `derive_conversation_id` was already mailbox-independent, so the
    canonical id is shared across copies. Added `MailboxView` (per-mailbox projection) as the
    universal substrate — every conversation has ≥1 view, so enabling org orchestration is a
    behavioural toggle, never a migration. Ingest attaches each fan-out copy as a view + a
    `ProviderMessageRef` (now carries `mailbox_id`) on the single canonical message; the shared run
    is not re-triggered. Commits `850a9b2` (substrate), `cee7f47` (fan-out).
  - *Deferred to T-B.2:* view-based conversation *listing* (so non-origin DL recipients see the
    conversation in their own mailbox) — a viewer/consumer concern that also needs the chat/API
    creation paths to emit views. T0.1's success criteria are met without it.

**T0.2 — `MailboxView` + conversation orchestration-mode + sticky promotion resolver.** Add
`MailboxView` (per-user projection: folder/label/priority/read/surfacing). Add mode
(`none/inbox-only/personal/org-shared`, default off) + resolver `(mode + new class + config) →
mode`. *Success:* internal message resolves inbox-only standalone, org-shared inside an org
conversation; promotion sticky. *Files:* `domain.py`, `conversation_manager.py`, `ingest/`. **M.
Depends:** T0.1.

**T0.3 — Scope dimension + role/permission vocabulary.** Add `scope {kind,ref}` to
`RuleDefinition` + tools/skills/classifiers (replace `created_by`); partition persistence, union
query. Define roles `org_admin`, `mailbox_admin:<id>` and permissions `config.global`,
`config.mailbox.<id>`. *Success:* rules round-trip by scope; union query returns applicable set.
*Files:* `domain.py`, `rules.py`, `setup_tools.py`, `persistence/`. **M.**

**T0.4 — Two-execution rules contract.** Define `evaluate_orchestration(scopes={GLOBAL,MAILBOX})`
and `evaluate_inbox(view, message, global_output)` entrypoints + the **tags/proposed-action
hand-off object**; enforce capability ceilings at authoring + runtime. *Success:* an inbox rule with
an LLM/send effect is rejected; the two entrypoints evaluate disjoint effect surfaces. *Files:*
`rules.py`, `setup_tools.py`. **M. Depends:** T0.3.

### Lane A — Classification & grouping (after Lane 0)

**T-A.1 — Metadata message-class classifier + caching.** Classify INTERNAL/INBOUND/OUTBOUND/SYSTEM*
from metadata; memoize per `(message, classifier-version)`. *Files:* `classifier.py`, `domain.py`,
`identity.py`. **M.**

**T-A.2 — Groups, DLs, membership & shared mailboxes.** `Group`/`DistributionList`/`Membership`;
shared mailbox = org account (org default + per-mailbox override; all viewers see the mailbox
version). *Files:* `domain.py`, `persistence/`, `identity.py`. **M.**

### Lane B — Inbox plane

**T-B.1 — Inbox-scoped execution pass.** Deterministic `evaluate_inbox` over a view: materialize
folder/label/flag from `{GLOBAL-inbox, MAILBOX, USER}` rules; **consume global tags/proposals and
override** (remap missing folder, suppress). *Success:* global proposes folder X → user view remaps
to Y; no LLM call. *Files:* `rules.py`, `conversation_manager.py`, `domain.py`. **M. Depends:**
T0.2, T0.4.

**T-B.2 — Viewer selection + global→local fan-out.** Implement §5 propagation (one tag set → N
views) and viewer-relative selection (PERSONAL_INBOUND personal/global toggle; shared mailbox shows
the mailbox version to all). *Files:* `conversation_manager.py`, `domain.py`, `api/`. **M. Depends:**
T-B.1, T-A.2.

### Lane C — Orchestration & outbound

**T-C.1 — Global run wiring for `org-shared`.** One run per org-shared conversation; emits tags +
**proposed** actions; never mutates a user mailbox. Extend `_execute_run`'s existing classify+re-eval
top. *Files:* `agent_runtime.py`, `conversation_manager.py`. **M. Depends:** T0.4.

**T-C.2 — Personal orchestration.** User-scoped run with the user's full tool set (superset of org);
on activation **fork the global run or start fresh**. *Files:* `agent_runtime.py`,
`conversation_manager.py`, `rules.py`. **M. Depends:** T-B.1, T0.4.

**T-C.3 — Rule-controlled `start_global_orchestration`.** A USER/inbox effect that promotes a
conversation to `org-shared` and launches the global run (only when none running). *Files:*
`rules.py`, `conversation_manager.py`, `agent_runtime.py`. **S/M. Depends:** T0.2, T-C.1.

**T-C.4 — Author identity + soft single-reply.** Add `author` to reply/forward/send tools; **HITL
approver = default author**; autonomous send requires a resolved author (configured default / in-
context) else gated. No hard enforcement. *Files:* `email_tools.py`, `agent_runtime.py`,
`domain.py`. **M.**

**T-C.5 — Outbound processing.** Extraction/metrics (quoted price + details, response latency,
action taken); **non-actionable** toggle; outbound-initiated conversations resolved via recipient-
tagging. *Files:* `conversation_manager.py`, `email_tools.py`, `classifier.py`. **M.**

### Lane D — Configuration & administration

**T-D.1 — Scope-aware `SetupService` + authority.** `scope`+`actor` on config writes; `admin.enter`
gate carrying `config.global`/`config.mailbox.<id>` for GLOBAL/MAILBOX; USER scope ungated within
ceiling; `allow_user_tools=declarative_only` policy; user tools register USER-scope only. *Files:*
`setup_tools.py`, `domain.py`, `tool_framework.py`. **M. Depends:** T0.3.

**T-D.2 — Config-chat scope context + agent projection.** Establish `config_scope` from entry +
explicit switch; build the scoped projection (writable + read-only inherited + ceiling + gate); the
four §6.5 scenarios. *Files:* `setup_tools.py`, `prompt_assembly.py`, `agent_runtime.py`, `api/`.
**M. Depends:** T-D.1.

**T-D.3 — Clarity & provenance UI.** Scope banner; per-rule scope in `rules.test` trace; "what
applies here" panel; ceiling feedback; progressive disclosure for solo tenants. *Files:* `frontend/`,
`api/`, `rules.py` (trace scope). **M. Coordinate:** Domain 07.

### Lane E — Governance

**T-E.1 — Onboarding/invite + shared-address mapping.** Invite users, provision personal mailboxes,
register shared mailboxes/DLs, configure default author/responder. *Files:* `identity.py`, `api/`,
`domain.py`. **M.**

**T-E.2 — Tenant-isolation audit + RBAC.** Tests proving cross-tenant reads/writes impossible across
every store; role gating for org-wide management. *Files:* `persistence/`, `domain.py`, `api/`. **M.**

---

## 9. Deferred

- **SYSTEM-echo / reverberation guard & service-account registry.** Out of this pass — user-
  configured inbox rules can **blacklist service addresses** if needed. The classifier may still emit
  SYSTEM* classes (T-A.1) but suppression/guard is not built now.
- Multi-rep participation / sub-task assignment beyond a single default responder (revisit if needed).

---

## 10. Prerequisites & blockers before a parallel swarm

The design is implementable, but **do not fan out a parallel swarm until Lane 0 is frozen** — every
other lane builds on its contracts:

1. **Lane 0 must land first (sequential, one chat / pair).** T0.1 (canonical key), T0.2
   (`MailboxView` + mode), T0.3 (scope dimension), T0.4 (two-execution contract). These define the
   data shapes and entrypoints every other lane imports. **T0.1 is the single riskiest item** — it
   changes the conversation primary key and needs a migration + flag-gate; treat it as a
   contract-freeze with its own review.
2. **External dependency — Domain 01 ingest contract.** Dedup + class resolution need the **full
   recipient set + owned-domain context + Message-ID** exposed *before* a conversation is minted.
   There is **in-flight ingestion work** (uncommitted, per repo state) — confirm/freeze that contract
   with Domain 01 before T0.1. *This is the one true external blocker.*
3. **Frozen vocabularies to agree up front:** the scope shape `{kind,ref}`, the role/permission
   strings (`org_admin`, `mailbox_admin:<id>`, `config.global`, `config.mailbox.<id>`), and the
   tags/proposed-action hand-off object (T0.4). Pin these in code (a `types`/constants module) so
   Lanes A–E compile against them.

**After Lane 0 freezes**, fan out: **A** (classify/group), **B** (inbox plane), **C**
(orchestration/outbound), **D** (configuration), **E** (governance) — A–D in worktree isolation
(some share `rules.py`/`conversation_manager.py`; coordinate or sequence within a lane), E last.

**Verification (whole domain):** `PYTHONPATH=src python -m pytest` green, plus fan-out, mode-
transition, class+cache, inbox-override, viewer-selection, scope-authority, fork/fresh, author-
resolution, and cross-tenant-denial fixtures.

---

## 11. Cross-domain coordination

- **Domain 01 (Ingestion) — the blocker seam (§10.2).** Freeze the recipient-set/owned-domain/Msg-ID
  contract before T0.1. See [[mail-watch-ingestion]].
- **Domain 04 (Rules & Classifier).** T0.3 scope + T0.4 two-execution + T-A.1 classifier extend the
  cascade and effect surface; keep class tags and content tags coexisting. See
  [[rules-engine-classifier-design]]. (Domain 04 already carries a coordination note back to here.)
- **Domain 02 (Runtime/Events).** Mode promotion, personal-run activation, author resolution are new
  event types for SSE/UI.
- **Domain 03 (Security).** `declarative_only` user tools + tenant isolation (T-E.2) coordinate with
  MCP sandboxing.
- **Domain 07 (Frontend).** T-D.3 clarity UI + scope toggle consume D/B contracts.
- **Domain 08 (Docs).** Promote §§2–6 into a first-class design doc once Lane 0 lands.

---

## 12. Checklist

**Lane 0 — foundation (freeze first)**
- [x] T0.1 Canonical, conversation-scoped dedup — MailboxView substrate + ingest fan-out (view-based listing deferred to T-B.2)
- [x] **Conversations — automation is scoped to conversations; messages may promote orchestration class** (T0.2 — resolver landed; live ingest-wiring lands with T-A.1)
- [x] T0.2 `MailboxView` + orchestration-mode + sticky promotion (org off by default) — `resolve_orchestration_mode` + `MessageClass`/`OrchestrationMode` vocab (commit `ead5404`)
- [x] T0.3 Scope dimension on artifacts + role/permission vocabulary — `RuleScope` + `authz` (commit `b592d82`)
- [x] T0.4 Two-execution rules contract (orchestration vs inbox) + capability ceilings — plane partition, `evaluate_orchestration`/`evaluate_inbox`, `OrchestrationHandoff`, ceiling validation (commit `8da9b6b`)

**Lane A — classification & grouping** ✅ integrated (`643763a`, `7a483a6`)
- [x] T-A.1 Metadata message-class classifier + caching (+ live mode-resolver wiring at ingest)
- [x] T-A.2 Groups, DLs, membership & shared mailboxes

**Lane B — inbox plane** ✅ integrated (`2eaed2a`)
- [x] T-B.1 Inbox-scoped execution pass (`apply_inbox_pass` — consume + override global proposals)
- [x] T-B.2 Viewer selection + global→local fan-out (`fan_out_inbox_pass`, `viewer_message_class`, view-based `list_conversations_for_mailbox`)

**Lane C — orchestration & outbound** ✅ integrated (merge of `worktree-agent-a02ea23ca72cadef9`)
- [x] T-C.1 Global run wiring for org-shared (emits proposals, never mutates a mailbox)
- [x] T-C.2 Personal orchestration (superset tools, fork-or-fresh)
- [x] T-C.3 Rule-controlled `start_global_orchestration` (promotion)
- [x] T-C.4 Author identity + soft single-reply (HITL approver = author; gate scoped to org-shared autonomous sends)
- [x] T-C.5 Outbound processing

**Lane D — configuration & administration** ✅ integrated (`a2a53ff`)
- [x] T-D.1 Scope-aware SetupService + authority (`allow_user_tools=declarative_only`)
- [x] T-D.2 Config-chat scope context + agent projection (four scenarios)
- [x] T-D.3 Clarity & provenance UI (scope in `rules.test` trace + backend support)

**Lane E — governance** ✅ integrated (`ba68136`)
- [x] T-E.1 Onboarding/invite + shared-address mapping
- [x] T-E.2 Tenant-isolation audit + RBAC
</content>

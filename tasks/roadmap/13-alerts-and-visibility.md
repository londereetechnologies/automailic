# Domain 13 — Alerts & Visibility

**Status:** In progress (started 2026-06-26) · **Priority:** P1 · **Parallel-safe with:** 01–08, 11

Design: `docs/alerts-and-visibility.md` · Stories: `tasks/user-stories/alerts-and-visibility.md`
(`US-WATCH/MUTE/POOL/LEAD/CFG/AGENT/ROUTE/PUSH/BUDGET/LIFE/NAV/TRUST`, functional `US-AV-F##`).

Builds on **Domain 02** (events/SSE), **Domain 04** (rules engine), **Domain 10** (two-plane
orchestration + scope ceiling), **Domain 12** (operator task queues), and the **Domain 07** vitals
visual language. The layer is the **cross-conversation projection** of the event stream: what
deserves a human's attention across hundreds of parallel conversations, who it reaches, how loud,
and how it's navigated.

---

## Driving thesis

The product runs an agent per thread and is measured by how *little* the user must watch — but
every `*_FAILED` / `RULE_ESCALATE` / `APPROVAL_REQUESTED` lands in a per-conversation timeline
nobody has open. At hundreds of accept/reject tasks per minute, the naive fix (notify per task)
destroys itself. The structural guarantee: **notifications are emitted by aggregate state
transitions and singleton exceptions, never by task arrival** — so notification volume is bounded
by threshold-crossings, independent of throughput.

---

## Aggregated findings

| Severity | Finding | Evidence | Status |
|----------|---------|----------|--------|
| significant | All realtime is conversation-scoped; no cross-conversation surface. | `events.py` `EventBus.subscribe(conversation_id)`; `GET /conversations/{id}/events/stream` | ⏳ T13.1 |
| significant | `notify`/`escalate` already exist as rule effects but emit only into the buried timeline — no global sink. | `conversation_manager.py:2059` emits `RULE_NOTIFY`/`RULE_ESCALATE` into the source conversation | ⏳ T13.2 |
| significant | `pending-approvals` is a flat scan of every gated action — the anti-pattern at scale. | `app.py:1478` `list_pending_approvals` | ⏳ T13.3 |
| significant | Rules are strictly per-message; meaningful notification needs an aggregate (count/rate/age) tier. | `rules.py` `RuleEvaluationContext` (single message) | ⏳ T13.6 |
| significant | A USER-scope rule can't run a classifier (orchestration-plane ceiling), so self-service intent watches have no home. | `rules.py` `validate_scope_ceiling` + `INBOX_PLANE_EFFECTS` | ⏳ T13.5 |
| info | The visual language already encodes "is this ok?" vs "needs you" vs "broken" + motion. | `index.css:21-27`, `lib/vitals.ts`, `StatusDot.tsx` | ✅ reused |
| info | Aggregate alerts can open a pre-filtered draining queue with no new queue engine. | Domain 12 `useAgenticSearch` / `QueuedConversationView` | ✅ reused |

---

## Current state & maturity

**Brownfield on a strong base.** The event substrate, rules cascade, `required_permission`/`roles`
authz, `Group`/`GroupMember` (with recipient→group resolution), the Domain-12 queue, and the
vitals tokens all exist. The net-new work is a **thin `AlertRecord` + lifecycle store**, a
**topic-keyed bus channel**, the **Attention UI**, and — later — the **aggregate tier** and the
**user-orchestration fork**. The store-vs-query tension is resolved by projecting content from the
source event while persisting only coordination state.

---

## Key files

- `src/automailic/alerts/` — new package: `store.py`, `projection.py`, `budget.py`, `routing.py`,
  `aggregate.py`.
- `src/automailic/events.py` — topic-keyed `EventBus` (subscribe by arbitrary topic, not only
  `conversation_id`).
- `src/automailic/domain.py` — `AlertRecord`, `AlertState`, `AlertSeverity`, `AudienceSpec`.
- `src/automailic/rules.py` — `RuleEffects.alert`; `RuleDefinition.expires_at`/`one_shot`;
  `start_user_orchestration` inbox-plane effect; `validate_scope_ceiling` fork routing.
- `src/automailic/conversation_manager.py` — emit at the notify/escalate site → budget → store →
  bus; `start_user_orchestration` materialization; the fork.
- `src/automailic/api/app.py` — `/api/alerts`, `/api/alerts/stream`, `/api/alerts/{id}/*`,
  `/api/alerts/badge`; subsume `pending-approvals`.
- `src/automailic/authz.py` — loudness permission strings.
- `frontend/src/features/attention/` — bell, Attention view, alert card/rollup, hooks, NotifyMe,
  My Watches / Alert loudness, batch-dispose; extend `Toasts.tsx`, `StatusDot.tsx`, `plugin/`.

---

## Tasks

### T13.1 — Topic-keyed bus + alert SSE (backend)
**Spec:** Generalize `EventBus.subscribe`/`publish` to arbitrary topic strings; publish alerts to
`alerts:{tenant}:{user}` and `alerts:{tenant}:role:{role}`. Add `GET /api/alerts/stream` (SSE)
subscribing the caller's user + role topics, with a persistence-poll fallback mirroring the
conversation stream.
**Success:** a published alert reaches a subscribed user's stream regardless of which conversation
is open. **Size:** M.

### T13.2 — AlertRecord + AlertStore + projection (backend)
**Spec:** `AlertRecord` (thin coordination state + source pointer + `dedup_key`); `AlertStore`
(persist, upsert-by-dedup with `count` bump, transitions `raised→seen→claimed→resolved|expired`);
`AlertProjection` (card view-model = record + source event). `GET /api/alerts` (filter by
band/severity/audience) + `POST /api/alerts/{id}/{ack|claim|snooze|resolve}` + `GET
/api/alerts/badge`.
**Success:** an alert can be created, listed, deduped, and resolved; badge counts needs-you only.
**Size:** M.

### T13.3 — Subsume pending-approvals as the first auto-resolving source (backend)
**Spec:** Project open approvals into `AlertRecord`s (severity = needs-you, audience =
`required_permission` or owner, source = the approval event); **auto-resolve** the alert when the
approval is granted/denied/expired. Keep `/conversations/pending-approvals` as a thin compatibility
read over the store.
**Success:** granting an approval (by anyone) clears its alert without manual dismissal.
**Size:** S.

### T13.4 — Attention UI: bell, view, alert stream (frontend)
**Spec:** `features/attention/`: `alertTokens.ts` (severity→`--ac-state-*` color/shape/motion);
`AttentionBell` + popover (badge = needs-you count, breathes only on live critical);
`AttentionView` (bands Needs-you / Watching / FYI); `AlertCard` + `AlertRollup`; `useAlertStream`
(SSE) + `useAttention` (list/triage/keyboard `j/k/Enter/e/c/s/w`). Wire critical alerts into the
existing `Toasts`. First-class nav entry beside Inbox.
**Success:** alerts stream live into the bell + view; triage verbs work; empty state is the
confident "all clear". **Size:** L.

### T13.5 — Watches + user-orchestration fork (backend + frontend)
**Spec:** `RuleDefinition.expires_at`/`one_shot` + cleanup sweep; `start_user_orchestration`
inbox-plane effect + `validate_scope_ceiling` routing USER orchestration effects to the fork;
the per-`(conversation, user)` fork (minimal: one forced classifier + gate, personal-only ceiling,
locked separately from the primary). `notify.watch` tool. Frontend `NotifyMePopover`/`WatchButton`
+ `MyWatchesList`.
**Success:** "tell me when Acme emails about the renewal" compiles to a self-resolving USER watch
that fires once; the fork never contends for the primary lock. **Size:** L.

### T13.6 — Unified alert effect + attention budget (backend)
**Spec:** `RuleEffects.alert` unifying `notify`/`escalate`/`set_priority`; `AttentionBudget`
(dedup `12×`, coalescing windows + rollups, per-rule/category token buckets with
flag-on-overflow). **Size:** M.

### T13.7 — Aggregate tier + baselines (backend)
**Spec:** `AggregateMonitor` — depth/rate/age counters + learned baselines per category/queue/
mailbox; aggregate-rule evaluation → breach alerts ("queue > 50", "filling faster than draining",
"40% over baseline"). **Size:** L.

### T13.8 — Routing, escalation chains, pool claim (backend + frontend)
**Spec:** `AudienceResolver` (role/group/relational → topics) + narrow-then-widen;
`EscalationScheduler` (ack-timeout fan-out); claim-driven eviction generalizing Domain-12
pin/evict across users; `LoudnessList` + `notify.set_loudness` (scope-gated). **Size:** L.

### T13.9 — Channels/push + batch-dispose + relational graph (backend + frontend)
**Spec:** Channel fan-out (email digest / mobile / webhook) by severity, routed by audience;
`BatchDispose` in the opened queue ("approve 194 routine / review 6"); the `entity→owner` graph
seeded from contacts. **Size:** L.

---

## Cross-domain coordination

- **Domain 02 (Realtime):** owns `EventBus`/SSE. T13.1 generalizes the subscribe key — coordinate
  so the conversation stream and the alert stream share the bus without regressing per-conversation
  delivery.
- **Domain 04 (Rules):** owns `rules.py`. T13.5/T13.6 add `alert`/`expires_at`/
  `start_user_orchestration` and a `validate_scope_ceiling` change — additive to the cascade.
- **Domain 10 (Multi-tenancy):** owns the plane split. The user-orchestration fork is a **third
  plane**; the ceiling change must preserve "USER scope cannot shape the *shared* run".
- **Domain 12 (Task Queues):** aggregate alerts open its queues; pool claim generalizes its
  navigate-away eviction. No change to the `search.query` contract.
- **Domain 07 (Frontend):** Attention is a new first-class surface alongside Inbox; reuses vitals
  tokens, `StatusDot`, `Toasts`, and `QueuedConversationView`.

---

## Checklist

- [x] T13.1 Topic-keyed bus + alert SSE — `EventBus.subscribe_topic`; `GET /api/alerts/stream`.
- [x] T13.2 AlertRecord + AlertStore + projection + endpoints — dedup/lifecycle/auto-resolve;
  `/api/alerts`, `/api/alerts/badge`, `/api/alerts/{id}/{ack|claim|snooze|resolve}`.
- [x] T13.3 Subsume pending-approvals (auto-resolving) — projected + self-clearing on grant.
- [x] T13.4 Attention UI: bell, view, alert stream — first-class tab + ambient toolbar bell.
- [x] T13.5 Watches + user-orchestration fork — `/api/watches`; `expires_at`/`one_shot`;
  `start_user_orchestration` + the fork (personal classifier, personal-only ceiling, lock).
- [x] T13.6 Attention budget (token bucket + throttle summary). ⚠️ *Unified `alert` effect
  deferred* — ergonomic only; `notify`/`escalate` already raise alerts, unifying would just
  overlap the working path.
- [x] T13.7 Aggregate tier — `AggregateMonitor`/`AggregateRule` (depth + oldest-age), self-
  resolving breaches, `/api/aggregate-rules`. ⚠️ *Learned baselines / anomaly deferred* — needs a
  periodic sampler, not read-triggered evaluation.
- [~] T13.8 Routing, escalation chains, pool claim — **pool claim done** (`claim` + bus push →
  teammates' views update + "X has this"). ⏳ *AudienceResolver per-user/role stream routing* and
  *escalation-chain ack-timeouts* deferred: per-user routing is gated on the Domain 14 auth front
  door (no per-request user identity yet — tenant-broadcast is correct until then); chains need a
  durable scheduler.
- [~] T13.9 Channels/push + batch-dispose + relational graph — ⏳ deferred on missing external
  dependencies: **push/webhook** needs a delivery service; the **relational entity→owner graph**
  needs a CRM/entity source; **batch-dispose** needs the queue-triage agent (Domain 12 + an
  agent pre-sort).

**Status:** ✅ **complete for the buildable scope on this stack** (T13.1–T13.7 + pool claim). The
remaining items (T13.8/T13.9 tail) are explicitly **dependency-gated** — external infra (push,
CRM) or a cross-domain seam (Domain 14 auth for per-user routing, a durable scheduler for
escalation timers) — and are documented above as follow-ups rather than silently dropped.

**Phasing:** P0 = T13.1–T13.4 · P1 = T13.5 · P2 = T13.6 · P3 = T13.7 · P4 = T13.8 (partial) ·
P5 = T13.9 (gated).

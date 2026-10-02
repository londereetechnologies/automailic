# Alerts & Visibility — User Stories

**Status:** Draft for implementation (2026-06-26). Companion to `docs/alerts-and-visibility.md`
and `tasks/roadmap/13-alerts-and-visibility.md`.

**Thesis.** Autonomy creates an inverse-visibility problem: the more the agent handles without
the user, the more it matters that the *few* things needing human eyes reach them — and that the
notification stream stays meaningful at hundreds of tasks/minute. The layer is the
cross-conversation projection of the event stream, with a lifecycle and an attention budget.

**ID scheme (by area):** `US-WATCH` (self-volunteered watches) · `US-MUTE` (suppression) ·
`US-POOL` (shared inbox/team) · `US-LEAD` (aggregate/SLA) · `US-CFG` (agentic config) ·
`US-AGENT` (agent escalation/triage) · `US-ROUTE` (audience/routing) · `US-PUSH` (channels) ·
`US-BUDGET` (attention budget) · `US-LIFE` (lifecycle) · `US-NAV` (navigation/queue bridge) ·
`US-TRUST` (observability).

---

## Scope Boundary

Per [[scope-boundary-domain-tools]]: email/chat-automation surface only. Alerts are projected
from existing events (`RULE_NOTIFY`/`RULE_ESCALATE`/approvals/agent escalation/aggregate breaches);
queues reuse the read-only Domain-12 `search.query`. No new outbound or mutate capability is
introduced by this layer — it surfaces and routes attention, it does not act.

---

## A. Self-volunteered watches (`US-WATCH`)

- **US-WATCH-01** — As an operator, I say "tell me when *acme.com* emails about the *renewal*",
  and a one-shot watch pings me once when it arrives, then **self-resolves**.
- **US-WATCH-02** — As an operator, I say "field *every* message from this customer about *X*,
  bring them to me immediately", and a standing watch fires at **elevated** severity (bypasses
  coalescing) for its lifetime.
- **US-WATCH-03** — As an operator, my watch can **override automation** for matched messages
  ("don't auto-handle these, route them to me").
- **US-WATCH-04** — As an operator, I set a watch in **plain chat** and the agent compiles it to a
  USER-scope rule without me opening a rules editor.
- **US-WATCH-05** — As an operator, my watches **expire** (on the awaited event, a date, or N days
  idle) so they don't accumulate as silent debt.
- **US-WATCH-06** — As an operator, I can watch for an **absence** ("if Acme hasn't replied by
  Thursday, tell me").
- **US-WATCH-07** — As an operator, I can watch **a specific thread** for any reply or agent action.
- **US-WATCH-08** — As an operator, I can see and manage my **active watches** in one place (*My
  Watches*: what, expiring when).
- **US-WATCH-09** — As an operator going on leave, I can **hand off/delegate** a watch to a
  colleague.

## B. Suppression (`US-MUTE`)

- **US-MUTE-01** — As an operator, I can **snooze** an alert or category until a chosen time.
- **US-MUTE-02** — As an operator, I can say "**stop telling me** about newsletter unsubscribes".
- **US-MUTE-03** — As an operator, "**not this one again**" on a single alert teaches its dedup key
  to stay quiet for that subject.

## C. Shared inbox & pools (`US-POOL`)

- **US-POOL-01** — As a `support@` member, I can **claim** a task/alert so it leaves teammates'
  active views.
- **US-POOL-02** — As a team member, I can **release/reassign** a claimed item.
- **US-POOL-03** — As a team member, I can see **how loaded teammates are** before grabbing work.
- **US-POOL-04** — As a team member, an unclaimed pool item **escalates in visibility** the longer
  it sits.

## D. Lead / aggregate (`US-LEAD`)

- **US-LEAD-01** — As a lead, I get **one** alert when the refund queue crosses 50 (not 50).
- **US-LEAD-02** — As a lead, I'm told when a queue **fills faster than it drains**.
- **US-LEAD-03** — As a lead, I'm alerted when a task **ages past SLA**.
- **US-LEAD-04** — As a lead, I'm alerted on **anomalous volume vs baseline** ("orders 40% over").
- **US-LEAD-05** — As a lead, fan-out reaches **me** when the team hasn't acknowledged a critical
  in N minutes.
- **US-LEAD-06** — As a lead, I get a periodic **digest** of handled-vs-escalated to tune trust.

## E. Agentic config (`US-CFG`)

- **US-CFG-01** — As an admin, "alert the **billing team** when an invoice over $10k needs
  approval" authors routing-by-responsibility in natural language.
- **US-CFG-02** — As an admin, I can define **who owns what** ("enterprise accounts → the named
  AM; else → the pool").
- **US-CFG-03** — As an admin, I can set **escalation chains** ("primary → backup after 15m → lead
  after 30m").
- **US-CFG-04** — As an admin, I set **per-category loudness** ("legal = reach-me; marketing =
  digest").
- **US-CFG-05** — As an admin, the agent **dry-runs** a new rule against recent traffic before it
  goes live.
- **US-CFG-06** — As an admin, my config changes are **gated by role** (org vs mailbox), and the
  agent tells me the scope it applied.
- **US-CFG-07** — As a user, anything I author in chat **materializes as editable chrome** (*My
  Watches* / *Alert loudness*) so I never need chat syntax to undo it.

## F. Agent escalation & triage (`US-AGENT`)

- **US-AGENT-01** — As the agent, I can `raise_alert(severity, reason)` — **ungated,
  side-effect-free** — when a thread genuinely needs a human.
- **US-AGENT-02** — As the agent, I **pre-sort a batch** into "routine / needs-your-eyes" so the
  human reviews the residue, not the bulk.
- **US-AGENT-03** — As the agent, I **attach evidence** to an escalation so the human judges in
  seconds.
- **US-AGENT-04** — As the agent, I can **withdraw/de-escalate** an alert I raised once it
  resolves.
- **US-AGENT-05** — As an operator, the agent **respects my watches as priority hints**.

## G. Routing & audience (`US-ROUTE`)

- **US-ROUTE-01** — As an admin, alerts address a **role/group**, resolved to whoever holds it at
  delivery (survives vacations/reorgs).
- **US-ROUTE-02** — As an operator, an alert about *my* customer reaches **me specifically**
  (relational routing).
- **US-ROUTE-03** — As an admin, a **fallback recipient** catches anything that resolves to nobody.
- **US-ROUTE-04** — As a recipient, delivery is **narrow-first**, widening only on non-response.

## H. Channels & push (`US-PUSH`)

- **US-PUSH-01** — As an operator, I get **transient toasts** for critical in-app and a **durable
  center** for everything.
- **US-PUSH-02** — As an operator away from the app, **critical** reaches me by email/mobile while
  routine waits.
- **US-PUSH-03** — As an operator, the **badge** means "things that need *me*", not raw volume.
- **US-PUSH-04** — As an integrator, critical alerts fire a **webhook** (PagerDuty/Slack).

## I. Attention budget (`US-BUDGET`)

- **US-BUDGET-01** — As an operator, repeats **collapse into one alert with a count** ("12×").
- **US-BUDGET-02** — As an operator, same-category alerts **roll up** with a drill-down.
- **US-BUDGET-03** — As an operator, a **misfiring rule is throttled and flagged**, not allowed to
  train me to ignore the channel.

## J. Lifecycle (`US-LIFE`)

- **US-LIFE-01** — As an operator, an "approval pending" alert **clears itself** when the approval
  is granted (by me or a teammate).
- **US-LIFE-02** — As an operator, **informational** alerts are **ack-once-and-gone**.
- **US-LIFE-03** — As an operator, a non-empty center **always means real outstanding
  attention-debt** ("empty = nothing needs me").

## K. Navigation & queue bridge (`US-NAV`)

- **US-NAV-01** — As an operator, the **bell** gives an ambient glance (badge + top 3); the
  **Attention view** is a first-class place I work.
- **US-NAV-02** — As an operator, clicking an **aggregate** alert opens the **pre-filtered draining
  queue** (Domain 12) behind it.
- **US-NAV-03** — As an operator, opening an alert and returning uses **pin/evict** so nothing is
  yanked mid-interaction.
- **US-NAV-04** — As an operator, I can **batch-dispose** the routine slice and review only the
  exceptions.
- **US-NAV-05** — As an operator, keyboard triage (`j/k`, `Enter`, `e`, `c`, `s`, `w`) lets me
  clear the stream without the mouse.
- **US-NAV-06** — As an operator, the **empty state** confidently shows what autopilot handled, so
  zero feels earned.

## L. Trust & observability (`US-TRUST`)

- **US-TRUST-01** — As a recipient, every alert shows **why it fired and why it came to me**.
- **US-TRUST-02** — As an admin, I can see **what *didn't* fire** (suppressed by budget/dedup/
  dry-run) — silence is auditable.
- **US-TRUST-03** — As an operator, I can see **who else got this** and **whether anyone acted**.

---

## Functional requirements (net-new) — `US-AV-F##`

- **US-AV-F01** — A durable `AlertRecord` (thin: coordination state + source pointer + dedup),
  upsert-by-`dedup_key`.
- **US-AV-F02** — A **topic-keyed** event bus channel (`alerts:{tenant}:{user}` /
  `:role:{role}`) and `GET /api/alerts/stream` SSE over the caller's user + role topics.
- **US-AV-F03** — `GET /api/alerts` (filterable) + `POST /api/alerts/{id}/{ack|claim|snooze|
  resolve}` + `GET /api/alerts/badge`.
- **US-AV-F04** — `pending-approvals` subsumed as the first **auto-resolving** alert source.
- **US-AV-F05** — `RuleEffects.alert` (unifies notify/escalate/set_priority) +
  `RuleDefinition.expires_at`/`one_shot`.
- **US-AV-F06** — `start_user_orchestration` inbox-plane effect + **user-orchestration fork**
  (personal classifier, personal-only ceiling) + `validate_scope_ceiling` routing.
- **US-AV-F07** — `AttentionBudget`: dedup, coalescing windows, per-rule/category token buckets.
- **US-AV-F08** — `AggregateMonitor`: depth/rate/age counters + baselines + aggregate-rule
  evaluation.
- **US-AV-F09** — `AudienceResolver` (role/group/relational → topics) + `EscalationScheduler`
  (ack-timeout fan-out).
- **US-AV-F10** — `notify.watch` / `notify.set_loudness` config tools (`{scope, level, duration}`
  → rules + channel bindings + expiry, scope-gated) + the loudness skill.
- **US-AV-F11** — Frontend `features/attention/`: bell+badge, Attention view, alert card/rollup,
  alert-stream hook, NotifyMe/Watch control, My Watches / Alert loudness, batch-dispose; toast +
  StatusDot extensions.

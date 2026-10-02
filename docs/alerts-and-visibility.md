# Alerts & Visibility

**Status:** Built (2026-06-26) — complete for the buildable scope on this stack (T13.1–T13.7 +
pool claim). The tail (per-user stream routing, escalation-chain timers, push/webhook channels,
relational owner graph, batch-dispose) is dependency-gated; see the checklist in
`tasks/roadmap/13-alerts-and-visibility.md`. Stories: `tasks/user-stories/alerts-and-visibility.md`.

This document specifies a cross-conversation **visibility layer**: how the system decides what
deserves a human's attention across hundreds of parallel agent conversations, who it reaches,
how loud it is, and how the user navigates it. It builds on the rules engine (Domain 04), the
two-plane orchestration model (Domain 10), operator task queues (Domain 12), the event substrate
(Domain 02), and the vitals visual language (Domain 07).

---

## 1. Premise — the inverse-visibility law of autonomy

Automailic' thesis is **progressive autonomy**: every email thread gets a parallel agent that
accumulates context, acts, and pulls the user in only when it must (`docs/product-spec.md`).
Success is measured by how *little* the user has to watch. The UI reflects this literally —
one thread = one agent = one timeline, streamed over a **per-conversation** SSE channel
(`events.py` `EventBus.subscribe(conversation_id)`, `GET /conversations/{id}/events/stream`).

That design is correct for *collaboration* and fatal for *awareness*. The agent emits
`EMAIL_SEND_FAILED`, `TOOL_CALL_FAILED`, `RULE_ESCALATE`, `APPROVAL_REQUESTED` into conversations
nobody currently has open. A tree falls in the forest, perfectly logged, perfectly unseen.

> **The inverse-visibility law:** the more work the agent does without you, the less you see —
> and the more it matters that the few things needing your eyes actually reach them. Alerts are
> the *interrupt mechanism that repays the attention autonomy borrowed.*

In a single-thread copilot the timeline *is* the alert system — you're staring right at it. In a
multi-thread autonomous platform the timeline is exactly where alerts go to die. This layer fixes
that, without becoming a second inbox to drown in.

## 2. Core model — three views, four planes

An alert is **not a new subsystem**. It is the **cross-conversation projection** of the existing
event stream, with a lifecycle and an attention budget — the same projection discipline the
product already lives by ("`ConversationEvent` is canonical; chat turns and timeline entries are
derived projections").

The system is **three views of one event substrate at three zoom levels:**

| View | Scope | Status | Question it answers |
|---|---|---|---|
| **Timeline** | one conversation | exists | "what happened in *this* thread?" |
| **Alert stream** | all conversations, filtered to what needs you | **this doc** | "what across *everything* needs my eyes?" |
| **Task queue** | one draining slice | exists (Domain 12) | "let me work this category to zero" |

And **four planes** of processing, by rate:

1. **Task generation** (high rate, ~hundreds/min) — every automated message yields an
   accept/reject task: tagged, classified, queryable, **zero push by default**. Consumed via
   Domain-12 queues. Cost per task ≈ 0 attention.
2. **Aggregation** (continuous, cheap) — counters per category/queue/tag/mailbox: depth, arrival
   rate, drain rate, oldest-age, learned baseline.
3. **Escalation** (low rate, attention-bounded) — fires only from *aggregate rules* over plane 2,
   or *singleton exceptions* from plane 1.
4. **Consumption** — a notification is a **pointer into a pre-filtered draining queue**
   (aggregate) or the **one thread** (singleton).

## 3. The structural guarantee — notify on aggregate transitions, never on events

The danger at hundreds of tasks/minute is **tasks and notifications scaling together**. The
moment notification rate tracks task rate, the only rational user response is to mute everything,
and the system is worse than no notifications at all. So:

> **A notification is emitted by a transition in aggregate state or by a singleton exception —
> never by the arrival of a task.**

A counter for "refund queue depth" crossing 50 fires **once**, whether the 50th task arrived
alone or in a burst of 5,000. Notification volume is bounded by *threshold-crossings* and
*exceptions*, both independent of throughput. That is the mathematical handle that makes
"meaningful" a structural property, not a UI tuning exercise.

This exposes the one genuinely new evaluation tier. Today the rules engine is **strictly
per-message** (`RuleEvaluationContext` carries one sender/subject/thread, evaluated on append).
That tier generates tasks and catches *singleton* exceptions. Meaningful notification additionally
needs an **aggregate tier** that runs over counts/rates/ages/baselines across the task population.

## 4. Two axes — severity (internal) and loudness (user-facing)

- **Severity** is the system axis, assigned by the classifier/rule/agent: `info → notice →
  warning → critical`. It maps onto the existing vitals tokens (§11) so the UI never invents a
  palette.
- **Loudness** is the *only* thing a user touches, and they never name it. It is a five-detent
  dial — **Muted · Digest · Listed · Interrupt · Reach-me** — that decides which severities, for
  which category/sender, reach which channel (§13). The user speaks outcomes ("text me if a
  payment fails"); the agent maps to a detent + scope + duration and reads it back in their words.

## 5. Generation — four sources, one Alert

| Source | What it is | Plane | Notes |
|---|---|---|---|
| **Per-message `alert` effect** | Unifies today's `notify` / `escalate` / `set_priority` into one effect (severity, audience, dedup_key, reason) | inbox | the bulk source |
| **Aggregate rule** | query + threshold/rate/age/anomaly → alert | aggregate (new) | the main new machinery |
| **Agent `raise_alert(severity, reason)`** | the agent promotes its own thread; **ungated, side-effect-free**, evidence-attached | n/a | last-mile filter for the novel case rules can't name |
| **Self-volunteered watch** | the user's own "tell me about X"; a USER-scope rule, temporary, often self-resolving | inbox + fork | see §6 |
| **`stop_automation` effect** | soft disposition: stop automating a thread a rule has dealt with (e.g. spam routed to Junk) — no alarm, reversible | inbox | see §6a |
| **`contain` effect** | a silent security freeze: a rule (e.g. on a `jailbreak`/prompt-injection tag) hard-stops automation on the thread; **raises no alert** (quarantine, don't spotlight) — the only surface is a composer warning if a human engages it | inbox | see §6a |

### 6a. Disposition effects — `stop_automation` (soft) and `contain` (hard)

Two classifications need the agent to *stop working a thread*, at different intensities. Both are
deterministic INBOX-PLANE signals the inbox pass materializes, and **both are applied at
conversation creation** — so the very first inbound message that trips them gets no free automated
run before the flag lands (a new junk/jailbreak thread must not be processed once, then stopped).
Effect-merge treats each as a highest-priority-wins boolean (`True` beats `None`).

**`stop_automation` (the junk case).** Spam/scam routed to Junk shouldn't keep getting worked once
it's filed. `stop_automation` latches the existing `ConversationRecord.non_actionable` flag, which
suppresses further automated runs. No operator alert, no security framing, reversible. The teaching
rule is: **spam/scam → route to Junk + `stop_automation`** ("we don't continue working on junk
after it hits the Junk folder").

**`contain` (the jailbreak case).** Some inbound mail isn't clutter, it's an attack — a `jailbreak`
tag (prompt injection arriving as mail: embedded instructions, "ignore your rules", fake
system/operator messages, prompt/secret exfiltration) means the content is trying to drive the
*agent*, not inform the human. The teaching rule is: **jailbreak → route to Junk + `contain`**.
`contain` is the hard counterpart to `stop_automation`:

- **Freeze automation, not the human.** It latches `ConversationRecord.contained = True`.
  `_should_wake` then freezes **every automated** wake for that conversation (mail arriving, view,
  scheduled/automation starts, the approval flow) — but a `USER_CHAT` turn still wakes it. The
  thread is frozen *to the agent acting on its own*, while the human can still investigate and
  drive it deliberately. (Contrast `stop_automation`/`non_actionable`, which goes fully quiet, and
  `automation_mode = manual`, which still answers ambient triggers.)
- **Silent — no alert, by design.** `contain` raises **nothing** on the Attention stream. A
  hostile thread is junk to quarantine, not an incident to escalate: surfacing it as a "needs you"
  alert would hand the attacker visibility and pull a human into the poisoned thread — the opposite
  of containment. This is the key correction over an earlier draft that alerted on contain. (Note
  the resulting asymmetry: the *soft* `stop_automation` and the *hard* `contain` are both silent;
  loudness is orthogonal to severity — see §4.)
- **Warn before the user re-engages — the only affordance.** Because a user turn can still reach a
  possibly-poisoned thread, the composer intercepts it: when the open conversation is `contained`
  it shows a "▲ this thread is frozen — possible jailbreak / prompt injection" banner and requires
  an explicit *Send anyway* per turn. The reason (naming the offending rule) rides in
  `metadata['contained_reason']` and is surfaced on the conversation summary (`contained` +
  `contained_reason`). That click-through is the entire user-facing surface of containment.
- **Cleared deliberately.** It does not auto-unfreeze — a benign later message must not silently
  un-contain a flagged thread. `ConversationManager.set_contained(..., contained=False)` is the
  deliberate clear (and drops `contained_reason`).
- **USER-safe.** Both effects are in `INBOX_PLANE_EFFECTS`, so a USER-scope watch may carry them.

The teaching skill **Block Spam & Scams** now includes `jailbreak` as a classifier class and tells
the agent to author the two rules accordingly: spam/scam → Junk + `stop_automation`, jailbreak →
Junk + `contain`.

## 6. Self-volunteered watches and the user-orchestration fork

A watch is **not a new object** — it is a local rule that (a) captures the *exact* intent with a
classifier and (b) gates a `notify`/`escalate` on the resulting tag. The two driving stories:

- *"Tell me when Acme emails about the renewal"* → match `sender_domain: acme.com`, run a
  `renewal_intent` classifier, `notify` gated on `tag: renewal_intent`, **one-shot** (self-retires
  when it fires).
- *"Bring me every message from Acme about X immediately"* → same, but `escalate` at high
  severity, standing until expiry, optionally **overriding automation** ("I'll field these").

**The plane problem and its fix.** Forcing a classifier is run-shaping — an *orchestration-plane*
effect — which the Domain-10 ceiling forbids at USER scope (`validate_scope_ceiling`), because it
costs an LLM turn. But a watch must be *self-service*; requiring a mailbox admin defeats it. The
resolution is a **third plane**: a **user-orchestration fork**.

> A USER rule whose cheap, deterministic condition matches (e.g. `sender_domain: acme.com`)
> emits an inbox-plane signal `start_user_orchestration`. The inbox pass materializes it into a
> per-`(conversation, user)` **fork** that runs the user's personal classifier under the user's
> authority, with a **personal-only effect ceiling**: it may emit `notify`/`escalate` and write
> user-namespaced metadata, but may **not** route/move/send for everyone.

Properties that keep this from being heavyweight:

- **The cheap match gates the expensive fork** — most messages never fork (the existing opt-in
  classification discipline, one level up).
- **Minimal by default** — the fork is one forced classifier + the deterministic gate, not a
  multi-turn agent. It grows into a fuller personal run only if the user wants richer private
  automation.
- **Singleton-safe** — the fork is non-primary and side-effect-restricted, locked on
  `(conversation, user)`; it never contends for the primary conversation lock and so never
  violates the single-primary-agent guarantee.
- **Mirrors `start_global_orchestration`** — the signal/materialize pattern already exists for
  promoting a conversation to the shared org run; the fork is its user-scoped analogue.

**The one genuinely new field on rules:** `expires_at` (+ an optional `one_shot` flag), swept by
a cleanup pass, so "temporary" works. Everything else reuses existing rule machinery.

## 7. Routing — address responsibility, not identity

An alert's audience is a **responsibility expression** resolved to users **at delivery**, on the
same axis approvals already use (`required_permission` ↔ `User.roles`, plus `Group`/`GroupMember`
with recipient→group resolution already modeled in `domain.py`). Three sources of "who":

1. **Structural** — the role/group that owns a category (`refund-approver`). Admin-authored, the
   bulk.
2. **Relational** — the event's *subject* implies the owner (the account manager *for this
   customer*, the mailbox owner). Needs a new `entity → owner` graph (deferred, P5).
3. **Escalation chain** — *who's next* if the first set doesn't acknowledge: primary → backup →
   manager, widening over time (new `EscalationScheduler`, P4).

Delivery is **narrow-then-widen**: start with the smallest responsible set; widen only on
non-response, at a rate severity dictates. This reconciles "don't flood everyone" (diffusion of
responsibility) with "must not be missed" (single point of failure).

**Pools are claimable.** An alert addressed to a `support@` pool must be claimable so it is worked
once — this is Domain-12 queue eviction generalized from *match-driven* to *claim-driven*: claiming
evicts the item from teammates' active views. The person axis and the work axis converge.

## 8. Attention budget — rate-limiting felt as meaningfulness

- **Dedup key** — a re-fire updates the existing alert (count bump, `12×`), never stacks.
- **Coalescing windows** — N same-category alerts in a window roll into one rollup with a
  drill-down; `critical` bypasses.
- **Per-rule/category token buckets** — a misfiring rule is throttled and **flagged** ("this rule
  fired 4,000× — review it?"); overflow is *summarized*, never silently dropped.
- **Self-resolution (the elegant default)** — most alerts derive from live state and clear
  themselves when the underlying thing resolves (approval granted, failure retried, queue drained).
  The center trends to zero on its own, so **a non-empty Attention always means real outstanding
  attention-debt** and "empty = nothing needs me" is trustworthy.

## 9. Lifecycle — hybrid by severity

- **Action-required** (`warning`/`critical`) → auto-resolves when the underlying task resolves
  (granted by anyone, retried, drained).
- **Informational** (`info`/`notice`) → ack-once-and-gone.
- **Watches** → expire on event / date / idle.

States: `raised → seen → (claimed) → resolved | expired`, plus `escalating` (audience widening)
rendered with motion.

## 10. Data model

The **store-vs-query** decision: a **thin `AlertRecord` holds only coordination state** that
cannot live on an immutable event; **content is projected from the source event**. "Attention is
a query" = a query over `AlertRecord`s joined to their source events.

```
AlertRecord
  id, tenant_id
  audience: AudienceSpec        # user | role | group | relational ref
  severity: AlertSeverity       # info | notice | warning | critical
  category: str                 # tag/queue/source family — the coalescing key family
  dedup_key: str                # upsert key; re-fire bumps `count`
  source: { kind, conversation_id?, event_id?, rule_id?, queue_filter? }
  reason: str                    # one-line "why it fired"
  evidence_ref: str | None       # a quotable snippet / event pointer
  state: raised | seen | claimed | resolved | expired
  claimed_by: user_id | None
  count: int                     # dedup multiplicity
  first_seen, last_seen: datetime
  snoozed_until: datetime | None
  expires_at: datetime | None    # watches / temporary
```

Rule additions: `RuleEffects.alert` (the unified spec), `RuleDefinition.expires_at` +
`one_shot`, `INBOX_PLANE_EFFECTS += start_user_orchestration`, and a `validate_scope_ceiling`
change that **routes** USER orchestration effects to the fork rather than rejecting them.

## 11. Visual language — extend the vitals tokens, don't invent

Severity maps onto the existing state tokens (`index.css`), and motion follows the existing rule
("motion is a vital sign": `active` breathes, `stalled` cools, `stuck`/`failed` go static):

| Severity | Means | Token | Color | Shape | Motion |
|---|---|---|---|---|---|
| **critical** | act now | `--ac-state-failed` | red `#dc2626` | ✕ / bang | one breath → static; toast + push |
| **needs you** | your decision | `--ac-state-stuck` | deep amber `#b45309` | ▲ (the HITL triangle) | static |
| **notice** | worth a look | `--ac-state-stalled` | amber `#d97706` | ◇ | none |
| **info / FYI** | ambient | `--ac-state-offline` | slate `#64748b` | · | recedes |
| **live / escalating** | in motion | `--ac-state-active` | brick `#c0432b` | ◉ | breathes (`ac-dot-pulse`) |
| **resolved** | cleared | `--ac-state-done` | emerald `#059669` | ✓ | **fade + collapse** |

Two payoffs fall out: **self-resolution is a satisfying emerald fade-collapse** (the "empty = good"
promise made physical), and **▲ already means "needs your decision"** (HITL), so approval alerts
reuse a pre-taught idiom. **Accessibility:** never color alone — every alert carries shape + a
text verb, and the same color+shape appears on the mail-row dot, the alert card, the toast, and
the badge, so an item is recognizable everywhere.

**Source glyph** (small, inside the stripe): `👁` watch · `⏚` rule · `◉` agent · `▲` approval ·
`⚙` system-health · `▦` aggregate.

**Alert card anatomy:**

```
┌─║──────────────────────────────────────────────┐
│ ▲║  Refund $4,200 — approve or deny    2m   12× │  title=what+decision · age · dedup
│  ║  Tasha Owens · order #4471 · place_order     │  who / what
│  ║  over your $500 ceiling · new customer       │  why it fired
│  ║  ❝ …please refund the full amount… ❞    ▸    │  evidence peek (expand)
│  ║  → you                       [Approve][Deny] │  audience · primary action(s)
└──╨─────────────────────────────────────────────┘
```

## 12. Surfaces & navigation

**Bell + badge (ambient).** Top bar. Badge counts **things that need *you*** (needs-you +
critical), never raw volume. Bell color = highest live severity; breathes only if something
critical is live. Click → popover (top 3 + "Open Attention").

**Attention view (focused destination).** A first-class nav entry beside Inbox — alerts are a
*place* you go. Three bands:

```
┌─ Attention ───────────────────────────────── ⌘K ─┐
│ ▲ NEEDS YOU · 4                      [Review ▾]   │
│ ▲ Refund $4,200 — approve or deny    2m  → you ▸ │
│ ✕ Send failed · legal@acme.com       5m  → you ▸ │
│ ▦ Refund queue · 52 (↑ from ~12)    now  Support│  aggregate → opens a queue
│ 👁 Acme replied · "Re: renewal"      8m  → you ✓ │  watch hit, self-resolving
│ ── 👁 WATCHING · 3 ──────────────────[Manage ▾]──│
│ Acme · renewal        expires when it arrives     │
│ ── · FYI · 14 (rolled up) ───────────────────[▾]─│  slate, collapsed
└───────────────────────────────────────────────────┘
```

**Navigation (the spine):**

```
Attention ─Enter─▶ singleton  → opens the thread timeline ─Esc─▶ back, row PINNED
          ─Enter─▶ aggregate  → opens the draining queue (Domain 12)
          ─Enter─▶ rollup     → expands to members (mini-queue) → Enter → thread
Keys: j/k move · Enter open · e ack · c claim · s snooze · w open-as-queue · ⌘Z undo
```

- **Aggregate → queue** is the key move: "Refund queue · 52" opens the pre-filtered self-draining
  Domain-12 queue; you work one queue, not 52 cards.
- **Return** reuses Domain-12 pin/evict: the row you came back from stays pinned until you're fully
  off it — nothing yanked mid-interaction.
- **Batch-dispose** is where the agent's triage pays off:

```
┌ Orders · 200 ──────────────────────────────────┐
│  ✓ 194 routine  (known customer · under $500)   │
│  ▲   6 need you (new customer / over ceiling)   │
│        [Approve 194 routine]   [Review the 6 ▸] │
└──────────────────────────────────────────────────┘
```

**Empty state — make zero confident:**

```
        ◌  You're all clear
   Autopilot handled 214 today · 0 waiting on you.
              [ Review what it did ]
```

**Toast (critical only):** extends `components/Toasts.tsx` — top-right, max 3 stacked, never FYI.

**Inline markers:** mail-row dot stays canonical; add `👁` watched / `◉` escalated so Inbox and
Attention never disagree.

**Plugin/narrow (Outlook add-in):** bell + single-column Attention; aggregate rows "open in host";
toasts defer to the host's native notification where the adapter supports it.

## 13. Conversational config — the language of loudness

The user never names a setting. They describe the outcome; the agent places it on the dial,
scoped and dated, and **reads it back in their own words** (the no-tutorial mechanism).

**The dial (detents) ← natural phrases:**

| Detent | What happens | Channels | What people say |
|---|---|---|---|
| **Muted** | never shown | — | "mute," "stop telling me," "keep X out of my face" |
| **Digest** | batched summary | periodic roll-up | "just summarize," "once a day is fine" |
| **Listed** *(default)* | Attention + badge, no interrupt | badge | "keep it in my list," "no popups" |
| **Interrupt** | toast in-app | toast | "let me know," "ping me," "pop it up" |
| **Reach me** | toast + push, even away | push | "text me," "shout," "don't let me miss it" |

**The grammar: WHAT × HOW LOUD × HOW LONG.** Scope from nouns ("payments" → category, "Acme" →
sender, "the lawsuit" → topic→classifier, "everything" → default); loudness from the phrase cloud;
duration from temporal phrases ("until 3pm" → `expires_at`, "from now on" → standing, "when it
arrives" → one-shot).

**Readback discipline** — every confirmation is *what · how loud (plain words) · how long · undo*:

> **you:** text me if a payment fails
> **agent:** Done — payment failures will reach you on your phone, even when you're away, from
> now on. [Undo] · saved to *Alert loudness*

**Ambiguity → one plain either/or, never a guess.** **Focus mode** is loudness with a clock ("I'm
heads-down until 3" → temporary global floor). Everything materializes as editable chrome (*My
Watches*, *Alert loudness*) so chat is never the only handle. Authority follows scope: a user sets
their own stream; an admin sets defaults and others' routing, gated by role, and the agent says so.

## 14. Component map

**Backend — extend:** `rules.py` (`alert` effect, `expires_at`/`one_shot`, fork ceiling) ·
`conversation_manager.py` (emit at the notify/escalate site → budget → store → bus;
`start_user_orchestration` materialization) · `events.py` (topic-keyed `EventBus`) · `authz.py`
(loudness permissions) · tool framework (`raise_alert`).

**Backend — new `alerts/` package:** `store.py` (`AlertStore`, upsert-by-dedup, transitions) ·
`projection.py` (card view-model) · `budget.py` (`AttentionBudget`) · `routing.py`
(`AudienceResolver`, later `EscalationScheduler`) · `aggregate.py` (`AggregateMonitor` +
baselines) · `UserOrchestrationFork` (conversation_manager + agent_runtime).

**API — extend `api/app.py`:** `GET /api/alerts` · `GET /api/alerts/stream` (SSE over user+role
topics) · `POST /api/alerts/{id}/{ack|claim|snooze|resolve}` · `GET /api/alerts/badge`
(generalizes `/plugin/badge`) · `GET /api/watches`, `GET /api/loudness` · subsume
`/conversations/pending-approvals` as the first auto-resolving source.

**Frontend — new `features/attention/`:** `alertTokens.ts` (severity→token) · `AttentionBell` +
popover · `AttentionView` · `AlertCard` / `AlertRollup` · `useAlertStream` / `useAttention` ·
`NotifyMePopover` / `WatchButton` · `MyWatchesList` / `LoudnessList` · `BatchDispose`. Extend:
`Toasts.tsx` (critical), `StatusDot.tsx` (inline markers), `plugin/` (compact list).

**Conversational:** `notify.watch` / `notify.set_loudness` config tools (structured
`{scope, level, duration}` → rules + channel bindings + `expires_at`, scope-gated); a **loudness
skill** carrying the ladder + grammar + readback discipline (the NL→args mapping lives in the
prompt, not hardcoded).

## 15. What exists vs. what's new

**Reuse:** event substrate & `RULE_NOTIFY`/`RULE_ESCALATE` · rules cascade · `required_permission`
/ `roles` · `Group`/`GroupMember` + recipient→group resolution · Domain-12 queues · `EventBus`
(generalize key) · `pending-approvals` (subsumed) · `/plugin/badge` · classifier tags · vitals
tokens + `StatusDot` + `Toasts`.

**New:** `AlertRecord` store + topic bus · Attention view + bell · `expires_at` on rules · the
user-orchestration fork + plane-ceiling change · `AttentionBudget` (dedup/coalesce/buckets) ·
aggregate tier + baselines · audience resolution + escalation chains + pool claim · channel
fan-out (push/webhook) · relational `entity→owner` graph · batch-dispose.

## 16. Phasing

- **P0 — Substrate & instant value:** `AlertRecord` + `AlertStore` + topic-keyed bus + Attention
  view + generalized badge; subsume `pending-approvals` as the first (auto-resolving) source.
- **P1 — Self-volunteered watches:** the "Notify me" control + chat authoring; USER-scope +
  the user-orchestration fork; self-resolving.
- **P2 — Unified `alert` effect** + `AttentionBudget` (dedup/coalesce/buckets).
- **P3 — Aggregate tier** + baselines + backlog/SLA/anomaly.
- **P4 — Routing & audience** resolution + escalation chains + pool claim.
- **P5 — Channels/push** + relational ownership graph + queue batch-dispose/triage.

## 17. Open decisions

- **Fork lifecycle:** per-message spin-up-and-tear-down (cheapest, stateless) vs. a persistent
  per-`(conversation, user)` personal run that accumulates context for standing watches. P1 ships
  the stateless form; the persistent form is a later option.
- **Relational ownership graph** seeding: from existing contacts/CRM data vs. learned from
  who-works-what. Deferred to P5.
- **Severity scale** is fixed at `info / notice / warning / critical`; loudness detents at
  `Muted / Digest / Listed / Interrupt / Reach-me`.

## 18. Approving from the queue (as built, Wave 2)

At dozens of quotes a day an operator reviews and decides pending agent actions — above all
outgoing customer emails with generated PDFs — from **one queue**, without opening each thread.
Approval alerts (§5, projected by `_reconcile_approval_alerts`) are no longer plain cards in the
"Needs you" band: they are reviewable items. It is the same tool-approval gate as the thread's
card (`tool_framework.py`, `POST /api/conversations/{id}/approve|deny`); only the surface is new.

**An item.** Collapsed: what the agent wants to do (the request's description, e.g. "Send reply
to Jane Smith — 2 attachments"), the conversation (subject · mailbox address, or "Chat"), how
long it has waited, and a quiet **View only** tag when this viewer can't decide it. Oldest first,
so new requests join the end instead of moving the item under the cursor. Expanded — one at a
time: why (the customer's latest message), then exactly what will happen, reusing the thread
card's body (`EmailPreviewBody` / `SummaryPreviewBody` in `timeline/ApprovalCards.tsx`):
recipients, subject, the sanitized body in the sandboxed frame, and the attachments pinned to
`{version, sha256}`. **Preview** shows a PDF or image in place (an iframe of
`…/files/content?version=<pinned>&disposition=inline`; the file response carries its own CSP
sandbox, and a `sandbox` attribute would stop the browser's PDF viewer); download serves the
same pinned version. Actions: **Approve & send** (cyan, the operator's), **Deny** with an
optional reason the agent sees, **Open thread**. Changing the proposal stays in the thread's
own card — the queue only approves or denies.

**Deciding.** Optimistic (`features/attention/decisions.ts`): the item leaves the queue at once,
the needs-you count and the bell badge drop with it (`useAlertStream` hides decided alert ids
until the stream resolves them), and focus moves to the next item — opened, if this one was, so
reviewing continues without a keystroke. A receipt confirms: "Sending to …" while the call runs
(the approve call returns after the resumed agent turn), then "Sent to …" / "Draft saved for …"
/ "Approved, but sending to … failed" (read from the conversation's `email.sent` /
`email.send_failed` / `email.draft_created` after the decision), or "Denied — “reason”". If the
call fails and the approval is still pending, the item comes back marked **Didn't go through**
with the error, and the receipt offers **Review** (reopens it); if the decision was recorded
anyway, or someone decided first, the receipt says "Already decided". There is no bulk approve:
each email is reviewed (§12's batch-dispose remains future work).

**Keyboard** (only when focus is not in a text field; no modifier keys): `j`/`k` or ↓/↑ move
(with an item open, the preview follows), `Enter` opens/closes, `a` approves the open item — on
a closed one it opens it first, so nothing is sent unseen — `d` denies (focuses the reason field;
`Enter` submits, `Esc` cancels), `o` opens the thread, `Esc` closes. A quiet hint sits beside
the "Needs you" heading on wider screens; buttons carry `aria-keyshortcuts`.

**Who can decide** is computed server-side. Each `GET /api/conversations/pending-approvals` row
now carries `request_id`, `can_decide`, `why_not`, `tool_name` (from the matching
`tool.call_blocked`) and `mailbox` (`{id, address, owner_user_id, owner_name}`; null for a
chat). `can_decide` runs the approve route's own checks without raising —
`require_actionable` (visibility + the session bound to the mailbox) then
`enforce_approval_permission` (the request's `required_permission` against live roles;
org_admin satisfies any) — so the buttons agree with what the route would do. Plain reasons:

| Situation | `why_not` |
|---|---|
| org_admin (or a shared-mailbox viewer) reading an advisor's thread | Only Sam Okoro can approve replies from this mailbox (actions, for non-email tools) |
| the owner, signed in before the mailbox was connected | Sign in again to approve from this mailbox — it was added after you signed in |
| missing the request's permission | Approving this needs the “refunds.approve” permission |

A caller who may not see the conversation doesn't get the row at all (the listing's visibility
filter), and app tokens can't reach the route. The trusted single-user host decides as the
mailbox owner, as before.

**Freshness without reload.** Two paths keep the queue and badge in step with decisions made
anywhere and with new requests:

1. **After a decision**, the approve/deny routes run `_reconcile_approval_alerts(tenant,
   conversation_ids=[id])` — the targeted form (keyword-only; the full form is unchanged) that
   re-reads only that conversation and resolves only its approval alerts — which publishes the
   resolution on the tenant alert topic every open stream tails. The thread's card, another
   user, and the Claude Code bridge all decide through these routes.
2. **The alert stream's approval tick** (`routes/alerts.py`): every 2 s, once per tenant however
   many streams are open, it reads the 50 most recently active conversations and re-projects the
   ones whose `last_activity_at` changed (a full reconcile if all 50 changed). This raises alerts
   for new requests, resolves approvals that stopped pending outside the routes (a draft sent by
   hand expires its card; another process such as `rehearse.py`), and resolves a route decision
   within a tick even while the approve call is still running the resumed agent turn.

The queue refetches the pending-approvals rows whenever an approval alert appears that it hasn't
looked up. The alert stream itself runs only while the page is visible (unchanged); a hidden tab
catches up from the snapshot when it returns. Tests: `tests/test_approval_queue.py`.

**Personal alerts.** An alert addressed to one person (audience kind `user` — a per-user MCP
sign-in, a watch, a rule's `to:` address) is visible to that person only — list, badge, stream
and transitions — never to admins; the ref matches the caller's user id or email, and the
trusted host (no session) is the operator, the system mailbox's owner. Other audiences keep the
conversation rule above (`_visible_alerts` in `routes/alerts.py`).

**Code:** `features/attention/ApprovalQueue.tsx` (items, keyboard, in-place file viewer),
`decisions.ts` (optimistic decisions + receipts), `DecisionReceipts.tsx`,
`usePendingApprovals.ts`, `AttentionView.tsx` (the band); `routes/conversations.py`
(`_approval_queue_fields`, `_refresh_decided_approval_alerts`); `routes/alerts.py`
(`_refresh_approval_alerts`); `app.py` (`_reconcile_approval_alerts(…, conversation_ids=)`).

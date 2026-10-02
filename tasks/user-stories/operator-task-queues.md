# Operator Task Queues — Requirements

**Status:** Draft for implementation (2026-06-25). Builds on `docs/agentic-search.md` /
`tasks/user-stories/agentic-inbox-search.md`. Front-end-leaning: the query contract already
exists; the net-new behaviour is the **live, self-draining queue**.

**Thesis.** An agentic search isn't only a one-shot lookup — it's an **operator task queue**.
The same `search.query` that answers "which messages match X" produces a *working set* the
operator churns through: each row is a conversation needing action, and the queue **drains as
work completes**. A row that stops matching the query disappears — but not mid-interaction.
The operator works a conversation as long as they like; eviction happens **when they navigate
away**, so the queue stays honest without ever yanking focus out from under them.

**ID scheme:** `US-OTQ-##` (scenario/experience), `US-OTQ-F##` (net-new functional). The query
itself is **already covered** by `US-AIS-F01/F02`; this file adds the live-queue dimension.

---

## Scope Boundary

Per [[scope-boundary-domain-tools]]: this is the email/chat-automation surface only. The queue
is built entirely from the existing read-only `search.query` (stored messages + automation
state) plus the approval-gated `search.reveal` — **no new outbound or mutate capability**. The
"order" semantics belong to the operator's installed classifier and `place_order` tool, not to
search; search only filters on the tag and the pending-tool name they produce.

---

## Driving scenario — the order-approval queue

> An operator runs a classifier that tags inbound messages that are **placing an order**. They
> have installed a `place_order` tool that, in the current config, **requires approval**. At the
> start of their shift they want a queue: *every conversation from the last day that is awaiting
> their acceptance on `place_order`.* They want it as plain search results they can work down.
> They can open a conversation and interact with it as much as they want; but once a
> conversation no longer satisfies the query — typically because they've **approved its
> `place_order`** — it should drop out of the queue **as they navigate away from it**.

This decomposes into **one** `search.query` call over the existing contract:

```jsonc
search.query({
  "tags": ["order"],            // the classifier's "placing an order" signal
  "awaiting_approval": true,    // WAITING_APPROVAL + pending_approvals > 0
  "pending_tool": "place_order",// sub-filter the task queue to this blocked tool
  "since": "1d"                 // arrived in the last day
})
```

No new query facet is required — this scenario **validates** the `awaiting_approval` +
`pending_tool` + `tags` + `since` shape already specified for search. What's new is what
happens *after* the results render.

---

## Epic A — The queue as a working set (experience)

- **US-OTQ-01** — As an operator, I run a query that combines a **classifier tag**
  (`order`), an **awaiting-approval** filter, a **specific pending tool** (`place_order`),
  and a **time window** (last day), and the results render as my task queue — one row per
  conversation needing my acceptance. *(reuses `US-AIS-F01/F02`)*
- **US-OTQ-02** — As an operator, each row shows enough to triage without opening it:
  subject, sender, date, the order tag, and that `place_order` is the action awaiting me.
  *(parity with `US-AIS-07`)*
- **US-OTQ-03** — As an operator, I can **open any row and work the conversation freely** —
  read the full thread, chat with the agent, inspect the pending call, approve or deny
  `place_order` — without the queue reshuffling under me while I'm focused on that row.
- **US-OTQ-04** — As an operator, the queue is a **list I clear**, not a static report:
  approving an order is the act that removes it. The queue's job is to shrink to empty as I
  finish my shift's orders.

## Epic B — Live re-evaluation on navigation (experience — the net-new behaviour)

- **US-OTQ-05** — As an operator, when I **navigate away from a conversation** back to the
  queue (or from one row to the next), any conversation that **no longer satisfies the
  query disappears** — the row I just approved is gone when I return to the list. *(the core
  requirement)*
- **US-OTQ-06** — As an operator, eviction happens at **navigation boundaries, never
  mid-interaction**: the conversation I currently have open is **pinned** even if my own
  action (approving) just made it stop matching — it only leaves once I move off it. No row
  is ever pulled out from under my cursor.
- **US-OTQ-07** — As an operator, the queue's membership reflects **current automation
  state**, not the snapshot from when I first ran the search: a conversation whose approval
  was satisfied elsewhere, whose window aged past `since`, or whose tag was removed is gone
  on the next navigation; I never act on a stale row.
- **US-OTQ-08** — As an operator, the queue is **ephemeral and disposable** — dismissing it
  with the `x` tears it down and returns me to where I was, exactly like any agentic search
  (`US-AIS-05`). I re-run it next shift; nothing persists.

## Epic C — Live-queue mechanics (functional)

- **US-OTQ-F01** — The result set is modeled as a **live membership query**, not a frozen
  array. Leaving a row or returning to the list **re-evaluates membership** by re-running the
  same `search.query` (same filter object captured at launch) and **diffs** the result:
  rows no longer present are evicted. *(re-run, don't cache)*
- **US-OTQ-F02** — The **currently-open conversation is pinned** through re-evaluation:
  even when it has dropped out of the fresh result set, it stays rendered (visibly marked
  "done"/"leaving") until the operator navigates off it, then is removed. *(US-OTQ-06)*
- **US-OTQ-F03** — Re-evaluation is **navigation-triggered, not a poll** (no timer
  churning the list while the operator reads). Triggers: row→list, row→row, and explicit
  refresh. *(stable focus, US-OTQ-03)*
- **US-OTQ-F04** — Approving `place_order` from inside a queued conversation transitions it
  out of `WAITING_APPROVAL`; because membership is recomputed against current automation
  state (`US-AIS-F02`'s `get_pending_approvals_all` join), the next re-evaluation naturally
  drops it. **No bespoke "remove on approve" wiring** — it falls out of re-running the query.
- **US-OTQ-F05** — The launched filter object is **retained on the search session**
  (alongside origin) so re-evaluation is exact and the agent need not re-derive it from
  natural language each time. *(deterministic membership)*

---

## Coverage — what exists vs. what's new

| Capability | Status | Where |
|---|---|---|
| `search.query` with `tags` + `awaiting_approval` + `pending_tool` + `since` | **Covered** | `US-AIS-F01/F02`, `docs/agentic-search.md` §4.2 |
| Open-tasks join exposing the blocked tool name | **Covered** | `US-AIS-F02`, `get_pending_approvals_all` |
| Render results as a task queue, per-row pending tool | **Covered** | `US-AIS-07/10` |
| Ephemeral session, `x` dismiss restores origin | **Covered** | `US-AIS-05`, `US-AIS-F09/F12` |
| **Live re-evaluation of membership on navigation** | **Net-new** | `US-OTQ-F01/F03` |
| **Pin the open row; evict only on navigate-away** | **Net-new** | `US-OTQ-F02`, `US-OTQ-06` |
| **Retain the launch filter for exact re-runs** | **Net-new** | `US-OTQ-F05` |

The backend `search.query` contract is unchanged — this is a **front-end behaviour** layered
over it: capture the filter, re-run on navigation, diff, pin the open row, evict the rest.

---

## Acceptance — driving scenario

1. Operator opens search, asks for "orders awaiting my approval on place_order from the last
   day" → agent calls `search.query({ tags:["order"], awaiting_approval:true,
   pending_tool:"place_order", since:"1d" })` (US-OTQ-01).
2. Queue renders, N rows, each marked as a `place_order` awaiting approval (US-OTQ-02).
3. Operator opens row 1, reads the thread, chats with the agent, **approves** `place_order`.
   Row 1 stays put while open — they're still on it (US-OTQ-03, US-OTQ-06).
4. Operator clicks row 2. On leaving row 1, membership is re-evaluated; row 1 no longer
   matches (`WAITING_APPROVAL` cleared) and **disappears** from the queue (US-OTQ-05,
   US-OTQ-F01/F04).
5. They work down the list; the queue **drains toward empty** as orders are approved
   (US-OTQ-04).
6. Operator hits `x` → queue torn down, back to their original folder (US-OTQ-08).

## Open questions

- **Insertion of new matches.** Re-evaluation naturally *could* surface orders that arrived
  after launch (a new inbound matching the same filter). The requirement is eviction; whether
  to also insert new rows on re-evaluation, or only ever shrink within a shift, is a product
  call — default proposed: **re-run is a full diff, so new matches appear too**, since the
  filter is "last day" and the operator expects a current queue.
- **"Done" affordance.** Whether an evicting row briefly shows a "cleared ✓" state before it
  leaves (US-OTQ-F02) or simply vanishes — a small UX polish, not a contract question.

## Related

- `tasks/user-stories/agentic-inbox-search.md` / `docs/agentic-search.md` — the search the
  queue is built on.
- `[[approval-authorization]]` — the gate `place_order` and `search.reveal` ride.
- `[[rules-engine-classifier-design]]` — the classifier that emits the `order` tag.
- `[[unified-mail-timeline-ui]]` — the timeline+chat reused when a queued row is opened.

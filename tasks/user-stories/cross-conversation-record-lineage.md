# Cross-Conversation Record Lineage

**Primary phase alignment:** Domain 09 (RAG retrieval, indexing, agentic QA), Domain 10 (multi-tenant / entity model)
**Secondary phase alignment:** 4.1 (message/event reading), 2.3 (agent runtime — tool-call events), 4.6 (tool registration)
**Related design:** `docs/rag-and-memory.md` (§3 retrieval, §4 entity/graph memory), `docs/agentic-search.md`
**Related stories:** tasks/user-stories/entity-resolution-on-inbound.md (US-ER-* — org resolution via the operator's resolver), tasks/user-stories/agentic-inbox-search.md, tasks/user-stories/quote-automation-functional-requirements.md (US-QAF-13 generated tools)

This is the story that joins **retrieval (read)** to **action (write)**. RAG can already
find a relevant past message; this adds the capabilities needed to (a) find the *right*
past conversation precisely when there is no shared identifier, and (b) trace that
conversation back to the **record that was produced**, so it can be acted on again.

The agent does **not** fire one fused query. It makes **three deliberate queries**,
narrowing by its own judgment between them:

1. **Individual** — did *this sender* place the order? (scope = the sender's address)
2. **Organization** — if not, did *anyone at their org* place it? (broaden: scope =
   the sender's domain, `*@acme.com`)
3. **Identifiers in the best hit** — having judged the strongest candidate from (1)/(2),
   search *that conversation chain* for the order's identifiers / the record it produced.

Then it **acts** (updates the record), approval-gated. This iterative, judgment-driven
shape is the point: the platform supplies precise, composable query scopes; the *agent*
decides how to narrow and which hit to trust.

## Persona and Background

The operator runs order intake over email. Orders are placed conversationally — a
customer emails details (items, quantities, a delivery note), the agent processes the
thread and at some point calls an **operator-integrated tool** (e.g. a
`create_order` / `qbo_sales_create_invoice`) that creates a record in the operator's
system and returns its **external id**. There is no order number in the email body.

Later, **a different person from the same organization** (a colleague, an assistant, a
finance contact) emails about that order, referencing it only by **details** — "the
pallet of valves we ordered last week, add two more." No id, no thread reference.

## Scope and Assumptions

- **Substrate, not application** (`[[scope-boundary-domain-tools]]`): the platform
  provides org-scoped retrieval and tool-call provenance reading. What "an order" *is*,
  which tool created it, where its id lives, and which tool updates it — that mapping is
  the operator's skill. The platform surfaces "tool `X` ran in conversation A and returned
  `{...}`"; it does not know that `{...}` is an order.
- Org resolution may use the platform default (email domain) **or** the operator's own
  resolver (`search_organizations` from US-ER) when registered.
- The acting step (updating the record) rides the standard approval gate
  (`[[approval-authorization]]`); recalled details obey recall governance
  (`docs/rag-and-memory.md` §5).
- **No fused queries.** Each query is one intent + one scope + filters + hybrid ranking;
  the agent composes across scopes by making separate calls and judging the results — the
  platform does not support OR-of-scopes, multi-intent, or sub-query composition
  (`docs/rag-and-memory.md` §2.8). The three queries below are three calls, by design.

---

## Epic A — Three Narrowing Queries

The three queries share one `search.query` contract; they differ only in the **scope**
the agent passes. Across all three: read-only, tenant-scoped, bounded to a small `k`
with a similarity floor, de-duplicated, and spanning both **email** and **agentic
conversation content** (a `types`/`source` param can isolate one) so an order is found
whether it lives in an email or a prior agent run.

### US-CRL-01: Query 1 — Scope to the Individual Sender

As the agent, I want to first look for the order under **this sender specifically** so
that the common case (the same person follows up) resolves with the tightest possible
scope and no collisions.

**Acceptance criteria**

- `search.query` accepts a participant/`from` filter matching an **exact address** (the
  referencing message's sender) combined with the order details (semantic/keyword) and a
  time window as hard `AND` filters.
- Returns a small, high-precision set; an empty/weak result is a valid signal to broaden
  (Query 2), not an error.

### US-CRL-02: Query 2 — Broaden to the Organization (Wildcard Domain)

As the agent, I want to broaden to **anyone at the sender's organization** when the
individual scope comes up empty, so that "same org, different person" still finds the
order — without a resolver or a separate entity table.

**Acceptance criteria**

- The same participant filter accepts a **wildcard domain** (`*@acme.com`); domain scope
  is the default org mechanism, backed by an indexed derived `from_domain` (efficient
  lookup, not a scan).
- Operator-supplied org resolution (`search_organizations`, US-ER) is an **opt-in**
  enrichment for fuzzier grouping (assistants, third parties), not a prerequisite.
- When more than one candidate survives, the agent surfaces a shortlist with
  distinguishing details rather than assuming the top hit (collision avoidance).

### US-CRL-03: Query 3 — Search the Best Hit's Conversation Chain for Identifiers

As the agent, having **judged the strongest candidate** from Query 1/2, I want to search
*that conversation chain* for the order's identifiers / the record it produced, so I can
recover what I need to act on.

**Acceptance criteria**

- `search.query` accepts a `conversation_ids` (the chosen chain) scope; the agent's
  selection of "the best hit" is its own judgment over the prior results, not a fixed
  top-1 rule.
- The query can target tool-call content (`source_type=tool_call`, filterable by
  `tool_name`) to locate the record-creating call, and message content for an identifier
  quoted in prose.
- Read-only and tenant-scoped; exact return-value recovery is the structured event read
  in US-CRL-04.

---

## Epic B — Record Lineage (Provenance)

### US-CRL-04: Recover the External Record Identifier

As the agent, I want to extract the **external record id** that a creating tool call
returned so that I can address the record in the operator's system.

**Acceptance criteria**

- A read-only provenance tool returns, for the chosen conversation, its tool-call events
  with `tool_name`, arguments, **result payload**, and timestamp (sourced from the
  persisted event log — `ToolCallStarted` / result events), filterable by tool name and
  bounded/paginated.
- The result exposes the creating call's **return value verbatim**, so a skill can read
  the id field it expects (the platform does not interpret which field is "the id").
- When no creating call is found in the scoped conversation(s), the agent reports that the
  record's origin could not be traced rather than fabricating an id.
- Read-only, tenant-scoped, side-effect free; recall governance applies to any sensitive
  values in the results.

---

## Epic C — Act on the Record

### US-CRL-05: Use the Recovered Record to Update the Order (Gated)

As the operator, I want the agent to update the existing order using the recovered id so
that the colleague's request modifies the right record instead of creating a duplicate.

**Acceptance criteria**

- The agent calls the operator's **update** tool with the recovered external id and the
  new details, through the normal tool framework and approval boundary.
- The action is approval-gated and visible in the timeline/audit, attributable to the
  conversation and the lineage trace that produced the id.
- If recovered details are governed-sensitive, surfacing them into the action passes the
  recall-reveal + egress gate (`docs/rag-and-memory.md` §5).

---

## What this story adds to the design (new substrate)

1. **Two-level participant scope** — the `from`/participant filter matches at two
   granularities so the agent can narrow then broaden: an **exact sender address**
   (Query 1, the individual) and a **wildcard domain** `*@acme.com` (Query 2, the org).
   This means the index needs a `from_address` field alongside the `from_domain` already
   built into `IndexItem` (the SearchService parses the wildcard to the right level).
   Operator `search_organizations` (US-ER) stays opt-in enrichment.
2. **Conversation-scoped query (Query 3)** — search bounded to a chosen `conversation_ids`
   (already supported by the index filter), optionally targeting `source_type=tool_call`
   to find the record-creating call.
3. **Tool-call provenance read ("record lineage")** — a read-only tool over the persisted
   event log that returns a conversation's tool calls + results verbatim, filterable by
   tool name. The bridge from RAG-read to action-write: recover the external id a prior
   tool call produced. *Substrate = "here are the calls and results"; meaning = operator
   skill maps it to an order + update tool.*

The shape itself is part of the design: **three composable query scopes, sequenced by
agent judgment** (individual → org → in-chain), not one fused retrieval. The platform
supplies precise scopes; the agent decides how to narrow and which hit to trust. All of
it honors the unopinionated boundary — the platform retrieves precisely and exposes
provenance; it never encodes what an order is or how to update one.

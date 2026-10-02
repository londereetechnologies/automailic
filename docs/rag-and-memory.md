# RAG, Retrieval & Memory

> **Status: design (2026-06-25).** Extends the Domain 09 roadmap
> (`tasks/roadmap/09-rag-retrieval-and-qa.md`) and the shipped agentic-search base
> (`docs/agentic-search.md`). Domain 09 locks the *retrieval* half (embed-at-ingest,
> pgvector/sqlite-vec, hybrid `search.query`, chat QA tools). This doc keeps those
> decisions and adds the dimension the roadmap does not cover: **memory** (open-ended,
> graph, entity-driven) and **governance of recallable secrets** — plus the
> search-engineering best practices each piece is built to.

---

## 0. Guiding principle — a substrate, not an application

Automailic ships **email + chat automation**, not a CRM, not a knowledge base
(`[[scope-boundary-domain-tools]]`). So the rule for everything below:

> **The platform owns the retrieval/memory _substrate and primitives_. It does not own
> the _policy_.** What is worth remembering, which entities matter, what an "order" or a
> "deal stage" is — that is application-specific and belongs in **user-installed skills**
> that call the substrate tools. We give them storage, embeddings, hybrid search, a
> generic memory store, entity anchoring, and governance. They bring the ontology.

| Layer | Platform builds (this design) | User brings (a skill) |
|---|---|---|
| Retrieval | embedder, vector index, indexer+ingest hook, hybrid `search.query`/`search.retrieve` | — |
| Memory store | `memory.write` / `memory.search` / `memory.forget` over the same index, scoped + governed | *what* to remember, *when*, decay/rollup policy |
| Entities | anchor memory to resolved contacts (`contacts.py`), `entity` filter on recall | the ontology (deal, ticket, order…) and extraction rules |
| Graph | node/edge **storage** + bounded `graph.traverse` | the schema of nodes/edges and the extraction that fills them |
| Governance | secret/PII classification, recall gating, egress guard, audit, forget | per-domain sensitivity labels (additive) |

A user who wants "track every order's status" installs a skill that defines the entity
schema and writes memories; the platform just stores, embeds, recalls, and governs. The
default install has mail RAG + generic memory + governance, and **no opinion** about
verticals.

---

## 1. Architecture at a glance

```
                          INGEST (best-effort hook, never blocks mail)
  inbound mail / rag.index_scan ──► chunk ──► classify(sensitivity) ──► embed ──► VectorIndex
        │                                                                    ▲   (kind=mail)
        │                                                                    │
  memory.write (agent/skill) ──► chunk ──► classify ──► embed ──────────────┘   (kind=memory)
                                                                                 (kind=entity)
                                              RETRIEVAL
  search.query / search.retrieve / memory.search
        │
        ├─ provider search (Graph/Gmail/IMAP)  ─┐
        ├─ keyword/FTS (tsvector / FTS5)        ├─► fuse (RRF) ─► metadata AND-filter
        └─ vector ANN (pgvector / sqlite-vec)   ─┘   + governance recall-filter ─► rank ─► highlight
                                                                                          │
                                                          results (snippet + spans + provenance + score)
```

One `VectorIndex` serves a single unified corpus discriminated by two dimensions, both
exposed as search params so a query can span everything or isolate a slice:

- **`kind`** — the storage family: `message | memory | entity`. (Memory recall and mail
  RAG are the *same* retrieval machine with a different `kind` pre-filter — no parallel
  embedding stacks.)
- **`source_type`** (within `kind=message`) — `email | agent_message | tool_call`. So
  **one search spans both real emails and agentic-conversation content** (agent turns and
  tool-call events), and a `types`/`source` param isolates one. Prose (`email`,
  `agent_message`) gets the vector + keyword legs; structured `tool_call` events are
  findable via the keyword + metadata legs (filter by `tool_name`/`conversation_id`) and
  read exactly via the event log (record lineage, §4.5). This aligns with the existing
  message-class model (`[[multi-tenant-automation-model]]`).

The substrate slots into seams that already exist:

- **Embedder** reuses the runtime's `openai_compatible` config shape
  (`runtime_bootstrap.py`: `base_url` + `secret_ref` resolved via `get_config`) — same
  pattern as the agent LLM, no new secret mechanism (R2).
- **Indexer** rides an additive `message_index_hook` after `upsert_message`
  (`conversation_manager.py:222,448`), guarded exactly like the inline-image `except` at
  `:1549` — *indexing failure must never break ingest*.
- **Best body** for chunking is `MessageRecord.unique_body` (already de-quoted/de-signed
  by `unique_content.py`) — quoted-reply noise is stripped before it ever hits a vector.
- **Hybrid search** swaps the candidate-selection inside the *existing* `SearchService`
  (`search_tools.py:431 _score`, `:219 _gather_candidates`) behind the **unchanged**
  output contract (D1).
- **Entities** reuse `ContactService` (`contacts.py` — resolve by normalized email); no
  parallel identity.
- **Recall gating** rides the tool-approval gate (`[[approval-authorization]]`,
  `[[admin-tool-gating]]`) and `risk.py` — no new auth model.

---

## 2. Search-engineering best practices → decisions

Each practice is stated, then mapped to a concrete choice for this codebase.

### 2.1 Vector / ANN search
- **Normalize + cosine.** Store L2-normalized embeddings; use cosine (`vector_cosine_ops`).
- **HNSW over IVFFlat.** The corpus grows by streaming ingest; HNSW needs no training and
  handles incremental inserts (IVFFlat needs a representative training set + periodic
  rebuild). Defaults `m=16, ef_construction=64`; tune `ef_search` per query
  (`SET LOCAL hnsw.ef_search`) to trade recall vs latency.
- **Version by model.** Persist `model_id` + `dim` on every row; queries filter to the
  active `model_id`. A model change ⇒ reindex into new rows, then atomically flip active
  model (no mixed-dimension comparisons — T09.7).
- **Over-fetch under filters.** ANN + a `WHERE` can under-return (the k nearest may be
  filtered out). Fetch `k × 4` then filter then truncate, or use pgvector 0.8 iterative
  scan. sqlite-vec is brute-force KNN — fine at small/medium corpus, just join metadata.

### 2.2 Keyword / full-text search
- **Postgres `tsvector` + GIN**, ranked by `ts_rank_cd`. **SQLite FTS5** + `bm25()`,
  porter stemming, prefix index. Maintain the FTS column by trigger/generated column so
  it never drifts from `unique_body`. This replaces today's naive `LIKE` evaluator
  (`base.py:37` notes the filtering is Python-side post-SQL today).

### 2.3 Boolean search
- Compile the agent-facing `text` DSL (`"quote OR estimate"`) to **`websearch_to_tsquery`**
  (pg) / **FTS5 `MATCH`** — injection-safe, parse-error-tolerant, supports `AND/OR/-/"…"`.
  Never hand raw agent text to SQL. Boolean and metadata filters always combine as `AND`.

### 2.4 Filtered metadata queries
- Tenant-leading composite **B-tree** on `(tenant_id, kind, date)`, `(tenant_id, mailbox_id)`;
  **GIN** on `tags`/`folders` arrays; **partial index** for hot predicates (e.g.
  `WHERE awaiting_approval`). Every query is tenant-scoped (existing invariant).
- The vector `query` accepts the *same* filter set `search.query` already exposes
  (mailbox/folder/tags/date/conversation) as the ANN **pre-filter** (roadmap contract).

### 2.5 pgvector / sqlite-vec specifics
- **pg:** `vector(dim)` (or `halfvec` at high dim to halve storage); HNSW with
  `vector_cosine_ops`; bump `maintenance_work_mem` + parallel workers for index build.
- **sqlite-vec:** `vec0` virtual table with auxiliary metadata columns + a join to the
  message/memory row; partition by `kind`. Shared contract test parametrized over both
  backends (roadmap T09.2 success criterion).

### 2.6 Hybrid search & fusion
- **RRF (Reciprocal Rank Fusion), `k≈60`, is the default fuser.** `score = Σ 1/(k+rank_i)`
  over each leg's ranking. It is score-scale-agnostic — critical here because we fuse up
  to **three** legs on incomparable scales: provider relevance (already rank-based,
  `search_tools.py:306`), local BM25/`ts_rank`, and vector cosine. Dedup by identity
  (`provider_message_id` / `agent_message_id`) before fusing. Weighted-normalized-sum is
  available as a tunable alternative but is brittle across scales.
- **Cross-encoder rerank** of the fused top-N is deferred (note as future; it's the
  highest-quality knob but adds a model dependency).
- Metadata filters are hard `AND` across *all* legs; governance recall-filter applies
  after fusion, before truncation (§5).

### 2.7 Results & hit highlights
- **Highlights:** `ts_headline` (pg) / `snippet()`+`highlight()` (FTS5) for keyword hits;
  for a vector hit, return the **best-scoring chunk** and a sentence window around it.
- **Additive output only.** Add `highlights: [{start,end}]` (or pre-marked snippet) and
  `provenance: {source, score}` to the result row. The `search.query` output schema is a
  *stable contract* — adding fields is safe because the search agent/UI ignore unknown
  keys; existing tests stay green (roadmap T09.5).
- Tiebreak by recency (already done, `search_tools.py:171`).

---

### 2.8 Non-goal: fused queries

A `search.query` call is **one intent + one scope + filters + hybrid ranking**. The
platform deliberately does **not** support *fused queries* — one call that combines
multiple distinct intents or disjoint scopes, or composes sub-queries. Composition across
scopes is the **agent's** job: it issues several queries and reasons over the results
(the three-query flow in `cross-conversation-record-lineage.md`). The boundary:

**Within one query (supported):**
- **Hybrid ranking** — vector + keyword + provider legs fused by RRF (§2.6). This fuses
  *ranking signals for one intent*, not intents.
- **Metadata filters** — mailbox / folder / tag / date / participant / conversation /
  `kind` / `source_type`, AND'd to narrow one result set (§2.4).
- **Boolean keyword operators** — `quote OR estimate`, `-spam` inside the `text` leg
  (§2.3). This combines *terms within the keyword leg*, not sub-queries.

**Across queries (the agent, not one call):**
- Disjoint scopes (individual **vs** org), multi-intent OR, "find X then within those
  find Y", cross-result joins — these are **separate tool calls** the agent sequences and
  judges between. No OR-of-scopes, no nested scope logic, no query DSL, no query planner.

Why: a single-intent/single-scope contract stays stable and simple, keeps RRF fusing
comparable signals (interpretable ranking), and keeps the agent in control of composition
— consistent with the agentic-search philosophy (`docs/agentic-search.md`).

## 3. Retrieval layer (Domain 09 — confirmed, with detail)

This section ratifies the roadmap's `rag/` package and adds the chunking/fusion
specifics above. No contract changes vs the roadmap; see T09.1–T09.7 there for tasks.

- `rag/embedder.py` — `Embedder` protocol + `OpenAICompatibleEmbedder` (R2), batched,
  typed "unavailable" error on credential/network failure → callers treat as
  *index-down*, never crash. Built async (`async def embed`) per `[[async-drivers-preference]]`.
- `rag/chunking.py` — split `unique_body` on paragraph/quote boundaries to the embedder's
  token budget with ~12% overlap; **subject is its own high-weight chunk**; content-hash
  each chunk to skip re-embed of unchanged text.
- `rag/index.py` — `VectorIndex` protocol (roadmap contract) **plus a `kind` field** on
  `IndexItem`/`query` so the same store serves mail/memory/entity.
- `rag/indexer.py` — `index_message`/`remove`/`reconcile`; best-effort, off the hot path
  (background task), idempotent on `(message_id, chunk_id, model_id)`, batched + retried.
- `search.query` hybrid path: provider → FTS → vector, fused by RRF, governance-filtered,
  highlighted. Falls back to today's term-overlap when no embedder/index configured (no
  hard dependency — roadmap D1).
- `rag.index_scan` (approval-gated admit/backfill), chat QA bundle (`search.query` /
  `search.launch` / `rules.simulate`) — exactly as roadmap T09.4/T09.6.

---

## 4. Memory layer (new — the roadmap does not cover this)

Memory is **a fourth tool surface on top of the same retrieval substrate**, not a new
store. A "memory" is a durable, tenant-scoped, embedded note that is not a mail message.

### 4.1 Data model
`memories` table (mirrors the index's metadata, `kind='memory'`):

```python
# domain.py
class MemoryRecord(DomainModel):
    id: str
    tenant_id: str
    scope: Literal["global", "mailbox", "conversation", "entity"]
    scope_id: str | None          # mailbox_id / conversation_id / entity_id
    entity_id: str | None         # resolved contact/entity anchor (§4.3)
    text: str                     # the fact
    source: Literal["agent", "skill", "user", "ingest"]
    source_ref: str | None        # message_id / conversation_id that grounds it
    confidence: float             # 0..1
    sensitivity: list[str]        # governance labels (§5) — same vocabulary as mail chunks
    supersedes: str | None        # prior memory id this replaces (audit chain)
    ttl: datetime | None          # optional expiry
    created_at / updated_at
```

Memories are chunked+embedded by the **same indexer** (`kind='memory'`), so recall is
semantic and honors the same metadata/governance filters as mail.

### 4.2 Open-ended memory — tools & hygiene
- `memory.write({text, scope, scope_id?, entity?, confidence?, ttl?, source_ref?})` —
  low-risk (writes the platform's own store, not mail). Classifies sensitivity on write
  (§5). Dedups against near-identical existing memories (cosine ≥ threshold) → updates +
  sets `supersedes` rather than appending, so the store doesn't balloon.
- `memory.search({query, scope?, entity?, k})` — read-only semantic recall; governance
  recall-filter applies (§5).
- `memory.forget({id | query})` — soft-delete + cascade vector `delete` (right-to-forget).
- **Hygiene (platform-default, conservative):** dedup on write, TTL expiry sweep in
  `reconcile`, supersede chains keep one live fact + audit. *Summarization/rollup of many
  memories into one is a policy* → exposed as an optional `memory.consolidate` a skill can
  drive, **off by default**.

### 4.3 Entity-driven memory
- **Reuse `ContactService`** (`contacts.py`) as the entity backbone: a memory's
  `entity_id` is a resolved contact (normalized email → contact). "What do I know about
  this sender?" = `memory.search(entity=<contact>)` + the entity's memory rollup.
- Mail chunks already carry `from`/recipients → the indexer can stamp `entity_id` on mail
  index rows too, so vector recall can be entity-scoped without a join.
- The **ontology beyond contacts** (is this entity a "customer", "vendor", "lead"?) is a
  user skill's concern — the platform only resolves and anchors.

### 4.4 Graph memory
- Storage primitives only: `graph_nodes(id, tenant_id, type, key, summary, embedding?)`
  and `graph_edges(tenant_id, src, dst, relation, weight, source_ref)`. Node `summary` is
  embeddable (`kind='entity'`) for semantic node lookup; edges are relational, traversed
  with a **bounded-depth recursive CTE** (pg) / iterative expansion (sqlite). No graph DB
  dependency — it's "graph memory," modeled relationally.
- Tools: `graph.upsert_node` / `graph.upsert_edge` / `graph.traverse({start, relation?,
  depth≤N})`. Bounded depth is mandatory (cycle/runaway guard).
- **Extraction is policy.** Turning a thread into `(Person)-(works_at)->(Org)` triples is
  the opinionated part → a user skill (optionally an off-by-default extraction classifier
  reusing `classifier.py`). The platform ships the graph *store + traverse*, not the
  extractor.

### 4.5 Organization scope & record lineage (driver: cross-conversation update)
Driving story: `tasks/user-stories/cross-conversation-record-lineage.md` — an order is
placed in conversation A (a tool call creates the record + returns its external id); later
a *different person from the same org* references it by **details only**, and the agent
must find A, recover the id, and update the record. Two substrate additions:

- **Two-level participant scope (not an entity table).** The `from`/participant filter
  matches at two granularities so the agent narrows then broadens: an **exact sender
  address** (the individual) and a **wildcard domain** `*@acme.com` (the org). No
  resolver, no org entity — backed by indexed `from_address` + `from_domain` on the index
  rows (the tool surface stays a wildcard, idiomatic — skill bundles already glob-match).
  Operator-supplied `search_organizations` (US-ER) is an **opt-in** enrichment for fuzzier
  grouping, not the default. Retrieval stays **high-precision**: participant + time-window
  as hard `AND` filters, small `k`, a similarity floor, dedup — surface a shortlist instead
  of guessing when more than one survives (collision avoidance).
  *(Index note: `IndexItem` ships with `from_domain`; `from_address` is added when the
  SearchService participant filter is wired.)*
- **Three queries, sequenced by agent judgment.** The agent does not fire one fused
  query — it issues three with progressively-different scope: **individual** (exact
  address) → **organization** (wildcard domain, on empty/weak) → **in-chain** (a chosen
  `conversation_ids`, optionally `source_type=tool_call`) to find the record. The platform
  supplies composable scopes; the *agent* decides how to narrow and which hit to trust.
  Driver: `tasks/user-stories/cross-conversation-record-lineage.md` (US-CRL-01..05).
- **Tool-call provenance read ("record lineage").** A read-only tool over the persisted
  event log returning a conversation's tool calls + results (`tool_name`, args, return
  value, ts), filterable by tool name. This is the **bridge from RAG-read to action-write**:
  it lets the agent recover the external id a prior creating call returned, then call the
  operator's update tool (approval-gated). The platform surfaces "tool `X` ran and returned
  `{…}`"; the skill knows that's an order and which field is the id.

### 4.6 Why this stays unopinionated
The platform exposes *verbs* (write/search/forget/upsert/traverse/lineage) and *scopes*
(global/mailbox/conversation/entity/org), never *nouns* (order, ticket, deal). A vertical
skill supplies the nouns and the policy and calls the verbs. Removing every user skill
leaves a working generic memory with no domain assumptions baked in.

---

## 5. Governance of recallable secrets (new — the critical section)

RAG's failure mode: mail and memory *will* contain credentials, MFA codes, PII, "the
gate code is 1234." Retrieval can resurface them to the agent and — worse — into an
outbound draft. Defense is layered; each layer reuses an existing mechanism.

**L0 — Never index true secrets.** Secure-input/`secret_ref` values live in the config
store (`get_config`), *never* the corpus. The indexer **excludes** config/secure-input
events and the secret store entirely. (Ties to `[[approval-authorization]]` + the
`secret_ref` mechanism at `agent_runtime.py:493`.)

**L1 — Classify at index time.** Before embedding, a detector (regex/entropy for
credentials & keys, PII patterns for SSN/card/etc.) stamps chunks/memories with
`sensitivity: ["credential"|"pii"|"financial"|...]` — the *same label vocabulary* used by
mail tags (`message_tags`, `metadata['tags']`). Optionally **embed a redacted form** so
the secret isn't even present in the vector's text payload (recall by *context*, reveal
gated). Detector is pluggable; user skills can add labels (additive).

**L2 — Recall filter (default-deny sensitive).** `search`/`memory.search` filter out
sensitive chunks **by default**. Surfacing them requires a distinct, approval-gated path:
`memory.recall_sensitive` (or `search.reveal` for mail) carries `required_permission` and
rides the standing tool-approval gate (`[[approval-authorization]]`, disabled
approve/deny when the role lacks it). The agent sees "N sensitive matches withheld" — it
knows they exist but must ask.

**L3 — Egress guard.** A check between *recall* and *outbound* (compose/send): sensitive
recalled content cannot flow into a draft/send without explicit human approval. Reuses
`risk.py` (`assess_tool`) + the approval gate + `net_guard.py` so a recalled credential
can't be silently exfiltrated in a reply.

**L4 — Audit + forget.** Every sensitive recall is logged (`logging_config.py`).
`memory.forget` + `reconcile` purge from the index (cascade vector `delete`) for
right-to-forget.

**L5 — Tenant + scope isolation.** Every query is `tenant_id`-scoped (existing invariant);
memory `scope`/`scope_id` further bound recall (a conversation-scoped memory never leaks
into another conversation's recall).

> Default posture: **secrets are stored-context-aware but recall-denied**; the agent can
> reason that "there is a credential on file" without the value, and only the gated path +
> human approval surfaces it. This is the genuinely new contribution beyond Domain 09 and
> should land *with* the memory layer, not after it.

---

## 6. Fit with intent, data model, and UI

- **Agent-controlled / agent-driven:** everything is a tool behind a skill bundle. Default
  chat gets the **Mail QA** bundle (`search.query`/`search.retrieve`/`search.launch`/
  `rules.simulate`); memory tools ship in a **Memory** bundle, auto-activated for chat,
  gated for mail agents like other skills (`builtin_skills.py` `activates` globs:
  `"memory.*"`, `"graph.*"`). Sensitive-recall + `rag.index_scan` are
  `side_effects`/`required_permission` so they hit the approval gate.
- **Data model:** one `VectorIndex` + a `kind` discriminator; `MemoryRecord`/graph tables
  are additive migrations alongside `message_embeddings` (T09.2). Entities reuse contacts.
  No change to `MessageRecord` (sensitivity rides `metadata['tags']`/index rows).
- **UI:** search surface already renders results + the search timeline (`docs/agentic-search.md`);
  add **highlight spans** (additive field) and a **"N sensitive results withheld"** affordance
  with an approve-to-reveal action on the existing approval widget. Memory is agent-facing
  in v1 (no dedicated panel); a later memory inspector is optional. All new in-flight/failed
  states use the shipped **Vitals** language (`[[vitals-feedback-design]]`) — index-down,
  embedding-slow, recall-gated all have defined feedback states.

---

## 7. Phased plan

Builds on the roadmap's WS-RAG-A…D and adds memory/governance streams. Integration order
strict; isolated worktrees off a committed base (agentic-search retro).

| Phase | Scope | Roadmap link |
|---|---|---|
| **R-A** Retrieval infra | embedder, `VectorIndex`(+`kind`), chunking, pg+sqlite stores | T09.1, T09.2 |
| **R-B** Indexer + ingest | `RagIndexer`, `message_index_hook` seam (coordinate Domain 01), reconcile, `rag.index_scan` | T09.3, T09.4 |
| **R-C** Hybrid + QA | RRF hybrid `search.query` (+FTS leg, highlights, provenance), Mail QA chat bundle, `search.launch`, `rules.simulate` | T09.5, T09.6 |
| **R-D** Ops | reindex CLI, index-health on healthcheck, model-change re-embed, resilience | T09.7 |
| **M-A** Memory store | `MemoryRecord`, migrations, `memory.write/search/forget`, dedup/TTL/supersede, Memory skill bundle | *new* |
| **M-B** Entity + graph | contact-anchored entity recall, `graph_nodes/edges`, `graph.upsert_*`/`graph.traverse` | *new* |
| **G** Governance | L0 exclude-secrets, L1 classify, L2 default-deny recall + gated reveal, L3 egress guard, L4 audit/forget | *new* |

**Sequencing:** R-A → R-B → R-C → R-D (retrieval first, it's the substrate). M-A lands on
the R-A index (same machine). **G must ship with M-A/R-C** — never expose recall (mail or
memory) without the default-deny + gated-reveal in place. M-B last (graph/entity richness
sits on a governed store).

---

## 8. Open decisions (flag, with a recommendation)

1. **Build memory now vs. design-now/retrieval-first.** *Recommend:* land R-A…R-D
   (retrieval, the roadmap's actual Domain 09 scope) first, then M/G as a fast follow on
   the same substrate. The memory contracts here are stable enough to build to.
2. **Sensitivity detector depth.** v1 = regex/entropy + a small PII set (cheap, local);
   a model-based PII classifier is a later accuracy upgrade. *Recommend:* ship the cheap
   detector with the gated-reveal gate — the *gate* is what matters, the detector can
   improve behind it.
3. **Cross-encoder rerank.** Deferred; RRF is the v1 fuser. Revisit if recall quality
   demands it.

## 9. Related
- `tasks/roadmap/09-rag-retrieval-and-qa.md` — the locked retrieval decisions + tasks.
- `docs/agentic-search.md` — the search surface, `search.query`/`reveal`, ephemeral kind.
- `[[approval-authorization]]` / `[[admin-tool-gating]]` — the gate sensitive recall rides.
- `[[email-representation-design]]` — `agent_message_id`, snippets, `unique_body`.
- `[[scope-boundary-domain-tools]]` — why memory ontology is a user skill.
- `[[async-drivers-preference]]` — embedder/index methods are `async def`.
- `[[vitals-feedback-design]]` — feedback states for index-down / embedding-slow / gated.

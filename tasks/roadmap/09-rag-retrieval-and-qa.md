# Domain 09 — RAG Retrieval, Indexing & Agentic QA

**Status:** Draft · **Priority:** P1 (depends on shipped agentic search + Domain 01 ingest) · **Parallel-safe with:** 05, 06, 08 · **Coordinate with:** 01 (ingest hook), 04 (rules simulate)

This domain turns the agentic search feature's "hybrid, index later" promise (`docs/agentic-search.md` D1) into a real retrieval-augmented layer: mail is **embedded and indexed as it is ingested**, an **admit/backfill tool** lets the agent pull-and-index arbitrary slices of the live mailserver, and the **chat agent** gains a query tool for open-ended QA, for handing the user off into a seeded search, and for running the **rules simulator** over relevant conversations.

It builds directly on what already shipped: the read-only `search.query` / `search.retrieve` / approval-gated `search.reveal` tools, the ephemeral `search` conversation kind, and `Persistence.search_messages` (the metadata/boolean corpus query). **Update (Domain 05 T05.D1):** `search.query` is now provider-first — content queries run the mailserver's own search (Graph/Gmail `full`, IMAP `basic`) over the whole mailbox, with local-index fallback — and a new **`search.retrieve`** tool performs the RAG read (top matches → actual bodies for the agent to extract from). This domain's job narrows to swapping the *candidate selection / ranking* behind those two tools for embedding/vector retrieval (the `semantic` path is still naive term-overlap, `search_tools.py`); the tool contracts and `search.retrieve` body-read seam are unchanged.

---

## Decisions (locked)

| # | Decision | Choice |
|---|----------|--------|
| R1 | Vector store | **pgvector** for the Postgres driver, **sqlite-vec** for the SQLite driver — aligned to whichever persistence backend is in use. |
| R2 | Embedding source | **Pluggable `Embedder` interface, default OpenAI-compatible** (`/embeddings` via the runtime's configurable base_url/secret_ref), with a local-model option behind config/extras. |
| R3 | Simulator (chat) | **Rules/classifier dry-run** as the initial implementation: the user passes or describes a conversation and the agent reports how the *current* rules + classifiers would process it. Reuses `rules.test` / `classifier.test` (`setup_tools.py:3361,3559`). Agent-response simulation is a later accuracy upgrade. |
| R4 | Corpus | Stored/ingested messages are indexed automatically at ingest; the **admit tool expands the corpus** by querying the live mailserver, materializing results through `ingest_message`, and indexing them (supersedes agentic-search D2's "stored only"). |

---

## Aggregated findings (current state)

| Severity | Finding | Evidence |
|----------|---------|----------|
| gap | No embedding/vector infra anywhere; `search.query` semantic ranking is term-overlap with an explicit "vector backend can slot in" seam. | `search_tools.py:227-249` |
| gap | No indexing hook at ingest. Messages are persisted via `upsert_message` in two paths but nothing indexes them. | `conversation_manager.py:199` (`_create_conversation_from_message`), `:407` (`ingest_message`) |
| gap | No backfill path to index the existing corpus or pull arbitrary live-mailserver slices into the index. | drivers expose `search_messages`/`list_messages` but nothing fans them into an index. |
| gap | Chat agent has no retrieval/QA tool and no way to hand the user into a seeded search or to dry-run rules over a conversation. | chat conversations load tools via skills/`active_tools`; no QA/handoff/simulate tool registered. |
| constraint | Runtime LLM provider is Anthropic/pydantic-ai (no embeddings API); an embedding endpoint is a separate concern. | `agent_runtime.py:15-17`, `runtime_bootstrap.py` |
| coordinate | `ingest/` and `conversation_manager.ingest_message` are owned by Domain 01's concurrent work; the index hook must be a minimal, additive seam. | `src/automailic/ingest/`, `conversation_manager.py:315` |

---

## Current state & maturity

**Maturity: Greenfield (on a shipped base).** The query *contract* and the search/chat surfaces exist; everything retrieval-augmented — embedder, vector store, indexer, backfill, hybrid ranking, chat QA tools — is unbuilt. The single behavioral change to existing code is swapping `search.query`'s `semantic` ranking for vector retrieval behind the same I/O schema.

---

## Key files

- `src/automailic/rag/` (**new package**) — `embedder.py`, `index.py`, `indexer.py`, `chunking.py`, `config.py`
- `src/automailic/persistence/base.py` — `VectorIndex` protocol + schema migration hooks
- `src/automailic/persistence/postgres_async.py` — pgvector implementation
- `src/automailic/persistence/sqlite.py` — sqlite-vec implementation
- `src/automailic/conversation_manager.py` — **seam only**: optional `message_index_hook` invoked after `upsert_message` (additive; coordinate with Domain 01)
- `src/automailic/search_tools.py` — `search.query` semantic path → hybrid vector retrieval; new `rag.index_scan`, `search.launch`, `rules.simulate` (or co-locate the chat tools in a new `qa_tools.py`)
- `src/automailic/builtin_skills.py` — a `Mail QA` chat skill bundle unlocking the chat-agent tools
- `src/automailic/api/app.py` — reuse `POST /api/search` for `search.launch` handoff; index health endpoint
- `src/automailic/cli.py` / app lifespan — corpus reconcile/reindex entrypoint
- `pyproject.toml` — `pgvector`, `sqlite-vec`, optional embedding extras

---

## Contracts (the seams to build to)

```python
# rag/embedder.py — R2
class Embedder(Protocol):
    model_id: str
    dimensions: int
    async def embed(self, texts: list[str]) -> list[list[float]]: ...

class OpenAICompatibleEmbedder:   # default; reuses base_url + secret_ref
    ...
def build_embedder(config: EmbeddingConfig) -> Embedder: ...   # default vs local

# rag/index.py — R1 (VectorIndex on the persistence protocol; pg + sqlite impls)
class VectorIndex(Protocol):
    async def upsert(self, items: list[IndexItem]) -> None: ...     # per-chunk vectors
    async def query(self, tenant_id: str, vector: list[float], *, k: int,
                    mailbox_ids=None, folders=None, tags=None,
                    since=None, until=None, conversation_ids=None,
                    ) -> list[VectorHit]: ...                       # ANN + metadata pre-filter
    async def delete(self, tenant_id: str, message_ids: list[str]) -> None: ...
# IndexItem: tenant_id, message_id, conversation_id, mailbox_id, chunk_id,
#            model_id, embedding, text, date, folders, tags
# VectorHit: message_id, conversation_id, chunk_id, score

# rag/indexer.py — the ingest hook target
class RagIndexer:
    async def index_message(self, message: MessageRecord) -> None: ...   # chunk→embed→upsert; best-effort
    async def remove(self, tenant_id: str, message_id: str) -> None: ...
    async def reconcile(self, tenant_id: str) -> IndexStats: ...         # backfill stored corpus

# conversation_manager seam (additive): ConversationManager(..., message_index_hook=None)
#   after upsert_message:  if self._message_index_hook: await self._message_index_hook(message_record)
```

**Hybrid retrieval (R4 / D1):** `search.query` with `semantic` set → embed the query, `VectorIndex.query` with the *same* metadata filters `search.query` already accepts (mailbox/folder/tags/date) as the ANN pre-filter, then merge/re-rank with the boolean `text` path. Output row schema (`agent_message_id, conversation_id, snippet, …, score`) is unchanged. No index/embedder configured → fall back to today's term-overlap (no hard dependency).

**New agent tools**
- `rag.index_scan` (admit/backfill, agent-callable) — args: `{ query?, folders?, mailbox_ids?, since?, until?, limit }`. Enumerates matching messages from the **live mailserver** (driver `search_messages`/`list_messages`), materializes each via `ingest_message` (so they enter the corpus identically to inbound mail), and indexes them. Side-effecting + potentially large → **approval-gated** by default. Returns `{ scanned, materialized, indexed, skipped }`.
- `search.query` for chat — the existing read-only tool, also unlocked for the chat agent (open-ended QA: query → read → answer inline).
- `search.launch` (chat handoff) — creates an ephemeral `search` conversation seeded with a query (the existing `POST /api/search` path) and returns a handle the UI uses to drop the user into the search surface (COLLAPSED bar + results) — "I set that search up for you." Reuses the shipped search-conversation machinery.
- `rules.simulate` (chat, R3) — args: `{ conversation_id }` or `{ query }` (RAG-select relevant conversations, then simulate each). Runs the existing `rules.test` + `classifier.test` dry-run and returns, per conversation, which rules would fire, in what order, and which tags classifiers would apply. Side-effect-free.

Chat tools are grouped into a `Mail QA` skill bundle in `builtin_skills.py`, auto-activated for the post-setup chat agent.

---

## Tasks

### T09.1 — Pluggable embedder (default OpenAI-compatible)
**Spec:** `rag/embedder.py` + `rag/config.py`: an `Embedder` protocol, an `OpenAICompatibleEmbedder` (POST `/embeddings` using a configurable `base_url` + `secret_ref` resolved via the existing secure-input/secret mechanism), an optional local embedder behind an extra, and `build_embedder(config)`. Batches inputs; surfaces `model_id`/`dimensions`. Network/credential failures raise a typed error callers can treat as "index unavailable."
**Motivation:** R2 — embeddings are the input to everything else; no vendor lock-in.
**Key files:** `rag/embedder.py`, `rag/config.py`, `runtime_bootstrap.py` (config), `pyproject.toml`.
**Success criteria:** A round-trip embed of a batch returns vectors of the advertised dimension; a missing endpoint degrades gracefully (no crash, "unavailable").
**Test plan:** `tests/test_rag_embedder.py` — fake HTTP endpoint; batch + dimension + failure-degradation assertions.
**Size:** M.

### T09.2 — Vector store: pgvector + sqlite-vec
**Spec:** `VectorIndex` protocol on the persistence layer with two implementations. Migration adds a `message_embeddings` table (tenant_id, message_id, conversation_id, mailbox_id, chunk_id, model_id, dim, embedding, text, date, folders, tags). Postgres uses `pgvector` (cosine ANN + B-tree/GIN on filter columns); SQLite uses `sqlite-vec` (vec0 virtual table + metadata join). `query` applies metadata pre-filters then ANN. `rag/chunking.py` splits message bodies into embed-sized chunks; query aggregates chunk hits to the best per message.
**Motivation:** R1 — the store retrieval reads from; must honor the same filters as `search.query`.
**Key files:** `persistence/base.py`, `persistence/postgres_async.py`, `persistence/sqlite.py`, `rag/index.py`, `rag/chunking.py`, `pyproject.toml`.
**Success criteria:** Upsert N chunked messages, query a vector with a tag+date filter, get the right messages ranked by cosine; identical semantics across both backends (shared contract test parametrized over sqlite + pg).
**Test plan:** `tests/test_rag_index_sqlite.py` (+ pg-guarded); chunk-aggregation + metadata-prefilter + delete tests.
**Size:** L.

### T09.3 — RagIndexer + ingest hook + corpus reconcile
**Spec:** `rag/indexer.py`: `index_message` (chunk→embed→upsert), `remove`, `reconcile` (backfill all stored messages missing/stale vs current `model_id`). Wire a **minimal additive seam** in `ConversationManager` — an optional `message_index_hook` callback invoked after `upsert_message` in both `ingest_message` and `_create_conversation_from_message`. Indexing is **best-effort and must never break ingestion** (mirror the existing inline-image `except` guard at `conversation_manager.py:1108`); offload embedding latency off the ingest path (background task / supervisor worker) with retry. App lifespan constructs the indexer and injects the hook; `reconcile` runs on startup and via CLI.
**Motivation:** "Index mail as it's ingested" — the core ask. The callback keeps coupling to Domain 01's code to one parameter + one call.
**Key files:** `rag/indexer.py`, `conversation_manager.py` (seam), `api/app.py` (lifespan wiring), `cli.py` (reindex), `persistence` (find-unindexed query).
**Success criteria:** A newly ingested message becomes retrievable via `search.query(semantic=…)` within the configured delay; ingestion still succeeds when the embedder is down; `reconcile` indexes a pre-existing corpus exactly once.
**Test plan:** `tests/test_rag_indexer.py` — fake embedder/index; assert hook fires on ingest, ingestion survives embedder failure, reconcile is idempotent.
**Size:** L. **Coordinate with Domain 01 before merging the seam.**

### T09.4 — `rag.index_scan` admit/backfill tool
**Spec:** Agent tool that enumerates the **live mailserver** by `{query, folders, mailbox_ids, since, until, limit}` via the driver, materializes each result through `ingest_message`, and indexes it. Bounded + paginated; approval-gated by default (`side_effects=true`); returns counts. Registered in the relevant skill bundle.
**Motivation:** "Admit tool to filter/query the mailserver and scan over/index the results" — lets the agent grow the corpus on demand beyond what arrived autonomously.
**Key files:** `search_tools.py` (or `qa_tools.py`), drivers (`search_messages`/`list_messages`), `conversation_manager.ingest_message`, `builtin_skills.py`.
**Success criteria:** Against a fake driver with scripted messages, a scan materializes + indexes exactly the filtered set, is approval-gated, and re-running doesn't double-index.
**Test plan:** `tests/test_rag_index_scan.py`.
**Size:** M.

### T09.5 — Hybrid vector retrieval behind `search.query`
**Spec:** Replace the `semantic` ranking in `search.query` with: embed the semantic query → `VectorIndex.query` using the tool's existing metadata filters as pre-filter → merge with the boolean `text` candidate set → re-rank. Output schema unchanged. Graceful fallback to term-overlap when no index/embedder. This upgrades the search agent automatically.
**Motivation:** Delivers D1's "vector backend slots in behind the unchanged contract."
**Key files:** `search_tools.py`, `rag/index.py`, `rag/embedder.py`.
**Success criteria:** A semantically-phrased query that shares no literal terms with the target message still surfaces it; metadata filters still constrain results; existing `search.query` tests stay green.
**Test plan:** extend `tests/test_search_service.py` with a semantic-recall case over a seeded index.
**Size:** M.

### T09.6 — Chat-agent QA tools (query / launch / simulate)
**Spec:** Unlock for the chat agent: `search.query` (read-only QA), `search.launch` (create a seeded ephemeral `search` conversation via `POST /api/search` and return a UI handle so the user is dropped into the search surface), and `rules.simulate` (R3 — dry-run rules + classifiers over a conversation id, or RAG-select then simulate). Group into a `Mail QA` skill bundle auto-activated for the post-setup chat agent. Frontend: handle the `search.launch` handle to navigate into the search bar; render `rules.simulate` output.
**Motivation:** "Chat agent should have a version of the query tool for open-ended QA, direct the user to a query like the search agent, and run the simulator over relevant conversations."
**Key files:** `qa_tools.py` (or `search_tools.py`), `builtin_skills.py`, `agent_runtime.py` (chat tool loading), `setup_tools.py` (reuse `rules.test`/`classifier.test`), `frontend/` (launch handoff + simulate rendering).
**Success criteria:** In a chat, the agent answers a corpus question with citations (query), offers and opens a search (launch), and reports what the current rules would do to a named conversation (simulate) — none of which mutate mail.
**Test plan:** `tests/test_qa_tools.py` — query QA path, launch creates a search conversation, simulate returns rule/classifier dry-run for a seeded conversation.
**Size:** L.

### T09.7 — Ops: reindex CLI, index health, resilience
**Spec:** A `reindex`/`reconcile` CLI command; an index-health field on the existing healthcheck (model_id, count, last-indexed, embedder reachability); backoff/retry + structured logging for embedding failures; a documented re-embed path when `model_id`/dimensions change.
**Motivation:** Operability — the index drifts (model changes, gaps) and needs a reconcile/repair story.
**Key files:** `cli.py`, `api/app.py` (health), `rag/indexer.py`, `logging_config.py`.
**Success criteria:** Operator can reindex from scratch; health surfaces a down embedder; a model change triggers a clean re-embed without duplicate rows.
**Test plan:** `tests/test_rag_ops.py`.
**Size:** S/M.

---

## Suggested work streams (for the later swarm)

- **WS-RAG-A** (T09.1, T09.2) — embedder + vector store + chunking (pure infra, no shared files). **Foundation; others build to its contract.**
- **WS-RAG-B** (T09.3, T09.4) — indexer + ingest seam + admit/backfill. **Coordinate the `conversation_manager` seam with Domain 01.**
- **WS-RAG-C** (T09.5, T09.6) — hybrid `search.query` + chat QA tools (backend) + frontend handoff/simulate rendering.
- **WS-RAG-D** (T09.7 + tests) — ops, health, resilience, cross-stream integration tests.

Integration order A → B → C → D. Run off a committed base in isolated worktrees (do **not** file-copy into a live working tree — see the agentic-search integration retro).

## Dependencies & relationships

- Builds on shipped **agentic search** (`docs/agentic-search.md`): `search.query`/`search.reveal`, ephemeral `search` kind, `search_messages`.
- **Domain 01** owns the ingest path the T09.3 hook rides — additive seam, coordinate before merge.
- **Domain 04** owns the rules/classifier dry-run `rules.simulate` reuses.
- Honors `[[scope-boundary-domain-tools]]`: retrieval/QA over mail only; no vertical/domain logic.

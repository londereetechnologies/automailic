"""Agentic inbox search tools — ``search.query`` / ``search.retrieve`` / ``search.reveal``.

WS-A / ``docs/agentic-search.md`` §4.2. A short-lived search agent loads only these
tools (gated behind the ``Search`` built-in skill, auto-activated for ``search``-kind
conversations).

- ``search.query`` returns an ordered result LIST. Content queries run the
  **mailserver's own search** (Graph/Gmail ``full``, IMAP ``basic``) so the whole
  mailbox is covered — not just ingested mail — and fall back to the local index;
  operational predicates (the awaiting-approval queue, our tags) stay local.
- ``search.retrieve`` is the RAG read: it runs the same retrieval, then pulls the
  ACTUAL message bodies of the top matches so the agent can read them for data
  extraction. The OUTPUT schema is the stable contract, so a vector/``pgvector``
  backend (roadmap Domain 09) can replace candidate selection without changing the
  agent or UI (design D1).
- ``search.reveal`` is the approval-gated action that asks the UI to surface a result.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

from markdownify import markdownify as _markdownify
from pydantic import Field

from automailic.conversation_manager import ConversationManager
from automailic.domain import MessageRecord, utc_now
from automailic.drivers.common import parse_from_header
from automailic.email import MessageListItem
from automailic.events import ApprovalRequestedPayload, EventType, ToolCallBlockedPayload
from automailic.message_ids import agent_message_id as compute_agent_message_id
from automailic.persistence.base import (
    AsyncPersistenceDriver,
    PersistenceNotFoundError,
    message_folders,
    message_tags,
)
from automailic.rag.embedder import EmbedderUnavailableError
from automailic.rag.index import KIND_MESSAGE, VectorIndex
from automailic.rag.indexer import EmbedderProvider
from automailic.visibility import access_for_tool_context  # Domain 14 — agent-side visibility

if TYPE_CHECKING:
    from automailic.drivers.manager import AsyncPersistedMailboxDriverManager
from automailic.tool_framework import (
    SKILL_GATED_TAG,
    ToolCategory,
    ToolDefinition,
    ToolExecutionContext,
    ToolRegistry,
    ToolSource,
)
from automailic.tool_schema import ToolInput

# Search-tool tag so the ``Search`` skill bundle's ``activates`` glob can gate them.
SEARCH_TOOL_TAG = SKILL_GATED_TAG
# Read-only search is part of holding the mailbox: available on every mail surface without
# a skill (a rule/scope override can still disable it). Only search.reveal stays gated.
SEARCH_READ_TAGS: list[str] = []

logger = logging.getLogger(__name__)

# How long a mail-server content search may take before search.query falls back to the
# local index. Well under the 60 s tool timeout so the fallback has time to answer.
_PROVIDER_SEARCH_TIMEOUT_SECONDS = 20.0

_RELATIVE_DAYS_RE = re.compile(r"^(\d+)\s*d$", re.IGNORECASE)


def _parse_since(value: str | None, *, now: datetime | None = None) -> datetime | None:
    """Parse the ``since`` argument: ISO8601, ``today``, ``yesterday``, or ``Nd``.

    Returns a tz-aware UTC datetime, or None when *value* is empty/unparseable
    (an unparseable bound is treated as "no lower bound" rather than an error, so
    a fuzzy agent query never hard-fails).
    """
    if value is None:
        return None
    text = value.strip().lower()
    if not text:
        return None
    reference = now or utc_now()
    if text == "today":
        return reference.replace(hour=0, minute=0, second=0, microsecond=0)
    if text == "yesterday":
        start = reference.replace(hour=0, minute=0, second=0, microsecond=0)
        return start - timedelta(days=1)
    match = _RELATIVE_DAYS_RE.match(text)
    if match is not None:
        return reference - timedelta(days=int(match.group(1)))
    return _parse_iso8601(value)


def _parse_iso8601(value: str | None) -> datetime | None:
    if value is None or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


@dataclass
class _QueryParams:
    text: str | None = None
    semantic: str | None = None
    sender: str | None = None
    tags: list[str] = field(default_factory=list)
    mailbox_ids: list[str] = field(default_factory=list)
    folders: list[str] = field(default_factory=list)
    since: datetime | None = None
    until: datetime | None = None
    awaiting_approval: bool = False
    pending_tool: str | None = None
    limit: int = 50


def _params_to_filter(params: "_QueryParams") -> dict[str, Any]:
    """Serialize resolved query params back to a replayable ``search.query`` filter dict
    (US-OTQ-F05). Dates are ISO strings; ``scope_to_origin`` is omitted because it is
    already resolved into ``folders``/``mailbox_ids``. Re-parsing this through
    ``_parse_params`` is idempotent."""
    return {
        "sender": params.sender,
        "text": params.text,
        "semantic": params.semantic,
        "tags": list(params.tags),
        "mailbox_ids": list(params.mailbox_ids),
        "folders": list(params.folders),
        "since": params.since.isoformat() if params.since else None,
        "until": params.until.isoformat() if params.until else None,
        "awaiting_approval": params.awaiting_approval,
        "pending_tool": params.pending_tool,
        "limit": params.limit,
    }


def _row_date(candidate: "_Candidate") -> datetime:
    if candidate.provider_item is not None:
        return candidate.provider_item.date
    return utc_now()


@dataclass
class _Candidate:
    """A single search hit, before it is shaped into an output row.

    ``record`` is our stored ``MessageRecord`` (present for indexed/ingested mail);
    ``provider_item`` is the mailserver's hit (present for provider-backed search).
    A provider hit we have also ingested carries BOTH.
    """

    mailbox_id: str
    score: float
    record: MessageRecord | None = None
    provider_item: MessageListItem | None = None
    pending_tool: str | None = None
    source: str = "index"  # "index" (local) | "mailserver" (provider)

    @property
    def provider_message_id(self) -> str | None:
        if self.provider_item is not None:
            return self.provider_item.provider_message_id
        if self.record is not None and self.record.provider_refs:
            return self.record.provider_refs[0].provider_message_id
        return None


class SearchService:
    """Backend for the agentic search tools (``search.query`` / ``search.retrieve``
    / ``search.reveal``).

    ``search.query`` is provider-first: when a text query targets a mailbox whose
    driver supports content search (Graph/Gmail ``full``, IMAP ``basic``), it runs
    the **mailserver's** search so the whole mailbox is covered — not just what we
    have ingested — and falls back to the local index otherwise. Operational
    predicates (awaiting-approval queue, our tags) stay local. ``search.retrieve``
    reuses the same retrieval and pulls the actual message bodies for the agent to
    read (the retrieval half of RAG; a vector backend slots in here later).
    """

    def __init__(
        self,
        persistence: AsyncPersistenceDriver,
        conversation_manager: ConversationManager,
        driver_manager: "AsyncPersistedMailboxDriverManager | None" = None,
        *,
        embedder_provider: "EmbedderProvider | None" = None,
        vector_index: VectorIndex | None = None,
    ) -> None:
        self._persistence = persistence
        self._conversation_manager = conversation_manager
        self._driver_manager = driver_manager
        # RAG hybrid retrieval (Domain 09 T09.5): when both are present and a query
        # carries a ``semantic`` intent, vector hits are RRF-fused with the
        # provider/keyword candidate set. The embedder is resolved per-tenant at query
        # time (lazy — picks up a mid-session embedding.configure). Absent either, ranking
        # falls back to the term-overlap `_score` — the output contract is unchanged (D1).
        self._embedder_provider = embedder_provider
        self._vector_index = vector_index

    async def query(self, args: dict[str, Any], ctx: ToolExecutionContext) -> dict[str, Any]:
        """Search the mailbox(es) and return an ordered result list.

        Provider-first for content queries; local index for operational predicates
        and as a fallback. Read-only.
        """
        params = self._parse_params(args, ctx)
        if not await self._scope_to_visibility(params, ctx):  # Domain 14
            return {"results": [], "total": 0, "truncated": False, "filter": _params_to_filter(params)}
        candidates = await self._gather_candidates(ctx.tenant_id, params)
        candidates.sort(key=lambda c: (c.score, c.record.date if c.record else _row_date(c)), reverse=True)
        total = len(candidates)
        top = candidates[: params.limit]
        return {
            "results": [self._row_from_candidate(c) for c in top],
            "total": total,
            "truncated": total > params.limit,
            # Echo the RESOLVED filter (scope_to_origin already baked into folders/
            # mailbox_ids, dates normalized to ISO) so an operator task queue can replay
            # this exact membership query without an agent turn (US-OTQ-F05). Re-parsing
            # this dict through `_parse_params` is idempotent.
            "filter": _params_to_filter(params),
        }

    async def retrieve(self, args: dict[str, Any], ctx: ToolExecutionContext) -> dict[str, Any]:
        """RAG retrieval: find the top matches, then pull their actual bodies so the
        agent can read them for data extraction (the retrieval half of RAG; a vector
        backend replaces candidate selection later without changing this contract)."""
        params = self._parse_params(args, ctx)
        params.limit = _coerce_limit(args.get("max_results"), default=5)
        max_chars = _coerce_limit(args.get("max_chars"), default=2000)
        if not await self._scope_to_visibility(params, ctx):  # Domain 14
            return {"documents": [], "total": 0}
        candidates = await self._gather_candidates(ctx.tenant_id, params)
        candidates.sort(key=lambda c: (c.score, c.record.date if c.record else _row_date(c)), reverse=True)
        documents = []
        for candidate in candidates[: params.limit]:
            row = self._row_from_candidate(candidate)
            row["body"] = await self._load_body(ctx.tenant_id, candidate, max_chars=max_chars)
            documents.append(row)
        return {"documents": documents, "total": len(documents)}

    def _parse_params(self, args: dict[str, Any], ctx: ToolExecutionContext) -> "_QueryParams":
        params = _QueryParams(
            text=_clean_str(args.get("text")),
            semantic=_clean_str(args.get("semantic")),
            sender=_clean_str(args.get("sender")),
            tags=_clean_str_list(args.get("tags")),
            mailbox_ids=_clean_str_list(args.get("mailbox_ids")),
            folders=_clean_str_list(args.get("folders")),
            since=_parse_since(_clean_str(args.get("since"))),
            until=_parse_iso8601(_clean_str(args.get("until"))),
            awaiting_approval=bool(args.get("awaiting_approval") or False),
            pending_tool=_clean_str(args.get("pending_tool")),
            limit=_coerce_limit(args.get("limit"), default=50),
        )
        # scope_to_origin narrows to the folder/mailbox the user was viewing when the
        # search started (seeded on the search conversation's metadata by WS-B).
        if bool(args.get("scope_to_origin") or False):
            origin = ctx.metadata.get("search_origin") or {}
            if origin.get("origin_folder") and not params.folders:
                params.folders = [str(origin["origin_folder"])]
            if origin.get("origin_mailbox_id") and not params.mailbox_ids:
                params.mailbox_ids = [str(origin["origin_mailbox_id"])]
        return params

    # --- Domain 14: agent-side visibility -------------------------------------------
    async def _scope_to_visibility(self, params: "_QueryParams", ctx: ToolExecutionContext) -> bool:
        """Confine the query to the mailboxes the conversation's owner may see: a mail thread
        its own mailbox, a chat or search conversation its owner's (org_admin: all). An
        explicit or origin-scoped ``mailbox_ids`` is narrowed to that set and an unscoped
        query pinned to it (an empty list would read as "every mailbox"). Covers the agent's
        search.query / search.retrieve and the agent-less requery, which all run through
        here. Returns False when nothing is visible."""
        access = await access_for_tool_context(ctx)
        if access is None or access.unrestricted:
            return True
        allowed = access.mailbox_ids
        params.mailbox_ids = sorted(set(params.mailbox_ids) & allowed) if params.mailbox_ids else sorted(allowed)
        return bool(params.mailbox_ids)

    async def _gather_candidates(self, tenant_id: str, params: "_QueryParams") -> list[_Candidate]:
        """Candidate set for a query: the provider/keyword base, RRF-fused with vector
        hits when a ``semantic`` intent is present and an index/embedder is configured.

        One query = one intent + one scope (no fused queries, design §2.8): the legs fuse
        *ranking signals* for the same query, not separate intents."""
        base = await self._base_candidates(tenant_id, params)
        vector = await self._vector_candidates(tenant_id, params)
        if not vector:
            return base
        return _rrf_merge([_ranked(base), _ranked(vector)], weights=[1.0, _RRF_VECTOR_WEIGHT])

    async def _vector_candidates(self, tenant_id: str, params: "_QueryParams") -> list[_Candidate]:
        """Embed the semantic intent and pull nearest stored messages, honoring the same
        metadata filters as the keyword path. Empty (→ no fusion) when the index/embedder
        is absent, no semantic intent was given, or the embedder is unavailable."""
        intent = params.semantic or params.text
        if not intent or self._embedder_provider is None or self._vector_index is None:
            return []
        embedder = await self._embedder_provider(tenant_id)
        if embedder is None:
            return []
        try:
            vectors = await embedder.embed([intent])
        except EmbedderUnavailableError:
            return []
        if not vectors or not vectors[0]:
            return []
        hits = await self._vector_index.query(
            tenant_id,
            vectors[0],
            k=max(params.limit, 50),
            kinds=[KIND_MESSAGE],
            mailbox_ids=params.mailbox_ids or None,
            folders=params.folders or None,
            tags=params.tags or None,
            since=params.since,
            until=params.until,
            model_id=embedder.model_id,
        )
        candidates: list[_Candidate] = []
        for hit in hits:
            try:
                record = await self._persistence.get_message(tenant_id, hit.doc_id)
            except PersistenceNotFoundError:
                continue
            candidates.append(
                _Candidate(mailbox_id=record.mailbox_id, score=hit.score, record=record, source="vector")
            )
        return candidates

    async def _base_candidates(self, tenant_id: str, params: "_QueryParams") -> list[_Candidate]:
        # Operational/tag predicates and tagless local matching can only be answered
        # from our own store; a pure content query against a search-capable mailbox
        # goes to the mailserver so the WHOLE mailbox is covered (not just ingested).
        provider_ok = (
            self._driver_manager is not None
            and bool(params.text)
            and not params.awaiting_approval
            and not params.tags
        )
        if provider_ok:
            provider = await self._provider_candidates(tenant_id, params)
            if provider is not None:
                return provider
        return await self._local_candidates(tenant_id, params)

    async def _local_candidates(self, tenant_id: str, params: "_QueryParams") -> list[_Candidate]:
        pending_by_conversation: dict[str, str] = {}
        conversation_filter: list[str] | None = None
        if params.awaiting_approval:
            pending_by_conversation = await self._pending_tools_by_conversation(tenant_id)
            if not pending_by_conversation:
                return []
            conversation_filter = list(pending_by_conversation.keys())
        messages = await self._persistence.search_messages(
            tenant_id,
            mailbox_ids=params.mailbox_ids or None,
            folders=params.folders or None,
            tags=params.tags or None,
            since=params.since,
            until=params.until,
            text=params.text,
            conversation_ids=conversation_filter,
            limit=max(params.limit, 200) * (4 if params.sender else 1),
        )
        candidates: list[_Candidate] = []
        # A keyword query must actually match; a semantic-only query with no embedder has
        # nothing better than term overlap, so it keeps the recency-ordered fallback.
        has_query = bool(params.text)
        for message in messages:
            if not _sender_matches(message, None, params.sender):
                continue
            pending_tool = pending_by_conversation.get(message.conversation_id)
            if params.awaiting_approval:
                if pending_tool is None:
                    continue
                if params.pending_tool and pending_tool != params.pending_tool:
                    continue
            score = self._score(message, text=params.text, semantic=params.semantic)
            if has_query and score <= 0.0 and not params.awaiting_approval:
                continue
            candidates.append(
                _Candidate(
                    mailbox_id=message.mailbox_id,
                    score=score,
                    record=message,
                    pending_tool=pending_tool,
                    source="index",
                )
            )
        return candidates

    async def _provider_candidates(
        self, tenant_id: str, params: "_QueryParams"
    ) -> list[_Candidate] | None:
        """Mailserver content search. Returns None (→ local fallback) when no target
        mailbox supports server-side search."""
        if not params.mailbox_ids:
            mailboxes = await self._persistence.list_mailboxes(tenant_id)
            target_ids = [m.id for m in mailboxes]
        else:
            target_ids = params.mailbox_ids
        folder = params.folders[0] if params.folders else None
        answered = False
        candidates: list[_Candidate] = []
        for mailbox_id in target_ids:
            try:
                driver = await self._driver_manager.get_driver(tenant_id, mailbox_id)  # type: ignore[union-attr]
                capabilities = driver.get_capabilities()
                if inspect.isawaitable(capabilities):
                    capabilities = await capabilities
                if getattr(capabilities, "search", "none") == "none":
                    continue
                # Bounded: a slow mail server must leave time for the local-index fallback
                # rather than run the whole tool call into its timeout and return nothing.
                items = await asyncio.wait_for(
                    driver.search_messages(mailbox_id, params.text or "", folder=folder),
                    timeout=_PROVIDER_SEARCH_TIMEOUT_SECONDS,
                )
            except Exception as exc:  # noqa: BLE001 - incl. TimeoutError: fall back below
                logger.warning(
                    "mail-server search failed for %s/%s (%s: %s); answering from the local index",
                    tenant_id, mailbox_id, type(exc).__name__, exc,
                )
                continue
            answered = True
            by_provider = await self._local_index_for(tenant_id, mailbox_id)
            count = len(items)
            for rank, item in enumerate(items):
                if not _sender_matches(by_provider.get(item.provider_message_id), item, params.sender):
                    continue
                if params.since and item.date < params.since:
                    continue
                if params.until and item.date > params.until:
                    continue
                # Preserve provider relevance order as the score.
                score = 1.0 - (rank / count) if count else 0.0
                candidates.append(
                    _Candidate(
                        mailbox_id=mailbox_id,
                        score=score,
                        record=by_provider.get(item.provider_message_id),
                        provider_item=item,
                        source="mailserver",
                    )
                )
        # No mail server answered (none can search, or every search failed): None sends the
        # caller to the local index, which is better than an empty result.
        return candidates if answered else None

    async def _local_index_for(self, tenant_id: str, mailbox_id: str) -> dict[str, MessageRecord]:
        """Map provider_message_id → our record, to enrich provider hits we've ingested."""
        records = await self._persistence.search_messages(
            tenant_id, mailbox_ids=[mailbox_id], limit=500
        )
        index: dict[str, MessageRecord] = {}
        for record in records:
            for ref in record.provider_refs:
                index[ref.provider_message_id] = record
        return index

    async def _load_body(self, tenant_id: str, candidate: _Candidate, *, max_chars: int) -> str:
        """Best body text for RAG: our rendered unique_body when ingested, else the
        mailserver body (converted to text)."""
        text: str | None = None
        if candidate.record is not None:
            text = candidate.record.unique_body or candidate.record.snippet
        if not text and candidate.provider_item is not None and self._driver_manager is not None:
            try:
                driver = await self._driver_manager.get_driver(tenant_id, candidate.mailbox_id)
                raw = await driver.get_message_body(
                    candidate.mailbox_id, candidate.provider_item.provider_message_id, format="html"
                )
                if raw:
                    text = _markdownify(raw) if "<" in raw else raw
            except Exception:
                text = None
        if not text:
            text = candidate.provider_item.snippet if candidate.provider_item else ""
        text = (text or "").strip()
        return text[:max_chars]

    def _row_from_candidate(self, candidate: _Candidate) -> dict[str, Any]:
        if candidate.record is not None:
            row = self._result_row(
                candidate.record, score=candidate.score, pending_tool=candidate.pending_tool
            )
            row["provider_message_id"] = candidate.provider_message_id
            row["source"] = candidate.source
            return row
        item = candidate.provider_item
        assert item is not None  # a candidate always has a record or a provider item
        return {
            "agent_message_id": None,
            "conversation_id": None,
            "mailbox_id": candidate.mailbox_id,
            "provider_message_id": item.provider_message_id,
            "subject": item.subject,
            "snippet": item.snippet,
            "summary": None,
            "brief": None,
            "from": item.from_address,
            "from_name": item.from_name,
            "date": item.date.isoformat(),
            "tags": [],
            "pending_tool": None,
            "score": round(candidate.score, 6),
            "source": candidate.source,
        }

    async def reveal(self, args: dict[str, Any], ctx: ToolExecutionContext) -> dict[str, Any]:
        """Approval-gated reveal of a single result (D4).

        ``side_effects=True`` on the tool definition makes this approval-gated by
        default; by the time this executor runs the approval has been granted.
        Returns a payload the UI listens for to expand + navigate to the message.
        """
        agent_message_id = _clean_str(args.get("agent_message_id"))
        if not agent_message_id:
            raise ValueError("agent_message_id is required")
        reason = _clean_str(args.get("reason"))
        return {
            "revealed": True,
            "agent_message_id": agent_message_id,
            "reason": reason,
        }

    async def _pending_tools_by_conversation(self, tenant_id: str) -> dict[str, str]:
        """Map conversation_id -> blocked tool name for live pending approvals.

        Joins ``get_pending_approvals_all`` (the standing approvals) with each
        conversation's ``TOOL_CALL_BLOCKED`` events to recover the tool name that
        is awaiting review (the approval event itself only carries the call id).
        """
        pending = await self._conversation_manager.get_pending_approvals_all(tenant_id)
        result: dict[str, str] = {}
        blocked_cache: dict[str, dict[str, str]] = {}
        for conversation, event in pending:
            payload = ApprovalRequestedPayload.model_validate(
                event.payload.model_dump(mode="json")
            )
            if payload.action_type != "tool_call" or payload.target_call_id is None:
                continue
            blocked = blocked_cache.get(conversation.id)
            if blocked is None:
                blocked = await self._blocked_tools_by_call(tenant_id, conversation.id)
                blocked_cache[conversation.id] = blocked
            tool_name = blocked.get(payload.target_call_id)
            if tool_name is not None:
                # First pending tool wins as the conversation's queue key.
                result.setdefault(conversation.id, tool_name)
        return result

    async def _blocked_tools_by_call(
        self, tenant_id: str, conversation_id: str
    ) -> dict[str, str]:
        events = await self._conversation_manager.get_events(tenant_id, conversation_id)
        mapping: dict[str, str] = {}
        for event in events:
            if event.type != EventType.TOOL_CALL_BLOCKED:
                continue
            payload = ToolCallBlockedPayload.model_validate(event.payload.model_dump(mode="json"))
            mapping[payload.call_id] = payload.tool_name
        return mapping

    def _score(self, message: MessageRecord, *, text: str | None, semantic: str | None) -> float:
        """Simple-but-correct relevance score (D1).

        Recency floor plus a match bonus for term overlap with the text/semantic
        intent. A vector backend can replace this; the OUTPUT row carries ``score``
        either way so the UI ordering contract is stable.
        """
        score = 0.0
        haystack = " ".join(
            part
            for part in (
                message.subject, message.unique_body, message.snippet, message.summary, message.brief, message.from_address
            )
            if part
        ).lower()
        subject = (message.subject or "").lower()
        any_terms = False
        for query in (text, semantic):
            if not query:
                continue
            terms = [term for term in re.split(r"\W+", query.lower()) if len(term) > 2]
            if not terms:
                continue
            any_terms = True
            hits = sum(1 for term in terms if term in haystack)
            subject_hits = sum(1 for term in terms if term in subject)
            score += hits / len(terms) + 0.5 * (subject_hits / len(terms))
        # Recency is a tiebreaker only: a small fraction that orders equal matches
        # newest-first. A query with real terms that matched nothing stays at 0 so an
        # irrelevant "newest 50" never masquerades as a result set.
        if any_terms and score == 0.0:
            return 0.0
        age_days = max(0.0, (utc_now() - message.date).total_seconds() / 86_400.0)
        score += 0.1 / (1.0 + age_days)
        return score

    def _result_row(
        self, message: MessageRecord, *, score: float, pending_tool: str | None
    ) -> dict[str, Any]:
        return {
            "agent_message_id": message.agent_message_id
            or compute_agent_message_id(message.message_id),
            "conversation_id": message.conversation_id,
            "mailbox_id": message.mailbox_id,
            "subject": message.subject,
            "snippet": message.snippet or (message.unique_body or "")[:200],
            "summary": message.summary,
            "brief": message.brief,
            "from": message.from_address,
            "from_name": parse_from_header(message.headers.get("From"))[1],
            "date": message.date.isoformat(),
            "tags": sorted(set(message_tags(message)) | set(message_folders(message))),
            "pending_tool": pending_tool,
            "score": round(score, 6),
        }


# Reciprocal Rank Fusion. RRF fuses ranked lists by position, not raw score, so it's
# agnostic to the incomparable scales of the legs (provider rank, term-overlap, cosine) —
# design §2.6. The vector leg is weighted above the keyword/recency base: when the caller
# supplies a `semantic` intent, semantic similarity is the signal they asked for, and the
# base score is recency-inflated (every message gets a recency floor even with no term
# match), which would otherwise tie out a strong semantic hit on recency alone.
_RRF_K = 60
_RRF_VECTOR_WEIGHT = 2.0


def _candidate_key(candidate: _Candidate) -> str | None:
    """Identity for fusion/dedup: our message id when ingested, else the provider id."""
    if candidate.record is not None:
        return candidate.record.message_id
    provider_id = candidate.provider_message_id
    return f"provider:{provider_id}" if provider_id else None


def _ranked(candidates: list[_Candidate]) -> list[_Candidate]:
    return sorted(candidates, key=lambda c: c.score, reverse=True)


def _rrf_merge(
    ranked_lists: list[list[_Candidate]], *, weights: list[float] | None = None
) -> list[_Candidate]:
    """Fuse already-ranked candidate lists by (weighted) Reciprocal Rank Fusion. The first
    representative seen for a key is kept; its ``score`` becomes the fused score."""
    fused: dict[str, float] = {}
    representative: dict[str, _Candidate] = {}
    for index, candidates in enumerate(ranked_lists):
        weight = weights[index] if weights is not None and index < len(weights) else 1.0
        for rank, candidate in enumerate(candidates):
            key = _candidate_key(candidate)
            if key is None:
                continue
            fused[key] = fused.get(key, 0.0) + weight / (_RRF_K + rank + 1)
            representative.setdefault(key, candidate)
    for key, candidate in representative.items():
        candidate.score = fused[key]
    return sorted(representative.values(), key=lambda c: c.score, reverse=True)


def _empty_results() -> dict[str, Any]:
    return {"results": [], "total": 0, "truncated": False}


def _clean_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _sender_matches(record: "MessageRecord | None", provider_item: Any, needle: str | None) -> bool:
    """Address, domain, or display-name fragment match (case-insensitive)."""
    if not needle:
        return True
    n = needle.strip().lower().lstrip("@")
    haystack: list[str] = []
    if record is not None:
        haystack.append(record.from_address or "")
        haystack.append(str(record.headers.get("From") or ""))
    if provider_item is not None:
        haystack.append(str(getattr(provider_item, "from_address", "") or ""))
        haystack.append(str(getattr(provider_item, "from_name", "") or ""))
    joined = " ".join(haystack).lower()
    return n in joined


def _clean_str_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        cleaned = value.strip()
        return [cleaned] if cleaned else []
    if isinstance(value, (list, tuple)):
        return [str(item).strip() for item in value if str(item).strip()]
    return []


def _coerce_limit(value: Any, *, default: int) -> int:
    if value is None:
        return default
    try:
        limit = int(value)
    except (TypeError, ValueError):
        return default
    return max(1, min(limit, 500))


class SearchQueryInput(ToolInput):
    text: str | None = Field(
        default=None,
        description=(
            "Boolean / substring query over subject + body, e.g. 'quote OR estimate' "
            "or 'invoice overdue' (AND is implicit between space-separated terms; OR "
            "splits alternatives). Case-insensitive."
        ),
    )
    semantic: str | None = Field(
        default=None,
        description=(
            "RAG-style natural-language intent, e.g. 'requesting a quote'. Used for "
            "ranking; a vector backend can slot in behind this without a schema change."
        ),
    )
    sender: str | None = Field(
        default=None,
        description=(
            "Only messages from this sender: an address ('jane@acme.com'), a domain "
            "('acme.com'), or a display-name fragment ('jane'). Combine with folders/since to "
            "browse 'everything from X' — no text needed."
        ),
    )
    tags: list[str] | None = Field(
        default=None, description="Message tags to match (any-of)."
    )
    mailbox_ids: list[str] | None = Field(
        default=None, description="Restrict to these mailbox ids (any-of)."
    )
    folders: list[str] | None = Field(
        default=None, description="Restrict to these folders/labels (any-of)."
    )
    since: str | None = Field(
        default=None,
        description="Lower date bound: ISO8601, or relative ('today', 'yesterday', '7d').",
    )
    until: str | None = Field(default=None, description="Upper date bound (ISO8601).")
    awaiting_approval: bool | None = Field(
        default=None,
        description=(
            "When true, restrict to messages in conversations that have a tool call "
            "awaiting approval — the open-tasks queue."
        ),
    )
    pending_tool: str | None = Field(
        default=None,
        description=(
            "Sub-filter the awaiting-approval queue to a single blocked tool name "
            "(e.g. 'email.reply'). Only meaningful with awaiting_approval=true."
        ),
    )
    scope_to_origin: bool | None = Field(
        default=None,
        description="Narrow results to the folder/mailbox the user was viewing before searching.",
    )
    limit: int | None = Field(
        default=None, description="Maximum results to return (default 50)."
    )


class SearchRetrieveInput(ToolInput):
    text: str = Field(
        description="The content query to retrieve documents for (mailserver content search)."
    )
    semantic: str | None = Field(
        default=None, description="Natural-language intent used for ranking."
    )
    mailbox_ids: list[str] | None = Field(
        default=None, description="Restrict to these mailbox ids (any-of)."
    )
    folders: list[str] | None = Field(
        default=None, description="Restrict to these folders/labels (any-of)."
    )
    since: str | None = Field(
        default=None, description="Lower date bound: ISO8601, or relative ('today', '7d')."
    )
    until: str | None = Field(default=None, description="Upper date bound (ISO8601).")
    max_results: int | None = Field(
        default=None, description="How many documents to retrieve and read (default 5)."
    )
    max_chars: int | None = Field(
        default=None, description="Max body characters per document (default 2000)."
    )


class SearchRevealInput(ToolInput):
    agent_message_id: str = Field(
        description="The agent_message_id of the result to reveal to the user."
    )
    reason: str | None = Field(
        default=None,
        description="Why this message answers the user — shown alongside the reveal approval.",
    )


async def register_search_tools(
    tool_registry: ToolRegistry,
    tenant_id: str,
    service: SearchService,
    *,
    persist: bool = False,
) -> list[ToolDefinition]:
    """Register ``search.query`` and ``search.reveal`` for *tenant_id*.

    Both are tagged ``skill_gated`` so the ``Search`` built-in skill bundle (whose
    ``activates`` glob is ``search.*``) controls their exposure.
    """
    definitions: list[tuple[ToolDefinition, Any, type[ToolInput]]] = [
        (
            ToolDefinition(
                id="builtin_search_query",
                tenant_id=tenant_id,
                name="search.query",
                description=(
                    "Search the mailbox and return an ordered result LIST (metadata + "
                    "snippet, not full bodies — use search.retrieve to read contents). A "
                    "text query runs the mailserver's own content search (whole mailbox, "
                    "not just ingested mail) and falls back to the local index; add tags, "
                    "mailbox/folder, or a date range to narrow. Set awaiting_approval=true "
                    "for the open-tasks queue (conversations with a tool call awaiting "
                    "approval), optionally sub-filtered by pending_tool. With no text, `sender` + "
                    "folders/since browses the mailbox like a person would ('everything from acme.com "
                    "this month'). Read-only. Each "
                    "row carries agent_message_id, conversation_id, mailbox_id, "
                    "provider_message_id, subject, snippet, summary and brief (model-written "
                    "previews, null until written), from, date, tags, source, and score."
                ),
                source=ToolSource.BUILTIN,
                category=ToolCategory.MEDIA_READING,
                side_effects=False,
                tags=list(SEARCH_READ_TAGS),
            ),
            service.query,
            SearchQueryInput,
        ),
        (
            ToolDefinition(
                id="builtin_search_retrieve",
                tenant_id=tenant_id,
                name="search.retrieve",
                description=(
                    "Retrieval-augmented read: run the mailserver content search for "
                    "'text', take the top matches, and return their ACTUAL message "
                    "bodies (subject, from, date, body) so you can read them and "
                    "extract the answer. Use this when you need the contents of "
                    "matching mail, not just a list. Bounded by max_results/max_chars. "
                    "Read-only."
                ),
                source=ToolSource.BUILTIN,
                category=ToolCategory.MEDIA_READING,
                side_effects=False,
                tags=list(SEARCH_READ_TAGS),
            ),
            service.retrieve,
            SearchRetrieveInput,
        ),
        (
            ToolDefinition(
                id="builtin_search_reveal",
                tenant_id=tenant_id,
                name="search.reveal",
                description=(
                    "Reveal a specific search result to the user — expands the message "
                    "inline and navigates the results list to it. Approval-gated: the "
                    "user must approve before the reveal takes effect. Supply the "
                    "agent_message_id from a search.query result and a short reason."
                ),
                source=ToolSource.BUILTIN,
                category=ToolCategory.INTERACTIVE,
                side_effects=True,
                requires_approval=True,
                tags=[SEARCH_TOOL_TAG],
            ),
            service.reveal,
            SearchRevealInput,
        ),
    ]

    registered: list[ToolDefinition] = []
    for definition, executor, input_model in definitions:
        registered.append(
            await tool_registry.register_tool(
                definition,
                executor=executor,
                input_model=input_model,
                persist=persist,
            )
        )
    return registered

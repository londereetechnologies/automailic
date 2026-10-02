"""Pluggable embedder (Domain 09 / R2).

Default is an **OpenAI-compatible** ``/embeddings`` client — the de-facto standard that
remote providers (OpenAI, Voyage, Cohere, Together…) and local servers (Ollama,
text-embeddings-inference, vLLM, LM Studio, LocalAI) all speak. Local hosting is the same
surface pointed at a localhost ``base_url``.

The embedder is the input to everything downstream (index, hybrid retrieval, memory
recall) and the thing the config-tool *probe* exercises to confirm reachability and lock
the model's output dimension. A credential/network failure raises
:class:`EmbedderUnavailableError` so callers can treat it as "index unavailable" and
degrade rather than crash (the indexer's best-effort guarantee).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

import httpx

# Most providers cap a single ``/embeddings`` request well above this; we sub-batch to
# stay safely under input-count limits and bound request size.
_MAX_BATCH = 96


class EmbedderUnavailableError(RuntimeError):
    """The embedding endpoint could not be reached or rejected the request.

    Callers (indexer, retriever, config probe) treat this as "index unavailable" and
    degrade gracefully — it must never propagate as an unhandled crash on the ingest path.
    """


@dataclass(frozen=True)
class EmbeddingConfig:
    """Resolved runtime config for building an embedder (secret already resolved)."""

    base_url: str
    model: str
    api_key: str | None = None
    provider: str = "openai_compatible"
    timeout_s: float = 30.0
    input_type: str = "none"
    # Optional: ask the provider for a specific output dimension (OpenAI v3 supports
    # Matryoshka truncation). None = the model's native dimension.
    dimensions: int | None = None


class Embedder:
    """Structural type for an embedder. Implementations expose ``model_id`` and embed."""

    model_id: str

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:  # pragma: no cover - protocol
        raise NotImplementedError

    async def probe(self) -> int:  # pragma: no cover - protocol
        raise NotImplementedError


# A factory so tests can inject an httpx transport without a live endpoint; production
# leaves it None and a default client is built per call.
ClientFactory = Callable[[], httpx.AsyncClient]


class OpenAICompatibleEmbedder(Embedder):
    def __init__(self, config: EmbeddingConfig, *, client_factory: ClientFactory | None = None) -> None:
        self._config = config
        self._client_factory = client_factory

    @property
    def model_id(self) -> str:
        return self._config.model

    def _client(self) -> httpx.AsyncClient:
        if self._client_factory is not None:
            return self._client_factory()
        return httpx.AsyncClient(timeout=self._config.timeout_s, follow_redirects=False)

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        """Embed *texts*, preserving order. Sub-batches to respect provider limits."""
        items = list(texts)
        if not items:
            return []
        vectors: list[list[float]] = []
        for start in range(0, len(items), _MAX_BATCH):
            vectors.extend(await self._embed_batch(items[start : start + _MAX_BATCH]))
        return vectors

    async def probe(self) -> int:
        """One-input test embed → the model's output dimension. Confirms credentials and
        reachability for the config tool, and locks the vector column size."""
        vectors = await self.embed(["probe"])
        if not vectors or not vectors[0]:
            raise EmbedderUnavailableError("embedding endpoint returned no vector for probe")
        return len(vectors[0])

    async def _embed_batch(self, batch: list[str]) -> list[list[float]]:
        url = self._config.base_url.rstrip("/") + "/embeddings"
        payload: dict[str, object] = {
            "model": self._config.model,
            "input": batch,
            "encoding_format": "float",
        }
        if self._config.dimensions is not None:
            payload["dimensions"] = self._config.dimensions
        headers = {"Content-Type": "application/json"}
        if self._config.api_key:
            headers["Authorization"] = f"Bearer {self._config.api_key}"
        try:
            async with self._client() as client:
                response = await client.post(url, json=payload, headers=headers)
                response.raise_for_status()
                body = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise EmbedderUnavailableError(f"embedding request failed: {exc}") from exc
        return _parse_embeddings(body, expected=len(batch))


def _parse_embeddings(body: object, *, expected: int) -> list[list[float]]:
    if not isinstance(body, dict):
        raise EmbedderUnavailableError("embedding response was not a JSON object")
    data = body.get("data")
    if not isinstance(data, list) or len(data) != expected:
        raise EmbedderUnavailableError("embedding response had an unexpected shape")
    # Providers may return rows out of order; sort by the declared index when present.
    rows = sorted(data, key=lambda row: row.get("index", 0) if isinstance(row, dict) else 0)
    vectors: list[list[float]] = []
    for row in rows:
        embedding = row.get("embedding") if isinstance(row, dict) else None
        if not isinstance(embedding, list) or not embedding:
            raise EmbedderUnavailableError("embedding response row had no vector")
        vectors.append([float(value) for value in embedding])
    return vectors


def build_embedder(config: EmbeddingConfig, *, client_factory: ClientFactory | None = None) -> Embedder:
    """Construct an embedder for *config*. Only ``openai_compatible`` today (R2)."""
    if config.provider == "openai_compatible":
        return OpenAICompatibleEmbedder(config, client_factory=client_factory)
    raise EmbedderUnavailableError(f"unsupported embedding provider: {config.provider!r}")

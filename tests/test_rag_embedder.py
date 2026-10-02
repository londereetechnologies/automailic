from __future__ import annotations

import asyncio

import httpx
import pytest

from automailic.rag.embedder import (
    EmbeddingConfig,
    EmbedderUnavailableError,
    OpenAICompatibleEmbedder,
    build_embedder,
)


def _embedder(handler, *, api_key: str | None = "sk-test", **config_kwargs) -> OpenAICompatibleEmbedder:
    """An embedder whose HTTP goes through a MockTransport — no live endpoint."""
    transport = httpx.MockTransport(handler)
    return OpenAICompatibleEmbedder(
        EmbeddingConfig(base_url="https://api.example.com/v1", model="test-embed", api_key=api_key, **config_kwargs),
        client_factory=lambda: httpx.AsyncClient(transport=transport),
    )


def _embeddings_response(inputs: list[str], *, dim: int = 4) -> httpx.Response:
    data = [{"index": i, "embedding": [float(i)] * dim} for i in range(len(inputs))]
    return httpx.Response(200, json={"data": data, "model": "test-embed"})


def test_embed_returns_one_vector_per_input_in_order() -> None:
    seen: list[list[str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        import json

        inputs = json.loads(request.content)["input"]
        seen.append(inputs)
        return _embeddings_response(inputs, dim=4)

    vectors = asyncio.run(_embedder(handler).embed(["a", "b", "c"]))
    assert len(vectors) == 3
    assert all(len(v) == 4 for v in vectors)
    assert seen == [["a", "b", "c"]]


def test_embed_sub_batches_large_inputs() -> None:
    batches: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        import json

        inputs = json.loads(request.content)["input"]
        batches.append(len(inputs))
        return _embeddings_response(inputs, dim=2)

    # 200 inputs > _MAX_BATCH (96) → multiple requests, all results concatenated in order.
    vectors = asyncio.run(_embedder(handler).embed([str(i) for i in range(200)]))
    assert len(vectors) == 200
    assert sum(batches) == 200
    assert len(batches) == 3  # 96 + 96 + 8


def test_probe_returns_model_dimension() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        import json

        inputs = json.loads(request.content)["input"]
        return _embeddings_response(inputs, dim=1536)

    assert asyncio.run(_embedder(handler).probe()) == 1536


def test_auth_header_present_only_with_key() -> None:
    captured: dict[str, str | None] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        import json

        captured["auth"] = request.headers.get("Authorization")
        inputs = json.loads(request.content)["input"]
        return _embeddings_response(inputs)

    asyncio.run(_embedder(handler, api_key="sk-secret").probe())
    assert captured["auth"] == "Bearer sk-secret"

    asyncio.run(_embedder(handler, api_key=None).probe())
    assert captured["auth"] is None


def test_http_error_raises_unavailable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": "boom"})

    with pytest.raises(EmbedderUnavailableError):
        asyncio.run(_embedder(handler).probe())


def test_connect_error_raises_unavailable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    with pytest.raises(EmbedderUnavailableError):
        asyncio.run(_embedder(handler).embed(["x"]))


def test_malformed_response_raises_unavailable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": [{"index": 0}]})  # row has no embedding

    with pytest.raises(EmbedderUnavailableError):
        asyncio.run(_embedder(handler).probe())


def test_build_embedder_rejects_unknown_provider() -> None:
    with pytest.raises(EmbedderUnavailableError):
        build_embedder(EmbeddingConfig(base_url="x", model="m", provider="cohere_native"))

from __future__ import annotations

import asyncio

import pytest

from automailic.rag.embedder import EmbedderUnavailableError
from automailic.runtime_bootstrap import EmbeddingProvider, EmbeddingRuntimeStatus

from tests.support_setup_runtime import seed_setup_runtime


def _setup_service(tmp_path):
    runtime, _fake_driver, _conversation_id = seed_setup_runtime(tmp_path)
    return runtime.setup_service


class _FakeEmbedder:
    def __init__(self, dim: int) -> None:
        self._dim = dim

    async def probe(self) -> int:
        return self._dim


class _DownEmbedder:
    async def probe(self) -> int:
        raise EmbedderUnavailableError("endpoint down")


def _patch_probe(monkeypatch, embedder) -> None:
    # _probe_embedding does a local `from automailic.rag.embedder import build_embedder`,
    # so patching the module attribute intercepts the probe without a live endpoint.
    monkeypatch.setattr("automailic.rag.embedder.build_embedder", lambda config: embedder)


def _configure(service, **kwargs):
    return asyncio.run(
        service.configure_embedding_bootstrap(
            "tenant_a",
            enabled=kwargs.pop("enabled", True),
            provider=kwargs.pop("provider", EmbeddingProvider.OPENAI_COMPATIBLE),
            model=kwargs.pop("model", None),
            base_url=kwargs.pop("base_url", None),
            actor="test",
            **kwargs,
        )
    )


def _healthcheck(service):
    return asyncio.run(service.healthcheck_embedding("tenant_a"))


def test_remote_without_secret_awaits_secret(tmp_path) -> None:
    service = _setup_service(tmp_path)
    summary = _configure(service, base_url="https://api.openai.com/v1")

    assert summary.status == EmbeddingRuntimeStatus.AWAITING_SECRET
    assert summary.secret_required is True
    assert summary.secret_configured is False
    assert summary.dimensions is None
    assert summary.ready is False
    assert summary.pending_secure_inputs  # a secure-input request was opened


def test_healthcheck_without_key_stays_awaiting_secret(tmp_path, monkeypatch) -> None:
    # Healthcheck must not probe (or crash) before the key is in — it just reports.
    service = _setup_service(tmp_path)
    _configure(service, base_url="https://api.openai.com/v1")
    _patch_probe(monkeypatch, _FakeEmbedder(1536))
    summary = _healthcheck(service)
    assert summary.status == EmbeddingRuntimeStatus.AWAITING_SECRET
    assert summary.dimensions is None


def test_configure_does_not_probe_then_healthcheck_locks_dimension(tmp_path, monkeypatch) -> None:
    # The agent flow: configure (no probe) leaves a remote endpoint awaiting its key;
    # once the secret is in, an explicit healthcheck verifies and locks the dimension.
    service = _setup_service(tmp_path)
    _configure(service, base_url="https://api.openai.com/v1")
    # Provide the key the way the API/CLI single-shot path does (also runs healthcheck).
    _patch_probe(monkeypatch, _FakeEmbedder(1536))
    summary = asyncio.run(service.provide_embedding_secret("tenant_a", "sk-live", actor="test"))

    assert summary.status == EmbeddingRuntimeStatus.READY
    assert summary.ready is True
    assert summary.secret_configured is True
    assert summary.dimensions == 1536


def test_local_needs_no_secret_configure_is_needs_probe_until_healthcheck(tmp_path, monkeypatch) -> None:
    service = _setup_service(tmp_path)
    configured = _configure(service, base_url="http://localhost:11434/v1", model="nomic-embed-text")
    # Local needs no key, but configure no longer probes → not ready until healthcheck.
    assert configured.secret_required is False
    assert configured.status == EmbeddingRuntimeStatus.NEEDS_PROBE

    _patch_probe(monkeypatch, _FakeEmbedder(768))
    checked = _healthcheck(service)
    assert checked.status == EmbeddingRuntimeStatus.READY
    assert checked.dimensions == 768


def test_healthcheck_failure_degrades_to_needs_probe(tmp_path, monkeypatch) -> None:
    service = _setup_service(tmp_path)
    _configure(service, base_url="http://localhost:8080/v1")
    _patch_probe(monkeypatch, _DownEmbedder())
    # A down endpoint must NOT raise — healthcheck degrades to needs_probe.
    summary = _healthcheck(service)
    assert summary.status == EmbeddingRuntimeStatus.NEEDS_PROBE
    assert summary.ready is False
    assert summary.dimensions is None
    assert summary.blocked_reason


def test_model_change_resets_dimension(tmp_path, monkeypatch) -> None:
    service = _setup_service(tmp_path)
    _configure(service, base_url="http://localhost:11434/v1", model="nomic-embed-text")
    _patch_probe(monkeypatch, _FakeEmbedder(768))
    assert _healthcheck(service).dimensions == 768

    # Switching models resets the dimension (no mixed-dim index); re-verify with healthcheck.
    reconfigured = _configure(service, base_url="http://localhost:11434/v1", model="bge-m3")
    assert reconfigured.dimensions is None
    assert reconfigured.status == EmbeddingRuntimeStatus.NEEDS_PROBE
    _patch_probe(monkeypatch, _FakeEmbedder(1024))
    assert _healthcheck(service).dimensions == 1024


def test_disabled_reports_disabled(tmp_path) -> None:
    service = _setup_service(tmp_path)
    summary = _configure(service, enabled=False, base_url="https://api.openai.com/v1")
    assert summary.status == EmbeddingRuntimeStatus.DISABLED
    assert summary.ready is False


def test_embedding_configured_as_agent_tools_like_mailbox(tmp_path) -> None:
    # The defining requirement: embeddings are configured by AGENT TOOLS (like a mailbox),
    # not API/CLI-only (like the LLM). Both tools must register, be skill-gated +
    # admin-tagged like the driver config tools, and be activated by the connect bundle.
    from automailic.builtin_skills import BUILTIN_SKILL_BUNDLES
    from automailic.tool_framework import ADMIN_TOOL_TAG, SKILL_GATED_TAG

    runtime, _driver, _conv = seed_setup_runtime(tmp_path)
    tools = {t.name: t for t in runtime.tool_registry.list_tools("tenant_a")}
    assert "embedding.configure" in tools
    assert "embedding.healthcheck" in tools
    assert SKILL_GATED_TAG in tools["embedding.configure"].tags
    assert ADMIN_TOOL_TAG in tools["embedding.configure"].tags

    bundle = next(b for b in BUILTIN_SKILL_BUNDLES if b.id == "builtin.connect_embedding_model")
    assert "embedding.configure" in bundle.activates
    assert "embedding.healthcheck" in bundle.activates

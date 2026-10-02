from __future__ import annotations

import asyncio

import pytest

from automailic.conversation_manager import ConversationManager


def _run(url: str, max_bytes: int = 1_000_000):
    return asyncio.run(ConversationManager._fetch_remote_image(url, max_bytes))


def test_fetch_remote_image_blocks_private_hosts_without_network() -> None:
    # SSRF guard short-circuits before any HTTP call (T06.6).
    assert _run("http://127.0.0.1/tracker.png") is None
    assert _run("http://169.254.169.254/latest/meta-data/") is None
    assert _run("http://10.0.0.5/x.png") is None
    assert _run("ftp://example.com/x.png") is None


class _FakeResponse:
    def __init__(self, *, content: bytes, content_type: str = "image/png") -> None:
        self.content = content
        self.headers = {"content-type": content_type}

    def raise_for_status(self) -> None:
        return None


class _FakeClient:
    def __init__(self, response: _FakeResponse) -> None:
        self._response = response

    async def __aenter__(self) -> "_FakeClient":
        return self

    async def __aexit__(self, *exc) -> None:  # type: ignore[no-untyped-def]
        return None

    async def get(self, url: str) -> _FakeResponse:
        return self._response

    # follow_redirects/timeout are passed positionally/kw to the constructor in real
    # httpx; our fake ignores them via the factory below.


def _patch_httpx(monkeypatch, response: _FakeResponse) -> None:
    import httpx

    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **k: _FakeClient(response))


def test_fetch_remote_image_returns_bytes_for_safe_url(monkeypatch) -> None:
    _patch_httpx(monkeypatch, _FakeResponse(content=b"PNGDATA"))
    # Public IP literal → passes the SSRF guard offline.
    result = _run("https://93.184.216.34/logo.png")
    assert result == b"PNGDATA"


def test_fetch_remote_image_rejects_oversize(monkeypatch) -> None:
    _patch_httpx(monkeypatch, _FakeResponse(content=b"x" * 50))
    assert _run("https://93.184.216.34/logo.png", max_bytes=10) is None


def test_fetch_remote_image_rejects_non_image_content_type(monkeypatch) -> None:
    _patch_httpx(monkeypatch, _FakeResponse(content=b"<html>", content_type="text/html"))
    assert _run("https://93.184.216.34/logo.png") is None

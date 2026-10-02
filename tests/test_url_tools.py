"""web.call_url — the guarded URL-invoke primitive (unsubscribe et al.)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import httpx

from automailic.url_tools import call_url


def _ctx():
    return SimpleNamespace(tenant_id="t", conversation_id="c", tool_name="web.call_url")


class _Resp:
    def __init__(self, status_code: int, text: str, url: str) -> None:
        self.status_code = status_code
        self.text = text
        self.url = url


class _Client:
    last: dict[str, object] = {}

    def __init__(self, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url):
        _Client.last = {"method": "GET", "url": url}
        return _Resp(200, "ok thanks", "https://final.example/done")

    async def post(self, url, content=None, headers=None):
        _Client.last = {"method": "POST", "url": url, "content": content}
        return _Resp(202, "accepted", url)


def test_call_url_refuses_private_and_bad_scheme():
    assert call_url_sync({"url": "http://127.0.0.1/unsub"})["ok"] is False
    assert call_url_sync({"url": "http://localhost/unsub"})["ok"] is False
    assert call_url_sync({"url": "ftp://x.example/unsub"})["ok"] is False
    assert call_url_sync({"url": ""})["ok"] is False


def call_url_sync(args):
    return asyncio.run(call_url(args, _ctx()))


def test_call_url_get(monkeypatch):
    monkeypatch.setattr(httpx, "AsyncClient", _Client)
    result = call_url_sync({"url": "https://list.example/unsub/abc"})
    assert result["ok"] is True
    assert result["status_code"] == 200
    assert result["final_url"] == "https://final.example/done"
    assert _Client.last == {"method": "GET", "url": "https://list.example/unsub/abc"}


def test_call_url_one_click_post(monkeypatch):
    monkeypatch.setattr(httpx, "AsyncClient", _Client)
    result = call_url_sync({"url": "https://list.example/u/9", "method": "post_one_click"})
    assert result["ok"] is True
    assert result["status_code"] == 202
    assert _Client.last["method"] == "POST"
    assert _Client.last["content"] == b"List-Unsubscribe=One-Click"

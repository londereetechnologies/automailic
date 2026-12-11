"""web.call_url — the guarded URL-invoke primitive (unsubscribe et al.)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import httpx
import pytest

from automailic import net_guard
from automailic.url_tools import call_url


def _ctx():
    return SimpleNamespace(tenant_id="t", conversation_id="c", tool_name="web.call_url")


class _Resp:
    def __init__(self, status_code: int, text: str, url: str) -> None:
        self.status_code = status_code
        self.text = text
        self.url = url
        self.headers: dict[str, str] = {}
        self.is_redirect = False
        self.extensions: dict[str, object] = {}


class _RedirectResp(_Resp):
    def __init__(self, location: str) -> None:
        super().__init__(302, "", "")
        self.headers = {"location": location}
        self.is_redirect = True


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


@pytest.fixture
def public_dns(monkeypatch):
    """Resolve every *.example name to a public documentation-range address."""

    real = net_guard.check_fetch_url_resolved

    async def fake(url, *, allowed_private_hosts=frozenset()):
        host, port, allow = net_guard.check_fetch_url(url, allowed_private_hosts=allowed_private_hosts)
        if host.endswith(".example"):
            return host, port, allow
        return await real(url, allowed_private_hosts=allowed_private_hosts)

    monkeypatch.setattr(net_guard, "check_fetch_url_resolved", fake)


def test_call_url_refuses_private_and_bad_scheme():
    assert call_url_sync({"url": "http://127.0.0.1/unsub"})["ok"] is False
    assert call_url_sync({"url": "http://localhost/unsub"})["ok"] is False
    assert call_url_sync({"url": "ftp://x.example/unsub"})["ok"] is False
    assert call_url_sync({"url": ""})["ok"] is False
    # Numeric / alternate spellings of loopback and the metadata endpoint.
    assert call_url_sync({"url": "http://2130706433/unsub"})["ok"] is False
    assert call_url_sync({"url": "http://0x7f000001/unsub"})["ok"] is False
    assert call_url_sync({"url": "http://169.254.169.254/latest/meta-data"})["ok"] is False
    assert call_url_sync({"url": "http://user:pw@list.example/unsub"})["ok"] is False


def test_call_url_refuses_redirect_to_private(monkeypatch, public_dns):
    class _Redirecting(_Client):
        async def get(self, url):
            _Client.last = {"method": "GET", "url": url}
            return _RedirectResp("http://127.0.0.1:8080/admin")

    monkeypatch.setattr(httpx, "AsyncClient", _Redirecting)
    result = call_url_sync({"url": "https://list.example/unsub/abc"})
    assert result["ok"] is False
    assert "refused" in result["error"]
    assert _Client.last["url"] == "https://list.example/unsub/abc"  # never fetched the private hop


def call_url_sync(args):
    return asyncio.run(call_url(args, _ctx()))


def test_call_url_get(monkeypatch, public_dns):
    monkeypatch.setattr(httpx, "AsyncClient", _Client)
    result = call_url_sync({"url": "https://list.example/unsub/abc"})
    assert result["ok"] is True
    assert result["status_code"] == 200
    assert result["final_url"] == "https://final.example/done"
    assert _Client.last == {"method": "GET", "url": "https://list.example/unsub/abc"}


def test_call_url_one_click_post(monkeypatch, public_dns):
    monkeypatch.setattr(httpx, "AsyncClient", _Client)
    result = call_url_sync({"url": "https://list.example/u/9", "method": "post_one_click"})
    assert result["ok"] is True
    assert result["status_code"] == 202
    assert _Client.last["method"] == "POST"
    assert _Client.last["content"] == b"List-Unsubscribe=One-Click"

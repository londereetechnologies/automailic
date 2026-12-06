"""HTTP helpers for REST-backed email drivers.

Two transports live here side by side during the async migration:

- :class:`HttpClient` / :class:`UrllibHttpClient` — the original synchronous
  transport, still used by the Graph and IMAP/SMTP drivers.
- :class:`AsyncHttpClient` / :class:`HttpxAsyncClient` — the native-async
  transport (httpx) the Gmail driver uses so its API calls never block the event
  loop. As each remaining driver is migrated it switches to the async client.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import httpx


class ResponseHeaders(dict):
    """Case-insensitive header dict (HTTP header names are case-insensitive; httpx hands
    them back lower-cased, so ``headers.get("Retry-After")`` used to always miss)."""

    def __init__(self, data: Any = None) -> None:
        super().__init__()
        for key, value in dict(data or {}).items():
            self[key] = value

    def __setitem__(self, key: str, value: str) -> None:
        super().__setitem__(str(key).lower(), value)

    def __getitem__(self, key: str) -> str:
        return super().__getitem__(str(key).lower())

    def __contains__(self, key: object) -> bool:
        return super().__contains__(str(key).lower())

    def get(self, key: str, default: Any = None) -> Any:  # type: ignore[override]
        return super().get(str(key).lower(), default)


def parse_retry_after(value: str | None, *, cap: float = 300.0) -> float | None:
    """Seconds to wait from a ``Retry-After`` value: delta-seconds or an HTTP-date.
    ``None`` if absent or unparseable; never negative; capped so a hostile/broken
    server can't park a worker for hours."""
    if value is None or not str(value).strip():
        return None
    text = str(value).strip()
    try:
        seconds = float(text)
    except ValueError:
        from email.utils import parsedate_to_datetime  # noqa: PLC0415
        from datetime import datetime, timezone  # noqa: PLC0415

        try:
            when = parsedate_to_datetime(text)
        except (TypeError, ValueError):
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        seconds = (when - datetime.now(timezone.utc)).total_seconds()
    return min(max(0.0, seconds), cap)


@dataclass(slots=True)
class HttpResponse:
    status_code: int
    headers: dict[str, str] = field(default_factory=ResponseHeaders)

    def __post_init__(self) -> None:
        if not isinstance(self.headers, ResponseHeaders):
            self.headers = ResponseHeaders(self.headers)
    json_body: Any | None = None
    text: str | None = None


@runtime_checkable
class HttpClient(Protocol):
    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        json_body: Any | None = None,
        data: bytes | None = None,
    ) -> HttpResponse: ...


class UrllibHttpClient:
    def __init__(self, timeout_seconds: float = 30.0) -> None:
        self._timeout_seconds = timeout_seconds

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        json_body: Any | None = None,
        data: bytes | None = None,
    ) -> HttpResponse:
        request_headers = dict(headers or {})
        request_url = _append_query(url, params)
        request_data = data
        if json_body is not None:
            request_data = json.dumps(json_body).encode("utf-8")
            request_headers.setdefault("Content-Type", "application/json")
        request = Request(request_url, data=request_data, headers=request_headers, method=method.upper())
        try:
            with urlopen(request, timeout=self._timeout_seconds) as response:
                payload = response.read()
                return _build_response(response.status, dict(response.headers.items()), payload)
        except HTTPError as exc:
            payload = exc.read()
            return _build_response(exc.code, dict(exc.headers.items()), payload)
        except URLError as exc:
            raise ConnectionError(str(exc.reason)) from exc


@runtime_checkable
class AsyncHttpClient(Protocol):
    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        json_body: Any | None = None,
        data: bytes | None = None,
    ) -> HttpResponse: ...


class HttpxAsyncClient:
    """Async HTTP transport backed by a shared httpx.AsyncClient.

    Mirrors :class:`UrllibHttpClient`'s request contract exactly (same kwargs,
    same :class:`HttpResponse`) so a driver swaps transports without touching its
    call sites — only the ``await`` in front changes.
    """

    def __init__(self, timeout_seconds: float = 30.0) -> None:
        self._client = httpx.AsyncClient(timeout=timeout_seconds)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        json_body: Any | None = None,
        data: bytes | None = None,
    ) -> HttpResponse:
        request_headers = dict(headers or {})
        content = data
        if json_body is not None:
            content = json.dumps(json_body).encode("utf-8")
            request_headers.setdefault("Content-Type", "application/json")
        filtered = {k: v for k, v in (params or {}).items() if v is not None} or None
        try:
            response = await self._client.request(
                method.upper(), url, headers=request_headers, params=filtered, content=content
            )
        except httpx.ConnectError as exc:
            raise ConnectionError(str(exc)) from exc
        return _build_response(response.status_code, dict(response.headers), response.content)


def _append_query(url: str, params: dict[str, Any] | None) -> str:
    if not params:
        return url
    query = urlencode({key: value for key, value in params.items() if value is not None}, doseq=True)
    separator = "&" if "?" in url else "?"
    return f"{url}{separator}{query}"


def _build_response(status_code: int, headers: dict[str, str], payload: bytes) -> HttpResponse:
    text = payload.decode("utf-8", errors="replace") if payload else ""
    json_body: Any | None = None
    content_type = headers.get("Content-Type", "")
    if text and "json" in content_type.lower():
        try:
            json_body = json.loads(text)
        except json.JSONDecodeError:
            json_body = None
    elif text:
        try:
            json_body = json.loads(text)
        except json.JSONDecodeError:
            json_body = None
    return HttpResponse(status_code=status_code, headers=headers, json_body=json_body, text=text)
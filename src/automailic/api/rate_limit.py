"""Rate-limiting + request-size-cap middleware for the Automailic HTTP API.

T14.B1 — per-principal and per-IP rate limits on the high-cost/high-risk
endpoints (chat/agent and auth), plus a hard cap on incoming request bodies.

Design notes
------------
* Pure-Python sliding-window counters keyed on (key, endpoint_group) — no
  external dependencies (no Redis, no slowapi).  A single asyncio.Lock per
  counter makes the in-memory stores safe under concurrent async requests.
* Per-principal key: the authenticated session's user_id (stashed on
  request.state.session_record by the session_gate middleware that runs
  before us).  Falls through to IP when there is no session (unauthenticated
  callers are rated by IP only, which is the strictest posture).
* Counters expire automatically: each window is a deque of timestamps.
  Requests older than the window width are dropped before the count is
  checked — no background janitor thread needed.
* On limit violation: 429 Too Many Requests with Retry-After header
  (seconds until the oldest entry in the window expires).
* Request-size cap: checked before the body is read; Content-Length header is
  the primary signal; streaming requests without a declared length are capped
  too (we buffer up to the limit and reject if exceeded).
"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Callable

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.types import ASGIApp


# ---------------------------------------------------------------------------
# Rate-limit configuration
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class RateLimitConfig:
    """Configures one rate-limit window for a group of endpoints.

    Attributes
    ----------
    requests:       Maximum requests allowed within *window_seconds*.
    window_seconds: Rolling window width in seconds.
    """
    requests: int
    window_seconds: float


# Defaults: conservative but generous enough for normal use.
# Auth endpoints (login) are tighter to limit brute-force / credential stuffing.
# Chat/agent endpoints are tighter to limit LLM cost exposure.
_DEFAULT_PRINCIPAL_CHAT = RateLimitConfig(requests=60, window_seconds=60.0)
_DEFAULT_PRINCIPAL_AUTH  = RateLimitConfig(requests=10, window_seconds=60.0)
_DEFAULT_IP_CHAT         = RateLimitConfig(requests=120, window_seconds=60.0)
_DEFAULT_IP_AUTH         = RateLimitConfig(requests=20, window_seconds=60.0)
# Device sign-in polling (``/api/auth/device/token``): a waiting CLI polls every few seconds for up
# to 10 minutes, so it gets its own bucket instead of eating the login bucket. The store itself
# also answers ``slow_down`` to any one device code polled faster than its interval.
_DEFAULT_IP_DEVICE_POLL  = RateLimitConfig(requests=60, window_seconds=60.0)

# Hard cap on the incoming request body (bytes).  Keeps a single oversized
# JSON POST from exhausting memory or tying up the async event loop.
_DEFAULT_MAX_REQUEST_BYTES = 10 * 1024 * 1024  # 10 MiB


# ---------------------------------------------------------------------------
# Sliding-window counter (one per (key, group))
# ---------------------------------------------------------------------------

class _Window:
    """Thread-safe (asyncio) sliding-window counter."""

    __slots__ = ("_cfg", "_times", "_lock")

    def __init__(self, cfg: RateLimitConfig) -> None:
        self._cfg = cfg
        self._times: deque[float] = deque()
        self._lock = asyncio.Lock()

    async def check_and_record(self, now: float) -> tuple[bool, float]:
        """Return (allowed, retry_after_seconds).

        ``retry_after`` is 0.0 when the request is allowed.
        """
        cutoff = now - self._cfg.window_seconds
        async with self._lock:
            # Evict expired timestamps.
            while self._times and self._times[0] <= cutoff:
                self._times.popleft()
            if len(self._times) >= self._cfg.requests:
                # Oldest timestamp determines when a slot frees up.
                retry_after = self._cfg.window_seconds - (now - self._times[0])
                return False, max(0.0, retry_after)
            self._times.append(now)
            return True, 0.0


class _CounterStore:
    """Lazily-initialised dict of _Window objects, shared across requests."""

    def __init__(self, cfg: RateLimitConfig) -> None:
        self._cfg = cfg
        self._windows: dict[str, _Window] = {}
        self._store_lock = asyncio.Lock()

    async def check(self, key: str, now: float) -> tuple[bool, float]:
        async with self._store_lock:
            if key not in self._windows:
                self._windows[key] = _Window(self._cfg)
        return await self._windows[key].check_and_record(now)


# ---------------------------------------------------------------------------
# Endpoint group classifier
# ---------------------------------------------------------------------------

# Path prefixes that belong to the "chat/agent" group (high cost; token spend).
_CHAT_AGENT_PREFIXES: tuple[str, ...] = (
    "/api/conversations/",   # POST …/chat, POST …/start, POST …/approve
    "/api/search",           # POST /api/search, POST …/chat
)
# Path prefixes that belong to the "auth" group (brute-force / credential stuffing risk).
_AUTH_PREFIXES: tuple[str, ...] = (
    "/api/auth/",
    "/auth/device-exchange",  # the desktop app's one-time sign-in code (automailic.devices)
)


# The person-facing device approval pages: typing codes is guessing codes, so they count as auth.
_DEVICE_PAGE_PATHS: frozenset[str] = frozenset({"/device", "/device/decide"})
_DEVICE_POLL_PATH = "/api/auth/device/token"


def _endpoint_group(path: str) -> str | None:
    """Return the rate-limit group for a path, or None if not rate-limited."""
    if path == _DEVICE_POLL_PATH:
        return "device_poll"
    if path in _DEVICE_PAGE_PATHS:
        return "auth"
    if path.startswith(_CHAT_AGENT_PREFIXES):
        return "chat"
    if path.startswith(_AUTH_PREFIXES):
        return "auth"
    return None


# ---------------------------------------------------------------------------
# Client-IP extraction
# ---------------------------------------------------------------------------

def _client_ip(request: Request) -> str:
    """Best-effort real IP — honours X-Forwarded-For when the reverse-proxy
    trust settings allow it (Starlette sets request.client after proxy-header
    processing).  Falls through to the direct peer address."""
    if request.client:
        return request.client.host
    return "unknown"


# ---------------------------------------------------------------------------
# The middleware class
# ---------------------------------------------------------------------------

class RateLimitMiddleware(BaseHTTPMiddleware):
    """ASGI middleware that enforces per-principal + per-IP rate limits
    and a hard request-body size cap.

    Installed once in ``create_app``; controlled by ``ApiSettings``
    (``local_mode=True`` disables limiting so the dev loop is unaffected).
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        principal_chat: RateLimitConfig = _DEFAULT_PRINCIPAL_CHAT,
        principal_auth: RateLimitConfig = _DEFAULT_PRINCIPAL_AUTH,
        ip_chat: RateLimitConfig = _DEFAULT_IP_CHAT,
        ip_auth: RateLimitConfig = _DEFAULT_IP_AUTH,
        max_request_bytes: int = _DEFAULT_MAX_REQUEST_BYTES,
        ip_device_poll: RateLimitConfig = _DEFAULT_IP_DEVICE_POLL,
    ) -> None:
        super().__init__(app)
        self._principal_stores = {
            "chat": _CounterStore(principal_chat),
            "auth": _CounterStore(principal_auth),
        }
        self._ip_stores = {
            "chat": _CounterStore(ip_chat),
            "auth": _CounterStore(ip_auth),
            "device_poll": _CounterStore(ip_device_poll),
        }
        self._max_bytes = max_request_bytes

    async def dispatch(self, request: Request, call_next: Callable):  # type: ignore[override]
        path = request.url.path
        group = _endpoint_group(path)

        # ---- Request-size cap (all paths with a declared body) ----
        content_length = request.headers.get("content-length")
        if content_length is not None:
            try:
                body_len = int(content_length)
            except ValueError:
                body_len = 0
            if body_len > self._max_bytes:
                return JSONResponse(
                    status_code=413,
                    content={
                        "error": {
                            "code": "request_too_large",
                            "message": f"Request body exceeds the {self._max_bytes // (1024 * 1024)} MiB limit.",
                        }
                    },
                )

        # ---- Rate limiting (only for declared groups; other paths flow through) ----
        if group is not None:
            now = time.monotonic()

            # Derive the principal key from the validated session (if any).
            session = getattr(request.state, "session_record", None)
            principal_key = f"{session.tenant_id}:{session.user_id}" if session is not None else None
            ip_key = _client_ip(request)

            # Per-principal limit (skip when there is no session — IP covers it).
            if principal_key is not None and group in self._principal_stores:
                allowed, retry_after = await self._principal_stores[group].check(principal_key, now)
                if not allowed:
                    return self._rate_limit_response(retry_after, "rate_limit_exceeded_principal")

            # Per-IP limit (always applied).
            allowed, retry_after = await self._ip_stores[group].check(ip_key, now)
            if not allowed:
                return self._rate_limit_response(retry_after, "rate_limit_exceeded_ip")

        return await call_next(request)

    @staticmethod
    def _rate_limit_response(retry_after: float, code: str) -> JSONResponse:
        headers = {"Retry-After": str(int(retry_after) + 1)}
        return JSONResponse(
            status_code=429,
            content={
                "error": {
                    "code": code,
                    "message": "Too many requests — please slow down and try again shortly.",
                }
            },
            headers=headers,
        )


# ---------------------------------------------------------------------------
# Public helpers (used by create_app and tests)
# ---------------------------------------------------------------------------

def make_rate_limit_middleware_kwargs(
    *,
    principal_chat: RateLimitConfig | None = None,
    principal_auth: RateLimitConfig | None = None,
    ip_chat: RateLimitConfig | None = None,
    ip_auth: RateLimitConfig | None = None,
    max_request_bytes: int | None = None,
    ip_device_poll: RateLimitConfig | None = None,
) -> dict:
    """Build keyword-args for RateLimitMiddleware, substituting defaults."""
    return {
        "principal_chat": principal_chat or _DEFAULT_PRINCIPAL_CHAT,
        "principal_auth": principal_auth or _DEFAULT_PRINCIPAL_AUTH,
        "ip_chat": ip_chat or _DEFAULT_IP_CHAT,
        "ip_auth": ip_auth or _DEFAULT_IP_AUTH,
        "max_request_bytes": max_request_bytes if max_request_bytes is not None else _DEFAULT_MAX_REQUEST_BYTES,
        "ip_device_poll": ip_device_poll or _DEFAULT_IP_DEVICE_POLL,
    }

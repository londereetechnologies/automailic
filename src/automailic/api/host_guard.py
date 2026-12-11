"""Host / Origin guard for the HTTP + WebSocket API.

On the trusted local host (``require_session=False``) every API route runs with the
operator's full authority, so the browser is the attack surface:

* **DNS rebinding** — a page on ``evil.example`` re-points its own name at 127.0.0.1 and
  becomes "same-origin" with the API. Its requests still carry ``Host: evil.example``, so
  pinning the Host header to loopback names defeats it.
* **Cross-site requests** — a page on any origin can fire a form/``fetch`` POST at
  ``https://127.0.0.1:<port>``. Browsers always attach ``Origin`` to such requests (and to
  WebSocket handshakes), so refusing unsafe methods whose Origin isn't ours defeats it.

Requests without an ``Origin`` header (CLI, bridge, server-to-server, curl) are not browser
cross-site requests and pass. ``/api/plugin/*`` (bearer-token surface, embedded in
Outlook/Gmail) and ``/api/mail/webhooks/*`` (provider push, verified by clientState) are
exempt from the Origin check; webhooks are also exempt from the Host check because they
arrive on whatever public name the push subscription points at.
"""

from __future__ import annotations

from collections.abc import Iterable
from urllib.parse import urlsplit

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

#: Names that always mean "this machine". ``testserver`` is Starlette's TestClient host.
LOOPBACK_HOSTNAMES = frozenset({"localhost", "127.0.0.1", "::1", "testserver"})
_UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
ORIGIN_EXEMPT_PREFIXES = ("/api/plugin/", "/api/mail/webhooks/")
HOST_EXEMPT_PREFIXES = ("/api/mail/webhooks/",)


def hostname_of(netloc: str | None) -> str | None:
    """``"Example.COM:443"`` → ``"example.com"``; ``"[::1]:3000"`` → ``"::1"``."""
    if not netloc:
        return None
    try:
        host = urlsplit(f"//{netloc.strip()}").hostname
    except ValueError:
        return None
    return host.lower() if host else None


def _is_allowed_hostname(hostname: str | None, allowed: frozenset[str]) -> bool:
    if not hostname:
        return False
    return hostname in allowed or hostname.endswith(".localhost")


class HostOriginGuard:
    """Pure-ASGI middleware (so it also covers WebSocket handshakes)."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        enforce_host: bool,
        allowed_hosts: Iterable[str] = (),
        allowed_origins: Iterable[str] = (),
    ) -> None:
        self.app = app
        self.enforce_host = enforce_host
        self.allowed_hosts = frozenset(LOOPBACK_HOSTNAMES | {h.lower() for h in allowed_hosts if h})
        self.allowed_origins = frozenset(o.rstrip("/").lower() for o in allowed_origins if o)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        path: str = scope.get("path", "")
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        host_header = headers.get("host")

        if self.enforce_host and not path.startswith(HOST_EXEMPT_PREFIXES):
            if not _is_allowed_hostname(hostname_of(host_header), self.allowed_hosts):
                await self._refuse(scope, receive, send, "host_not_allowed", "This server only answers to its own host name.")
                return

        is_ws = scope["type"] == "websocket"
        if (is_ws or scope.get("method", "GET").upper() in _UNSAFE_METHODS) and not path.startswith(ORIGIN_EXEMPT_PREFIXES):
            origin = headers.get("origin")
            if origin is not None and not self._origin_allowed(origin, host_header):
                await self._refuse(scope, receive, send, "origin_not_allowed", "Cross-site request refused.")
                return

        await self.app(scope, receive, send)

    def _origin_allowed(self, origin: str, host_header: str | None) -> bool:
        normalized = origin.strip().rstrip("/").lower()
        if not normalized or normalized == "null":
            return False
        if normalized in self.allowed_origins:
            return True
        try:
            parts = urlsplit(normalized)
        except ValueError:
            return False
        if parts.scheme not in ("http", "https"):
            return False
        # Same-origin: the page was served by this very host:port.
        if host_header and parts.netloc == host_header.strip().lower():
            return True
        # A page served from this machine's loopback (e.g. the Vite dev server, which may
        # proxy to a remote backend) is ours in either mode; an attacker would already need
        # code running locally.
        return _is_allowed_hostname(parts.hostname, LOOPBACK_HOSTNAMES)

    @staticmethod
    async def _refuse(scope: Scope, receive: Receive, send: Send, code: str, message: str) -> None:
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        response = JSONResponse(status_code=403, content={"error": {"code": code, "message": message}})
        await response(scope, receive, send)


class PathScopedCORS:
    """Route ``/api/plugin/*`` through the plugin CORS policy (operator origins + the
    Outlook/Gmail embed origins) and everything else through the operator-configured one,
    so the plugin embed origins never get credentialed reach into the main API."""

    def __init__(self, app: ASGIApp, *, plugin_origins: list[str], general_origins: list[str]) -> None:
        from starlette.middleware.cors import CORSMiddleware  # noqa: PLC0415

        def build(origins: list[str]) -> ASGIApp | None:
            if not origins:
                return None
            return CORSMiddleware(
                app, allow_origins=origins, allow_credentials=True, allow_methods=["*"], allow_headers=["*"]
            )

        self.app = app
        self.plugin_app = build(plugin_origins)
        self.general_app = build(general_origins)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            target = self.plugin_app if scope.get("path", "").startswith("/api/plugin/") else self.general_app
            if target is not None:
                await target(scope, receive, send)
                return
        await self.app(scope, receive, send)

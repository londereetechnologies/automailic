"""Platform surface for hosted cells: the operator's view, and attestation for clients.

docs/hosted-zero-operator-access.md §5.3, §5.6 and §10.

- ``GET /api/attestation`` (public): evidence that this cell runs an attested build, so a client
  can verify before it sends secrets. Never carries key material.
- ``GET /api/platform/health``, ``/api/platform/cell`` (platform operator only): what the
  maintainer needs to run and bill a cell — liveness, key/encryption posture, opaque tenant ids
  and counts. No names, addresses, subjects, bodies or prompts.
- A confinement middleware: a request presenting a platform-operator credential may reach only
  the platform surface. On every tenant-data route it gets 403, whatever else it carries, in
  every auth mode (including the trusted local posture).

The operator credential is a bearer secret whose **SHA-256** is configured in
``AUTOMAILIC_PLATFORM_OPERATOR_TOKEN_SHA256``; the cell never stores the secret itself. With the
variable unset the platform routes are disabled (404).
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import logging
import os

from fastapi import HTTPException, Query, Request
from fastapi.responses import JSONResponse

from automailic.authz import ROLE_PLATFORM_OPERATOR, is_platform_operator_path
from automailic.security.key_release import KeyReleaseError, resolve_attestation_source

logger = logging.getLogger(__name__)

PLATFORM_OPERATOR_HEADER = "X-Platform-Operator-Token"
PLATFORM_OPERATOR_TOKEN_SHA256_ENV = "AUTOMAILIC_PLATFORM_OPERATOR_TOKEN_SHA256"
MAX_ATTESTATION_NONCE_BYTES = 64


def _configured_digest() -> bytes | None:
    raw = os.environ.get(PLATFORM_OPERATOR_TOKEN_SHA256_ENV, "").strip()
    if not raw:
        return None
    try:
        digest = bytes.fromhex(raw)
    except ValueError:
        logger.error("%s is not hex; platform routes disabled", PLATFORM_OPERATOR_TOKEN_SHA256_ENV)
        return None
    return digest if len(digest) == 32 else None


def verify_platform_operator(request: Request) -> None:
    """Raise unless the request carries the configured platform-operator credential."""
    expected = _configured_digest()
    if expected is None:
        raise HTTPException(status_code=404, detail="not found")
    presented = request.headers.get(PLATFORM_OPERATOR_HEADER)
    if not presented:
        raise HTTPException(status_code=401, detail="platform operator credential required")
    if not hmac.compare_digest(hashlib.sha256(presented.encode("utf-8")).digest(), expected):
        raise HTTPException(status_code=401, detail="invalid platform operator credential")


def _key_posture(runtime) -> dict[str, object]:
    """Which key tier and store encryption the cell runs with: names and booleans only."""
    provider = None
    vault = getattr(getattr(runtime, "persistence", None), "_vault", None)
    if vault is None:
        sync = getattr(getattr(runtime, "persistence", None), "_sync", None)
        vault = getattr(sync, "_vault", None)
    if vault is not None:
        provider = getattr(vault, "_key_provider", None)
    posture: dict[str, object] = {"key_provider": type(provider).__name__ if provider is not None else None}
    if provider is not None and hasattr(provider, "unlocked"):
        posture["unlocked"] = bool(provider.unlocked)
    try:
        from automailic.persistence.connect import store_encryption_mode  # noqa: PLC0415

        posture["store_encryption"] = store_encryption_mode()
    except ImportError:  # pragma: no cover - store encryption module absent
        posture["store_encryption"] = None
    return posture


_OPERATOR_HEADER_BYTES = PLATFORM_OPERATOR_HEADER.lower().encode("latin-1")
_FORBIDDEN_BODY = json.dumps(
    {
        "error": {
            "code": "platform_operator_forbidden",
            "message": "a platform operator credential cannot access tenant data",
        }
    }
).encode("utf-8")


class PlatformOperatorConfinement:
    """ASGI middleware: a request presenting a platform-operator credential may reach only the
    platform surface (``authz.PLATFORM_OPERATOR_PATHS``). HTTP gets 403; a WebSocket handshake is
    refused. Requests without the header pass through untouched."""

    def __init__(self, app) -> None:  # type: ignore[no-untyped-def]
        self.app = app

    async def __call__(self, scope, receive, send):  # type: ignore[no-untyped-def]
        if scope["type"] in {"http", "websocket"}:
            presents = any(name == _OPERATOR_HEADER_BYTES for name, _ in scope.get("headers") or ())
            if presents and not is_platform_operator_path(scope.get("path", "")):
                if scope["type"] == "websocket":
                    await send({"type": "websocket.close", "code": 1008})
                    return
                await send(
                    {
                        "type": "http.response.start",
                        "status": 403,
                        "headers": [
                            (b"content-type", b"application/json"),
                            (b"content-length", str(len(_FORBIDDEN_BODY)).encode()),
                        ],
                    }
                )
                await send({"type": "http.response.body", "body": _FORBIDDEN_BODY})
                return
        await self.app(scope, receive, send)


def register(app, deps):
    # Added after the session gate, so it wraps it: an operator credential never reaches a tenant
    # route, and the session gate never sees one. Pure ASGI, so event streams pass straight through.
    app.add_middleware(PlatformOperatorConfinement)

    @app.get("/api/attestation")
    async def attestation(
        request: Request,
        nonce: str | None = Query(default=None, description="base64url, up to 64 bytes, bound into the report"),
    ) -> JSONResponse:
        runtime_data: bytes | None = None
        if nonce:
            try:
                runtime_data = base64.urlsafe_b64decode(nonce + "=" * (-len(nonce) % 4))
            except (binascii.Error, ValueError) as exc:
                raise HTTPException(status_code=422, detail="nonce must be base64url") from exc
            if not runtime_data or len(runtime_data) > MAX_ATTESTATION_NONCE_BYTES:
                raise HTTPException(status_code=422, detail=f"nonce must be 1-{MAX_ATTESTATION_NONCE_BYTES} bytes")
        source = getattr(request.app.state, "attestation_source", None)
        if source is None:
            try:
                source = resolve_attestation_source()
            except KeyReleaseError as exc:
                logger.error("attestation: misconfigured: %s", exc)
                return JSONResponse(status_code=503, content={"attested": False, "error": "attestation unavailable"})
        if source is None:
            return JSONResponse(
                content={
                    "attested": False,
                    "provider": None,
                    "message": "this server is not running in an attested environment",
                }
            )
        try:
            evidence = source.attest(runtime_data)
        except Exception as exc:  # noqa: BLE001 - report unavailability, never details of the TEE
            logger.error("attestation: evidence unavailable: %s", type(exc).__name__)
            return JSONResponse(status_code=503, content={"attested": False, "error": "attestation unavailable"})
        payload = evidence.as_dict()
        payload["attested"] = not evidence.provider.startswith("mock")
        return JSONResponse(content=payload)

    @app.get("/api/platform/health")
    async def platform_health(request: Request) -> dict[str, object]:
        verify_platform_operator(request)
        status_code, readiness = await deps.readiness_payload()
        return {
            "principal": ROLE_PLATFORM_OPERATOR,
            "ready": status_code == 200,
            "status": readiness.get("status") if isinstance(readiness, dict) else None,
            "version": getattr(deps.resolved_settings, "version", None),
            "security": _key_posture(deps.runtime),
        }

    @app.get("/api/platform/cell")
    async def platform_cell(request: Request) -> dict[str, object]:
        """Billing and capacity metadata: opaque ids and counts, nothing a tenant wrote."""
        verify_platform_operator(request)
        persistence = deps.async_persistence
        tenants = []
        for tenant in await persistence.list_tenants():
            mailboxes = await persistence.list_mailboxes(tenant.id)
            users = await persistence.list_users(tenant.id)
            tenants.append({"tenant_id": tenant.id, "mailboxes": len(mailboxes), "users": len(users)})
        return {"principal": ROLE_PLATFORM_OPERATOR, "tenant_count": len(tenants), "tenants": tenants}

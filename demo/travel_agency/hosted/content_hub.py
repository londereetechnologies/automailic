"""Castle & Compass Content Hub — a hosted SaaS MCP server behind OAuth 2.1 (mock).

Unlike the agency's other tools (stdio processes under ``servers/``), this one stands in
for a *hosted* service: the agency's cloud CMS, reached over streamable HTTP at
``<base>/mcp`` and protected exactly as the MCP Authorization spec describes — protected
resource metadata (RFC 9728), an OAuth 2.1 authorization server with PKCE, dynamic client
registration (RFC 7591), resource indicators (RFC 8707), refresh-token rotation,
revocation (RFC 7009), and ``WWW-Authenticate`` challenges with step-up for write scope.
OpenID Connect (``openid email profile``: an RS256 id_token, /userinfo, a JWKS) and the
``whoami`` tool let a client show which account is connected. It exists so an MCP client's
OAuth sign-in can be developed and tested end to end offline.

Tools: search_content, get_article, list_assets, get_asset, list_published, whoami (read,
``content.read``) and publish_document (needs ``content.write``).

Run:   python demo/travel_agency/hosted/content_hub.py --port 8765 [--auto-approve]
Tests: ``serve_in_thread(HubSettings(port=0, auto_approve=True))`` — see hosted/README.md.
"""

from __future__ import annotations

import sys
from pathlib import Path

_DEMO_ROOT = str(Path(__file__).resolve().parents[1])
if _DEMO_ROOT not in sys.path:
    sys.path.insert(0, _DEMO_ROOT)

import argparse
import base64
import binascii
import contextlib
import hashlib
import html
import io
import json
import logging
import mimetypes
import re
import secrets
import socket
import threading
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from functools import lru_cache
from typing import Annotated, Any, AsyncIterator, Callable
from urllib.parse import parse_qs, quote, urlsplit

import uvicorn
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken
from mcp.server.fastmcp import Context, FastMCP
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolResult
from pydantic import Field
from starlette.applications import Starlette
from starlette.authentication import AuthCredentials
from starlette.datastructures import Headers
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from agency_tools import content_data
from agency_tools.common import file_result, read_only, writes
from agency_tools.illustrations import logo
from hosted.oauth import (
    GRANT_TYPES,
    ID_TOKEN_CLAIMS,
    IDENTITY_SCOPES,
    RESOURCE_SCOPES,
    SCOPES,
    TOKEN_ENDPOINT_AUTH_METHODS,
    AuthorizationPageError,
    AuthorizationRedirectError,
    AuthorizationRequest,
    AuthorizationServer,
    Identity,
    OAuthError,
    canonical_uri,
    redirect_uri_problem,
)

log = logging.getLogger("content_hub")

RESOURCE_NAME = "Castle & Compass Content Hub"
USER_EMAIL = "alex@castleandcompass.example"
USER_NAME = "Alex Rivera"
WORKSPACE = "Castle & Compass Travel"
WRITE_TOOLS = frozenset({"publish_document"})
MAX_MCP_BODY = 32 * 1024 * 1024
MAX_DOCUMENT_BYTES = 20 * 1024 * 1024
NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}
PAGE_HEADERS = {
    "Cache-Control": "no-store",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; img-src data:; frame-ancestors 'none'; base-uri 'none'",
    "Referrer-Policy": "no-referrer",
}


# ---------------------------------------------------------------------- settings


@dataclass(frozen=True)
class HubSettings:
    """Knobs for one Content Hub. ``port=0`` binds a free port (serve_in_thread resolves it)."""

    host: str = "127.0.0.1"
    port: int = 8765
    public_url: str | None = None  # externally visible base URL; default http://HOST:PORT
    auto_approve: bool = False  # skip the consent screen
    access_token_ttl: int = 3600
    refresh_token_ttl: int = 30 * 24 * 3600  # 0 = never expires
    authorization_code_ttl: int = 60
    dcr_enabled: bool = True  # RFC 7591 dynamic client registration at /register
    client_id: str | None = None  # optional pre-registered client (the only one when dcr_enabled=False)
    client_secret: str | None = None
    client_name: str | None = None
    redirect_uris: tuple[str, ...] = ()  # pre-registered client's redirect URIs; empty = any loopback URI
    rotate_refresh_tokens: bool = True
    user_email: str = USER_EMAIL  # the signed-in user: consent screen, id_token, /userinfo, whoami
    user_name: str = USER_NAME
    workspace: str = WORKSPACE  # whoami's workspace
    clock: Callable[[], float] = field(default=time.time, compare=False, repr=False)  # tests inject a fake clock

    @property
    def base_url(self) -> str:
        if self.public_url:
            return canonical_uri(self.public_url).rstrip("/")
        host = {"": "127.0.0.1", "0.0.0.0": "127.0.0.1", "::": "::1"}.get(self.host, self.host)
        return f"http://{f'[{host}]' if ':' in host else host}:{self.port}"


@dataclass(frozen=True)
class PublishedDocument:
    doc_id: str
    title: str
    filename: str
    mime_type: str
    data: bytes = field(repr=False)
    sha256: str
    published_at: str
    published_by: str

    def listing(self, base_url: str) -> dict[str, Any]:
        return {
            "doc_id": self.doc_id,
            "title": self.title,
            "filename": self.filename,
            "mime_type": self.mime_type,
            "size_bytes": len(self.data),
            "sha256": self.sha256,
            "url": f"{base_url}/published/{self.doc_id}",
            "published_at": self.published_at,
            "published_by": self.published_by,
        }


class ContentHub:
    """One running Content Hub: settings, the authorization server, and the CMS state."""

    def __init__(self, settings: HubSettings) -> None:
        base = settings.base_url
        parts = urlsplit(base)
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.path or parts.query or parts.fragment:
            raise ValueError(f"the public URL must look like scheme://host[:port] with no path, got {base!r}")
        if not settings.dcr_enabled and not settings.client_id:
            raise ValueError("with dynamic client registration off, a pre-registered client_id is required")
        self.settings = settings
        self.base_url = base
        self.resource_url = f"{base}/mcp"
        self.resource_metadata_url = f"{base}/.well-known/oauth-protected-resource/mcp"
        self.auth = AuthorizationServer(
            issuer=base,
            resource=self.resource_url,
            realm=RESOURCE_NAME,
            access_token_ttl=settings.access_token_ttl,
            refresh_token_ttl=settings.refresh_token_ttl,
            code_ttl=settings.authorization_code_ttl,
            rotate_refresh_tokens=settings.rotate_refresh_tokens,
            identity=Identity(email=settings.user_email, name=settings.user_name),
            clock=settings.clock,
        )
        if settings.client_id:
            self.auth.add_client(
                settings.client_id,
                client_secret=settings.client_secret,
                redirect_uris=settings.redirect_uris,
                client_name=settings.client_name,
            )
        self.session_manager: StreamableHTTPSessionManager | None = None  # set while the app runs
        self._published: dict[str, PublishedDocument] = {}
        self._lock = threading.Lock()

    # -------------------------------------------------------------- metadata

    def protected_resource_metadata(self) -> dict[str, Any]:
        """RFC 9728 — served at both well-known paths. Only the resource's own scopes: the
        OpenID Connect scopes belong to the authorization server, whose metadata lists them."""
        return {
            "resource": self.resource_url,
            "authorization_servers": [self.base_url],
            "scopes_supported": list(RESOURCE_SCOPES),
            "bearer_methods_supported": ["header"],
            "resource_name": RESOURCE_NAME,
        }

    def authorization_server_metadata(self) -> dict[str, Any]:
        """RFC 8414, which is also OpenID Connect Discovery (served as /.well-known/openid-configuration)."""
        base = self.base_url
        metadata: dict[str, Any] = {
            "issuer": base,
            "authorization_endpoint": f"{base}/authorize",
            "token_endpoint": f"{base}/token",
            "userinfo_endpoint": f"{base}/userinfo",
            "jwks_uri": f"{base}/.well-known/jwks.json",
        }
        if self.settings.dcr_enabled:
            metadata["registration_endpoint"] = f"{base}/register"
        metadata.update(
            revocation_endpoint=f"{base}/revoke",
            scopes_supported=list(SCOPES),
            response_types_supported=["code"],
            grant_types_supported=list(GRANT_TYPES),
            subject_types_supported=["public"],
            id_token_signing_alg_values_supported=["RS256"],
            claims_supported=list(ID_TOKEN_CLAIMS),
            token_endpoint_auth_methods_supported=list(TOKEN_ENDPOINT_AUTH_METHODS),
            revocation_endpoint_auth_methods_supported=list(TOKEN_ENDPOINT_AUTH_METHODS),
            code_challenge_methods_supported=["S256"],
            authorization_response_iss_parameter_supported=True,
        )
        return metadata

    def transport_security(self) -> TransportSecuritySettings:
        """DNS-rebinding protection for /mcp: the public host plus loopback."""
        parts = urlsplit(self.base_url)
        loopback = ("127.0.0.1", "localhost", "[::1]")
        return TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=[parts.netloc, *(f"{host}:*" for host in loopback)],
            allowed_origins=[
                f"{parts.scheme}://{parts.netloc}",
                *(f"{scheme}://{host}:*" for scheme in ("http", "https") for host in loopback),
            ],
        )

    # ------------------------------------------------------------------ CMS

    def asset_url(self, asset: content_data.Asset) -> str:
        return f"{self.base_url}/assets/{asset.filename}"

    def asset_listing(self, asset_id: str) -> dict[str, Any]:
        asset = content_data.ASSETS[asset_id]
        width, height = asset.size
        return {
            "asset_id": asset.asset_id,
            "title": asset.title,
            "alt": asset.alt,
            "mime_type": asset.mime_type,
            "width": width,
            "height": height,
            "url": self.asset_url(asset),
        }

    def publish(self, *, title: str, filename: str, mime_type: str, data: bytes, published_by: str) -> PublishedDocument:
        doc = PublishedDocument(
            doc_id=f"doc-{secrets.token_hex(6)}",
            title=title,
            filename=filename,
            mime_type=mime_type,
            data=data,
            sha256=hashlib.sha256(data).hexdigest(),
            published_at=datetime.fromtimestamp(self.settings.clock(), tz=timezone.utc).isoformat(timespec="seconds"),
            published_by=published_by,
        )
        with self._lock:
            self._published[doc.doc_id] = doc
        log.info("published %s (%s, %d bytes) by %s", doc.doc_id, doc.filename, len(data), published_by)
        return doc

    def published(self, doc_id: str) -> PublishedDocument | None:
        with self._lock:
            return self._published.get(doc_id)

    def published_documents(self) -> list[PublishedDocument]:
        """Newest first."""
        with self._lock:
            return list(reversed(self._published.values()))


# --------------------------------------------------------------------- MCP tools


def _find_asset(value: str) -> content_data.Asset:
    key = value.strip().rsplit("/", 1)[-1]  # accept an id, a filename, or an asset URL
    stem, dot, ext = key.rpartition(".")
    if dot and ext.lower() in ("jpg", "jpeg", "png"):
        key = stem
    asset = content_data.ASSETS.get(key)
    if asset is None:
        raise ValueError(f"No asset {value!r}; list_assets shows the image library")
    return asset


def _decode_base64(value: str) -> bytes:
    compact = "".join(value.split())
    compact += "=" * (-len(compact) % 4)
    for altchars in (None, b"-_"):  # standard, then URL-safe alphabet
        try:
            return base64.b64decode(compact, altchars=altchars, validate=True)
        except (binascii.Error, ValueError):
            continue
    raise ValueError("document_base64 is not valid base64")


def _caller(hub: ContentHub, ctx: Context) -> str:
    """Who is publishing: the signed-in user via the OAuth client behind the bearer token."""
    try:
        request = ctx.request_context.request
    except (LookupError, ValueError, AttributeError):
        request = None
    user = getattr(request, "scope", {}).get("user") if request is not None else None
    if not isinstance(user, AuthenticatedUser):
        return hub.settings.user_email
    client = hub.auth.get_client(user.access_token.client_id)
    return f"{hub.settings.user_email} via {client.display_name if client else user.access_token.client_id}"


def build_mcp_server(hub: ContentHub) -> FastMCP:
    mcp = FastMCP(
        "content-hub",
        instructions=(
            "Castle & Compass Content Hub, the agency's hosted CMS. search_content finds client-ready copy "
            "(resort blurbs, first-timer tips, when-to-go guidance, offer copy); get_article returns the markdown "
            "plus image_urls you can download; get_asset returns an image as a file. publish_document (needs the "
            "content.write scope) publishes a finished document and returns its shareable URL."
        ),
        website_url=hub.base_url,
        log_level="WARNING",
        transport_security=hub.transport_security(),
    )

    @mcp.tool(annotations=read_only("Search content"))
    def search_content(query: str, limit: int = 5) -> dict[str, Any]:
        """Search client-ready articles: resort blurbs, first-timer tips, when-to-go guidance and offer copy
        (e.g. 'polynesian', 'skyliner resorts', 'summer offer'). Returns matches with a snippet; open one with get_article."""
        results = content_data.search(query, limit)
        return {
            "query": query,
            "results": [
                {
                    "article_id": article.article_id,
                    "title": article.title,
                    "kind": article.kind,
                    "summary": article.summary,
                    "snippet": snippet,
                    "image_count": len(article.asset_ids),
                }
                for article, _score, snippet in results
            ],
        }

    @mcp.tool(annotations=read_only("Open an article"))
    def get_article(article_id: str) -> dict[str, Any]:
        """Open an article: its markdown body plus image_urls — plain, absolute URLs of its illustrations
        that can be downloaded without signing in. Use get_asset to receive an image as a file instead."""
        article = content_data.ARTICLES.get(article_id.strip())
        if article is None:
            raise ValueError(f"No article {article_id!r}; find one with search_content")
        images = [hub.asset_listing(asset_id) for asset_id in article.asset_ids]
        result: dict[str, Any] = {
            "article_id": article.article_id,
            "title": article.title,
            "kind": article.kind,
            "summary": article.summary,
            "tags": list(article.tags),
            "updated": article.updated,
        }
        if article.resort_id:
            result["resort_id"] = article.resort_id
        if article.offer_id:
            result["offer_id"] = article.offer_id
        result.update(
            body_markdown=article.body_markdown,
            image_urls=[image["url"] for image in images],
            images=[{key: image[key] for key in ("asset_id", "url", "alt", "mime_type")} for image in images],
        )
        return result

    @mcp.tool(annotations=read_only("List images"))
    def list_assets() -> dict[str, Any]:
        """The image library — resort and park illustrations plus the agency logo — with URLs and the articles using each."""
        return {
            "assets": [
                {**hub.asset_listing(asset_id), "used_in": content_data.articles_using(asset_id)}
                for asset_id in content_data.ASSETS
            ]
        }

    @mcp.tool(annotations=read_only("Get an image file"))
    def get_asset(asset_id: str) -> CallToolResult:
        """Get one image from the library as a file (an embedded resource that can be saved or attached to an email)."""
        asset = _find_asset(asset_id)
        data = content_data.asset_bytes(asset.asset_id)
        summary = {
            **hub.asset_listing(asset.asset_id),
            "filename": asset.filename,
            "size_bytes": len(data),
            "note": "The image is attached as a file resource.",
        }
        return file_result(summary, files=[(hub.asset_url(asset), asset.mime_type, data)])

    @mcp.tool(annotations=writes("Publish a document"))
    def publish_document(
        title: Annotated[str, Field(description="Title shown in the Content Hub, e.g. 'Smith Family — Vacation Proposal'")],
        filename: Annotated[str, Field(description="File name with extension, e.g. 'smith-proposal.pdf'")],
        mime_type: Annotated[str, Field(description="Media type of the document, e.g. 'application/pdf'")],
        document_base64: Annotated[
            str,
            Field(
                description="The document's bytes, base64-encoded",
                json_schema_extra={"contentEncoding": "base64"},
            ),
        ],
        ctx: Context,
    ) -> dict[str, Any]:
        """Publish a finished document (a proposal PDF, a flyer, an itinerary) to the Content Hub and get a
        shareable download URL. Requires the content.write scope."""
        data = _decode_base64(document_base64)
        if not data:
            raise ValueError("document_base64 decodes to an empty document")
        if len(data) > MAX_DOCUMENT_BYTES:
            raise ValueError(f"documents are limited to {MAX_DOCUMENT_BYTES // (1024 * 1024)} MB")
        name = Path(filename.replace("\\", "/")).name.strip()
        if not name or name.startswith("."):
            raise ValueError(f"invalid filename {filename!r}")
        media_type = mime_type.strip().lower() or mimetypes.guess_type(name)[0] or "application/octet-stream"
        if not re.fullmatch(r"[\w.+-]+/[\w.+-]+", media_type):
            raise ValueError(f"invalid mime_type {mime_type!r}")
        doc = hub.publish(
            title=title.strip() or name,
            filename=name[:200],
            mime_type=media_type,
            data=data,
            published_by=_caller(hub, ctx),
        )
        return {"published": doc.listing(hub.base_url)}

    @mcp.tool(annotations=read_only("List published documents"))
    def list_published() -> dict[str, Any]:
        """Documents published to the Content Hub, newest first, with their download URLs."""
        return {"documents": [doc.listing(hub.base_url) for doc in hub.published_documents()]}

    @mcp.tool(annotations=read_only("Who am I signed in as"))
    def whoami() -> dict[str, Any]:
        """The Content Hub account this connection is signed in as: email, name and workspace."""
        settings = hub.settings
        return {"account": {"email": settings.user_email, "name": settings.user_name, "workspace": settings.workspace}}

    return mcp


# ----------------------------------------------------------- resource-server gate


class _BodyTooLarge(Exception):
    pass


class _ClientGone(Exception):
    pass


def _bearer_token(header: str | None) -> str | None:
    scheme, _, token = (header or "").strip().partition(" ")
    if scheme.lower() != "bearer":
        return None
    return token.strip() or None


async def _read_body(scope: Scope, receive: Receive, limit: int) -> bytes:
    declared = Headers(scope=scope).get("content-length", "")
    if declared.isdigit() and int(declared) > limit:
        raise _BodyTooLarge
    chunks: list[bytes] = []
    size = 0
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            raise _ClientGone
        chunk = message.get("body", b"")
        size += len(chunk)
        if size > limit:
            raise _BodyTooLarge
        chunks.append(chunk)
        if not message.get("more_body", False):
            return b"".join(chunks)


def _replay(body: bytes, receive: Receive) -> Receive:
    """A receive() that hands the already-read body to the app once, then defers to the client."""
    delivered = False

    async def replay() -> dict[str, Any]:
        nonlocal delivered
        if not delivered:
            delivered = True
            return {"type": "http.request", "body": body, "more_body": False}
        return await receive()

    return replay


def _write_tool_calls(body: bytes) -> list[str]:
    """Names of write tools invoked by a JSON-RPC message (or batch) in a POST body."""
    try:
        payload = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return []
    names = []
    for message in payload if isinstance(payload, list) else [payload]:
        if isinstance(message, dict) and message.get("method") == "tools/call":
            params = message.get("params")
            name = params.get("name") if isinstance(params, dict) else None
            if name in WRITE_TOOLS:
                names.append(name)
    return names


class BearerGate:
    """The MCP resource server's front door (RFC 6750 + MCP Authorization).

    * no token → 401 ``Bearer resource_metadata="…", scope="content.read"``
    * bad token (unknown, expired, revoked, other audience) → 401 with ``error="invalid_token"`` first
    * a ``tools/call`` of a write tool without ``content.write`` → 403
      ``Bearer error="insufficient_scope", scope="content.read content.write", resource_metadata="…"``
      (the POST body is peeked here, then replayed to the transport)

    Authorized requests carry ``scope["user"]`` (an ``AuthenticatedUser``), which also binds each
    MCP session to the OAuth client that created it.
    """

    def __init__(self, hub: ContentHub, app: ASGIApp) -> None:
        self.hub = hub
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        token = _bearer_token(Headers(scope=scope).get("authorization"))
        if token is None:
            await self._reject(scope, receive, send, 401, None, f"Sign in to {RESOURCE_NAME}: this endpoint requires an OAuth bearer token")
            return
        record, problem = self.hub.auth.check_access_token(token)
        if record is None:
            await self._reject(scope, receive, send, 401, "invalid_token", problem or "Invalid access token")
            return
        granted = set(record.scope)
        if "content.read" not in granted:
            await self._reject(scope, receive, send, 403, "insufficient_scope", "This token lacks content.read", "content.read")
            return
        if scope["method"] == "POST":
            try:
                body = await _read_body(scope, receive, MAX_MCP_BODY)
            except _ClientGone:
                return
            except _BodyTooLarge:
                response = JSONResponse({"error": "request_too_large", "error_description": "Request body is too large"}, status_code=413)
                await response(scope, receive, send)
                return
            blocked = _write_tool_calls(body)
            if blocked and "content.write" not in granted:
                await self._reject(
                    scope, receive, send, 403, "insufficient_scope",
                    f"{blocked[0]} requires the content.write scope", "content.read content.write",
                )
                return
            receive = _replay(body, receive)
        access = AccessToken(
            token=token,
            client_id=record.client_id,
            scopes=list(record.scope),
            expires_at=int(record.expires_at) if record.expires_at is not None else None,
            resource=record.resource,
            subject=self.hub.settings.user_email,
            claims={"iss": self.hub.base_url},
        )
        scope = {**scope, "user": AuthenticatedUser(access), "auth": AuthCredentials(list(record.scope))}
        await self.app(scope, receive, send)

    def challenge(self, error: str | None, needed: str = "content.read") -> str:
        metadata = self.hub.resource_metadata_url
        if error == "insufficient_scope":
            return f'Bearer error="insufficient_scope", scope="{needed}", resource_metadata="{metadata}"'
        prefix = f'error="{error}", ' if error else ""
        return f'Bearer {prefix}resource_metadata="{metadata}", scope="content.read"'

    async def _reject(
        self, scope: Scope, receive: Receive, send: Send, status: int, error: str | None, description: str, needed: str = "content.read"
    ) -> None:
        body = {"error": error or "unauthorized", "error_description": description}
        headers = {"WWW-Authenticate": self.challenge(error, needed), "Cache-Control": "no-store"}
        await JSONResponse(body, status_code=status, headers=headers)(scope, receive, send)


# ------------------------------------------------------------------------ pages

_CSS = """
:root { --navy:#152242; --gold:#c9a24a; --ink:#1f242d; --muted:#6a7280; --rule:#e2ddd2; --cream:#faf6ee; }
* { box-sizing: border-box; }
body { margin:0; padding:16px; background:var(--cream); color:var(--ink);
  font:15px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif; }
.card { max-width:460px; margin:40px auto; background:#fff; border:1px solid var(--rule); border-radius:12px;
  overflow:hidden; box-shadow:0 8px 30px rgba(21,34,66,.08); }
header { background:var(--navy); color:#fff; padding:18px 24px; display:flex; gap:14px; align-items:center; }
header img { border-radius:50%; }
.brand { font-weight:700; font-size:17px; }
.sub { color:var(--gold); font-size:12px; letter-spacing:.06em; text-transform:uppercase; }
main { padding:22px 24px 8px; }
.who { color:var(--muted); font-size:13px; margin:0 0 14px; }
h1 { font-size:19px; margin:0 0 14px; }
ul.scopes { list-style:none; padding:0; margin:0 0 16px; }
ul.scopes li { padding:10px 12px; border:1px solid var(--rule); border-radius:8px; margin-bottom:8px; }
ul.scopes strong { display:block; }
ul.scopes span, .note { color:var(--muted); font-size:13px; }
.actions { display:flex; gap:12px; justify-content:flex-end; margin:18px 0 16px; }
button { font:inherit; padding:9px 20px; border-radius:8px; cursor:pointer; border:1px solid var(--navy); }
button.allow { background:var(--navy); color:#fff; }
button.deny { background:#fff; color:var(--navy); }
footer { padding:12px 24px; border-top:1px solid var(--rule); color:var(--muted); font-size:12px; }
code { font-size:12px; background:var(--cream); padding:1px 5px; border-radius:4px; overflow-wrap:anywhere; }
table { border-collapse:collapse; width:100%; font-size:13px; margin-bottom:16px; }
td { padding:6px 0; border-bottom:1px solid var(--rule); vertical-align:top; }
td:first-child { color:var(--muted); padding-right:12px; white-space:nowrap; }
"""


@lru_cache(maxsize=1)
def _logo_data_uri() -> str:
    buffer = io.BytesIO()
    logo(96).save(buffer, format="PNG", optimize=True)
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


def _html_page(title: str, body: str) -> str:
    esc = html.escape
    return (
        f'<!doctype html>\n<html lang="en"><head><meta charset="utf-8">'
        f'<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{esc(title)}</title><style>{_CSS}</style></head>\n"
        f'<body><div class="card">\n<header><img src="{_logo_data_uri()}" alt="" width="40" height="40">'
        f'<div><div class="brand">{esc(RESOURCE_NAME)}</div><div class="sub">Castle &amp; Compass Travel</div></div></header>\n'
        f"{body}\n</div></body></html>\n"
    )


def render_consent_page(hub: ContentHub, request: AuthorizationRequest, nonce: str) -> str:
    esc = html.escape
    client = hub.auth.get_client(request.client_id)
    name = client.display_name if client else request.client_id
    items = []
    if set(request.scope) & set(IDENTITY_SCOPES):
        items.append(
            "<li><strong>See your email address and name</strong>"
            "<span>So the app can show which Castle &amp; Compass account is connected.</span></li>"
        )
    if "content.read" in request.scope:
        items.append(
            "<li><strong>Read content (articles, images)</strong>"
            "<span>Search and open articles, resort blurbs, offer copy and the image library.</span></li>"
        )
    if "content.write" in request.scope:
        items.append(
            "<li><strong>Publish documents</strong>"
            "<span>Publish finished documents to the Content Hub with shareable links.</span></li>"
        )
    target = urlsplit(request.redirect_uri)
    back_to = f"{target.scheme}://{target.netloc}"
    scope_items = "".join(items)
    body = f"""<main>
<p class="who">Signed in as <strong>{esc(hub.settings.user_email)}</strong></p>
<h1><span class="client">{esc(name)}</span> wants to:</h1>
<ul class="scopes">{scope_items}</ul>
<p class="note">Choosing either option sends you back to <code>{esc(back_to)}</code>.</p>
<form method="post" action="{esc(hub.base_url)}/authorize/decision">
<input type="hidden" name="nonce" value="{esc(nonce)}">
<div class="actions"><button class="deny" type="submit" name="decision" value="deny">Deny</button><button class="allow" type="submit" name="decision" value="allow" autofocus>Allow</button></div>
</form>
</main>
<footer>Client ID <code>{esc(request.client_id)}</code> · Only allow applications you trust.</footer>"""
    return _html_page(f"Allow {name}? · {RESOURCE_NAME}", body)


def render_error_page(title: str, detail: str) -> str:
    esc = html.escape
    body = f"""<main>
<h1>{esc(title)}</h1>
<p>{esc(detail)}</p>
<p class="note">Go back to the application and start signing in again. If this keeps happening, contact the application's developer.</p>
</main>"""
    return _html_page(f"{title} · {RESOURCE_NAME}", body)


def render_landing_page(hub: ContentHub) -> str:
    esc = html.escape
    rows = [
        ("MCP endpoint", hub.resource_url),
        ("Resource metadata", hub.resource_metadata_url),
        ("Authorization server", f"{hub.base_url}/.well-known/oauth-authorization-server"),
        ("Client registration", f"{hub.base_url}/register" if hub.settings.dcr_enabled else "pre-registered client only"),
    ]
    table = "".join(f"<tr><td>{esc(label)}</td><td><code>{esc(value)}</code></td></tr>" for label, value in rows)
    body = f"""<main>
<h1>The agency's hosted CMS</h1>
<p class="note">Client-ready articles, resort artwork and published documents for Castle &amp; Compass Travel,
available to AI assistants over MCP (streamable HTTP) with OAuth 2.1 sign-in. Demo service — all content is fictional.</p>
<table>{table}</table>
</main>
<footer>{len(content_data.ARTICLES)} articles · {len(content_data.ASSETS)} images · {len(hub.published_documents())} published documents</footer>"""
    return _html_page(RESOURCE_NAME, body)


# ------------------------------------------------------------------------ routes


def _hub(request: Request) -> ContentHub:
    return request.app.state.hub


def _page(body: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(body, status_code=status, headers=PAGE_HEADERS)


def _redirect(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=302, headers={"Cache-Control": "no-store"})


def _oauth_error(error: OAuthError) -> JSONResponse:
    return JSONResponse(error.body(), status_code=error.status, headers={**NO_STORE, **error.headers})


def _not_found() -> JSONResponse:
    return JSONResponse({"error": "not_found"}, status_code=404)


def _media_type(request: Request) -> str:
    return request.headers.get("content-type", "").split(";", 1)[0].strip().lower()


def _parse_form(body: bytes) -> dict[str, list[str]]:
    try:
        return parse_qs(body.decode("utf-8"), keep_blank_values=True)
    except UnicodeDecodeError:
        return {}


def _content_disposition(kind: str, filename: str) -> str:
    fallback = re.sub(r'[^A-Za-z0-9._ -]', "_", filename) or "download"
    return f"{kind}; filename=\"{fallback}\"; filename*=UTF-8''{quote(filename, safe='')}"


async def _landing(request: Request) -> Response:
    return _page(render_landing_page(_hub(request)))


async def _protected_resource_metadata(request: Request) -> Response:
    return JSONResponse(_hub(request).protected_resource_metadata())


async def _authorization_server_metadata(request: Request) -> Response:
    return JSONResponse(_hub(request).authorization_server_metadata())


async def _register(request: Request) -> Response:
    if _media_type(request) != "application/json":
        return _oauth_error(OAuthError("invalid_client_metadata", "Send the registration request as application/json"))
    try:
        metadata = json.loads(await request.body())
    except ValueError:
        return _oauth_error(OAuthError("invalid_client_metadata", "The request body is not valid JSON"))
    try:
        client = _hub(request).auth.register_client(metadata)
    except OAuthError as error:
        return _oauth_error(error)
    return JSONResponse(client.registration_response(), status_code=201, headers=NO_STORE)


async def _authorize(request: Request) -> Response:
    hub = _hub(request)
    try:
        auth_request = hub.auth.validate_authorization_request(parse_qs(request.url.query, keep_blank_values=True))
    except AuthorizationPageError as error:
        return _page(render_error_page(error.title, error.detail), status=400)
    except AuthorizationRedirectError as error:
        return _redirect(hub.auth.error_redirect(error.redirect_uri, error.error, error.description, error.state))
    if hub.settings.auto_approve:
        return _redirect(hub.auth.success_redirect(auth_request, hub.auth.issue_code(auth_request)))
    return _page(render_consent_page(hub, auth_request, hub.auth.begin_consent(auth_request)))


async def _decision(request: Request) -> Response:
    hub = _hub(request)
    form = _parse_form(await request.body())
    nonce = (form.get("nonce") or [""])[0]
    auth_request = hub.auth.complete_consent(nonce) if nonce else None
    if auth_request is None:
        return _page(
            render_error_page(
                "This sign-in request has expired",
                "The consent screen was already used or has timed out, so it can't be submitted again.",
            ),
            status=400,
        )
    if (form.get("decision") or [""])[0] == "allow":
        return _redirect(hub.auth.success_redirect(auth_request, hub.auth.issue_code(auth_request)))
    log.info("user denied authorization for %s", auth_request.client_id)
    return _redirect(
        hub.auth.error_redirect(auth_request.redirect_uri, "access_denied", "The user denied the request", auth_request.state)
    )


async def _token(request: Request) -> Response:
    if _media_type(request) != "application/x-www-form-urlencoded":
        return _oauth_error(OAuthError("invalid_request", "Token requests must be application/x-www-form-urlencoded"))
    try:
        body = _hub(request).auth.token(_parse_form(await request.body()), request.headers.get("authorization"))
    except OAuthError as error:
        return _oauth_error(error)
    return JSONResponse(body, headers=NO_STORE)


async def _revoke(request: Request) -> Response:
    if _media_type(request) != "application/x-www-form-urlencoded":
        return _oauth_error(OAuthError("invalid_request", "Revocation requests must be application/x-www-form-urlencoded"))
    try:
        _hub(request).auth.revoke(_parse_form(await request.body()), request.headers.get("authorization"))
    except OAuthError as error:
        return _oauth_error(error)
    return Response(status_code=200, headers=NO_STORE)


async def _userinfo(request: Request) -> Response:
    """OIDC UserInfo (GET or POST, bearer token in the Authorization header)."""
    try:
        claims = _hub(request).auth.userinfo(request.headers.get("authorization"))
    except OAuthError as error:
        return _oauth_error(error)
    return JSONResponse(claims, headers=NO_STORE)


async def _jwks(request: Request) -> Response:
    return JSONResponse(_hub(request).auth.jwks())


async def _asset(request: Request) -> Response:
    stem, dot, ext = request.path_params["filename"].rpartition(".")
    asset = content_data.ASSETS.get(stem) if dot else None
    if asset is None or ext.lower() not in ({"jpg", "jpeg"} if asset.extension == "jpg" else {asset.extension}):
        return _not_found()
    return Response(
        content_data.asset_bytes(asset.asset_id),
        media_type=asset.mime_type,
        headers={"Cache-Control": "public, max-age=3600", "Content-Disposition": _content_disposition("inline", asset.filename)},
    )


async def _published(request: Request) -> Response:
    doc = _hub(request).published(request.path_params["doc_id"])
    if doc is None:
        return _not_found()
    return Response(
        doc.data,
        media_type=doc.mime_type,
        headers={
            "Content-Disposition": _content_disposition("attachment", doc.filename),
            "ETag": f'"{doc.sha256}"',
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox; default-src 'none'",  # user content never runs as this origin
        },
    )


def create_app(settings: HubSettings | None = None) -> Starlette:
    """The Content Hub as an ASGI app. ``app.state.hub`` is its ContentHub (state, auth server)."""
    hub = ContentHub(settings or HubSettings())

    @contextlib.asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncIterator[None]:
        server = build_mcp_server(hub)  # fresh per run: a session manager can only run once
        server.streamable_http_app()  # creates server.session_manager
        async with server.session_manager.run():
            hub.session_manager = server.session_manager
            try:
                yield
            finally:
                hub.session_manager = None

    async def mcp_transport(scope: Scope, receive: Receive, send: Send) -> None:
        manager = hub.session_manager
        if manager is None:
            response = JSONResponse({"error": "temporarily_unavailable", "error_description": "The MCP service is not running"}, status_code=503)
            await response(scope, receive, send)
            return
        await manager.handle_request(scope, receive, send)

    routes = [
        Route("/", _landing, methods=["GET"]),
        Route("/.well-known/oauth-protected-resource/mcp", _protected_resource_metadata, methods=["GET"]),
        Route("/.well-known/oauth-protected-resource", _protected_resource_metadata, methods=["GET"]),
        Route("/.well-known/oauth-authorization-server", _authorization_server_metadata, methods=["GET"]),
        Route("/.well-known/openid-configuration", _authorization_server_metadata, methods=["GET"]),
        Route("/.well-known/jwks.json", _jwks, methods=["GET"]),
        Route("/userinfo", _userinfo, methods=["GET", "POST"]),
        Route("/authorize", _authorize, methods=["GET"]),
        Route("/authorize/decision", _decision, methods=["POST"]),
        Route("/token", _token, methods=["POST"]),
        Route("/revoke", _revoke, methods=["POST"]),
        Route("/assets/{filename}", _asset, methods=["GET"]),
        Route("/published/{doc_id}", _published, methods=["GET"]),
        Route("/mcp", BearerGate(hub, mcp_transport)),
    ]
    if hub.settings.dcr_enabled:
        routes.append(Route("/register", _register, methods=["POST"]))
    middleware = [
        Middleware(
            CORSMiddleware,  # browser-based MCP clients (e.g. the MCP Inspector)
            allow_origins=["*"],
            allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
            allow_headers=["Authorization", "Content-Type", "Mcp-Session-Id", "Mcp-Protocol-Version", "Last-Event-ID"],
            expose_headers=["Mcp-Session-Id", "Mcp-Protocol-Version", "WWW-Authenticate"],
        )
    ]
    app = Starlette(routes=routes, middleware=middleware, lifespan=lifespan)
    app.state.hub = hub
    return app


# ------------------------------------------------------------ background server


class ContentHubServer:
    """A Content Hub running on a background uvicorn thread. Use as a context manager, or call stop()."""

    def __init__(self, app: Starlette, server: uvicorn.Server, thread: threading.Thread, sock: socket.socket) -> None:
        self.app = app
        self._server = server
        self._thread = thread
        self._socket = sock

    @property
    def hub(self) -> ContentHub:
        return self.app.state.hub

    @property
    def settings(self) -> HubSettings:
        return self.hub.settings

    @property
    def base_url(self) -> str:
        return self.hub.base_url

    @property
    def mcp_url(self) -> str:
        return self.hub.resource_url

    def mint_tokens(self, scope: str = "content.read", **kwargs: Any) -> dict[str, Any]:
        """Tokens as if an authorization had just completed — for tests that only need a bearer token."""
        return self.hub.auth.mint_tokens(scope=scope, **kwargs)

    def stop(self, timeout: float = 5.0) -> None:
        if self._thread.is_alive():
            self._server.should_exit = True
            self._thread.join(timeout)
            if self._thread.is_alive():
                self._server.force_exit = True
                self._thread.join(timeout)
        with contextlib.suppress(OSError):
            self._socket.close()

    def __enter__(self) -> ContentHubServer:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.stop()


def _bind(host: str, port: int) -> socket.socket:
    sock = socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
    except OSError:
        sock.close()
        raise
    return sock


def serve_in_thread(settings: HubSettings | None = None, *, startup_timeout: float = 10.0, **overrides: Any) -> ContentHubServer:
    """Start a Content Hub on a background thread and wait until it accepts requests.

    ``settings`` defaults to ``HubSettings(port=0)`` (a free port on 127.0.0.1); keyword
    overrides are applied on top, e.g. ``serve_in_thread(auto_approve=True)``. The returned
    handle has ``base_url``, ``mcp_url``, ``hub`` and ``stop()``.
    """
    settings = replace(settings or HubSettings(port=0), **overrides)
    sock = _bind(settings.host, settings.port)
    try:
        settings = replace(settings, port=sock.getsockname()[1])
        app = create_app(settings)
        config = uvicorn.Config(
            app, log_config=None, log_level="warning", access_log=False, lifespan="on", ws="none", timeout_graceful_shutdown=2
        )
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, name=f"content-hub:{settings.port}", daemon=True)
        thread.start()
    except BaseException:
        sock.close()
        raise
    handle = ContentHubServer(app, server, thread, sock)
    deadline = time.monotonic() + startup_timeout
    while not server.started:
        if not thread.is_alive() or time.monotonic() > deadline:
            handle.stop(1.0)
            raise RuntimeError(f"the Content Hub did not start on {settings.base_url}")
        time.sleep(0.01)
    return handle


# ------------------------------------------------------------------------- CLI


def _duration(seconds: int) -> str:
    for unit, size in (("day", 86400), ("hour", 3600), ("minute", 60)):
        if seconds >= size and seconds % size == 0:
            count = seconds // size
            return f"{count} {unit}{'s' if count != 1 else ''}"
    return f"{seconds} s"


def _banner(hub: ContentHub) -> str:
    settings = hub.settings
    clients = []
    if settings.dcr_enabled:
        clients.append(f"dynamic registration at {hub.base_url}/register")
    if settings.client_id:
        kind = "confidential: client_secret_basic or client_secret_post" if settings.client_secret else "public"
        redirects = ", ".join(settings.redirect_uris) or "any loopback redirect URI"
        clients.append(f"pre-registered {settings.client_id} ({kind}; {redirects})")
    refresh = _duration(settings.refresh_token_ttl) if settings.refresh_token_ttl > 0 else "never expires"
    lines = [
        f"{RESOURCE_NAME} — hosted MCP server behind OAuth 2.1 (demo)",
        f"  MCP endpoint          {hub.resource_url}",
        f"  Resource metadata     {hub.resource_metadata_url}",
        f"  Authorization server  {hub.base_url}/.well-known/oauth-authorization-server",
        f"  Clients               {'; '.join(clients)}",
        f"  Consent               {'auto-approve' if settings.auto_approve else f'consent screen, signed in as {settings.user_email}'}",
        f"  Identity              {settings.user_name} <{settings.user_email}> · OpenID Connect: id_token (RS256), "
        f"{hub.base_url}/userinfo",
        f"  Tokens                access {_duration(settings.access_token_ttl)} · refresh {refresh} · "
        f"rotation {'on' if settings.rotate_refresh_tokens else 'off'}",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="content_hub.py",
        description=f"{RESOURCE_NAME}: a hosted MCP server protected by OAuth 2.1 (demo).",
    )
    parser.add_argument("--host", default="127.0.0.1", help="interface to bind (default 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8765, help="port to bind; 0 picks a free one (default 8765)")
    parser.add_argument("--public-url", help="externally visible base URL, e.g. behind a tunnel (default http://HOST:PORT)")
    parser.add_argument("--auto-approve", action="store_true", help="skip the consent screen and approve every request")
    parser.add_argument("--token-ttl", type=int, default=3600, metavar="SECONDS", help="access-token lifetime (default 3600)")
    parser.add_argument(
        "--refresh-token-ttl", type=int, default=30 * 24 * 3600, metavar="SECONDS",
        help="refresh-token lifetime, 0 = never expires (default 30 days)",
    )
    parser.add_argument("--no-dcr", action="store_true", help="turn off dynamic client registration (pre-registered client only)")
    parser.add_argument("--client-id", help="a pre-registered client ID (required with --no-dcr)")
    parser.add_argument("--client-secret", help="its secret; omit for a public client")
    parser.add_argument("--client-name", help="its name on the consent screen")
    parser.add_argument(
        "--redirect-uri", action="append", default=[], metavar="URI",
        help="its registered redirect URI (repeatable; default: any loopback URI)",
    )
    parser.add_argument("--no-rotate-refresh-tokens", action="store_true", help="keep refresh tokens valid after use")
    parser.add_argument("--log-level", default="info", choices=["debug", "info", "warning", "error"])
    args = parser.parse_args(argv)
    if args.no_dcr and not args.client_id:
        parser.error("--no-dcr needs --client-id (and usually --client-secret)")
    if (args.client_secret or args.client_name or args.redirect_uri) and not args.client_id:
        parser.error("--client-secret, --client-name and --redirect-uri describe the --client-id client")
    if args.token_ttl <= 0 or args.refresh_token_ttl < 0:
        parser.error("token lifetimes must be positive")
    for uri in args.redirect_uri:
        problem = redirect_uri_problem(uri)
        if problem:
            parser.error(f"--redirect-uri {uri!r} {problem}")

    logging.basicConfig(level=args.log_level.upper(), format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    logging.getLogger("mcp").setLevel(logging.WARNING)
    settings = HubSettings(
        host=args.host,
        port=args.port,
        public_url=args.public_url,
        auto_approve=args.auto_approve,
        access_token_ttl=args.token_ttl,
        refresh_token_ttl=args.refresh_token_ttl,
        dcr_enabled=not args.no_dcr,
        client_id=args.client_id,
        client_secret=args.client_secret,
        client_name=args.client_name,
        redirect_uris=tuple(args.redirect_uri),
        rotate_refresh_tokens=not args.no_rotate_refresh_tokens,
    )
    sock = _bind(settings.host, settings.port)
    settings = replace(settings, port=sock.getsockname()[1])
    try:
        app = create_app(settings)
    except ValueError as exc:
        sock.close()
        parser.error(str(exc))
    print(_banner(app.state.hub), flush=True)
    config = uvicorn.Config(app, log_level=args.log_level, lifespan="on", ws="none", timeout_graceful_shutdown=3)
    uvicorn.Server(config).run(sockets=[sock])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

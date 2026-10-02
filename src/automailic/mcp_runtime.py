"""MCP client runtime — turns a stored McpServerManifest into a live, queryable client.

This module maps manifest data to ``pydantic_ai.mcp.MCPToolset`` objects (each wraps a
fastmcp ``Client``), resolves env/header secrets, and exposes async helpers to list and
call MCP tools over an open *session* (an entered toolset). Tool calls use the **raw** MCP
protocol result — ``CallToolResult``: content blocks + ``structuredContent`` + ``isError``
— via the fastmcp client (``call_tool_mcp``), not pydantic-ai's agent-facing mapping, which
drops resource URIs/names and turns binary blocks into model content. The raw result is
reduced by :func:`extract_tool_output` into JSON-safe content plus file parts that the
setup layer (``setup/tooling.py``) writes into the conversation's ``/workspace``.

Registration, governance and file capture live in the setup layer; this module stays a
transport/protocol adapter.

Public surface
--------------
- ``build_mcp_toolset(manifest, *, secret_resolver)`` → ``MCPToolset``
- ``open_mcp_session(manifest, *, secret_resolver, pool=None)`` → async context manager
  yielding an open session — warm from :class:`McpConnectionPool` when one is given,
  otherwise a one-shot connection torn down on exit
- ``async list_mcp_tools(toolset)`` / ``async list_session_tools(session)`` → ``list[McpToolInfo]``
- ``async call_mcp_tool(toolset, tool_name, arguments)`` → raw ``mcp.types.CallToolResult``
  (one-shot)
- ``async call_session_tool(session, tool_name, arguments)`` → raw ``CallToolResult``
- ``async read_session_resource(session, uri)`` → raw ``mcp.types.ReadResourceResult``
- ``async extract_tool_output(result, *, tool_name, read_resource=None)`` → :class:`McpToolOutput`
- ``McpToolInfo`` — one advertised tool, including its MCP ``annotations`` (behavior hints)
- ``MCPConnectionError`` — transport / protocol failures
- ``McpToolCallError`` — the server ran the tool and reported ``isError``
- ``McpConnectionPool`` — keeps stdio/HTTP sessions warm across calls

Deprecated aliases
------------------
- ``build_mcp_server`` — alias for ``build_mcp_toolset`` (backwards compat).
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import io
import json
import logging
import mimetypes
import os
import re
import sys
import time
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, TextIO
from urllib.parse import unquote, urlparse

from mcp import types as mcp_types
from mcp.shared.exceptions import McpError
from pydantic import BaseModel, ConfigDict, Field

# T03.M2 — migrate from deprecated MCPServerStdio/MCPServerStreamableHTTP to MCPToolset.
# pydantic-ai v1 deprecated the legacy server classes; v2 removes them entirely.
# We use MCPToolset with explicit (fastmcp) transports:
#   stdio: MCPToolset(StdioTransport(command=..., args=[...], env=..., cwd=...))
#   http:  MCPToolset(StreamableHttpTransport(url=..., headers=...))
#   sse:   MCPToolset(SSETransport(url=..., headers=...))
from pydantic_ai.mcp import (
    MCPError,
    MCPToolset,
    SSETransport,
    StdioTransport,
    StreamableHttpTransport,
)

from automailic.mcp_sandbox import McpSandboxError, validate_stdio_command, validate_stdio_cwd
from automailic.mcp_schema_guard import McpSchemaError, validate_mcp_schema
from automailic.setup_tools import McpEnvVarSpec, McpServerManifest, McpTransport
from automailic.tool_framework import ToolFrameworkError

logger = logging.getLogger(__name__)

#: Seconds to wait for a server's ``initialize`` handshake. fastmcp's 5s default is too
#: tight for ``npx``/``uvx`` launchers, which may download the package on first run.
MCP_INIT_TIMEOUT_S: float = 30.0


# ---------------------------------------------------------------------------
# Public data model
# ---------------------------------------------------------------------------

#: MCP ``ToolAnnotations`` keys we keep (all optional behavior *hints* per the spec).
_ANNOTATION_BOOL_KEYS = ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint")


class McpToolInfo(BaseModel):
    """Metadata for a single tool advertised by an MCP server."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(description="The tool's canonical name as reported by the server.")
    description: str | None = Field(
        default=None,
        description="Human-readable description of what the tool does.",
    )
    input_schema: dict[str, Any] = Field(
        default_factory=dict,
        description="JSON Schema object describing the tool's input parameters.",
    )
    title: str | None = Field(
        default=None,
        description="Human-readable display title, when the server provides one.",
    )
    annotations: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "MCP tool annotations (behavior hints): title, readOnlyHint, destructiveHint, "
            "idempotentHint, openWorldHint. Only keys the server actually set are present."
        ),
    )

    @property
    def read_only(self) -> bool:
        """The server declares the tool does not modify its environment."""
        return self.annotations.get("readOnlyHint") is True


def _tool_annotations(tool: Any) -> dict[str, Any]:
    """Normalise a tool's ``annotations`` to a plain dict of the keys the server set.

    Defensive by design: anything that is not a pydantic model or a dict (including test
    doubles) yields ``{}`` rather than leaking objects into persisted tool definitions.
    """
    raw = getattr(tool, "annotations", None)
    if isinstance(raw, BaseModel):
        raw = raw.model_dump(exclude_none=True)
    if not isinstance(raw, dict):
        return {}
    annotations: dict[str, Any] = {}
    title = raw.get("title")
    if isinstance(title, str) and title.strip():
        annotations["title"] = title.strip()
    for key in _ANNOTATION_BOOL_KEYS:
        if isinstance(raw.get(key), bool):
            annotations[key] = raw[key]
    return annotations


# ---------------------------------------------------------------------------
# Error types
# ---------------------------------------------------------------------------


class MCPConnectionError(RuntimeError):
    """Raised when an MCP operation fails due to transport or invocation errors.

    Wraps :class:`pydantic_ai.mcp.MCPError`, the MCP SDK's ``McpError`` and other
    lower-level exceptions so callers get a single exception type to handle without
    depending on pydantic-ai / fastmcp internals.
    """

    def __init__(self, message: str, *, cause: BaseException | None = None) -> None:
        super().__init__(message)
        self.__cause__ = cause

    @classmethod
    def from_mcp_error(cls, err: MCPError, *, context: str = "") -> "MCPConnectionError":
        """Build from a pydantic_ai ``MCPError``."""
        prefix = f"{context}: " if context else ""
        return cls(
            f"{prefix}MCP server returned an error: {err.message} (code {err.code})",
            cause=err,
        )


class McpToolCallError(ToolFrameworkError):
    """The MCP server ran the tool and reported ``isError``.

    A *tool failure the model sees* — the invocation gateway turns it into a FAILED
    outcome (``error_code="McpToolCallError"``) carrying the server's error text — not a
    transport crash, so the warm session is kept.
    """


def _as_connection_error(context: str, exc: BaseException) -> MCPConnectionError:
    if isinstance(exc, MCPConnectionError):
        return exc
    if isinstance(exc, MCPError):
        return MCPConnectionError.from_mcp_error(exc, context=context)
    if isinstance(exc, McpError):
        error = getattr(exc, "error", None)
        message = getattr(error, "message", None) or str(exc)
        code = getattr(error, "code", None)
        return MCPConnectionError(
            f"{context}: MCP server returned an error: {message} (code {code})", cause=exc
        )
    return MCPConnectionError(f"{context}: {exc}", cause=exc)


# ---------------------------------------------------------------------------
# Secret / env / header resolution
# ---------------------------------------------------------------------------

#: Type alias for the secret-resolver callable.
SecretResolver = Callable[[str], str | None]


def _resolve_specs(
    manifest: McpServerManifest,
    specs: dict[str, McpEnvVarSpec],
    secret_resolver: SecretResolver,
    *,
    label: str,
) -> dict[str, str]:
    """Resolve a map of :class:`~automailic.setup_tools.McpEnvVarSpec` to plain strings.

    Each spec has exactly one of:
    - ``value`` — a literal string, used as-is.
    - ``secret_ref`` — a key passed to *secret_resolver*; an unresolvable ref raises.
    - ``secure_field`` — a value still pending in the secure-input flow; omitted here
      (the server may fail to start; the caller decides).

    Raises:
        MCPConnectionError: if a required secret ref cannot be resolved.
    """
    resolved_map: dict[str, str] = {}
    for name, spec in specs.items():
        if spec.value is not None:
            resolved_map[name] = spec.value
        elif spec.secret_ref is not None:
            resolved = secret_resolver(spec.secret_ref)
            if resolved is None:
                # Required secret unresolved — surface a clear error.
                raise MCPConnectionError(
                    f"MCP server {manifest.name!r}: secret ref {spec.secret_ref!r} "
                    f"for {label} {name!r} could not be resolved."
                )
            resolved_map[name] = resolved
        # secure_field: value must come through the secure-input flow before
        # the server is started; skip silently here.
    return resolved_map


def _resolve_env(
    manifest: McpServerManifest,
    secret_resolver: SecretResolver,
) -> dict[str, str]:
    """Return the ``env`` dict for a stdio child (see :func:`_resolve_specs`)."""
    return _resolve_specs(manifest, manifest.env, secret_resolver, label="env var")


def _resolve_headers(
    manifest: McpServerManifest,
    secret_resolver: SecretResolver,
) -> dict[str, str]:
    """Return the HTTP headers for a remote server (see :func:`_resolve_specs`)."""
    return _resolve_specs(manifest, manifest.headers, secret_resolver, label="header")


# ---------------------------------------------------------------------------
# Manifest → MCPToolset  (T03.M2 — MCPToolset migration)
# ---------------------------------------------------------------------------


def build_mcp_toolset(
    manifest: McpServerManifest,
    *,
    secret_resolver: SecretResolver,
    auth: Any | None = None,  # --- mcp oauth --- an httpx.Auth for http/sse (McpOAuthHttpAuth)
) -> MCPToolset:
    """Map a stored :class:`~automailic.setup_tools.McpServerManifest` to a live
    :class:`pydantic_ai.mcp.MCPToolset` instance.

    The toolset is **not** started here — it enters its async context when used
    (e.g. inside :func:`open_mcp_session`, :func:`list_mcp_tools`, or acquired from
    :class:`McpConnectionPool`).

    Args:
        manifest: The stored server manifest (transport type, command/url, env, headers…).
        secret_resolver: Callable ``(secret_ref: str) -> str | None`` that resolves
            a ``secret_ref`` string to its plaintext value.  Return ``None`` to
            indicate the secret is not yet available.

    Returns:
        A :class:`~pydantic_ai.mcp.MCPToolset` bound to the appropriate transport.

    Raises:
        MCPConnectionError: if a required secret cannot be resolved, the stdio command /
            cwd is rejected by the sandbox, or the transport type is not supported.
        ValueError: if the manifest fails its own invariants (e.g. missing command
            for stdio transport).
    """
    env = _resolve_env(manifest, secret_resolver)

    if manifest.transport == McpTransport.STDIO:
        if not manifest.command:
            raise ValueError(
                f"MCP server {manifest.name!r}: command is required for stdio transport."
            )
        # T03.S1 — Sandbox: validate command + args against allowlist and reject shell
        # metacharacters before constructing the transport; the cwd must be absolute.
        try:
            validate_stdio_command(manifest.command, list(manifest.args))
            cwd = validate_stdio_cwd(manifest.cwd) if manifest.cwd else None
        except McpSandboxError as exc:
            raise MCPConnectionError(
                f"MCP server {manifest.name!r}: stdio command rejected by sandbox: {exc}"
            ) from exc
        transport = StdioTransport(
            command=manifest.command,
            args=list(manifest.args),
            env=env if env else None,
            cwd=cwd,
            # The child's lifetime is the toolset's *entered* lifetime: a one-shot call tears
            # the subprocess down on exit, and McpConnectionPool keeps the toolset entered
            # while the session is warm. (fastmcp's keep_alive=True default would leave the
            # child running after exit until the transport is garbage-collected.)
            keep_alive=False,
            log_file=_child_stderr(),
        )
        return MCPToolset(transport, init_timeout=MCP_INIT_TIMEOUT_S)

    if manifest.transport in {McpTransport.HTTP, McpTransport.WEBSOCKET, McpTransport.SSE}:
        if not manifest.url:
            raise ValueError(
                f"MCP server {manifest.name!r}: url is required for "
                f"{manifest.transport} transport."
            )
        # Headers come from the manifest's ``headers`` (literal values or secret refs). The
        # legacy well-known env key ``MCP_AUTH_HEADER`` is still lifted to ``Authorization``
        # when no explicit Authorization header is set; other env vars are meaningless for
        # a remote server (they only make sense for a subprocess) and are ignored.
        headers = _resolve_headers(manifest, secret_resolver)
        auth_header = env.pop("MCP_AUTH_HEADER", None)
        if auth_header and not any(name.lower() == "authorization" for name in headers):
            headers["Authorization"] = auth_header
        # fastmcp's HTTP transports validate the scheme eagerly and only accept http(s).
        # A WEBSOCKET manifest maps to streamable-HTTP (which is HTTP-based), so normalise
        # the ws(s):// scheme to http(s):// — preserving the prior behaviour where a
        # wss:// manifest produced a working HTTP server.
        url = manifest.url
        if url.startswith("wss://"):
            url = "https://" + url[len("wss://") :]
        elif url.startswith("ws://"):
            url = "http://" + url[len("ws://") :]
        # --- mcp oauth --- OAuth servers get an httpx.Auth that attaches (and refreshes) the
        # stored access token per request; the token never lives in the manifest/headers.
        auth_kwargs: dict[str, Any] = {"auth": auth} if auth is not None else {}
        # --- end mcp oauth ---
        if manifest.transport == McpTransport.SSE:
            transport_remote: SSETransport | StreamableHttpTransport = SSETransport(
                url=url, headers=headers or None, **auth_kwargs
            )
        else:
            transport_remote = StreamableHttpTransport(url=url, headers=headers or None, **auth_kwargs)
        return MCPToolset(transport_remote, init_timeout=MCP_INIT_TIMEOUT_S)

    raise MCPConnectionError(
        f"MCP server {manifest.name!r}: unsupported transport {manifest.transport!r}. "
        "Supported transports are 'stdio', 'http' and 'sse'."
    )


_DEVNULL: TextIO | None = None


def _child_stderr() -> TextIO | None:
    """Where a stdio child's stderr goes: ours (``None`` = fastmcp's ``sys.stderr``
    default) when it is a real file, else ``/dev/null`` — a host that swapped
    ``sys.stderr`` for an in-memory buffer (a CLI test runner, some log captures) would
    otherwise make the spawn fail with "fileno"."""
    global _DEVNULL
    try:
        sys.stderr.fileno()
        return None
    except (AttributeError, OSError, ValueError):
        if _DEVNULL is None or _DEVNULL.closed:
            _DEVNULL = open(os.devnull, "w")  # noqa: SIM115 - process-lifetime sink
        return _DEVNULL


# Backwards-compatible alias — callers in setup_tools.py reference build_mcp_server;
# rename happens as Agent A's security edits (pre-launch validation) land and are
# integrated. Keep the alias so the integration merge is additive, not a rename clash.
build_mcp_server = build_mcp_toolset


async def _aexit_quietly(toolset: Any, exc: BaseException | None = None) -> None:
    try:
        if exc is None:
            await toolset.__aexit__(None, None, None)
        else:
            await toolset.__aexit__(type(exc), exc, exc.__traceback__)
    except Exception as close_exc:  # noqa: BLE001 - teardown must never mask the real error
        logger.debug("MCP: error closing toolset %r: %s", toolset, close_exc)


# ---------------------------------------------------------------------------
# Async operations
# ---------------------------------------------------------------------------


@asynccontextmanager
async def open_mcp_session(
    manifest: McpServerManifest,
    *,
    secret_resolver: SecretResolver,
    pool: "McpConnectionPool | None" = None,
    auth: Any | None = None,  # --- mcp oauth --- see build_mcp_toolset
):
    """Yield an open MCP session (an entered ``MCPToolset``) for *manifest*.

    With a *pool* the session is warm and shared (the stdio child / HTTP connection
    survives the block); without one this is a one-shot connection torn down on exit.
    Use the ``*_session_*`` helpers on the yielded object.

    Raises:
        MCPConnectionError: if the server cannot be started / connected.
    """
    # --- mcp oauth --- only forwarded when set (keeps (manifest, *, secret_resolver) doubles working)
    auth_kwargs: dict[str, Any] = {"auth": auth} if auth is not None else {}
    # --- end mcp oauth ---
    if pool is not None:
        async with pool.acquire(manifest, secret_resolver=secret_resolver, **auth_kwargs) as session:
            yield session
        return
    toolset = build_mcp_toolset(manifest, secret_resolver=secret_resolver, **auth_kwargs)
    try:
        session = await toolset.__aenter__()
    except Exception as exc:
        await _aexit_quietly(toolset, exc)
        raise _as_connection_error(f"Failed to connect to MCP server {manifest.id!r}", exc) from exc
    try:
        yield session
    finally:
        await _aexit_quietly(toolset)


def _tool_info(tool: Any) -> McpToolInfo:
    # T03.S2 — Schema guard: validate input_schema depth/size/$ref before registration.
    # Pass the raw value straight to the guard (which rejects non-dict roots);
    # coercing with dict() here would crash before the guard could fail closed.
    try:
        validated_schema = validate_mcp_schema(tool.inputSchema)
    except McpSchemaError as exc:
        raise MCPConnectionError(
            f"MCP tool {tool.name!r} advertises an unsafe input_schema: {exc}"
        ) from exc
    title = getattr(tool, "title", None)
    return McpToolInfo(
        name=tool.name,
        description=tool.description,
        input_schema=validated_schema,
        title=title.strip() if isinstance(title, str) and title.strip() else None,
        annotations=_tool_annotations(tool),
    )


async def list_session_tools(session: Any) -> list[McpToolInfo]:
    """List (and schema-guard) the tools advertised on an already-open session."""
    try:
        tools = await session.list_tools()
    except MCPConnectionError:
        raise
    except MCPError as err:
        raise MCPConnectionError.from_mcp_error(err, context="list_tools") from err
    except Exception as exc:
        raise MCPConnectionError(
            f"Failed to list tools from MCP server: {exc}", cause=exc
        ) from exc
    return [_tool_info(tool) for tool in tools]


async def list_mcp_tools(toolset: MCPToolset) -> list[McpToolInfo]:
    """Connect to *toolset* and return the tools it advertises.

    Opens the toolset's async context, lists tools, and closes it (discovery is always a
    fresh connection; see :class:`McpConnectionPool` for warm call sessions).

    Returns:
        A list of :class:`McpToolInfo` objects, one per advertised tool.

    Raises:
        MCPConnectionError: on transport failure, an MCP-level error response, or an
            unsafe advertised input schema.
    """
    try:
        async with toolset as active:
            return await list_session_tools(active)
    except MCPConnectionError:
        raise
    except MCPError as err:
        raise MCPConnectionError.from_mcp_error(err, context="list_tools") from err
    except Exception as exc:
        raise MCPConnectionError(
            f"Failed to list tools from MCP server: {exc}", cause=exc
        ) from exc


async def call_session_tool(
    session: Any,
    tool_name: str,
    arguments: dict[str, Any],
    *,
    timeout: float | None = None,
) -> mcp_types.CallToolResult:
    """Call *tool_name* on an open session and return the raw ``CallToolResult``.

    A tool-level failure is **not** raised: it comes back with ``isError=True`` (see
    :func:`extract_tool_output`). Only transport / protocol failures raise.

    Raises:
        MCPConnectionError: on transport failure or a JSON-RPC error response.
    """
    try:
        return await session.client.call_tool_mcp(tool_name, arguments, timeout=timeout)
    except MCPConnectionError:
        raise
    except Exception as exc:
        raise _as_connection_error(f"call_tool({tool_name!r})", exc) from exc


async def read_session_resource(session: Any, uri: str) -> mcp_types.ReadResourceResult:
    """``resources/read`` on an open session; returns the raw ``ReadResourceResult``."""
    try:
        return await session.client.read_resource_mcp(uri)
    except MCPConnectionError:
        raise
    except Exception as exc:
        raise _as_connection_error(f"read_resource({uri!r})", exc) from exc


async def call_mcp_tool(
    toolset: MCPToolset,
    tool_name: str,
    arguments: dict[str, Any],
) -> mcp_types.CallToolResult:
    """One-shot: connect to *toolset*, call *tool_name*, disconnect.

    Returns the raw MCP ``CallToolResult`` (content blocks + ``structuredContent`` +
    ``isError``). Prefer :func:`open_mcp_session` with a :class:`McpConnectionPool` for
    repeated calls, and :func:`extract_tool_output` to map the result.

    Raises:
        MCPConnectionError: on transport failure or an MCP-level error response.
    """
    try:
        async with toolset as active:
            return await call_session_tool(active, tool_name, arguments)
    except MCPConnectionError:
        raise
    except Exception as exc:
        raise _as_connection_error(f"call_tool({tool_name!r})", exc) from exc


# ---------------------------------------------------------------------------
# Result mapping: CallToolResult → JSON-safe content + file parts
# ---------------------------------------------------------------------------

#: Largest single file accepted from one MCP result; larger parts are dropped with a warning.
MAX_MCP_FILE_BYTES: int = 64 * 1024 * 1024

#: Longest filename kept (the extension is preserved when truncating).
MAX_FILENAME_CHARS: int = 150

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_PATH_SEPARATORS_RE = re.compile(r"[\\/]+")
_PLAUSIBLE_EXT_RE = re.compile(r"\.[A-Za-z0-9]{1,8}")

# mimetypes' answers vary by platform for a few common types; pin the ones we emit.
_EXTENSION_BY_MIME = {
    "application/pdf": ".pdf",
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/svg+xml": ".svg",
    "text/plain": ".txt",
    "text/csv": ".csv",
    "text/markdown": ".md",
    "text/html": ".html",
    "application/json": ".json",
    "audio/mpeg": ".mp3",
    "audio/wav": ".wav",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
}


def safe_filename(raw: str | None, *, max_chars: int = MAX_FILENAME_CHARS) -> str | None:
    """A customer-facing filename from a URI segment or resource name.

    URL-decodes and keeps the name readable (spaces, parentheses, hyphens, commas,
    apostrophes…): it only removes path separators (a decoded ``/`` or ``\\`` becomes
    ``-``), control characters and leading dots, and caps the length (keeping the
    extension). Returns ``None`` when nothing usable is left.
    """
    if not isinstance(raw, str):
        return None
    name = unquote(raw)
    name = _CONTROL_CHARS_RE.sub("", name)
    name = _PATH_SEPARATORS_RE.sub("-", name)
    name = name.strip().lstrip(".").strip()
    if not name:
        return None
    if len(name) > max_chars:
        stem, ext = os.path.splitext(name)
        if not _PLAUSIBLE_EXT_RE.fullmatch(ext):
            stem, ext = name, ""
        name = stem[: max_chars - len(ext)].rstrip() + ext
    return name


def _has_extension(name: str) -> bool:
    return bool(_PLAUSIBLE_EXT_RE.fullmatch(os.path.splitext(name)[1]))


def _base_mime(mime: str | None) -> str:
    return (mime or "").split(";", 1)[0].strip().lower()


def extension_for_mime(mime: str | None) -> str:
    base = _base_mime(mime)
    if base in _EXTENSION_BY_MIME:
        return _EXTENSION_BY_MIME[base]
    return (mimetypes.guess_extension(base) if base else None) or ".bin"


def _uri_basename(uri: Any) -> str | None:
    """The (decoded, sanitised) last path segment of a resource URI."""
    text = str(uri or "")
    if not text:
        return None
    parsed = urlparse(text)
    segment = (parsed.path or "").rstrip("/").rsplit("/", 1)[-1]
    if not segment and not parsed.path and parsed.netloc:
        segment = parsed.netloc  # e.g. drive://brochure.pdf
    return safe_filename(segment)


def _pick_name(*candidates: str | None) -> str | None:
    """First candidate carrying a real extension, else the first usable one."""
    names = [name for name in (safe_filename(c) for c in candidates) if name]
    return next((name for name in names if _has_extension(name)), names[0] if names else None)


@dataclass(slots=True)
class McpFilePart:
    """One binary/file-like block of an MCP result, ready to be written to the VFS."""

    data: bytes
    mime_type: str
    filename: str
    kind: str  # "image" | "audio" | "resource" | "resource_link"
    uri: str | None = None

    @property
    def is_image(self) -> bool:
        return _base_mime(self.mime_type).startswith("image/")


@dataclass(slots=True)
class McpToolOutput:
    """A ``CallToolResult`` reduced to JSON-safe content plus file parts (no base64)."""

    content: Any = None
    files: list[McpFilePart] = field(default_factory=list)
    # ResourceLinks that could not be fetched, passed through as data.
    links: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    is_error: bool = False
    error_text: str | None = None


@dataclass(slots=True)
class _RawPart:
    data: bytes
    mime_type: str | None
    name: str | None
    kind: str
    uri: str | None = None


#: ``uri -> ReadResourceResult`` (see :func:`read_session_resource`).
ResourceReader = Callable[[str], Awaitable[Any]]


def _decode_b64(value: str, warnings: list[str], *, what: str) -> bytes | None:
    try:
        return base64.b64decode(value, validate=False)
    except (binascii.Error, ValueError) as exc:
        warnings.append(f"dropped {what}: invalid base64 ({exc})")
        return None


def _maybe_json(text: str) -> Any:
    """Parse text that *is* a JSON object/array; anything else stays text."""
    stripped = text.strip()
    if stripped[:1] in ("{", "["):
        try:
            return json.loads(stripped)
        except ValueError:
            return text
    return text


def _unwrap_structured(value: Any) -> Any:
    # The MCP SDK wraps non-object results as {"result": ...}; hand back the raw value.
    if isinstance(value, dict) and set(value) == {"result"}:
        return value["result"]
    return value


def _error_text(result: mcp_types.CallToolResult) -> str:
    texts = [
        block.text
        for block in (result.content or [])
        if isinstance(block, mcp_types.TextContent) and block.text
    ]
    text = "\n".join(texts).strip()
    if not text and result.structuredContent:
        text = json.dumps(result.structuredContent, default=str)
    return text or "the MCP tool reported an error without details"


async def _fetch_resource_link(
    link: mcp_types.ResourceLink,
    read_resource: ResourceReader | None,
    parts: list[_RawPart],
    output: McpToolOutput,
) -> None:
    uri = str(link.uri)
    descriptor = {
        key: value
        for key, value in {
            "uri": uri,
            "name": link.name,
            "mime_type": link.mimeType,
            "description": link.description,
        }.items()
        if value
    }
    if read_resource is None:
        output.links.append(descriptor)
        return
    try:
        read = await read_resource(uri)
    except Exception as exc:  # noqa: BLE001 - an unreadable link degrades to pass-through data
        output.links.append({**descriptor, "error": f"could not read resource: {exc}"})
        return
    contents = list(getattr(read, "contents", None) or [])
    if not contents:
        output.links.append({**descriptor, "error": "the resource returned no contents"})
        return
    for item in contents:
        mime = item.mimeType or link.mimeType
        if isinstance(item, mcp_types.BlobResourceContents):
            data = _decode_b64(item.blob, output.warnings, what=f"resource {uri}")
            if data is None:
                continue
        else:
            data = item.text.encode("utf-8")
            mime = mime or "text/plain"
        name = _pick_name(_uri_basename(item.uri), _uri_basename(uri), link.name)
        parts.append(_RawPart(data, mime, name, "resource_link", str(item.uri)))


def _name_parts(parts: list[_RawPart], tool_name: str, warnings: list[str]) -> list[McpFilePart]:
    """Assign each part a filename, unique within this result.

    Named parts keep their (decoded) name — the extension is added from the MIME type when
    missing. An unnamed image that accompanies a named document (a rendered page preview
    next to the PDF) becomes ``<document stem>-preview-<n>.<ext>``; any other unnamed part
    becomes ``<tool>-<n>.<ext>``.
    """
    tool_slug = safe_filename(tool_name) or "result"
    document_stem = next(
        (
            os.path.splitext(part.name)[0]
            for part in parts
            if part.name and not _base_mime(part.mime_type).startswith("image/")
        ),
        None,
    )
    used: set[str] = set()
    files: list[McpFilePart] = []
    unnamed = 0
    previews = 0
    for part in parts:
        if len(part.data) > MAX_MCP_FILE_BYTES:
            warnings.append(
                f"dropped {part.name or part.kind} ({len(part.data)} bytes): larger than the "
                f"{MAX_MCP_FILE_BYTES // (1024 * 1024)} MB per-file limit"
            )
            continue
        mime = (part.mime_type or "").strip()
        if not mime:
            mime = (mimetypes.guess_type(part.name)[0] if part.name else None) or "application/octet-stream"
        if part.name:
            name = part.name if _has_extension(part.name) else part.name + extension_for_mime(mime)
        elif _base_mime(mime).startswith("image/") and document_stem:
            previews += 1
            name = f"{document_stem}-preview-{previews}{extension_for_mime(mime)}"
        else:
            unnamed += 1
            name = f"{tool_slug}-{unnamed}{extension_for_mime(mime)}"
        name = safe_filename(name) or f"{tool_slug}-{len(files) + 1}{extension_for_mime(mime)}"
        if name in used:
            stem, ext = os.path.splitext(name)
            suffix = 2
            while f"{stem}-{suffix}{ext}" in used:
                suffix += 1
            name = f"{stem}-{suffix}{ext}"
        used.add(name)
        files.append(McpFilePart(part.data, mime, name, part.kind, part.uri))
    return files


async def extract_tool_output(
    result: mcp_types.CallToolResult,
    *,
    tool_name: str,
    read_resource: ResourceReader | None = None,
) -> McpToolOutput:
    """Reduce a raw ``CallToolResult`` to JSON-safe content plus file parts.

    - ``isError`` → ``is_error`` with the server's error text (nothing else is mapped).
    - ``structuredContent`` → ``content`` (a lone ``{"result": x}`` wrapper is unwrapped);
      text blocks are then treated as its serialisation.
    - Otherwise text blocks → ``content`` (text that is a JSON object/array is parsed;
      several blocks become a list), as do ``text/plain`` (or untyped) embedded text
      resources.
    - ImageContent / AudioContent, EmbeddedResource blobs, and embedded text resources of
      any other MIME type (csv, html, json, markdown…) → file parts.
    - ResourceLink → fetched with *read_resource* (the same session's ``resources/read``)
      into file parts; when that fails (or no reader) the link is passed through as data
      in ``links``.
    """
    if result.isError:
        return McpToolOutput(is_error=True, error_text=_error_text(result))
    output = McpToolOutput()
    texts: list[str] = []
    parts: list[_RawPart] = []
    for block in result.content or []:
        if isinstance(block, mcp_types.TextContent):
            texts.append(block.text)
        elif isinstance(block, (mcp_types.ImageContent, mcp_types.AudioContent)):
            kind = "image" if isinstance(block, mcp_types.ImageContent) else "audio"
            data = _decode_b64(block.data, output.warnings, what=f"{kind} block")
            if data is not None:
                parts.append(_RawPart(data, block.mimeType, None, kind))
        elif isinstance(block, mcp_types.EmbeddedResource):
            resource = block.resource
            uri = str(resource.uri)
            if isinstance(resource, mcp_types.BlobResourceContents):
                data = _decode_b64(resource.blob, output.warnings, what=f"resource {uri}")
                if data is not None:
                    parts.append(_RawPart(data, resource.mimeType, _uri_basename(uri), "resource", uri))
            elif _base_mime(resource.mimeType) in ("", "text/plain"):
                texts.append(resource.text)
            else:
                parts.append(
                    _RawPart(resource.text.encode("utf-8"), resource.mimeType, _uri_basename(uri), "resource", uri)
                )
        elif isinstance(block, mcp_types.ResourceLink):
            await _fetch_resource_link(block, read_resource, parts, output)
        else:
            output.warnings.append(
                f"ignored an unsupported MCP content block of type {getattr(block, 'type', type(block).__name__)!r}"
            )
    if result.structuredContent is not None:
        output.content = _unwrap_structured(result.structuredContent)
    elif texts:
        values = [_maybe_json(text) for text in texts]
        output.content = values[0] if len(values) == 1 else values
    output.files = _name_parts(parts, tool_name, output.warnings)
    return output


def pdf_page_count(data: bytes) -> int | None:
    """Page count of a PDF (cheap: pypdf reads the page tree lazily); None if unreadable."""
    try:
        from pypdf import PdfReader  # noqa: PLC0415

        count = len(PdfReader(io.BytesIO(data)).pages)
    except Exception:  # noqa: BLE001 - a malformed PDF just has no page count
        return None
    return count if count > 0 else None


# ---------------------------------------------------------------------------
# T03.M1 — MCP connection pool / session reuse
# ---------------------------------------------------------------------------

#: Default idle timeout before an unused session is evicted (seconds).
_DEFAULT_IDLE_TTL: float = 300.0  # 5 minutes

#: Default interval between eviction sweeps (seconds).
_DEFAULT_EVICT_INTERVAL: float = 60.0


def _manifest_fingerprint(
    manifest: McpServerManifest,
    secret_resolver: SecretResolver | None = None,
    auth: Any | None = None,
) -> str:
    """Stable hash of the parts of a manifest that affect the connection.

    Changes to transport/command/args/cwd/url/env/headers invalidate an existing session.
    With a *secret_resolver*, the resolved secret values count too (hashed — never kept),
    so rotating a key through the secure-input flow reconnects with the new credential.
    Fields like ``name``, ``metadata``, ``updated_at``, and ``tools`` (the declared-tool
    list) do not affect the live connection so are excluded.
    """
    key: dict[str, Any] = {
        "transport": manifest.transport,
        "command": manifest.command,
        "args": list(manifest.args),
        "cwd": manifest.cwd,
        "url": manifest.url,
        # Env/headers are serialised sorted so dict ordering doesn't matter.
        "env": {k: v.model_dump(mode="json") for k, v in sorted(manifest.env.items())},
        "headers": {k: v.model_dump(mode="json") for k, v in sorted(manifest.headers.items())},
    }
    # --- mcp oauth --- The OAuth *configuration* and the connection identity (tenant/server/
    # subject) key the session — never token values: McpOAuthHttpAuth reads the current access
    # token per request, so a refresh/rotation needs no reconnect (and no re-keying).
    auth_config = getattr(manifest, "auth", None)
    if auth_config is not None:
        key["auth"] = auth_config.model_dump(mode="json")
    if auth is not None:
        key["auth_identity"] = str(getattr(auth, "pool_identity", type(auth).__name__))
    # --- end mcp oauth ---
    if secret_resolver is not None:
        refs = sorted(
            {spec.secret_ref for spec in [*manifest.env.values(), *manifest.headers.values()] if spec.secret_ref}
        )
        # --- mcp oauth --- a rotated pre-registered client secret reconnects too
        client_secret = getattr(auth_config, "client_secret", None) if auth_config is not None else None
        if client_secret is not None and client_secret.secret_ref:
            refs = sorted({*refs, client_secret.secret_ref})
        # --- end mcp oauth ---
        key["secrets"] = {
            ref: hashlib.sha256((secret_resolver(ref) or "").encode()).hexdigest() for ref in refs
        }
    return hashlib.sha256(json.dumps(key, sort_keys=True, default=str).encode()).hexdigest()[:16]


class _PoolEntry:
    """One live session in the pool."""

    def __init__(self, toolset: MCPToolset, active: Any) -> None:
        self.toolset = toolset  # the MCPToolset (owns the context-manager lifecycle)
        self.active = active    # the entered context (what callers use to list/call)
        self.last_used: float = time.monotonic()
        self.in_use = 0         # callers currently inside acquire(); never evicted then
        self.retired = False    # superseded/evicted while in use: close on last release

    def touch(self) -> None:
        self.last_used = time.monotonic()


class McpConnectionPool:
    """Async pool that keeps stdio/HTTP MCP sessions warm across tool calls.

    Usage::

        pool = McpConnectionPool()
        async with pool.acquire(manifest, secret_resolver=resolver) as session:
            result = await call_session_tool(session, "tool", {...})
        ...
        await pool.close_all()   # app shutdown (the pool stays usable)

    (``async with McpConnectionPool() as pool:`` also works and shuts it down on exit.)

    Sessions are keyed by ``(tenant_id, server_id, identity, fingerprint)`` where
    *identity* is who the session acts as (``auth.pool_identity`` — a per-user MCP server
    has one session per person, never shared across them; ``""`` without auth) and
    *fingerprint* hashes the connection-relevant manifest fields and resolved secrets. A
    changed manifest (new command, env, headers, rotated secret) gets a fresh session and the
    superseded one (same server and identity) is closed; :meth:`close_server` drops a
    server's sessions — or one identity's — explicitly (refresh, unregister, a sign-out, a
    dead transport).

    Idle sessions (unused for *idle_ttl* seconds) are reaped by a background task started
    lazily on first use. Sessions belong to the event loop that opened them: when the pool
    is used from a new loop (the CLI and tests call ``asyncio.run`` repeatedly) sessions
    from the previous loop are dropped — that loop's shutdown already cancelled their
    tasks, which tears the child processes down.
    """

    def __init__(
        self,
        *,
        idle_ttl: float = _DEFAULT_IDLE_TTL,
        evict_interval: float = _DEFAULT_EVICT_INTERVAL,
    ) -> None:
        self._idle_ttl = idle_ttl
        self._evict_interval = evict_interval
        # key → _PoolEntry
        self._sessions: dict[tuple[str, str, str, str], _PoolEntry] = {}
        # key → asyncio.Lock (per-key serialisation of connect/acquire)
        self._locks: dict[tuple[str, str, str, str], asyncio.Lock] = {}
        self._evict_task: asyncio.Task[None] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._closed = False

    # --- lifecycle ---

    async def __aenter__(self) -> "McpConnectionPool":
        self._bind_loop()
        self._ensure_evictor()
        return self

    async def __aexit__(self, *_: Any) -> None:
        await self.shutdown()

    async def shutdown(self) -> None:
        """Tear down all live sessions and close the pool for good."""
        self._closed = True
        await self.close_all()

    async def close_all(self) -> None:
        """Tear down every live session and stop the eviction task.

        Unlike :meth:`shutdown` the pool stays usable (the next acquire reconnects) — the
        right call for an app lifespan shutdown whose runtime may outlive the app.
        """
        await self._stop_evictor()
        if self._loop is not None and self._loop is not _running_loop():
            self._abandon_sessions()
            return
        for key in list(self._sessions):
            await self._close_entry(key)

    async def close_server(self, tenant_id: str, server_id: str, *, identity: str | None = None) -> int:
        """Close every session for one server (config change, refresh, unregister, or a
        dead transport) — or, with *identity*, only the sessions acting as it (one person's
        sign-out). Returns the number of sessions closed."""
        if self._loop is not None and self._loop is not _running_loop():
            self._abandon_sessions()
            return 0
        keys = [
            key
            for key in self._sessions
            if key[0] == tenant_id and key[1] == server_id and (identity is None or key[2] == identity)
        ]
        for key in keys:
            await self._close_entry(key)
        return len(keys)

    # --- public API ---

    @asynccontextmanager
    async def acquire(
        self,
        manifest: McpServerManifest,
        *,
        secret_resolver: SecretResolver,
        auth: Any | None = None,  # --- mcp oauth --- see build_mcp_toolset
    ):
        """Yield an active MCP session for *manifest*, reusing an existing one if warm.

        The yielded object is the entered ``MCPToolset`` (``list_tools()``, and
        ``client.call_tool_mcp`` / ``client.read_resource_mcp`` via the session helpers).

        The session is returned to the pool (with its last-used time refreshed) when
        the ``async with`` block exits; it is NOT torn down.

        Raises:
            MCPConnectionError: if the pool is closed or the server cannot be started.
        """
        if self._closed:
            raise MCPConnectionError("McpConnectionPool is closed")
        self._bind_loop()
        self._ensure_evictor()

        fp = _manifest_fingerprint(manifest, secret_resolver, auth)
        # --- mcp oauth --- who the session acts as is part of its key: a per-user server keeps
        # one session per person, and one person's session is never handed to another.
        identity = str(getattr(auth, "pool_identity", type(auth).__name__)) if auth is not None else ""
        key = (manifest.tenant_id, manifest.id, identity, fp)

        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            # A changed manifest for the same server supersedes its old session(s): close
            # them so a config change never leaves an orphaned child process running. With
            # auth only the same identity's (and unauthenticated) sessions are superseded —
            # other people's sessions to a per-user server are left alone.
            for stale in [
                k for k in self._sessions if k[:2] == key[:2] and k != key and (k[2] == identity or "" in (k[2], identity))
            ]:
                await self._close_entry(stale)
            entry = self._sessions.get(key)
            if entry is None:
                # No warm session — start one.
                # --- mcp oauth --- only forwarded when set
                toolset = build_mcp_toolset(
                    manifest, secret_resolver=secret_resolver, **({"auth": auth} if auth is not None else {})
                )
                try:
                    active = await toolset.__aenter__()
                except Exception as exc:
                    # Tear down partially-started toolset.
                    await _aexit_quietly(toolset, exc)
                    raise MCPConnectionError(
                        f"Failed to connect to MCP server {manifest.id!r}: {exc}",
                        cause=exc,
                    ) from exc
                entry = _PoolEntry(toolset, active)
                self._sessions[key] = entry
                logger.debug("MCP pool: started new session for %s/%s", manifest.tenant_id, manifest.id)
            else:
                logger.debug("MCP pool: reusing session for %s/%s", manifest.tenant_id, manifest.id)
            entry.in_use += 1
            entry.touch()

        try:
            yield entry.active
        finally:
            # Refresh last-used even if the caller raised (don't evict a healthy session).
            entry.in_use -= 1
            entry.touch()
            if entry.retired and entry.in_use == 0:
                await _aexit_quietly(entry.toolset)

    # --- internals ---

    def _bind_loop(self) -> None:
        loop = asyncio.get_running_loop()
        if self._loop is loop:
            return
        if self._loop is not None:
            self._abandon_sessions()
        self._loop = loop

    def _abandon_sessions(self) -> None:
        """Forget sessions opened on another event loop (they can't be awaited from here)."""
        old_loop = self._loop
        entries = list(self._sessions.values())
        self._sessions.clear()
        self._locks.clear()
        self._evict_task = None
        self._loop = None
        if entries:
            logger.debug("MCP pool: dropping %d session(s) from a previous event loop", len(entries))
        if old_loop is not None and not old_loop.is_closed() and old_loop.is_running():
            # Still alive on another thread: ask it to close its own sessions.
            for entry in entries:
                asyncio.run_coroutine_threadsafe(_aexit_quietly(entry.toolset), old_loop)

    def _ensure_evictor(self) -> None:
        if self._evict_task is None or self._evict_task.done():
            self._evict_task = asyncio.create_task(self._evict_loop(), name="mcp-pool-evict")

    async def _stop_evictor(self) -> None:
        task, self._evict_task = self._evict_task, None
        if task is None or task.done():
            return
        if task.get_loop() is not _running_loop():
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    async def _evict_loop(self) -> None:
        """Periodically evict idle sessions."""
        while True:
            try:
                await asyncio.sleep(self._evict_interval)
            except asyncio.CancelledError:
                return
            await self._evict_idle()

    async def _evict_idle(self) -> None:
        now = time.monotonic()
        idle_keys = [
            key
            for key, entry in list(self._sessions.items())
            if entry.in_use == 0 and (now - entry.last_used) >= self._idle_ttl
        ]
        for key in idle_keys:
            logger.debug("MCP pool: evicting idle session %s", key)
            await self._close_entry(key)

    async def _close_entry(self, key: tuple[str, str, str, str]) -> None:
        # The key's lock is kept: a caller already waiting on it must serialise with the
        # next one, or two sessions could be started for the same key.
        entry = self._sessions.pop(key, None)
        if entry is None:
            return
        if entry.in_use:
            # A caller is mid-call on this session: close it when they release it.
            entry.retired = True
            return
        try:
            await entry.toolset.__aexit__(None, None, None)
        except Exception as exc:
            logger.warning("MCP pool: error closing session %s: %s", key, exc)

    # --- stats (for tests / observability) ---

    def active_session_count(self) -> int:
        """Return the number of currently live sessions."""
        return len(self._sessions)

    def session_keys(self) -> list[tuple[str, str, str, str]]:
        """Return the pool keys of live sessions (for testing/debugging)."""
        return list(self._sessions.keys())


def _running_loop() -> asyncio.AbstractEventLoop | None:
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None

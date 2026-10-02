"""Tests for automailic.mcp_runtime.

Coverage strategy
-----------------
- ``build_mcp_toolset`` (T03.M2): unit-tested — pure mapping, no network/subprocess.
  Covers stdio, HTTP, secret-ref resolution, literal values, missing secrets,
  unsupported transport, and manifest validation errors.
  Returns MCPToolset instances backed by the appropriate transport.
- ``_resolve_env``: tested indirectly through build_mcp_toolset (env mapping).
- ``list_mcp_tools`` / ``call_mcp_tool``: tested with a minimal in-memory fake
  toolset that monkey-patches the MCPToolset async-context-manager interface.
  Calls go through the fastmcp client's raw ``call_tool_mcp`` (the full MCP
  ``CallToolResult``), never pydantic-ai's lossy ``call_tool`` mapping.
  No real subprocess or network connection is spawned (the real-server end-to-end
  coverage lives in ``tests/test_mcp_e2e.py``).
- ``extract_tool_output``: raw ``CallToolResult`` → JSON-safe content + file parts
  (filenames, previews, resource links, isError).
- ``McpConnectionPool`` (T03.M1): tested with mocked transports / build_mcp_toolset;
  verifies that N sequential calls spawn the toolset only once, that idle eviction
  works, and that shutdown tears down all sessions without leaks.
- ``MCPConnectionError`` / ``McpToolInfo``: model and exception shape.

Async tests use ``asyncio.run()`` inside synchronous test functions, consistent
with the rest of this test suite (no pytest-asyncio dependency).
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch
from typing import Any

import pytest

pytest.importorskip("mcp")

from automailic.mcp_runtime import (
    MCPConnectionError,
    McpConnectionPool,
    McpToolInfo,
    SecretResolver,
    _manifest_fingerprint,
    _resolve_env,
    build_mcp_toolset,
    build_mcp_server,  # backwards-compat alias — must still work
    call_mcp_tool,
    call_session_tool,
    extract_tool_output,
    list_mcp_tools,
    open_mcp_session,
    safe_filename,
)
from automailic.setup_tools import (
    McpEnvVarSpec,
    McpServerManifest,
    McpTransport,
    SecureFieldSpec,
)
from mcp import types as mcp_types
from pydantic_ai.mcp import MCPToolset, MCPError, SSETransport, StdioTransport, StreamableHttpTransport


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_manifest(
    transport: McpTransport = McpTransport.STDIO,
    *,
    command: str | None = "npx",
    args: list[str] | None = None,
    url: str | None = None,
    env: dict[str, McpEnvVarSpec] | None = None,
    name: str = "test-server",
    tenant_id: str = "t1",
    server_id: str = "srv1",
) -> McpServerManifest:
    """Build a McpServerManifest with sensible defaults."""
    return McpServerManifest(
        id=server_id,
        tenant_id=tenant_id,
        name=name,
        transport=transport,
        command=command,
        args=args or ["-y", "@modelcontextprotocol/server-filesystem", "/tmp"],
        url=url,
        env=env or {},
    )


def _no_secrets(ref: str) -> str | None:
    """A resolver that always returns None (no secrets available)."""
    return None


def _static_resolver(secrets: dict[str, str]) -> SecretResolver:
    """A resolver backed by a static dict."""
    return lambda ref: secrets.get(ref)


def _text_result(text: str) -> mcp_types.CallToolResult:
    return mcp_types.CallToolResult(content=[mcp_types.TextContent(type="text", text=text)])


def _make_fake_active_session(
    tools: list[MagicMock] | None = None,
    call_result: Any = None,
) -> MagicMock:
    """Build a fake 'active' session returned by ``async with toolset as active:``.

    Mirrors an entered ``MCPToolset``: ``list_tools()`` on the toolset, raw protocol calls
    on its fastmcp ``client`` (``call_tool_mcp`` / ``read_resource_mcp``).
    """
    session = MagicMock()
    session.list_tools = AsyncMock(return_value=tools or [])
    session.client.call_tool_mcp = AsyncMock(
        return_value=call_result if call_result is not None else _text_result("ok")
    )
    session.client.read_resource_mcp = AsyncMock()
    return session


def _make_fake_toolset(active_session: MagicMock) -> MagicMock:
    """Build a fake MCPToolset that yields *active_session* from its async context.

    ``async with toolset as active:`` calls ``await toolset.__aenter__()`` which
    returns *active_session*, then calls ``await toolset.__aexit__(...)`` on exit.
    """
    toolset = MagicMock(spec=MCPToolset)
    toolset.__aenter__ = AsyncMock(return_value=active_session)
    toolset.__aexit__ = AsyncMock(return_value=False)
    return toolset


def _make_fake_mcp_tool(name: str, description: str | None = None) -> MagicMock:
    """Build a fake mcp_types.Tool-like object."""
    tool = MagicMock()
    tool.name = name
    tool.description = description
    tool.inputSchema = {"type": "object", "properties": {"path": {"type": "string"}}}
    return tool


# ---------------------------------------------------------------------------
# McpToolInfo model
# ---------------------------------------------------------------------------


class TestMcpToolInfo:
    def test_minimal(self) -> None:
        info = McpToolInfo(name="read_file", input_schema={"type": "object"})
        assert info.name == "read_file"
        assert info.description is None
        assert info.input_schema == {"type": "object"}

    def test_full(self) -> None:
        info = McpToolInfo(
            name="write_file",
            description="Write content to a file",
            input_schema={"type": "object", "properties": {"path": {"type": "string"}}},
        )
        assert info.description == "Write content to a file"

    def test_extra_fields_forbidden(self) -> None:
        with pytest.raises(Exception):
            McpToolInfo(name="x", input_schema={}, unknown_field="oops")  # type: ignore[call-arg]

    def test_default_input_schema(self) -> None:
        info = McpToolInfo(name="ping")
        assert info.input_schema == {}


# ---------------------------------------------------------------------------
# MCPConnectionError
# ---------------------------------------------------------------------------


class TestMCPConnectionError:
    def test_basic(self) -> None:
        err = MCPConnectionError("something went wrong")
        assert "something went wrong" in str(err)
        assert err.__cause__ is None

    def test_with_cause(self) -> None:
        cause = ValueError("root cause")
        err = MCPConnectionError("wrapper", cause=cause)
        assert err.__cause__ is cause

    def test_from_mcp_error(self) -> None:
        mcp_err = MCPError(message="tool not found", code=404)
        conn_err = MCPConnectionError.from_mcp_error(mcp_err, context="list_tools")
        assert "404" in str(conn_err)
        assert "tool not found" in str(conn_err)
        assert "list_tools" in str(conn_err)
        assert conn_err.__cause__ is mcp_err

    def test_from_mcp_error_no_context(self) -> None:
        mcp_err = MCPError(message="oops", code=500)
        conn_err = MCPConnectionError.from_mcp_error(mcp_err)
        assert "oops" in str(conn_err)
        # No "context: " prefix — the message should not start with ":"
        assert not str(conn_err).startswith(":")


# ---------------------------------------------------------------------------
# _resolve_env
# ---------------------------------------------------------------------------


class TestResolveEnv:
    def test_literal_value(self) -> None:
        manifest = _make_manifest(env={"API_KEY": McpEnvVarSpec(value="abc123")})
        env = _resolve_env(manifest, _no_secrets)
        assert env == {"API_KEY": "abc123"}

    def test_secret_ref_resolved(self) -> None:
        manifest = _make_manifest(env={"API_KEY": McpEnvVarSpec(secret_ref="mcp.secret.mykey")})
        resolver = _static_resolver({"mcp.secret.mykey": "supersecret"})
        env = _resolve_env(manifest, resolver)
        assert env == {"API_KEY": "supersecret"}

    def test_secret_ref_unresolved_raises(self) -> None:
        manifest = _make_manifest(env={"API_KEY": McpEnvVarSpec(secret_ref="mcp.secret.missing")})
        with pytest.raises(MCPConnectionError, match="mcp.secret.missing"):
            _resolve_env(manifest, _no_secrets)

    def test_secure_field_skipped(self) -> None:
        """secure_field vars are omitted — value must come through secure-input flow."""
        spec = SecureFieldSpec(name="API_KEY", description="The API key")
        manifest = _make_manifest(env={"API_KEY": McpEnvVarSpec(secure_field=spec)})
        env = _resolve_env(manifest, _no_secrets)
        assert "API_KEY" not in env
        assert env == {}

    def test_mixed_env_vars(self) -> None:
        spec = SecureFieldSpec(name="TOKEN", description="Token")
        manifest = _make_manifest(
            env={
                "LITERAL": McpEnvVarSpec(value="hello"),
                "SECRET": McpEnvVarSpec(secret_ref="ref1"),
                "PENDING": McpEnvVarSpec(secure_field=spec),
            }
        )
        resolver = _static_resolver({"ref1": "resolved_secret"})
        env = _resolve_env(manifest, resolver)
        assert env == {"LITERAL": "hello", "SECRET": "resolved_secret"}
        assert "PENDING" not in env

    def test_empty_env(self) -> None:
        manifest = _make_manifest(env={})
        env = _resolve_env(manifest, _no_secrets)
        assert env == {}


# ---------------------------------------------------------------------------
# T03.M2 — build_mcp_toolset: transport selection (returns MCPToolset)
# ---------------------------------------------------------------------------


class TestBuildMcpToolsetTransport:
    def test_stdio_returns_mcp_toolset(self) -> None:
        """build_mcp_toolset returns an MCPToolset for stdio transport."""
        manifest = _make_manifest(transport=McpTransport.STDIO, command="node")
        toolset = build_mcp_toolset(manifest, secret_resolver=_no_secrets)
        assert isinstance(toolset, MCPToolset)

    def test_stdio_transport_is_stdio(self) -> None:
        """The MCPToolset client is a StdioTransport for stdio manifests."""
        manifest = _make_manifest(
            transport=McpTransport.STDIO,
            command="npx",
            args=["-y", "my-server"],
        )
        toolset = build_mcp_toolset(manifest, secret_resolver=_no_secrets)
        assert isinstance(toolset, MCPToolset)
        # MCPToolset wraps the transport in a fastmcp Client; the transport is
        # reachable at toolset.client.transport.
        assert isinstance(toolset.client.transport, StdioTransport)
        assert toolset.client.transport.command == "npx"
        assert list(toolset.client.transport.args) == ["-y", "my-server"]

    def test_http_returns_mcp_toolset(self) -> None:
        """build_mcp_toolset returns an MCPToolset for HTTP transport."""
        manifest = _make_manifest(
            transport=McpTransport.HTTP,
            command=None,
            url="https://mcp.example.com/sse",
        )
        toolset = build_mcp_toolset(manifest, secret_resolver=_no_secrets)
        assert isinstance(toolset, MCPToolset)

    def test_http_transport_is_streamable_http(self) -> None:
        """The MCPToolset client is a StreamableHttpTransport for HTTP manifests."""
        manifest = _make_manifest(
            transport=McpTransport.HTTP,
            command=None,
            url="https://mcp.example.com/",
        )
        toolset = build_mcp_toolset(manifest, secret_resolver=_no_secrets)
        assert isinstance(toolset.client.transport, StreamableHttpTransport)
        assert toolset.client.transport.url == "https://mcp.example.com/"

    def test_websocket_transport_maps_to_streamable_http(self) -> None:
        """WebSocket manifest maps to a StreamableHttpTransport."""
        manifest = _make_manifest(
            transport=McpTransport.WEBSOCKET,
            command=None,
            url="wss://mcp.example.com/ws",
        )
        toolset = build_mcp_toolset(manifest, secret_resolver=_no_secrets)
        assert isinstance(toolset, MCPToolset)
        assert isinstance(toolset.client.transport, StreamableHttpTransport)
        # wss:// is normalised to https:// for the HTTP-based streamable transport.
        assert toolset.client.transport.url == "https://mcp.example.com/ws"

    def test_build_mcp_server_alias_works(self) -> None:
        """build_mcp_server is a backwards-compatible alias for build_mcp_toolset."""
        manifest = _make_manifest(transport=McpTransport.STDIO, command="node")
        toolset = build_mcp_server(manifest, secret_resolver=_no_secrets)
        assert isinstance(toolset, MCPToolset)

    def test_no_deprecation_warnings(self, recwarn) -> None:
        """build_mcp_toolset must not emit DeprecationWarning (T03.M2 success criterion)."""
        manifest = _make_manifest(transport=McpTransport.STDIO, command="node")
        build_mcp_toolset(manifest, secret_resolver=_no_secrets)
        deprecation_warnings = [
            w for w in recwarn.list if issubclass(w.category, DeprecationWarning)
        ]
        assert deprecation_warnings == [], (
            f"Unexpected DeprecationWarnings: {[str(w.message) for w in deprecation_warnings]}"
        )


# ---------------------------------------------------------------------------
# T03.M2 — build_mcp_toolset: env / secret resolution
# ---------------------------------------------------------------------------


class TestBuildMcpToolsetEnv:
    def test_literal_env_var_passed_to_stdio(self) -> None:
        manifest = _make_manifest(
            env={"HOME": McpEnvVarSpec(value="/home/test")},
        )
        toolset = build_mcp_toolset(manifest, secret_resolver=_no_secrets)
        assert isinstance(toolset, MCPToolset)
        assert isinstance(toolset.client.transport, StdioTransport)
        assert toolset.client.transport.env == {"HOME": "/home/test"}

    def test_resolved_secret_passed_to_stdio(self) -> None:
        manifest = _make_manifest(
            env={"API_KEY": McpEnvVarSpec(secret_ref="myref")},
        )
        resolver = _static_resolver({"myref": "tok123"})
        toolset = build_mcp_toolset(manifest, secret_resolver=resolver)
        assert isinstance(toolset.client.transport, StdioTransport)
        assert toolset.client.transport.env == {"API_KEY": "tok123"}

    def test_unresolved_secret_raises(self) -> None:
        manifest = _make_manifest(
            env={"API_KEY": McpEnvVarSpec(secret_ref="missing.ref")},
        )
        with pytest.raises(MCPConnectionError, match="missing.ref"):
            build_mcp_toolset(manifest, secret_resolver=_no_secrets)

    def test_no_env_vars_gives_none_to_stdio(self) -> None:
        """When no env vars, stdio gets env=None (inherits parent env)."""
        manifest = _make_manifest(env={})
        toolset = build_mcp_toolset(manifest, secret_resolver=_no_secrets)
        assert isinstance(toolset.client.transport, StdioTransport)
        assert toolset.client.transport.env is None

    def test_http_auth_header_extracted(self) -> None:
        """MCP_AUTH_HEADER env var is mapped to the Authorization HTTP header."""
        manifest = _make_manifest(
            transport=McpTransport.HTTP,
            command=None,
            url="https://mcp.example.com/",
            env={"MCP_AUTH_HEADER": McpEnvVarSpec(value="Bearer tok123")},
        )
        toolset = build_mcp_toolset(manifest, secret_resolver=_no_secrets)
        assert isinstance(toolset.client.transport, StreamableHttpTransport)
        assert toolset.client.transport.headers == {"Authorization": "Bearer tok123"}

    def test_http_no_auth_header_gives_no_headers(self) -> None:
        manifest = _make_manifest(
            transport=McpTransport.HTTP,
            command=None,
            url="https://mcp.example.com/",
            env={},
        )
        toolset = build_mcp_toolset(manifest, secret_resolver=_no_secrets)
        assert isinstance(toolset.client.transport, StreamableHttpTransport)
        # fastmcp normalises absent headers to an empty dict.
        assert toolset.client.transport.headers == {}


# ---------------------------------------------------------------------------
# T03.M2 — build_mcp_toolset: manifest validation
# ---------------------------------------------------------------------------


class TestBuildMcpToolsetValidation:
    def test_stdio_without_command_raises(self) -> None:
        """McpServerManifest itself should reject this, but build_mcp_toolset also guards."""
        with pytest.raises(Exception):  # pydantic ValidationError or ValueError
            _make_manifest(transport=McpTransport.STDIO, command=None)

    def test_http_without_url_raises(self) -> None:
        with pytest.raises(Exception):  # pydantic ValidationError or ValueError
            _make_manifest(transport=McpTransport.HTTP, command=None, url=None)

    def test_unsupported_transport_raises_connection_error(self) -> None:
        """An unsupported transport value surfaces MCPConnectionError."""
        # Use model_construct to skip pydantic validation and inject an
        # unknown transport — simulates a future transport type we don't handle.
        manifest = McpServerManifest.model_construct(
            id="srv-ftp",
            tenant_id="t1",
            name="ftp-server",
            transport="ftp",  # type: ignore[arg-type]
            command="ftp",
            args=[],
            url=None,
            env={},
            tools=[],
            enabled=True,
            metadata={},
        )
        with pytest.raises(MCPConnectionError, match="unsupported transport"):
            build_mcp_toolset(manifest, secret_resolver=_no_secrets)


# ---------------------------------------------------------------------------
# list_mcp_tools — mocked toolset context manager
# ---------------------------------------------------------------------------


class TestListMcpTools:
    def _run_list(self, toolset) -> list[McpToolInfo]:
        return asyncio.run(list_mcp_tools(toolset))

    def test_returns_tool_infos(self) -> None:
        fake_tool = _make_fake_mcp_tool("read_file", "Read a file from the filesystem")
        session = _make_fake_active_session(tools=[fake_tool])
        toolset = _make_fake_toolset(session)

        result = self._run_list(toolset)

        assert len(result) == 1
        assert isinstance(result[0], McpToolInfo)
        assert result[0].name == "read_file"
        assert result[0].description == "Read a file from the filesystem"
        assert result[0].input_schema == {"type": "object", "properties": {"path": {"type": "string"}}}

    def test_multiple_tools(self) -> None:
        tools = [
            _make_fake_mcp_tool("read_file"),
            _make_fake_mcp_tool("write_file"),
            _make_fake_mcp_tool("list_dir"),
        ]
        session = _make_fake_active_session(tools=tools)
        toolset = _make_fake_toolset(session)

        result = self._run_list(toolset)
        assert [r.name for r in result] == ["read_file", "write_file", "list_dir"]

    def test_empty_tool_list(self) -> None:
        session = _make_fake_active_session(tools=[])
        toolset = _make_fake_toolset(session)
        result = self._run_list(toolset)
        assert result == []

    def test_tool_without_description(self) -> None:
        fake_tool = _make_fake_mcp_tool("ping", description=None)
        session = _make_fake_active_session(tools=[fake_tool])
        toolset = _make_fake_toolset(session)
        result = self._run_list(toolset)
        assert result[0].description is None

    def test_mcp_error_wrapped_as_connection_error(self) -> None:
        session = _make_fake_active_session()
        session.list_tools = AsyncMock(side_effect=MCPError(message="not connected", code=503))
        toolset = _make_fake_toolset(session)

        with pytest.raises(MCPConnectionError, match="not connected"):
            self._run_list(toolset)

    def test_generic_exception_wrapped(self) -> None:
        session = _make_fake_active_session()
        session.list_tools = AsyncMock(side_effect=OSError("connection refused"))
        toolset = _make_fake_toolset(session)

        with pytest.raises(MCPConnectionError, match="connection refused"):
            self._run_list(toolset)


# ---------------------------------------------------------------------------
# call_mcp_tool — mocked toolset context manager
# ---------------------------------------------------------------------------


class TestCallMcpTool:
    """call_mcp_tool is a one-shot raw call: the fastmcp client's ``call_tool_mcp``
    (never pydantic-ai's 4-arg ``MCPToolset.call_tool`` / lossy ``direct_call_tool``)."""

    def test_returns_raw_call_tool_result(self) -> None:
        raw = _text_result('{"results": ["acme"]}')
        session = _make_fake_active_session(call_result=raw)
        toolset = _make_fake_toolset(session)

        result = asyncio.run(call_mcp_tool(toolset, "read_file", {"path": "/tmp/a.txt"}))
        assert result is raw
        toolset.__aexit__.assert_awaited_once()

    def test_forwards_arguments_to_raw_protocol_call(self) -> None:
        session = _make_fake_active_session()
        toolset = _make_fake_toolset(session)

        asyncio.run(call_mcp_tool(toolset, "write_file", {"path": "/tmp/x", "content": "data"}))

        session.client.call_tool_mcp.assert_awaited_once_with(
            "write_file", {"path": "/tmp/x", "content": "data"}, timeout=None
        )
        session.call_tool.assert_not_called()

    def test_is_error_result_is_returned_not_raised(self) -> None:
        raw = mcp_types.CallToolResult(
            content=[mcp_types.TextContent(type="text", text="boom")], isError=True
        )
        session = _make_fake_active_session(call_result=raw)
        result = asyncio.run(call_mcp_tool(_make_fake_toolset(session), "explode", {}))
        assert result.isError is True

    def test_mcp_error_wrapped_as_connection_error(self) -> None:
        session = _make_fake_active_session()
        session.client.call_tool_mcp = AsyncMock(side_effect=MCPError(message="tool not found", code=404))
        toolset = _make_fake_toolset(session)

        with pytest.raises(MCPConnectionError, match="tool not found"):
            asyncio.run(call_mcp_tool(toolset, "nonexistent_tool", {}))

    def test_sdk_mcp_error_wrapped_as_connection_error(self) -> None:
        from mcp.shared.exceptions import McpError

        session = _make_fake_active_session()
        session.client.call_tool_mcp = AsyncMock(
            side_effect=McpError(mcp_types.ErrorData(code=-32602, message="Unknown tool: nope"))
        )
        with pytest.raises(MCPConnectionError, match="Unknown tool: nope"):
            asyncio.run(call_mcp_tool(_make_fake_toolset(session), "nope", {}))

    def test_mcp_error_includes_tool_name(self) -> None:
        session = _make_fake_active_session()
        session.client.call_tool_mcp = AsyncMock(side_effect=MCPError(message="failed", code=500))
        toolset = _make_fake_toolset(session)

        with pytest.raises(MCPConnectionError, match="my_tool"):
            asyncio.run(call_mcp_tool(toolset, "my_tool", {}))

    def test_generic_exception_wrapped(self) -> None:
        session = _make_fake_active_session()
        session.client.call_tool_mcp = AsyncMock(side_effect=RuntimeError("transport died"))
        toolset = _make_fake_toolset(session)

        with pytest.raises(MCPConnectionError, match="transport died"):
            asyncio.run(call_mcp_tool(toolset, "read_file", {"path": "/x"}))


# ---------------------------------------------------------------------------
# T03.S1 — Sandbox: command allowlist and shell-injection rejection
# ---------------------------------------------------------------------------


class TestStdioSandbox:
    """Ensure build_mcp_server rejects dangerous commands before spawning anything."""

    def test_allowlisted_command_accepted(self) -> None:
        """npx is on the allowlist — should build without error."""
        manifest = _make_manifest(transport=McpTransport.STDIO, command="npx")
        server = build_mcp_server(manifest, secret_resolver=_no_secrets)
        assert isinstance(server, MCPToolset)
        assert isinstance(server.client.transport, StdioTransport)

    def test_absolute_path_accepted(self) -> None:
        """Absolute path is accepted regardless of being on the allowlist."""
        manifest = _make_manifest(
            transport=McpTransport.STDIO,
            command="/usr/local/bin/my-mcp-server",
            args=["--port", "3000"],
        )
        server = build_mcp_server(manifest, secret_resolver=_no_secrets)
        assert isinstance(server, MCPToolset)
        assert isinstance(server.client.transport, StdioTransport)

    def test_unapproved_bare_command_rejected(self) -> None:
        """A bare command not on the allowlist is rejected."""
        manifest = _make_manifest(
            transport=McpTransport.STDIO,
            command="curl",
            args=[],
        )
        with pytest.raises(MCPConnectionError, match="not on the approved command list"):
            build_mcp_server(manifest, secret_resolver=_no_secrets)

    def test_shell_metacharacter_in_command_rejected(self) -> None:
        """Shell metacharacter in command is rejected."""
        manifest = _make_manifest(
            transport=McpTransport.STDIO,
            command="npx; rm -rf /",
            args=[],
        )
        with pytest.raises(MCPConnectionError, match="shell metacharacter"):
            build_mcp_server(manifest, secret_resolver=_no_secrets)

    def test_shell_pipe_injection_rejected(self) -> None:
        """Pipe character in command is rejected."""
        manifest = _make_manifest(
            transport=McpTransport.STDIO,
            command="node | cat /etc/passwd",
            args=[],
        )
        with pytest.raises(MCPConnectionError, match="shell metacharacter"):
            build_mcp_server(manifest, secret_resolver=_no_secrets)

    def test_shell_metacharacter_in_arg_rejected(self) -> None:
        """Shell metacharacter in an argument is rejected."""
        manifest = _make_manifest(
            transport=McpTransport.STDIO,
            command="npx",
            args=["-y", "@my/server; rm -rf /"],
        )
        with pytest.raises(MCPConnectionError, match="shell metacharacter"):
            build_mcp_server(manifest, secret_resolver=_no_secrets)

    def test_relative_path_command_rejected(self) -> None:
        """Relative paths are rejected (could be path traversal)."""
        manifest = _make_manifest(
            transport=McpTransport.STDIO,
            command="./malicious-server",
            args=[],
        )
        with pytest.raises(MCPConnectionError, match="relative path"):
            build_mcp_server(manifest, secret_resolver=_no_secrets)

    def test_backtick_injection_rejected(self) -> None:
        manifest = _make_manifest(
            transport=McpTransport.STDIO,
            command="node",
            args=["`whoami`"],
        )
        with pytest.raises(MCPConnectionError, match="shell metacharacter"):
            build_mcp_server(manifest, secret_resolver=_no_secrets)

    def test_dollar_expansion_in_arg_rejected(self) -> None:
        manifest = _make_manifest(
            transport=McpTransport.STDIO,
            command="python3",
            args=["-c", "$HOME/evil.py"],
        )
        with pytest.raises(MCPConnectionError, match="shell metacharacter"):
            build_mcp_server(manifest, secret_resolver=_no_secrets)

    def test_http_transport_not_sandboxed(self) -> None:
        """HTTP transport is not subject to stdio command validation."""
        manifest = _make_manifest(
            transport=McpTransport.HTTP,
            command=None,
            url="https://mcp.example.com/",
        )
        server = build_mcp_server(manifest, secret_resolver=_no_secrets)
        assert isinstance(server, MCPToolset)
        assert isinstance(server.client.transport, StreamableHttpTransport)


# ---------------------------------------------------------------------------
# T03.S2 — Schema guard: adversarial input_schema rejection
# ---------------------------------------------------------------------------


class TestSchemaGuardInListMcpTools:
    """Ensure list_mcp_tools rejects pathological schemas from the server."""

    def _make_tool(self, name: str, schema: Any) -> MagicMock:
        tool = MagicMock()
        tool.name = name
        tool.description = None
        tool.inputSchema = schema
        return tool

    def test_valid_schema_passes(self) -> None:
        schema = {"type": "object", "properties": {"path": {"type": "string"}}, "additionalProperties": False}
        toolset = _make_fake_toolset(
            _make_fake_active_session(tools=[self._make_tool("read_file", schema)])
        )
        result = asyncio.run(list_mcp_tools(toolset))
        assert len(result) == 1
        assert result[0].input_schema == schema

    def test_deeply_nested_schema_rejected(self) -> None:
        """A schema deeper than MAX_SCHEMA_DEPTH is rejected."""
        # Build a deeply nested schema
        node: dict[str, Any] = {"type": "string"}
        for _ in range(25):  # exceeds MAX_SCHEMA_DEPTH=20
            node = {"type": "object", "properties": {"x": node}}
        toolset = _make_fake_toolset(
            _make_fake_active_session(tools=[self._make_tool("deep", node)])
        )
        with pytest.raises(MCPConnectionError, match="unsafe input_schema"):
            asyncio.run(list_mcp_tools(toolset))

    def test_oversized_schema_rejected(self) -> None:
        """A schema that exceeds MAX_SCHEMA_SIZE characters is rejected."""
        big_schema = {
            "type": "object",
            "properties": {f"field_{i}": {"type": "string", "description": "x" * 200} for i in range(400)},
        }
        toolset = _make_fake_toolset(
            _make_fake_active_session(tools=[self._make_tool("big", big_schema)])
        )
        with pytest.raises(MCPConnectionError, match="unsafe input_schema"):
            asyncio.run(list_mcp_tools(toolset))

    def test_repeated_ref_rejected(self) -> None:
        """A schema with a repeated $ref (cycle proxy) is rejected."""
        schema = {
            "type": "object",
            "properties": {
                "a": {"$ref": "#/$defs/Node"},
                "b": {"$ref": "#/$defs/Node"},  # repeated $ref — rejected
            },
        }
        toolset = _make_fake_toolset(
            _make_fake_active_session(tools=[self._make_tool("cycle", schema)])
        )
        with pytest.raises(MCPConnectionError, match="unsafe input_schema"):
            asyncio.run(list_mcp_tools(toolset))

    def test_non_dict_root_schema_rejected(self) -> None:
        """A schema whose root is not a dict is rejected."""
        toolset = _make_fake_toolset(
            _make_fake_active_session(tools=[self._make_tool("bad", ["not", "a", "dict"])])
        )
        with pytest.raises(MCPConnectionError, match="unsafe input_schema"):
            asyncio.run(list_mcp_tools(toolset))


# ---------------------------------------------------------------------------
# _manifest_fingerprint — keying helper
# ---------------------------------------------------------------------------


class TestManifestFingerprint:
    def test_same_manifest_same_fingerprint(self) -> None:
        m1 = _make_manifest(command="npx")
        m2 = _make_manifest(command="npx")
        assert _manifest_fingerprint(m1) == _manifest_fingerprint(m2)

    def test_different_command_different_fingerprint(self) -> None:
        m1 = _make_manifest(command="npx")
        m2 = _make_manifest(command="node")
        assert _manifest_fingerprint(m1) != _manifest_fingerprint(m2)

    def test_different_env_different_fingerprint(self) -> None:
        m1 = _make_manifest(env={"KEY": McpEnvVarSpec(value="a")})
        m2 = _make_manifest(env={"KEY": McpEnvVarSpec(value="b")})
        assert _manifest_fingerprint(m1) != _manifest_fingerprint(m2)

    def test_name_change_does_not_change_fingerprint(self) -> None:
        """Non-connection fields (name) should not affect the fingerprint."""
        m1 = _make_manifest(name="server-alpha")
        m2 = _make_manifest(name="server-beta")
        assert _manifest_fingerprint(m1) == _manifest_fingerprint(m2)


# ---------------------------------------------------------------------------
# T03.M1 — McpConnectionPool
# ---------------------------------------------------------------------------


def _make_pool_manifest(server_id: str = "srv1", tenant_id: str = "t1") -> McpServerManifest:
    return _make_manifest(
        transport=McpTransport.STDIO,
        command="npx",
        server_id=server_id,
        tenant_id=tenant_id,
    )


def _make_mock_toolset_factory(session: MagicMock):
    """Return a factory that creates a mock MCPToolset yielding *session*."""
    instances: list[MagicMock] = []

    def factory(manifest, *, secret_resolver):
        toolset = _make_fake_toolset(session)
        instances.append(toolset)
        return toolset

    factory.instances = instances  # type: ignore[attr-defined]
    return factory


class TestMcpConnectionPool:
    """T03.M1 — connection pool keeps sessions warm; spawns only once per server."""

    def test_pool_reuses_session_across_calls(self) -> None:
        """N sequential acquires for the same server must start the toolset exactly once."""
        session = _make_fake_active_session()
        factory = _make_mock_toolset_factory(session)
        manifest = _make_pool_manifest()

        async def run():
            async with McpConnectionPool(idle_ttl=60, evict_interval=300) as pool:
                with patch("automailic.mcp_runtime.build_mcp_toolset", side_effect=factory):
                    for _ in range(5):
                        async with pool.acquire(manifest, secret_resolver=_no_secrets) as active:
                            await call_session_tool(active, "ping", {})

            return factory.instances

        instances = asyncio.run(run())
        # Toolset should have been constructed only once — 5 calls reuse the same session.
        assert len(instances) == 1, (
            f"Expected 1 toolset instantiation, got {len(instances)}"
        )
        assert session.client.call_tool_mcp.await_count == 5

    def test_pool_starts_fresh_session_after_manifest_change(self) -> None:
        """A changed manifest (different command) gets a new session, not the old one."""
        session = _make_fake_active_session(call_result="result")
        factory = _make_mock_toolset_factory(session)

        async def run():
            m1 = _make_pool_manifest()
            m2 = _make_manifest(
                transport=McpTransport.STDIO,
                command="node",   # different command → different fingerprint
                server_id="srv1",
                tenant_id="t1",
            )
            async with McpConnectionPool(idle_ttl=60, evict_interval=300) as pool:
                with patch("automailic.mcp_runtime.build_mcp_toolset", side_effect=factory):
                    async with pool.acquire(m1, secret_resolver=_no_secrets):
                        pass
                    async with pool.acquire(m2, secret_resolver=_no_secrets):
                        pass
            return factory.instances

        instances = asyncio.run(run())
        assert len(instances) == 2, (
            f"Expected 2 toolset instantiations (different manifests), got {len(instances)}"
        )

    def test_pool_separate_sessions_for_different_server_ids(self) -> None:
        """Two different server_ids get separate sessions."""
        session = _make_fake_active_session()
        factory = _make_mock_toolset_factory(session)

        async def run():
            m1 = _make_pool_manifest(server_id="srv1")
            m2 = _make_pool_manifest(server_id="srv2")
            async with McpConnectionPool(idle_ttl=60, evict_interval=300) as pool:
                with patch("automailic.mcp_runtime.build_mcp_toolset", side_effect=factory):
                    async with pool.acquire(m1, secret_resolver=_no_secrets):
                        pass
                    async with pool.acquire(m2, secret_resolver=_no_secrets):
                        pass
            return factory.instances

        instances = asyncio.run(run())
        assert len(instances) == 2

    def test_pool_shutdown_closes_all_sessions(self) -> None:
        """shutdown() exits the async context manager for every live session."""
        session = _make_fake_active_session()
        toolset = _make_fake_toolset(session)

        async def run():
            pool = McpConnectionPool(idle_ttl=60, evict_interval=300)
            manifest = _make_pool_manifest()
            with patch("automailic.mcp_runtime.build_mcp_toolset", return_value=toolset):
                async with pool as p:
                    async with p.acquire(manifest, secret_resolver=_no_secrets):
                        assert p.active_session_count() == 1
            # After exiting the pool context, all sessions must be closed.
            assert p.active_session_count() == 0
            # __aexit__ on the toolset must have been called exactly once.
            toolset.__aexit__.assert_awaited_once()

        asyncio.run(run())

    def test_pool_idle_eviction(self) -> None:
        """Sessions idle beyond idle_ttl are reaped by the eviction sweep."""
        session = _make_fake_active_session()
        toolset = _make_fake_toolset(session)
        manifest = _make_pool_manifest()

        async def run():
            pool = McpConnectionPool(idle_ttl=0.0, evict_interval=300)
            with patch("automailic.mcp_runtime.build_mcp_toolset", return_value=toolset):
                async with pool as p:
                    async with p.acquire(manifest, secret_resolver=_no_secrets):
                        pass
                    # Session is now idle; last_used is old enough (idle_ttl=0).
                    assert p.active_session_count() == 1
                    await p._evict_idle()
                    assert p.active_session_count() == 0

        asyncio.run(run())

    def test_pool_raises_on_use_after_shutdown(self) -> None:
        """Acquiring from a closed pool raises MCPConnectionError."""
        manifest = _make_pool_manifest()

        async def run():
            pool = McpConnectionPool()
            await pool.shutdown()
            async with pool.acquire(manifest, secret_resolver=_no_secrets):
                pass  # should not reach here

        with pytest.raises(MCPConnectionError, match="closed"):
            asyncio.run(run())

    def test_pool_tracks_active_session_count(self) -> None:
        """active_session_count returns the number of live sessions."""
        session = _make_fake_active_session()
        toolset = _make_fake_toolset(session)
        manifest = _make_pool_manifest()

        async def run():
            async with McpConnectionPool(idle_ttl=60, evict_interval=300) as pool:
                with patch("automailic.mcp_runtime.build_mcp_toolset", return_value=toolset):
                    assert pool.active_session_count() == 0
                    async with pool.acquire(manifest, secret_resolver=_no_secrets):
                        # Inside: session is alive.
                        assert pool.active_session_count() == 1
                    # After: session is still in pool (warm).
                    assert pool.active_session_count() == 1
            # After pool exit: shutdown cleared all sessions.
            assert pool.active_session_count() == 0

        asyncio.run(run())

    def test_pool_connection_error_on_failed_start(self) -> None:
        """If the toolset __aenter__ fails, MCPConnectionError is raised and the
        pool remains in a consistent state (no dangling entry)."""
        bad_toolset = MagicMock(spec=MCPToolset)
        bad_toolset.__aenter__ = AsyncMock(side_effect=OSError("subprocess failed"))
        bad_toolset.__aexit__ = AsyncMock(return_value=False)
        manifest = _make_pool_manifest()

        async def run():
            async with McpConnectionPool(idle_ttl=60, evict_interval=300) as pool:
                with patch("automailic.mcp_runtime.build_mcp_toolset", return_value=bad_toolset):
                    with pytest.raises(MCPConnectionError, match="subprocess failed"):
                        async with pool.acquire(manifest, secret_resolver=_no_secrets):
                            pass
                    # Pool should have no dangling entry.
                    assert pool.active_session_count() == 0

        asyncio.run(run())


# ---------------------------------------------------------------------------
# Tool annotations at discovery
# ---------------------------------------------------------------------------


class TestToolAnnotations:
    def test_annotations_and_title_are_captured(self) -> None:
        tool = mcp_types.Tool(
            name="quote",
            title="Quote a price",
            inputSchema={"type": "object"},
            annotations=mcp_types.ToolAnnotations(title="Quote", readOnlyHint=True, openWorldHint=False),
        )
        session = _make_fake_active_session(tools=[tool])
        [info] = asyncio.run(list_mcp_tools(_make_fake_toolset(session)))
        assert info.title == "Quote a price"
        assert info.annotations == {"title": "Quote", "readOnlyHint": True, "openWorldHint": False}
        assert info.read_only is True

    def test_missing_or_bogus_annotations_are_empty(self) -> None:
        plain = mcp_types.Tool(name="write", inputSchema={"type": "object"})
        mocked = _make_fake_mcp_tool("mocked")  # MagicMock attributes must not leak in
        session = _make_fake_active_session(tools=[plain, mocked])
        infos = asyncio.run(list_mcp_tools(_make_fake_toolset(session)))
        assert [info.annotations for info in infos] == [{}, {}]
        assert not any(info.read_only for info in infos)


# ---------------------------------------------------------------------------
# extract_tool_output — raw CallToolResult → content + file parts
# ---------------------------------------------------------------------------

_PNG = b"\x89PNG\r\n\x1a\nfake"


def _b64(data: bytes) -> str:
    import base64

    return base64.b64encode(data).decode("ascii")


def _extract(result: mcp_types.CallToolResult, **kwargs: Any):
    return asyncio.run(extract_tool_output(result, tool_name=kwargs.pop("tool_name", "render"), **kwargs))


class TestExtractToolOutput:
    def test_json_text_is_parsed_and_plain_text_kept(self) -> None:
        assert _extract(_text_result('{"total": 12.5}')).content == {"total": 12.5}
        assert _extract(_text_result("[1, 2]")).content == [1, 2]
        assert _extract(_text_result("just words")).content == "just words"
        assert _extract(_text_result("42")).content == "42"  # scalars stay text

    def test_multiple_text_blocks_become_a_list(self) -> None:
        result = mcp_types.CallToolResult(
            content=[mcp_types.TextContent(type="text", text="a"), mcp_types.TextContent(type="text", text='{"b": 1}')]
        )
        assert _extract(result).content == ["a", {"b": 1}]

    def test_structured_content_wins_and_result_wrapper_is_unwrapped(self) -> None:
        wrapped = mcp_types.CallToolResult(
            content=[mcp_types.TextContent(type="text", text="1")], structuredContent={"result": [1, 2]}
        )
        assert _extract(wrapped).content == [1, 2]
        plain = mcp_types.CallToolResult(
            content=[mcp_types.TextContent(type="text", text="ignored")],
            structuredContent={"message": "hi", "count": 2},
        )
        assert _extract(plain).content == {"message": "hi", "count": 2}

    def test_is_error_carries_the_server_text(self) -> None:
        result = mcp_types.CallToolResult(
            content=[mcp_types.TextContent(type="text", text="pricing engine down")], isError=True
        )
        output = _extract(result)
        assert output.is_error and output.error_text == "pricing engine down"
        assert output.files == []

    def test_blob_resource_keeps_decoded_customer_facing_filename(self) -> None:
        uri = (
            "design://exports/CC-2027-0142/Smith%20Family%20-%20Walt%20Disney%20World%20Proposal"
            "%20%28CC-2027-0142%29.pdf"
        )
        result = mcp_types.CallToolResult(
            content=[
                mcp_types.EmbeddedResource(
                    type="resource",
                    resource=mcp_types.BlobResourceContents(uri=uri, mimeType="application/pdf", blob=_b64(b"%PDF-1.4")),
                ),
                mcp_types.ImageContent(type="image", data=_b64(_PNG), mimeType="image/png"),
                mcp_types.ImageContent(type="image", data=_b64(_PNG), mimeType="image/png"),
            ]
        )
        files = _extract(result).files
        assert [f.filename for f in files] == [
            "Smith Family - Walt Disney World Proposal (CC-2027-0142).pdf",
            "Smith Family - Walt Disney World Proposal (CC-2027-0142)-preview-1.png",
            "Smith Family - Walt Disney World Proposal (CC-2027-0142)-preview-2.png",
        ]
        assert files[0].data == b"%PDF-1.4" and files[0].uri == uri
        assert files[1].is_image and files[1].data == _PNG

    def test_unnamed_parts_fall_back_to_tool_name_and_dedupe(self) -> None:
        result = mcp_types.CallToolResult(
            content=[
                mcp_types.ImageContent(type="image", data=_b64(_PNG), mimeType="image/png"),
                mcp_types.AudioContent(type="audio", data=_b64(b"ID3"), mimeType="audio/mpeg"),
                mcp_types.EmbeddedResource(
                    type="resource",
                    resource=mcp_types.BlobResourceContents(uri="x://a/report", mimeType="application/pdf", blob=_b64(b"1")),
                ),
                mcp_types.EmbeddedResource(
                    type="resource",
                    resource=mcp_types.BlobResourceContents(uri="x://b/report.pdf", mimeType="application/pdf", blob=_b64(b"2")),
                ),
            ]
        )
        names = [f.filename for f in _extract(result, tool_name="snapshot").files]
        # The named PDF ("report") also makes the image a preview of it.
        assert names == ["report-preview-1.png", "snapshot-1.mp3", "report.pdf", "report-2.pdf"]

    def test_text_resources_plain_inline_other_types_become_files(self) -> None:
        result = mcp_types.CallToolResult(
            content=[
                mcp_types.EmbeddedResource(
                    type="resource",
                    resource=mcp_types.TextResourceContents(uri="notes://a", mimeType="text/plain", text="inline me"),
                ),
                mcp_types.EmbeddedResource(
                    type="resource",
                    resource=mcp_types.TextResourceContents(uri="data://rates.csv", mimeType="text/csv", text="a,b\n1,2\n"),
                ),
            ]
        )
        output = _extract(result)
        assert output.content == "inline me"
        assert [(f.filename, f.mime_type, f.data) for f in output.files] == [("rates.csv", "text/csv", b"a,b\n1,2\n")]

    def test_resource_link_is_read_over_the_session(self) -> None:
        link = mcp_types.ResourceLink(
            type="resource_link",
            uri="drive://library/Resort%20Spotlights/Polynesian%20Village%20Resort%20-%20Resort%20Spotlight.pdf",
            name="Polynesian brochure",
            mimeType="application/pdf",
        )
        reads: list[str] = []

        async def reader(uri: str):
            reads.append(uri)
            return mcp_types.ReadResourceResult(
                contents=[mcp_types.BlobResourceContents(uri=uri, mimeType="application/pdf", blob=_b64(b"%PDF"))]
            )

        output = _extract(mcp_types.CallToolResult(content=[link]), read_resource=reader)
        assert reads == [str(link.uri)]
        assert [f.filename for f in output.files] == ["Polynesian Village Resort - Resort Spotlight.pdf"]
        assert output.links == []

    def test_unreadable_resource_link_passes_through_as_data(self) -> None:
        link = mcp_types.ResourceLink(type="resource_link", uri="https://x.invalid/b.pdf", name="b.pdf", mimeType="application/pdf")

        async def failing(uri: str):
            raise MCPConnectionError("Unknown resource")

        output = _extract(mcp_types.CallToolResult(content=[link]), read_resource=failing)
        assert output.files == []
        assert output.links[0]["uri"] == "https://x.invalid/b.pdf"
        assert "Unknown resource" in output.links[0]["error"]
        # Without a reader the link is passed through untouched.
        assert _extract(mcp_types.CallToolResult(content=[link])).links[0]["name"] == "b.pdf"

    def test_oversized_parts_are_dropped_with_a_warning(self, monkeypatch) -> None:
        import automailic.mcp_runtime as runtime_module

        monkeypatch.setattr(runtime_module, "MAX_MCP_FILE_BYTES", 3)
        result = mcp_types.CallToolResult(
            content=[mcp_types.ImageContent(type="image", data=_b64(_PNG), mimeType="image/png")]
        )
        output = _extract(result)
        assert output.files == [] and "per-file limit" in output.warnings[0]


class TestSafeFilename:
    def test_keeps_readable_punctuation(self) -> None:
        assert safe_filename("Smith%20Family%20-%20O%27Neil%2C%20Proposal%20(A).pdf") == "Smith Family - O'Neil, Proposal (A).pdf"

    def test_strips_separators_control_chars_and_leading_dots(self) -> None:
        assert safe_filename("..%2F..%2Fetc%2Fpasswd") == "-..-etc-passwd"
        assert safe_filename("a\x00b\nc.txt") == "abc.txt"
        assert safe_filename(" .hidden.pdf") == "hidden.pdf"
        assert safe_filename("...") is None
        assert safe_filename(None) is None

    def test_caps_length_but_keeps_extension(self) -> None:
        name = safe_filename("x" * 400 + ".pdf")
        assert name is not None and len(name) == 150 and name.endswith(".pdf")


# ---------------------------------------------------------------------------
# build_mcp_toolset — cwd / keep_alive / headers / SSE
# ---------------------------------------------------------------------------


class TestBuildMcpToolsetTransportsExtended:
    def test_stdio_cwd_and_one_shot_lifetime(self, tmp_path) -> None:
        manifest = _make_manifest(command="node").model_copy(update={"cwd": str(tmp_path / "sub" / "..")})
        toolset = build_mcp_toolset(manifest, secret_resolver=_no_secrets)
        transport = toolset.client.transport
        assert transport.cwd == str(tmp_path)
        # The child must not outlive the toolset's entered lifetime.
        assert transport.keep_alive is False

    def test_relative_cwd_rejected(self) -> None:
        manifest = _make_manifest(command="node").model_copy(update={"cwd": "relative/dir"})
        with pytest.raises(MCPConnectionError, match="relative path"):
            build_mcp_toolset(manifest, secret_resolver=_no_secrets)

    def test_http_headers_literal_and_secret(self) -> None:
        manifest = _make_manifest(
            transport=McpTransport.HTTP,
            command=None,
            url="https://mcp.example.com/mcp",
        ).model_copy(
            update={
                "headers": {
                    "X-Workspace": McpEnvVarSpec(value="agency"),
                    "Authorization": McpEnvVarSpec(secret_ref="mcp.secret.srv1.header.authorization"),
                },
                "env": {"MCP_AUTH_HEADER": McpEnvVarSpec(value="Bearer legacy")},
            }
        )
        toolset = build_mcp_toolset(
            manifest, secret_resolver=_static_resolver({"mcp.secret.srv1.header.authorization": "Bearer new"})
        )
        # The explicit Authorization header wins over the legacy env key.
        assert toolset.client.transport.headers == {"X-Workspace": "agency", "Authorization": "Bearer new"}

    def test_unresolved_header_secret_raises(self) -> None:
        manifest = _make_manifest(transport=McpTransport.HTTP, command=None, url="https://x.example/mcp").model_copy(
            update={"headers": {"Authorization": McpEnvVarSpec(secret_ref="missing")}}
        )
        with pytest.raises(MCPConnectionError, match="header 'Authorization'"):
            build_mcp_toolset(manifest, secret_resolver=_no_secrets)

    def test_sse_transport(self) -> None:
        manifest = _make_manifest(transport=McpTransport.SSE, command=None, url="https://x.example/sse")
        toolset = build_mcp_toolset(manifest, secret_resolver=_no_secrets)
        assert isinstance(toolset.client.transport, SSETransport)


class TestFingerprintExtended:
    def test_cwd_and_headers_change_fingerprint(self) -> None:
        base = _make_manifest(command="npx")
        assert _manifest_fingerprint(base) != _manifest_fingerprint(base.model_copy(update={"cwd": "/srv"}))
        http = _make_manifest(transport=McpTransport.HTTP, command=None, url="https://x.example/mcp")
        with_header = http.model_copy(update={"headers": {"X-A": McpEnvVarSpec(value="1")}})
        assert _manifest_fingerprint(http) != _manifest_fingerprint(with_header)

    def test_rotated_secret_changes_fingerprint_without_storing_it(self) -> None:
        manifest = _make_manifest(env={"API_KEY": McpEnvVarSpec(secret_ref="ref")})
        first = _manifest_fingerprint(manifest, _static_resolver({"ref": "old-secret"}))
        second = _manifest_fingerprint(manifest, _static_resolver({"ref": "new-secret"}))
        assert first != second
        assert "old-secret" not in first


class TestMcpConnectionPoolExtended:
    def test_close_server_closes_only_that_server(self) -> None:
        session = _make_fake_active_session()
        factory = _make_mock_toolset_factory(session)

        async def run():
            pool = McpConnectionPool(idle_ttl=60, evict_interval=300)
            with patch("automailic.mcp_runtime.build_mcp_toolset", side_effect=factory):
                for server_id in ("a", "b"):
                    async with pool.acquire(_make_pool_manifest(server_id=server_id), secret_resolver=_no_secrets):
                        pass
                assert await pool.close_server("t1", "a") == 1
                assert [key[1] for key in pool.session_keys()] == ["b"]
                await pool.close_all()
                assert pool.active_session_count() == 0
                # close_all keeps the pool usable (app lifespan shutdown).
                async with pool.acquire(_make_pool_manifest(server_id="a"), secret_resolver=_no_secrets):
                    pass
                await pool.shutdown()

        asyncio.run(run())
        factory.instances[0].__aexit__.assert_awaited_once()

    def test_manifest_change_closes_the_superseded_session(self) -> None:
        session = _make_fake_active_session()
        factory = _make_mock_toolset_factory(session)

        async def run():
            async with McpConnectionPool(idle_ttl=60, evict_interval=300) as pool:
                with patch("automailic.mcp_runtime.build_mcp_toolset", side_effect=factory):
                    async with pool.acquire(_make_pool_manifest(), secret_resolver=_no_secrets):
                        pass
                    changed = _make_pool_manifest().model_copy(update={"args": ["-y", "other-server"]})
                    async with pool.acquire(changed, secret_resolver=_no_secrets):
                        pass
                    assert pool.active_session_count() == 1
                    factory.instances[0].__aexit__.assert_awaited_once()

        asyncio.run(run())

    def test_in_use_session_is_not_evicted_and_retires_on_release(self) -> None:
        session = _make_fake_active_session()
        toolset = _make_fake_toolset(session)
        manifest = _make_pool_manifest()

        async def run():
            pool = McpConnectionPool(idle_ttl=0.0, evict_interval=300)
            with patch("automailic.mcp_runtime.build_mcp_toolset", return_value=toolset):
                async with pool.acquire(manifest, secret_resolver=_no_secrets):
                    await pool._evict_idle()
                    assert pool.active_session_count() == 1  # busy: kept
                    await pool.close_server("t1", "srv1")
                    toolset.__aexit__.assert_not_awaited()  # closed on release instead
                toolset.__aexit__.assert_awaited_once()
            await pool.shutdown()

        asyncio.run(run())

    def test_sessions_from_a_previous_event_loop_are_dropped(self) -> None:
        session = _make_fake_active_session()
        factory = _make_mock_toolset_factory(session)
        pool = McpConnectionPool(idle_ttl=60, evict_interval=300)
        manifest = _make_pool_manifest()

        async def use():
            with patch("automailic.mcp_runtime.build_mcp_toolset", side_effect=factory):
                async with pool.acquire(manifest, secret_resolver=_no_secrets):
                    pass

        asyncio.run(use())
        asyncio.run(use())  # a new loop (CLI / tests call asyncio.run repeatedly)
        assert len(factory.instances) == 2
        assert pool.active_session_count() == 1

    def test_open_mcp_session_one_shot_path(self) -> None:
        session = _make_fake_active_session()
        toolset = _make_fake_toolset(session)

        async def run():
            with patch("automailic.mcp_runtime.build_mcp_toolset", return_value=toolset):
                async with open_mcp_session(_make_pool_manifest(), secret_resolver=_no_secrets) as active:
                    await call_session_tool(active, "ping", {})
            toolset.__aexit__.assert_awaited_once()

        asyncio.run(run())

    def test_open_mcp_session_connect_failure(self) -> None:
        bad = MagicMock(spec=MCPToolset)
        bad.__aenter__ = AsyncMock(side_effect=OSError("spawn failed"))
        bad.__aexit__ = AsyncMock(return_value=False)

        async def run():
            with patch("automailic.mcp_runtime.build_mcp_toolset", return_value=bad):
                async with open_mcp_session(_make_pool_manifest(), secret_resolver=_no_secrets):
                    pass

        with pytest.raises(MCPConnectionError, match="spawn failed"):
            asyncio.run(run())


class TestSandboxCwd:
    def test_validate_stdio_cwd(self, tmp_path) -> None:
        from automailic.mcp_sandbox import McpSandboxError, validate_stdio_cwd

        assert validate_stdio_cwd(str(tmp_path / "a" / "..")) == str(tmp_path)
        assert validate_stdio_cwd("~").startswith("/")
        for bad in ("", "rel/dir", "/tmp/a\nb"):
            with pytest.raises(McpSandboxError):
                validate_stdio_cwd(bad)

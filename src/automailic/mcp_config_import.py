"""Claude-compatible MCP config import → ``McpServerManifest`` plans.

Translates a Claude Code ``.mcp.json`` / Claude Desktop ``claude_desktop_config.json``
document — ``{"mcpServers": {"<name>": {"type"?, "command", "args", "env", "cwd"?, "url",
"headers"}}}`` — into one :class:`PlannedServer` per entry. Pure translation: no
persistence and no network; the setup layer (``SetupService.import_mcp_config``) registers
and refreshes the plans.

Variable expansion (``${VAR}`` / ``${VAR:-default}``, defaults may nest) follows Claude
Code, with a secrets-first twist:

- ``${CLAUDE_PROJECT_DIR}`` / ``${CLAUDE_PLUGIN_ROOT}`` → the explicit ``project_dir``,
  else the directory holding the imported file (its parent when that is ``.claude/``).
- Other variables in command / args / cwd / url / non-secret env values expand from the
  Automailic process environment, falling back to the default. Variables whose *name*
  looks credential-like are never read from the environment (only their default is used),
  so an imported config cannot copy this process's own secrets into a manifest.
- Env vars whose NAME is sensitive (``SENSITIVE_FIELD_RE``), sensitive headers
  (Authorization, Cookie, X-Api-Key…), and header values whose ``${VAR}`` references do
  not resolve become ``secure_field`` requests (the secure-input flow) — raw secrets are
  never persisted.
- Unresolved variables are reported per server instead of failing the import: a server
  whose command/args/cwd/url cannot be resolved gets an error (not registered); a
  non-secret env var that cannot be resolved is left unset with a warning.

Expanded absolute paths are normalised (``..`` collapsed) so ``${CLAUDE_PROJECT_DIR}/../..``
style commands become clean absolute paths that pass ``validate_stdio_command``.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from automailic.mcp_sandbox import McpSandboxError, validate_stdio_command, validate_stdio_cwd
from automailic.setup.models import (
    SENSITIVE_FIELD_RE,
    McpEnvVarSpec,
    McpServerManifest,
    McpTransport,
    SecureFieldSpec,
    is_sensitive_header,
)

#: Largest config file ``load_mcp_config`` will read.
MAX_CONFIG_BYTES = 1024 * 1024

#: Path-like variables Claude Code defines for a project / plugin.
PROJECT_DIR_VARIABLES = ("CLAUDE_PROJECT_DIR", "CLAUDE_PLUGIN_ROOT")

# Credential-ish variable names are never *read from this process's environment* during
# expansion (broader than SENSITIVE_FIELD_RE, which misses e.g. ANTHROPIC_KEY or
# DB_PASSWD). Their ``:-default`` still applies.
_CREDENTIAL_LIKE_VAR_RE = re.compile(
    r"KEY|SECRET|TOKEN|PASSW|CREDENTIAL|AUTH|COOKIE|SESSION|PRIVATE|CERT", re.IGNORECASE
)
_VAR_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_TRANSPORT_ALIASES = {
    "stdio": McpTransport.STDIO,
    "http": McpTransport.HTTP,
    "streamable-http": McpTransport.HTTP,
    "streamable_http": McpTransport.HTTP,
    "streamablehttp": McpTransport.HTTP,
    "sse": McpTransport.SSE,
}


class McpConfigImportError(ValueError):
    """The config document itself is unusable (bad JSON, wrong shape, unreadable file)."""


@dataclass(slots=True)
class PlannedServer:
    """One config entry translated for registration (``manifest`` is None on error)."""

    name: str
    server_id: str
    transport: str | None = None
    manifest: McpServerManifest | None = None
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    unresolved_variables: list[str] = field(default_factory=list)
    secure_fields: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------


def load_mcp_config(config: Mapping[str, Any] | str | None = None, *, path: str | None = None) -> tuple[dict[str, Any], str | None]:
    """Parse the config from a dict, a JSON string, or a file ``path``.

    Returns ``(document, absolute_source_path | None)``.
    """
    if (config is None) == (path is None):
        raise McpConfigImportError("provide exactly one of a config (JSON object/string) or a file path")
    source_path: str | None = None
    if path is not None:
        file_path = Path(os.path.expanduser(path)).absolute()
        if not file_path.is_file():
            raise McpConfigImportError(f"MCP config file not found: {path}")
        if file_path.stat().st_size > MAX_CONFIG_BYTES:
            raise McpConfigImportError(f"MCP config file is larger than {MAX_CONFIG_BYTES} bytes: {path}")
        try:
            config = file_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise McpConfigImportError(f"could not read MCP config file {path}: {exc}") from exc
        source_path = str(file_path)
    if isinstance(config, str):
        try:
            config = json.loads(config)
        except ValueError as exc:
            raise McpConfigImportError(f"MCP config is not valid JSON: {exc}") from exc
    if not isinstance(config, Mapping):
        raise McpConfigImportError("MCP config must be a JSON object with an 'mcpServers' map")
    return dict(config), source_path


def resolve_project_dir(project_dir: str | None, source_path: str | None) -> str | None:
    """``${CLAUDE_PROJECT_DIR}``: explicit dir, else the imported file's directory (the
    project root for ``.mcp.json``; the parent of ``.claude/`` for files kept there)."""
    if project_dir:
        return os.path.normpath(os.path.abspath(os.path.expanduser(project_dir)))
    if source_path:
        parent = Path(source_path).parent
        if parent.name == ".claude":
            parent = parent.parent
        return os.path.normpath(str(parent))
    return None


def server_entries(document: Mapping[str, Any]) -> dict[str, Any]:
    """The ``name -> server spec`` map (Claude's ``mcpServers``; VS Code's ``servers``)."""
    for key in ("mcpServers", "servers"):
        servers = document.get(key)
        if isinstance(servers, Mapping):
            return dict(servers)
    raise McpConfigImportError("MCP config has no 'mcpServers' object")


def slugify_server_id(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")
    return slug or "mcp-server"


# ---------------------------------------------------------------------------
# Variable expansion
# ---------------------------------------------------------------------------


def _env_lookup_allowed(name: str) -> bool:
    return not SENSITIVE_FIELD_RE.search(name) and not _CREDENTIAL_LIKE_VAR_RE.search(name)


class _Expander:
    def __init__(self, *, project_dir: str | None, environ: Mapping[str, str]) -> None:
        self._project_dir = project_dir
        self._environ = environ

    def lookup(self, name: str) -> str | None:
        if name in PROJECT_DIR_VARIABLES and self._project_dir:
            return self._project_dir
        if not _env_lookup_allowed(name):
            return None
        value = self._environ.get(name)
        return value if value else None

    def expand(self, text: str, unresolved: list[str], referenced: list[str] | None = None) -> str:
        """Expand ``${VAR}`` / ``${VAR:-default}`` (nested defaults allowed). Unresolved
        references are kept verbatim and their names appended to *unresolved*; every
        variable name encountered is appended to *referenced* (when given)."""
        out: list[str] = []
        index = 0
        while index < len(text):
            if not text.startswith("${", index):
                out.append(text[index])
                index += 1
                continue
            match = _VAR_NAME_RE.match(text, index + 2)
            if match is None:
                out.append(text[index])
                index += 1
                continue
            name = match.group(0)
            cursor = match.end()
            default: str | None = None
            if text.startswith(":-", cursor):
                depth, scan = 1, cursor + 2
                while scan < len(text):
                    if text.startswith("${", scan):
                        depth, scan = depth + 1, scan + 2
                        continue
                    if text[scan] == "}":
                        depth -= 1
                        if depth == 0:
                            break
                    scan += 1
                if depth:  # unterminated: leave the rest literal
                    out.append(text[index:])
                    break
                default, cursor = text[cursor + 2 : scan], scan
            elif not text.startswith("}", cursor):
                out.append(text[index])
                index += 1
                continue
            if referenced is not None:
                referenced.append(name)
            value = self.lookup(name)
            if value is None and default is not None:
                value = self.expand(default, unresolved, referenced)
            if value is None:
                unresolved.append(name)
                value = text[index : cursor + 1]
            out.append(value)
            index = cursor + 1
        return "".join(out)


def _has_reference(text: str) -> bool:
    return "${" in text


def _clean_path(value: str) -> str:
    return os.path.normpath(value) if os.path.isabs(value) else value


# ---------------------------------------------------------------------------
# Planning
# ---------------------------------------------------------------------------


def _transport_for(spec: Mapping[str, Any], planned: PlannedServer) -> McpTransport | None:
    raw_type = str(spec.get("type") or spec.get("transport") or "").strip().lower()
    if raw_type:
        transport = _TRANSPORT_ALIASES.get(raw_type)
        if transport is None:
            planned.errors.append(f"unsupported server type {raw_type!r} (use stdio, http or sse)")
        return transport
    if spec.get("command"):
        return McpTransport.STDIO
    if spec.get("url"):
        path = urlparse(str(spec["url"])).path.rstrip("/")
        return McpTransport.SSE if path.endswith("/sse") else McpTransport.HTTP
    planned.errors.append("server has neither a 'command' (stdio) nor a 'url' (http/sse)")
    return None


def _secure(name: str, description: str, *, required: bool = True) -> McpEnvVarSpec:
    return McpEnvVarSpec(secure_field=SecureFieldSpec(name=name, description=description, required=required))


def _plan_env(
    env: Mapping[str, Any],
    expander: _Expander,
    planned: PlannedServer,
    *,
    server_name: str,
) -> dict[str, McpEnvVarSpec]:
    specs: dict[str, McpEnvVarSpec] = {}
    for env_name, raw_value in env.items():
        value = "" if raw_value is None else str(raw_value)
        unresolved: list[str] = []
        expanded = expander.expand(value, unresolved)
        # A sensitive NAME is always a secret (and register_tool_manifest refuses literal
        # values under such names): collected through the secure form, never persisted from
        # the file. So is a plain name whose value embeds a credential-like variable that
        # doesn't resolve (DATABASE_URL=postgres://u:${DB_PASSWORD}@db/app).
        needs_secret = bool(SENSITIVE_FIELD_RE.search(env_name)) or any(
            not _env_lookup_allowed(name) for name in unresolved
        )
        if needs_secret:
            if value and not _has_reference(value):
                planned.warnings.append(
                    f"env {env_name}: the literal value in the config was not stored — provide it via the secure form"
                )
            hint = f" (the config uses {value!r})" if _has_reference(value) else ""
            specs[env_name] = _secure(
                env_name,
                f"Value for {env_name} (MCP server '{server_name}'){hint}",
                required=":-" not in value,
            )
            planned.secure_fields.append(env_name)
            continue
        if unresolved:
            planned.unresolved_variables.extend(unresolved)
            planned.warnings.append(
                f"env {env_name}: unresolved variable(s) {', '.join(sorted(set(unresolved)))}; "
                "left unset (set them in the Automailic environment, or pass project_dir)"
            )
            continue
        specs[env_name] = McpEnvVarSpec(value=_clean_path(expanded) if _has_reference(value) else expanded)
    return specs


def _plan_headers(
    headers: Mapping[str, Any],
    expander: _Expander,
    planned: PlannedServer,
    *,
    server_name: str,
) -> dict[str, McpEnvVarSpec]:
    specs: dict[str, McpEnvVarSpec] = {}
    for header_name, raw_value in headers.items():
        value = "" if raw_value is None else str(raw_value)
        unresolved: list[str] = []
        expanded = expander.expand(value, unresolved)
        # Credential headers (Authorization, Cookie, X-Api-Key…) are always secrets; any
        # other header whose ${VAR} references don't resolve is collected the same way.
        if is_sensitive_header(header_name) or unresolved:
            if value and not _has_reference(value):
                planned.warnings.append(
                    f"header {header_name}: the literal value in the config was not stored — provide it via the secure form"
                )
            hint = f" (the config uses {value!r})" if _has_reference(value) else ""
            specs[header_name] = _secure(
                header_name,
                f"Full value of the {header_name} header for MCP server '{server_name}'{hint}",
            )
            planned.secure_fields.append(header_name)
            if unresolved:
                planned.unresolved_variables.extend(unresolved)
            continue
        specs[header_name] = McpEnvVarSpec(value=expanded)
    return specs


# --- mcp oauth --- (docs/mcp-oauth.md)
def _plan_oauth(
    spec: Mapping[str, Any],
    expander: _Expander,
    planned: PlannedServer,
    *,
    server_name: str,
) -> dict[str, Any] | None:
    """An ``"auth": {"type": "oauth", …}`` / Claude-style ``"oauth": {"clientId", …}`` block →
    ``McpAuthConfig`` fields. Servers without one still get OAuth when they answer 401 +
    ``WWW-Authenticate: Bearer`` (detected at connect time). A client secret is never taken
    from the file: it becomes a secure-input request, like credential headers."""
    raw = spec.get("auth") if isinstance(spec.get("auth"), Mapping) else spec.get("oauth")
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        planned.warnings.append("'oauth' must be a JSON object; ignored (sign-in is still detected automatically)")
        return None
    if str(raw.get("type") or "oauth").strip().lower() != "oauth":
        planned.warnings.append(f"auth type {raw.get('type')!r} is not supported; only OAuth sign-in is")
        return None

    def pick(*keys: str) -> Any:
        return next((raw[key] for key in keys if raw.get(key) not in (None, "")), None)

    auth: dict[str, Any] = {"type": "oauth"}
    client_id = pick("client_id", "clientId")
    if client_id is not None:
        unresolved: list[str] = []
        value = expander.expand(str(client_id), unresolved)
        if unresolved:
            planned.unresolved_variables.extend(unresolved)
            planned.warnings.append(
                f"oauth client id: unresolved variable(s) {', '.join(sorted(set(unresolved)))}; left unset"
            )
        else:
            auth["client_id"] = value
    secret = pick("client_secret", "clientSecret")
    if secret is not None:
        if "client_id" not in auth:
            planned.warnings.append("oauth client secret ignored: it needs a client id")
        else:
            text = str(secret)
            if not _has_reference(text):
                planned.warnings.append(
                    "oauth client secret: the literal value in the config was not stored — provide it via the secure form"
                )
            hint = f" (the config uses {text!r})" if _has_reference(text) else ""
            auth["client_secret"] = _secure(
                "oauth_client_secret", f"OAuth client secret for MCP server '{server_name}'{hint}"
            )
            planned.secure_fields.append("oauth_client_secret")
    scopes = pick("scopes", "scope")
    if isinstance(scopes, str):
        auth["scopes"] = scopes.split()
    elif isinstance(scopes, list):
        auth["scopes"] = [str(item) for item in scopes]
    for key, aliases in (("authorization_server", ("authorization_server", "authorizationServer")), ("resource", ("resource",))):
        value = pick(*aliases)
        if value is not None:
            auth[key] = str(value)
    return auth
# --- end mcp oauth ---


def plan_server(
    name: str,
    spec: Any,
    *,
    server_id: str,
    project_dir: str | None,
    environ: Mapping[str, str],
) -> PlannedServer:
    """Translate one ``mcpServers`` entry. Never raises: problems land in ``errors``."""
    planned = PlannedServer(name=name, server_id=server_id)
    if not isinstance(spec, Mapping):
        planned.errors.append("server entry must be a JSON object")
        return planned
    transport = _transport_for(spec, planned)
    if transport is None:
        return planned
    planned.transport = transport.value
    expander = _Expander(project_dir=project_dir, environ=environ)
    unresolved: list[str] = []
    fields: dict[str, Any] = {
        "id": server_id,
        "name": name,
        "transport": transport,
        "enabled": not bool(spec.get("disabled", False)),
        "metadata": {"imported_from": "claude_mcp_config", "config_name": name},
    }
    raw_env = spec.get("env") or {}
    raw_headers = spec.get("headers") or {}
    if not isinstance(raw_env, Mapping) or not isinstance(raw_headers, Mapping):
        planned.errors.append("'env' and 'headers' must be JSON objects")
        return planned

    if transport == McpTransport.STDIO:
        command = spec.get("command")
        args = spec.get("args") or []
        if not isinstance(command, str) or not command.strip():
            planned.errors.append("stdio server needs a 'command'")
            return planned
        if not isinstance(args, list) or not all(isinstance(arg, (str, int, float)) for arg in args):
            planned.errors.append("'args' must be a list of strings")
            return planned
        command_value = _clean_path(expander.expand(command.strip(), unresolved))
        arg_values = [
            _clean_path(expander.expand(str(arg), unresolved)) if _has_reference(str(arg)) else str(arg)
            for arg in args
        ]
        cwd_value: str | None = None
        if spec.get("cwd"):
            cwd_value = expander.expand(str(spec["cwd"]), unresolved)
        if unresolved:
            planned.unresolved_variables.extend(unresolved)
            planned.errors.append(
                f"unresolved variable(s) in command/args/cwd: {', '.join(sorted(set(unresolved)))} "
                "(pass project_dir, or set them in the Automailic environment)"
            )
            return planned
        try:
            validate_stdio_command(command_value, arg_values)
            if cwd_value:
                cwd_value = validate_stdio_cwd(cwd_value)
        except McpSandboxError as exc:
            planned.errors.append(str(exc))
            return planned
        fields.update(command=command_value, args=arg_values, cwd=cwd_value)
        fields["env"] = _plan_env(raw_env, expander, planned, server_name=name)
        if raw_headers:
            planned.warnings.append("'headers' only apply to http/sse servers; ignored for stdio")
    else:
        url = spec.get("url")
        if not isinstance(url, str) or not url.strip():
            planned.errors.append(f"{transport.value} server needs a 'url'")
            return planned
        url_value = expander.expand(url.strip(), unresolved)
        if unresolved:
            planned.unresolved_variables.extend(unresolved)
            planned.errors.append(f"unresolved variable(s) in url: {', '.join(sorted(set(unresolved)))}")
            return planned
        if urlparse(url_value).scheme not in ("http", "https"):
            planned.errors.append(f"url must be http(s): {url_value!r}")
            return planned
        fields["url"] = url_value
        fields["headers"] = _plan_headers(raw_headers, expander, planned, server_name=name)
        if raw_env:
            planned.warnings.append("'env' only applies to stdio servers; ignored for a remote server")
        # --- mcp oauth ---
        auth = _plan_oauth(spec, expander, planned, server_name=name)
        if auth is not None:
            fields["auth"] = auth
        # --- end mcp oauth ---
    try:
        planned.manifest = McpServerManifest.model_validate(fields)
    except Exception as exc:  # noqa: BLE001 - reported per server
        planned.errors.append(f"invalid server definition: {exc}")
    planned.unresolved_variables = sorted(set(planned.unresolved_variables))
    return planned


def plan_mcp_import(
    document: Mapping[str, Any],
    *,
    project_dir: str | None = None,
    only: list[str] | None = None,
    reserved_ids: set[str] | frozenset[str] = frozenset(),
    environ: Mapping[str, str] | None = None,
) -> list[PlannedServer]:
    """Plan every server in *document* (optionally only those named in *only*, matched on
    config name or server id). Server id = slug of the name, suffixed ``-mcp`` when it
    would collide with a built-in tool family (``reserved_ids``) or another entry."""
    entries = server_entries(document)
    wanted = {item.strip().lower() for item in (only or []) if item and item.strip()}
    env = os.environ if environ is None else environ
    plans: list[PlannedServer] = []
    taken: set[str] = set()
    for name, spec in entries.items():
        server_id = slugify_server_id(str(name))
        if wanted and str(name).strip().lower() not in wanted and server_id not in wanted:
            continue
        if server_id in reserved_ids:
            server_id = f"{server_id}-mcp"
        base, suffix = server_id, 2
        while server_id in taken:
            server_id, suffix = f"{base}-{suffix}", suffix + 1
        taken.add(server_id)
        plans.append(plan_server(str(name), spec, server_id=server_id, project_dir=project_dir, environ=env))
    if wanted:
        found = {plan.name.lower() for plan in plans} | {plan.server_id for plan in plans}
        for missing in sorted(wanted - found):
            plans.append(PlannedServer(name=missing, server_id=slugify_server_id(missing), errors=["not found in the config"]))
    return plans

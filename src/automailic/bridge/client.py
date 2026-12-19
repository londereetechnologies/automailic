"""HTTP client for the automailic bridge API (used by ``automailic mcp-serve`` and the CLI).

Both are *thin clients* of a running automailic server: they hold an app token and call the
same HTTP API the web UI uses, so every scope / tenant / mailbox rule is enforced server-side.

Connection settings resolve in this order (first non-empty wins):

* URL:   explicit → ``AUTOMAILIC_URL`` → ``CLAUDE_PLUGIN_OPTION_AUTOMAILIC_URL`` (plugin hooks) →
  the client config file → the saved ``automailic`` server config (host/port, always HTTPS) →
  ``http://127.0.0.1:3000``.
* Token: explicit → ``AUTOMAILIC_TOKEN`` → ``CLAUDE_PLUGIN_OPTION_AUTOMAILIC_TOKEN`` → the client
  config file (written ``0600`` by ``automailic apps register --write-client-config``).
* TLS:   ``AUTOMAILIC_CA_FILE`` → client config ``ca_file`` → the local server's self-signed
  certificate (for a loopback https URL) → system trust. ``AUTOMAILIC_INSECURE_TLS=1`` disables
  verification (not recommended).

**Remote profiles** (``automailic remote login``) name a server and the token a person approved
for it, saved together in ``$AUTOMAILIC_HOME/remotes/<name>.json`` (``0600``). A profile is always
used whole (its URL, token and CA file together), so a token is never sent to a server it wasn't
issued by. Which one applies:

* ``profile=`` / ``AUTOMAILIC_PROFILE`` names one explicitly: it wins over the URL/token sources
  above (an explicit ``url``/``token`` argument still wins over it);
* otherwise the *current* profile (``automailic remote use``) applies only when no URL or token was
  given by argument or environment, ahead of the client config file and the saved local server.
"""

from __future__ import annotations

import base64
import json
import os
import re
import ssl
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

import httpx

from automailic._legacy import LEGACY_NAME, prefer_existing

DEFAULT_URL = "http://127.0.0.1:3000"
CLIENT_CONFIG_FILENAME = "claude-code-bridge.json"
PROFILES_DIRNAME = "remotes"
_CURRENT_PROFILE_FILE = "current"
#: ``automailic remote use local`` (or no current profile) means "this machine's own server".
LOCAL_PROFILE = "local"
_PROFILE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]"}


def automailic_home() -> Path:
    """The workspace home (mirrors ``automailic.cli.default_root_dir`` without importing the CLI)."""
    override = os.environ.get("AUTOMAILIC_HOME", "").strip()
    if override:
        return Path(override).expanduser().absolute()
    return prefer_existing(Path.home() / ".automailic", Path.home() / f".{LEGACY_NAME}")


def client_config_path() -> Path:
    return automailic_home() / CLIENT_CONFIG_FILENAME


def _env(*names: str) -> str | None:
    for name in names:
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return None


def read_client_config_file(path: Path | None = None) -> dict[str, Any]:
    target = path or client_config_path()
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_client_config_file(
    *,
    url: str,
    token: str,
    app_id: str | None = None,
    app_name: str | None = None,
    ca_file: str | None = None,
    path: Path | None = None,
) -> Path:
    """Persist the client connection (owner-only ``0600``) so local clients need no pasted token."""
    target = path or client_config_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {"url": url, "token": token, "app_id": app_id, "app_name": app_name, "ca_file": ca_file}
    # Create with 0600 from the start so the token is never world-readable, even briefly.
    fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, stat.S_IRUSR | stat.S_IWUSR)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps({k: v for k, v in payload.items() if v is not None}, indent=2) + "\n")
    os.chmod(target, stat.S_IRUSR | stat.S_IWUSR)
    return target


def _saved_server_endpoint() -> tuple[str | None, str | None]:
    """``(url, ca_file)`` from the saved ``automailic`` server config, if any."""
    try:
        raw = json.loads((automailic_home() / "config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, None
    if not isinstance(raw, dict):
        return None, None
    host = str(raw.get("host") or "127.0.0.1")
    if host in {"0.0.0.0", "", "::"}:
        host = "127.0.0.1"
    port = raw.get("port") or 3000
    certfile = raw.get("ssl_certfile")
    if not certfile:
        # ``automailic serve`` always serves HTTPS; it mints this self-signed cert on first run.
        data_dir = Path(str(raw.get("data_dir") or (automailic_home() / "data"))).expanduser()
        candidate = prefer_existing(data_dir / "tls" / "automailic-local-cert.pem", data_dir / "tls" / f"{LEGACY_NAME}-local-cert.pem")
        certfile = str(candidate) if candidate.is_file() else None
    display_host = f"[{host}]" if ":" in host and not host.startswith("[") else host
    return f"https://{display_host}:{port}", certfile


@dataclass(slots=True)
class ServerEndpoint:
    """Where the automailic API is and how to trust its TLS certificate."""

    url: str
    ca_file: str | None = None
    verify: bool = True


def resolve_server_endpoint(explicit_url: str | None = None) -> ServerEndpoint:
    file_config = read_client_config_file()
    saved_url, saved_ca = _saved_server_endpoint()
    url = (
        explicit_url
        or _env("AUTOMAILIC_URL", "CLAUDE_PLUGIN_OPTION_AUTOMAILIC_URL")
        or (file_config.get("url") if isinstance(file_config.get("url"), str) else None)
        or saved_url
        or DEFAULT_URL
    ).rstrip("/")
    ca_file = _env("AUTOMAILIC_CA_FILE") or file_config.get("ca_file")
    parsed = urlparse(url)
    if not ca_file and parsed.scheme == "https" and (parsed.hostname or "") in _LOOPBACK_HOSTS:
        ca_file = saved_ca
    if ca_file and not Path(str(ca_file)).expanduser().is_file():
        ca_file = None
    verify = os.environ.get("AUTOMAILIC_INSECURE_TLS", "").strip() not in {"1", "true", "yes"}
    return ServerEndpoint(url=url, ca_file=str(ca_file) if ca_file else None, verify=verify)


# ---------------------------------------------------------------------------------------------
# Remote profiles
# ---------------------------------------------------------------------------------------------


class ProfileError(ValueError):
    """A profile name is invalid or the profile doesn't exist."""


def profiles_dir() -> Path:
    return automailic_home() / PROFILES_DIRNAME


def profile_name_for_url(url: str) -> str:
    """A default profile name from a server URL: ``https://Mail.Example.com:8443`` → ``mail.example.com``."""
    host = (urlparse(url).hostname or "remote").lower()
    name = re.sub(r"[^a-z0-9._-]+", "-", host).strip("-.") or "remote"
    return name[:64] if name != LOCAL_PROFILE else "local-server"


def validate_profile_name(name: str) -> str:
    clean = str(name or "").strip().lower()
    if not _PROFILE_NAME_RE.match(clean) or clean in {LOCAL_PROFILE, _CURRENT_PROFILE_FILE}:
        raise ProfileError(
            f"invalid profile name {name!r}: use lowercase letters, digits, '.', '_' or '-' "
            f"(not {LOCAL_PROFILE!r} or {_CURRENT_PROFILE_FILE!r})"
        )
    return clean


def profile_path(name: str) -> Path:
    return profiles_dir() / f"{validate_profile_name(name)}.json"


def read_profile(name: str) -> dict[str, Any] | None:
    try:
        data = json.loads(profile_path(name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("url"), str) or not isinstance(data.get("token"), str):
        return None
    return data


def write_profile(name: str, payload: dict[str, Any]) -> Path:
    """Save a profile owner-only (``0600`` file in a ``0700`` directory), created that way from the start."""
    target = profile_path(name)
    target.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(target.parent, stat.S_IRWXU)
    fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, stat.S_IRUSR | stat.S_IWUSR)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps({k: v for k, v in payload.items() if v is not None}, indent=2, sort_keys=True) + "\n")
    os.chmod(target, stat.S_IRUSR | stat.S_IWUSR)
    return target


def delete_profile(name: str) -> bool:
    path = profile_path(name)
    existed = path.exists()
    path.unlink(missing_ok=True)
    if current_profile_name() == validate_profile_name(name):
        set_current_profile(None)
    return existed


def current_profile_name() -> str | None:
    try:
        name = (profiles_dir() / _CURRENT_PROFILE_FILE).read_text(encoding="utf-8").strip()
    except OSError:
        return None
    try:
        return validate_profile_name(name) if name else None
    except ProfileError:
        return None


def set_current_profile(name: str | None) -> None:
    """Make ``name`` the current profile; ``None`` or ``"local"`` goes back to this machine's server."""
    marker = profiles_dir() / _CURRENT_PROFILE_FILE
    if name is None or str(name).strip().lower() == LOCAL_PROFILE:
        marker.unlink(missing_ok=True)
        return
    clean = validate_profile_name(name)
    if read_profile(clean) is None:
        raise ProfileError(f"no remote profile named {clean!r}; run `automailic remote login <url>` first")
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(clean + "\n", encoding="utf-8")


def list_profiles() -> list[dict[str, Any]]:
    """Every saved profile, listing-safe: no token, only its last 4 characters."""
    current = current_profile_name()
    items: list[dict[str, Any]] = []
    try:
        paths = sorted(profiles_dir().glob("*.json"))
    except OSError:
        return items
    for path in paths:
        name = path.stem
        try:
            data = read_profile(name)
        except ProfileError:
            continue
        if data is None:
            continue
        public = {k: v for k, v in data.items() if k != "token"}
        public["name"] = name
        public["token_hint"] = data["token"][-4:]
        public["current"] = name == current
        items.append(public)
    return items


def _explicit_profile(profile: str | None) -> str | None:
    name = profile or _env("AUTOMAILIC_PROFILE")
    if not name:
        return None
    return None if name.strip().lower() == LOCAL_PROFILE else name


def _profile_config(name: str, *, source: str) -> BridgeClientConfig:
    data = read_profile(name)
    if data is None:
        raise ProfileError(f"no remote profile named {name!r}; run `automailic remote login <url>` or `automailic remote list`")
    ca_file = data.get("ca_file")
    if ca_file and not Path(str(ca_file)).expanduser().is_file():
        ca_file = None
    verify = os.environ.get("AUTOMAILIC_INSECURE_TLS", "").strip() not in {"1", "true", "yes"}
    return BridgeClientConfig(
        url=str(data["url"]).rstrip("/"),
        token=str(data["token"]),
        ca_file=str(ca_file) if ca_file else None,
        verify=verify,
        token_source=f"profile {validate_profile_name(name)} ({source})",
        profile=validate_profile_name(name),
    )


@dataclass(slots=True)
class BridgeClientConfig:
    url: str
    token: str | None
    ca_file: str | None = None
    verify: bool = True
    token_source: str = "none"
    extra_headers: dict[str, str] = field(default_factory=dict)
    profile: str | None = None


def resolve_client_config(
    url: str | None = None, token: str | None = None, *, profile: str | None = None
) -> BridgeClientConfig:
    """Where to connect and with which token (module docstring has the order). Raises
    :class:`ProfileError` when a named profile doesn't exist."""
    if not url and not token:
        explicit = _explicit_profile(profile)
        if explicit:
            return _profile_config(explicit, source="AUTOMAILIC_PROFILE" if not profile else "--profile")
        env_given = _env(
            "AUTOMAILIC_URL", "CLAUDE_PLUGIN_OPTION_AUTOMAILIC_URL", "AUTOMAILIC_TOKEN", "CLAUDE_PLUGIN_OPTION_AUTOMAILIC_TOKEN"
        )
        current = current_profile_name()
        if current and not env_given and read_profile(current) is not None:
            return _profile_config(current, source="current")
    endpoint = resolve_server_endpoint(url)
    file_config = read_client_config_file()
    token_source = "none"
    resolved_token = token
    if resolved_token:
        token_source = "argument"
    else:
        resolved_token = _env("AUTOMAILIC_TOKEN")
        if resolved_token:
            token_source = "AUTOMAILIC_TOKEN"
        else:
            resolved_token = _env("CLAUDE_PLUGIN_OPTION_AUTOMAILIC_TOKEN")
            if resolved_token:
                token_source = "plugin option"
            elif isinstance(file_config.get("token"), str) and file_config["token"].strip():
                resolved_token = file_config["token"].strip()
                token_source = str(client_config_path())
    return BridgeClientConfig(
        url=endpoint.url,
        token=resolved_token or None,
        ca_file=endpoint.ca_file,
        verify=endpoint.verify,
        token_source=token_source,
    )


#: Tells the server which client and version is calling (it may answer with minimum versions).
CLIENT_HEADER = "X-Automailic-Client"


def client_header_value(kind: str = "cli") -> str:
    from automailic import __version__  # noqa: PLC0415 - tiny module, kept lazy for slim clients

    return f"{kind}/{__version__}"


class BridgeClientError(Exception):
    """An API call failed; ``message`` is safe to show to the user / model."""

    def __init__(self, message: str, *, status_code: int | None = None, code: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code


def _error_message(response: httpx.Response) -> tuple[str, str | None]:
    try:
        body = response.json()
    except ValueError:
        text = response.text.strip()
        return (text[:300] or f"HTTP {response.status_code}"), None
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict):
            return str(error.get("message") or error), (str(error.get("code")) if error.get("code") else None)
        detail = body.get("detail")
        if detail:
            return (detail if isinstance(detail, str) else json.dumps(detail))[:500], None
    return f"HTTP {response.status_code}", None


class BridgeClient:
    """Async client for the bridge-facing automailic API."""

    def __init__(
        self,
        config: BridgeClientConfig,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 30.0,
    ) -> None:
        self.config = config
        headers = {"Accept": "application/json", CLIENT_HEADER: client_header_value(), **config.extra_headers}
        if config.token:
            headers["Authorization"] = f"Bearer {config.token}"
        verify: bool | ssl.SSLContext = config.verify
        if config.verify and config.ca_file:
            verify = ssl.create_default_context(cafile=str(Path(config.ca_file).expanduser()))
        self._client = httpx.AsyncClient(
            base_url=config.url,
            headers=headers,
            timeout=timeout,
            verify=verify,
            transport=transport,
        )

    @property
    def has_token(self) -> bool:
        return bool(self.config.token)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> BridgeClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    # ------------------------------------------------------------------ transport

    def _require_token(self) -> None:
        if not self.config.token:
            raise BridgeClientError(
                "No automailic app token is configured. Register this app in automailic (ask the "
                "automailic agent to 'connect Claude Code', or run `automailic apps register --name "
                "\"Claude Code\" --write-client-config`) or set AUTOMAILIC_TOKEN.",
                code="no_token",
            )

    async def _send(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        timeout: float | None = None,
    ) -> httpx.Response:
        self._require_token()
        clean_params = {k: v for k, v in (params or {}).items() if v is not None}
        try:
            response = await self._client.request(
                method,
                path,
                params=clean_params or None,
                json=json_body,
                timeout=timeout if timeout is not None else httpx.USE_CLIENT_DEFAULT,
            )
        except httpx.ConnectError as exc:
            raise BridgeClientError(
                f"Can't reach automailic at {self.config.url} ({exc}). Is `automailic serve` running?",
                code="unreachable",
            ) from exc
        except httpx.TimeoutException as exc:
            raise BridgeClientError(f"automailic at {self.config.url} timed out", code="timeout") from exc
        except httpx.HTTPError as exc:
            raise BridgeClientError(f"HTTP error talking to automailic: {exc}", code="http_error") from exc
        if response.status_code >= 400:
            message, code = _error_message(response)
            raise BridgeClientError(message, status_code=response.status_code, code=code)
        return response

    async def _json(self, method: str, path: str, **kwargs: Any) -> Any:
        response = await self._send(method, path, **kwargs)
        if not response.content:
            return None
        return response.json()

    # ------------------------------------------------------------------ identity

    async def whoami(self) -> dict[str, Any]:
        return await self._json("GET", "/api/bridge/whoami")

    # ------------------------------------------------------------------ conversations

    async def list_conversations(
        self,
        *,
        query: str | None = None,
        awaiting_approval: bool | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        return await self._json(
            "GET",
            "/api/bridge/conversations",
            params={"query": query or None, "awaiting_approval": awaiting_approval, "limit": limit},
        )

    async def get_conversation(self, conversation_id: str, *, max_items: int = 60) -> dict[str, Any]:
        return await self._json(
            "GET", f"/api/bridge/conversations/{conversation_id}", params={"max_items": max_items}
        )

    async def list_files(self, conversation_id: str) -> dict[str, Any]:
        return await self._json("GET", f"/api/bridge/conversations/{conversation_id}/files")

    async def download(self, conversation_id: str, ref: str) -> tuple[str, str, bytes]:
        response = await self._send(
            "GET", f"/api/bridge/conversations/{conversation_id}/files/content", params={"ref": ref}, timeout=120.0
        )
        filename = ref.rstrip("/").rsplit("/", 1)[-1] or "download"
        disposition = response.headers.get("content-disposition", "")
        marker = "filename*=UTF-8''"
        if marker in disposition:
            from urllib.parse import unquote

            filename = unquote(disposition.split(marker, 1)[1].strip()) or filename
        mime = response.headers.get("content-type", "application/octet-stream").split(";", 1)[0].strip()
        return filename, mime, response.content

    async def upload(
        self,
        conversation_id: str,
        *,
        filename: str,
        data: bytes,
        mime_type: str | None = None,
    ) -> dict[str, Any]:
        return await self._json(
            "POST",
            f"/api/bridge/conversations/{conversation_id}/files",
            json_body={
                "filename": filename,
                "content_base64": base64.b64encode(data).decode("ascii"),
                "content_type": mime_type,
            },
            timeout=120.0,
        )

    async def send_message(
        self, conversation_id: str, text: str, *, file_refs: list[str] | None = None
    ) -> dict[str, Any]:
        return await self._json(
            "POST",
            f"/api/bridge/conversations/{conversation_id}/messages",
            json_body={"text": text, "file_refs": list(file_refs or [])},
        )

    # ------------------------------------------------------------------ approvals

    async def pending_approvals(self) -> dict[str, Any]:
        return await self._json("GET", "/api/bridge/approvals")

    async def decide_approval(
        self,
        conversation_id: str,
        request_id: str,
        *,
        approve: bool,
        comment: str | None = None,
    ) -> dict[str, Any]:
        if approve:
            return await self._json(
                "POST",
                f"/api/conversations/{conversation_id}/approve",
                json_body={"request_id": request_id, "comment": comment},
            )
        return await self._json(
            "POST",
            f"/api/conversations/{conversation_id}/deny",
            json_body={"request_id": request_id, "reason": comment},
        )

    # ------------------------------------------------------------------ tasks

    async def list_tasks(self, *, status: str | None = "queued", conversation_id: str | None = None) -> dict[str, Any]:
        return await self._json(
            "GET", "/api/bridge/tasks", params={"status": status or None, "conversation_id": conversation_id}
        )

    async def get_task(self, task_id: str) -> dict[str, Any]:
        return await self._json("GET", f"/api/bridge/tasks/{task_id}")

    async def claim_task(self, task_id: str) -> dict[str, Any]:
        return await self._json("POST", f"/api/bridge/tasks/{task_id}/claim", json_body={})

    async def complete_task(
        self,
        task_id: str,
        *,
        summary: str,
        outputs: list[tuple[str, bytes, str | None]] | None = None,
        output_file_refs: list[str] | None = None,
    ) -> dict[str, Any]:
        return await self._json(
            "POST",
            f"/api/bridge/tasks/{task_id}/complete",
            json_body={
                "summary": summary,
                "outputs": [
                    {
                        "filename": name,
                        "content_base64": base64.b64encode(data).decode("ascii"),
                        "content_type": mime,
                    }
                    for name, data, mime in (outputs or [])
                ],
                "output_file_refs": list(output_file_refs or []),
            },
            timeout=300.0,
        )

    async def fail_task(self, task_id: str, *, reason: str) -> dict[str, Any]:
        return await self._json("POST", f"/api/bridge/tasks/{task_id}/fail", json_body={"reason": reason})

    async def wait_events(
        self,
        *,
        cursor: str | None = None,
        approvals_digest: str | None = None,
        timeout_s: float = 25.0,
    ) -> dict[str, Any]:
        return await self._json(
            "GET",
            "/api/bridge/events",
            params={"cursor": cursor, "approvals_digest": approvals_digest, "timeout_s": timeout_s},
            timeout=timeout_s + 15.0,
        )

    # ------------------------------------------------------------------ admin console (mail:search, admin:read)

    async def search_mail(self, **filters: Any) -> dict[str, Any]:
        """Search the owner's mailboxes (``search.query`` filter keys; ``None`` values dropped)."""
        body = {key: value for key, value in filters.items() if value is not None}
        return await self._json("POST", "/api/bridge/search", json_body=body, timeout=60.0)

    async def read_mail(self, **filters: Any) -> dict[str, Any]:
        """The top matches with their bodies (``search.retrieve``)."""
        body = {key: value for key, value in filters.items() if value is not None}
        return await self._json("POST", "/api/bridge/search/read", json_body=body, timeout=90.0)

    async def admin_status(self) -> dict[str, Any]:
        return await self._json("GET", "/api/bridge/admin/status", timeout=60.0)

    async def get_program(self, scope: str | None = None) -> dict[str, Any]:
        return await self._json("GET", "/api/bridge/admin/program", params={"scope": scope or None})

    async def explain_program(
        self,
        *,
        conversation_id: str | None = None,
        message_id: str | None = None,
        context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        body = {
            key: value
            for key, value in {"conversation_id": conversation_id, "message_id": message_id, "context": context}.items()
            if value is not None
        }
        return await self._json("POST", "/api/bridge/admin/program/explain", json_body=body)

    async def secret_link(self, request_id: str) -> dict[str, Any]:
        """A one-time link for the operator to type a pending secret into automailic."""
        return await self._json("POST", "/api/bridge/admin/secret-link", json_body={"request_id": request_id})

    # ------------------------------------------------------------------ whole-mailbox triage (mail:triage)

    async def triage_stats(self, **body: Any) -> dict[str, Any]:
        """Counts over the whole mailbox, grouped (``CatalogFilter`` keys plus group_by/order_by/limit)."""
        payload = {key: value for key, value in body.items() if value is not None}
        return await self._json("POST", "/api/bridge/triage/stats", json_body=payload, timeout=150.0)

    async def triage_select(self, **body: Any) -> dict[str, Any]:
        """Save the messages matching a filter as a named selection."""
        payload = {key: value for key, value in body.items() if value is not None}
        return await self._json("POST", "/api/bridge/triage/select", json_body=payload, timeout=150.0)

    async def triage_selection(self, selection_id: str, *, offset: int = 0, limit: int = 25) -> dict[str, Any]:
        return await self._json(
            "GET", f"/api/bridge/triage/selections/{quote(selection_id, safe='')}", params={"offset": offset, "limit": limit}
        )

    async def triage_batches(self, *, mailbox_id: str | None = None, limit: int = 10) -> dict[str, Any]:
        return await self._json("GET", "/api/bridge/triage/batches", params={"mailbox_id": mailbox_id, "limit": limit})

    async def triage_request_batch(self, selection_id: str, action: str, *, folder: str | None = None) -> dict[str, Any]:
        """REQUEST a batch: automailic shows the owner an approval card; nothing runs until approved."""
        body: dict[str, Any] = {"selection_id": selection_id, "action": action}
        if folder:
            body["folder"] = folder
        return await self._json("POST", "/api/bridge/triage/batch", json_body=body, timeout=60.0)

    async def triage_request_undo(self, batch_id: str) -> dict[str, Any]:
        return await self._json("POST", "/api/bridge/triage/undo", json_body={"batch_id": batch_id}, timeout=60.0)

    async def triage_combine(
        self, *, name: str, op: str, selection_ids: list[str], mailbox_id: str | None = None, preview: int = 5
    ) -> dict[str, Any]:
        body = {"name": name, "op": op, "selection_ids": selection_ids, "preview": preview, "mailbox_id": mailbox_id}
        return await self._json("POST", "/api/bridge/triage/combine", json_body=_drop_none(body))

    async def triage_folders(self, *, mailbox_id: str | None = None) -> dict[str, Any]:
        return await self._json("GET", "/api/bridge/triage/folders", params=_drop_none({"mailbox_id": mailbox_id}))

    async def triage_create_folder(self, name: str, *, mailbox_id: str | None = None) -> dict[str, Any]:
        """Create an empty folder (no approval: it moves no mail)."""
        body = _drop_none({"name": name, "mailbox_id": mailbox_id})
        return await self._json("POST", "/api/bridge/triage/folders", json_body=body, timeout=60.0)

    async def triage_plan(
        self, *, name: str, entries: list[dict[str, Any]], mailbox_id: str | None = None
    ) -> dict[str, Any]:
        body = {"name": name, "entries": entries, "mailbox_id": mailbox_id}
        return await self._json("POST", "/api/bridge/triage/plan", json_body=_drop_none(body), timeout=120.0)

    async def triage_plan_program(
        self, selection_id: str, *, steps: list[str] | None = None, name: str | None = None, mailbox_id: str | None = None
    ) -> dict[str, Any]:
        body = {"selection_id": selection_id, "steps": steps or [], "name": name, "mailbox_id": mailbox_id}
        return await self._json("POST", "/api/bridge/triage/plan-program", json_body=_drop_none(body), timeout=300.0)

    async def triage_plans(
        self, *, plan_id: str | None = None, mailbox_id: str | None = None, limit: int = 10
    ) -> dict[str, Any]:
        params = _drop_none({"plan_id": plan_id, "mailbox_id": mailbox_id, "limit": limit})
        return await self._json("GET", "/api/bridge/triage/plans", params=params)

    async def triage_request_apply(self, plan_id: str) -> dict[str, Any]:
        """REQUEST that a plan run: automailic shows the owner ONE card listing every step."""
        return await self._json("POST", "/api/bridge/triage/apply", json_body={"plan_id": plan_id}, timeout=60.0)


def _drop_none(values: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in values.items() if value is not None}


# ---------------------------------------------------------------------------------------------
# Device sign-in (``automailic remote login``): automailic/bridge/device_auth.py is the server side
# ---------------------------------------------------------------------------------------------


def check_remote_url(url: str) -> str:
    """Normalize a server URL for sign-in. Plain ``http`` is refused except on this machine: the
    token would otherwise cross the network in clear text."""
    raw = url.strip()
    if "://" not in raw:
        raw = f"https://{raw}"
    parsed = urlparse(raw)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise BridgeClientError(f"not a server URL: {url!r}", code="invalid_url")
    if parsed.scheme == "http" and parsed.hostname not in _LOOPBACK_HOSTS:
        raise BridgeClientError(
            f"refusing plain http for {parsed.hostname}: use https:// (the token must not cross the network unencrypted)",
            code="insecure_url",
        )
    if parsed.query or parsed.fragment or parsed.username:
        raise BridgeClientError("give just the server address, e.g. https://mail.example.com", code="invalid_url")
    return raw.rstrip("/")


def _device_error(response: httpx.Response) -> tuple[str, str]:
    try:
        body = response.json()
    except ValueError:
        return "http_error", (response.text.strip()[:300] or f"HTTP {response.status_code}")
    if isinstance(body, dict) and isinstance(body.get("error"), str):
        return body["error"], str(body.get("error_description") or body["error"])
    message, code = _error_message(response)
    return code or "http_error", message


async def device_login(
    url: str,
    *,
    client_name: str,
    client_kind: str = "cli",
    scopes: list[str] | None = None,
    ca_file: str | None = None,
    on_code: Any = None,
    max_wait_s: float | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    sleep: Any = None,
) -> dict[str, Any]:
    """Run a device sign-in against ``url`` and return the server's token response.

    ``on_code(user_code, verification_uri, expires_in)`` is called once with what to show the
    person. Polls at the server's interval (backing off on ``slow_down``) until approved, denied,
    expired or ``max_wait_s`` elapses; failures raise :class:`BridgeClientError`.
    """
    import asyncio  # noqa: PLC0415
    import time  # noqa: PLC0415

    sleeper = sleep or asyncio.sleep
    verify: bool | ssl.SSLContext = os.environ.get("AUTOMAILIC_INSECURE_TLS", "").strip() not in {"1", "true", "yes"}
    if verify and ca_file:
        verify = ssl.create_default_context(cafile=str(Path(ca_file).expanduser()))
    headers = {"Accept": "application/json", CLIENT_HEADER: client_header_value(client_kind or "cli")}
    async with httpx.AsyncClient(base_url=url, headers=headers, verify=verify, timeout=30.0, transport=transport) as http:
        try:
            started = await http.post(
                "/api/auth/device/start",
                json={"client_name": client_name, "client_kind": client_kind, "scopes": scopes},
            )
        except httpx.ConnectError as exc:
            raise BridgeClientError(f"Can't reach automailic at {url} ({exc})", code="unreachable") from exc
        except httpx.HTTPError as exc:
            raise BridgeClientError(f"HTTP error talking to automailic at {url}: {exc}", code="http_error") from exc
        if started.status_code == 404:
            raise BridgeClientError(
                f"{url} doesn't offer device sign-in (is it an automailic server, and up to date?)", code="unsupported"
            )
        if started.status_code >= 400:
            code, message = _device_error(started)
            raise BridgeClientError(message, status_code=started.status_code, code=code)
        grant = started.json()
        verification_uri = f"{url}/device"  # what *we* reached, not what a proxy thinks it is
        expires_in = int(grant.get("expires_in") or 600)
        if on_code is not None:
            on_code(grant["user_code"], verification_uri, expires_in)
        interval = max(1, int(grant.get("interval") or 5))
        deadline = time.monotonic() + min(expires_in, max_wait_s if max_wait_s is not None else expires_in)
        while True:
            if time.monotonic() >= deadline:
                raise BridgeClientError("nobody approved the request in time; run the command again", code="expired_token")
            await sleeper(interval)
            try:
                response = await http.post("/api/auth/device/token", json={"device_code": grant["device_code"]})
            except httpx.TimeoutException:
                continue
            except httpx.HTTPError as exc:
                raise BridgeClientError(f"HTTP error while waiting for approval: {exc}", code="http_error") from exc
            if response.status_code == 200:
                return response.json()
            if response.status_code == 429:
                interval += 5
                continue
            code, message = _device_error(response)
            if code == "authorization_pending":
                continue
            if code == "slow_down":
                interval += 5
                continue
            raise BridgeClientError(message, status_code=response.status_code, code=code)


async def self_revoke(config: BridgeClientConfig, *, transport: httpx.AsyncBaseTransport | None = None) -> dict[str, Any]:
    """Revoke the app behind ``config``'s token on its server (sign-out)."""
    async with BridgeClient(config, transport=transport) as client:
        return await client._json("POST", "/api/bridge/whoami/revoke")

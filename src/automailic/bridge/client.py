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
"""

from __future__ import annotations

import base64
import json
import os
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


@dataclass(slots=True)
class BridgeClientConfig:
    url: str
    token: str | None
    ca_file: str | None = None
    verify: bool = True
    token_source: str = "none"
    extra_headers: dict[str, str] = field(default_factory=dict)


def resolve_client_config(url: str | None = None, token: str | None = None) -> BridgeClientConfig:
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
        headers = {"Accept": "application/json", **config.extra_headers}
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

"""Interactive CLI for local Automailic bootstrap and frontend launch."""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import ssl
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path
from urllib.parse import urlencode, urlsplit, urlunsplit

import click
import typer
import uvicorn
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from automailic._legacy import LEGACY_NAME, prefer_existing
from automailic.agent_runtime import AgentExecutionStatus
from automailic.branding import DEFAULT_BRANDING
from automailic.api import ApiSettings, create_app
from automailic.logging_config import configure_logging, uvicorn_launch_log_config
from automailic.bootstrap import RuntimeServices, build_runtime_services, refresh_agent_runtime
from automailic.conversation_manager import WakeTrigger
from automailic.authz import stub_owner_roles
from automailic.domain import AutomationMode, ConversationRecord, ConversationState, Mailbox, Tenant, User
from automailic.events import AutomationStartRequestedPayload, ConversationCreatedPayload, EventSource, EventType, create_event, create_user_chat_event, generate_event_id

SYSTEM_MAILBOX_ID = "__system__"
from automailic.persistence import SQLitePersistenceDriver
from automailic.runtime_bootstrap import DEFAULT_AGENT_MODEL, DEFAULT_OPENAI_COMPATIBLE_BASE_URL
from automailic.server_lifecycle import (
    WorkspaceInUseError,
    WorkspaceLock,
    parent_pid_from_env,
    port_in_use,
    port_in_use_message,
    watch_parent,
)
from automailic.tls import LOOPBACK_BIND_HOSTS, ensure_managed_cert
from automailic.manifest import (
    ManifestConfigError,
    OutlookDeploymentScenario,
    OutlookManifestConfig,
    deployment_runbook,
    render_outlook_manifest,
    validate_manifest_xml,
)


# Mail watch settings (docs/mail-push.md): config.json keys whose env overrides and `serve`
# flags resolve flag > env > config.json (resolve_mail_watch_settings).
MAIL_WATCH_NOTIFICATION_URL_ENV = "AUTOMAILIC_MAIL_WATCH_NOTIFICATION_URL"
MAIL_WATCH_POLL_SECONDS_ENV = "AUTOMAILIC_MAIL_WATCH_POLL_SECONDS"
MIN_MAIL_WATCH_POLL_SECONDS = 10.0
GRAPH_WEBHOOK_PATH = "/api/mail/webhooks/graph"


def normalize_notification_url(value: str | None) -> str | None:
    """The push notification URL as Microsoft Graph needs it: absolute and https (a bare
    origin points at the Graph receiver, GRAPH_WEBHOOK_PATH). Blank means none; anything
    else raises ValueError."""
    if value is None or not value.strip():
        return None
    parts = urlsplit(value.strip())
    if parts.scheme.lower() != "https" or not parts.hostname:
        raise ValueError(
            "the mail-watch notification URL must be a public https:// URL "
            "(Microsoft Graph only delivers to HTTPS)"
        )
    if parts.path in ("", "/"):
        parts = parts._replace(path=GRAPH_WEBHOOK_PATH)
    return urlunsplit(parts)


class CliModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LocalCliConfig(CliModel):
    version: int = 1
    data_dir: str = Field(default_factory=lambda: str(default_data_dir()))
    sensitive_config_path: str = Field(default_factory=lambda: str(default_sensitive_config_path()))
    host: str = "127.0.0.1"
    port: int = 3000
    ssl_certfile: str | None = None
    ssl_keyfile: str | None = None
    # Which peers may set X-Forwarded-* headers (the trusted reverse proxy). Default
    # trusts only a same-host proxy — the common TLS-terminating sidecar. The old "*"
    # let any client spoof the forwarded proto/host (which feeds OAuth redirect origins
    # and the Secure-cookie decision); set this to your proxy's address, not "*".
    forwarded_allow_ips: str = "127.0.0.1"
    # A reverse proxy / cloud ingress in front of us terminates TLS and forwards plain HTTP
    # (Azure Container Apps, App Service, nginx/Caddy). The server then binds plaintext even
    # off-loopback, but ALWAYS enforces sessions + rate limits and marks cookies Secure,
    # whatever the bind address — a loopback bind behind a proxy is still a remote exposure.
    tls_terminated_by_proxy: bool = False
    # Mail watch (docs/mail-push.md). The public HTTPS URL Microsoft Graph pushes new-mail
    # notifications to (a bare origin gets /api/mail/webhooks/graph); unset = poll only.
    # Overridden by AUTOMAILIC_MAIL_WATCH_NOTIFICATION_URL and `serve --mail-watch-notification-url`.
    mail_watch_notification_url: str | None = None
    # Seconds between mail-watch polls (default 30, minimum 10). Overridden by
    # AUTOMAILIC_MAIL_WATCH_POLL_SECONDS and `serve --mail-watch-poll-seconds`.
    mail_watch_poll_seconds: float | None = Field(default=None, ge=MIN_MAIL_WATCH_POLL_SECONDS)
    agent_model: str | None = None
    agent_base_url: str | None = None
    tenant_id: str = "local"
    tenant_name: str = "Local Workspace"
    user_id: str = "local-user"
    user_email: str = ""

    @field_validator("mail_watch_notification_url")
    @classmethod
    def _valid_notification_url(cls, value: str | None) -> str | None:
        return normalize_notification_url(value)

    @property
    def tls_enabled(self) -> bool:
        return bool(self.ssl_certfile and self.ssl_keyfile)

    @property
    def scheme(self) -> str:
        return "https" if self.tls_enabled else "http"

    @property
    def data_path(self) -> Path:
        return Path(self.data_dir).expanduser()

    @property
    def db_path(self) -> Path:
        return prefer_existing(self.data_path / "automailic.db", self.data_path / f"{LEGACY_NAME}.db")

    @property
    def sensitive_config_file(self) -> Path:
        return Path(self.sensitive_config_path).expanduser()


class AgentRuntimeSensitiveConfig(CliModel):
    api_key: str | None = None


class TenantSensitiveConfig(CliModel):
    agent_runtime: AgentRuntimeSensitiveConfig = Field(default_factory=AgentRuntimeSensitiveConfig)


class LocalSensitiveConfig(CliModel):
    tenants: dict[str, TenantSensitiveConfig] = Field(default_factory=dict)


app = typer.Typer(
    add_completion=False,
    help=(
        "Configure and launch a local Automailic workspace from a pip-installed package. "
        "The workspace (config, database, secrets, sandbox mail) lives in ~/.automailic; set "
        "AUTOMAILIC_HOME to use another directory, e.g. a separate demo workspace."
    ),
)
rules_app = typer.Typer(help="Manage automation rules in the saved local runtime.")
app.add_typer(rules_app, name="rules")
skills_app = typer.Typer(help="Manage skills (Anthropic-style SKILL.md) in the saved local runtime.")
app.add_typer(skills_app, name="skills")
mcp_app = typer.Typer(help="Manage MCP servers in the saved local runtime.")
app.add_typer(mcp_app, name="mcp")
manifest_app = typer.Typer(help="Generate email-client add-in manifests and deployment directions.")
app.add_typer(manifest_app, name="manifest")
mailbox_app = typer.Typer(help="Connect the saved workspace to a mailbox (e.g. a local sandbox mailbox).")
app.add_typer(mailbox_app, name="mailbox")
mail_app = typer.Typer(
    help="Local sandbox mail for demos and tests: deliver, compose and list messages (no real account needed)."
)
app.add_typer(mail_app, name="mail")
migrate_app = typer.Typer(
    help=(
        "Move this workspace to another deployment (laptop → cloud and back): export a "
        "passphrase-encrypted bundle, import it on the other side. See docs/migration.md."
    )
)
app.add_typer(migrate_app, name="migrate")

AUTOMAILIC_HOME_ENV = "AUTOMAILIC_HOME"


def default_root_dir() -> Path:
    """The workspace home: config.json, sensitive-config.json and data/ live here.

    ``~/.automailic`` unless ``AUTOMAILIC_HOME`` names another directory — e.g.
    ``AUTOMAILIC_HOME=~/.automailic-demo`` keeps a demo/trial workspace (its own database,
    secrets and sandbox mail) fully separate from the real one.
    """
    override = os.environ.get(AUTOMAILIC_HOME_ENV, "").strip()
    if override:
        return Path(override).expanduser().absolute()
    return prefer_existing(Path.home() / ".automailic", Path.home() / f".{LEGACY_NAME}")


def default_data_dir() -> Path:
    return default_root_dir() / "data"


def default_sensitive_config_path() -> Path:
    return default_root_dir() / "sensitive-config.json"


def config_path() -> Path:
    return default_root_dir() / "config.json"


def slugify(value: str, *, fallback: str) -> str:
    normalized = "".join(character.lower() if character.isalnum() else "-" for character in value.strip())
    compacted = "-".join(part for part in normalized.split("-") if part)
    return compacted or fallback


# Default model inferred from the provider endpoint. Keep this list short and
# obvious; anything else falls through to an explicit prompt.
_MODEL_BY_BASE_URL_HOST = (
    ("openai.com", "gpt-5.4-mini"),
    ("anthropic.com", "claude-sonnet-5"),
)


def default_model_for_base_url(base_url: str) -> str | None:
    """Infer a sensible default model from the API base URL, or None if unknown."""
    needle = base_url.strip().lower()
    if not needle:
        return None
    for host, model in _MODEL_BY_BASE_URL_HOST:
        if host in needle:
            return model
    return None


def normalize_base_url(base_url: str) -> str:
    """Append the OpenAI-compatibility path segment known providers require.

    The agent runtime always talks the OpenAI chat-completions wire format
    (``ConfiguredPydanticAIModelRunner`` builds an ``OpenAIProvider``). Plain
    ``https://api.anthropic.com`` 404s because Anthropic's OpenAI-compatible
    shim only answers under ``/v1`` (confirmed live: a bare-host POST to
    ``/chat/completions`` returns 404, while ``/v1/chat/completions`` reaches
    the real handler — it then 401s on a bad key, which is the expected
    auth-class failure). Normalize known bare hosts to include ``/v1`` so the
    default flow doesn't hand back a URL that's guaranteed to 404.
    """
    stripped = base_url.strip()
    lowered = stripped.lower().rstrip("/")
    if lowered.endswith("anthropic.com") or lowered.endswith("openai.com"):
        return f"{stripped.rstrip('/')}/v1"
    return stripped


def managed_cert_paths(config: LocalCliConfig) -> tuple[Path, Path]:
    """Where automailic keeps the certificate it manages for this workspace."""
    tls_dir = config.data_path / "tls"
    cert = prefer_existing(tls_dir / "automailic-local-cert.pem", tls_dir / f"{LEGACY_NAME}-local-cert.pem")
    stem = cert.name.removesuffix("-cert.pem")
    return cert, tls_dir / f"{stem}-key.pem"


def uses_managed_cert(config: LocalCliConfig) -> bool:
    """False when the operator pointed automailic at their own certificate. The saved config
    records automailic's own paths too, so those still count as managed."""
    if not (config.ssl_certfile or config.ssl_keyfile):
        return True
    cert_path, key_path = managed_cert_paths(config)
    try:
        return (
            Path(str(config.ssl_certfile)).expanduser().resolve() == cert_path.resolve()
            and Path(str(config.ssl_keyfile)).expanduser().resolve() == key_path.resolve()
        )
    except OSError:
        return False


def ensure_https(config: LocalCliConfig) -> LocalCliConfig:
    """Guarantee the config serves HTTPS — automailic never starts on HTTP.

    If the operator supplied their own cert/key, respect it (``launch_server``
    validates the pair). Otherwise use the certificate automailic manages (``tls``): on a
    loopback bind one issued by the per-user local certificate authority, which browsers accept
    once that authority is trusted. Only a missing certificate is made here; replacing an older
    or expiring one is ``renew_managed_cert``'s job at server start, so no other entrypoint ever
    swaps the files under a running server.
    """
    if config.tls_terminated_by_proxy or not uses_managed_cert(config):
        return config
    cert_path, key_path = managed_cert_paths(config)
    if not (cert_path.is_file() and key_path.is_file()):
        ensure_managed_cert(cert_path, key_path, host=config.host)
    return config.model_copy(update={"ssl_certfile": str(cert_path), "ssl_keyfile": str(key_path)})


def renew_managed_cert(config: LocalCliConfig) -> None:
    """Server start: replace an older (plain self-signed) or expiring managed certificate."""
    if uses_managed_cert(config):
        cert_path, key_path = managed_cert_paths(config)
        ensure_managed_cert(cert_path, key_path, host=config.host)


def is_server_running(config: LocalCliConfig) -> bool:
    """Return True if a local Automailic server answers on /health."""
    url = f"{config.scheme}://{config.host}:{config.port}/health"
    # The local TLS cert is typically self-signed, so skip verification for
    # this loopback liveness probe.
    context = ssl._create_unverified_context() if config.tls_enabled else None
    try:
        with urllib.request.urlopen(url, timeout=1.0, context=context) as response:  # noqa: S310 - local loopback only
            return 200 <= response.status < 300
    except (urllib.error.URLError, OSError, ValueError):
        return False


def mask_secret(value: str) -> str:
    """Render a secret as a short, non-recoverable preview, e.g. ``sk-…wxyz``."""
    cleaned = value.strip()
    if len(cleaned) <= 8:
        return "…" + cleaned[-2:] if cleaned else "(empty)"
    return f"{cleaned[:3]}…{cleaned[-4:]}"


_REMOVED_CONFIG_KEYS = {"frontend"}


def load_config() -> LocalCliConfig | None:
    target = config_path()
    if not target.exists():
        return None
    try:
        raw = json.loads(target.read_text())
    except (json.JSONDecodeError, OSError) as exc:
        raise typer.BadParameter(f"invalid CLI config at {target}: {exc}") from exc
    if isinstance(raw, dict):
        for key in _REMOVED_CONFIG_KEYS:
            raw.pop(key, None)
    try:
        return LocalCliConfig.model_validate(raw)
    except ValidationError as exc:
        raise typer.BadParameter(f"invalid CLI config at {target}: {exc}") from exc


def save_config(config: LocalCliConfig) -> Path:
    target = config_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(config.model_dump(mode="json"), indent=2) + "\n")
    return target


def load_sensitive_config(config: LocalCliConfig) -> LocalSensitiveConfig | None:
    target = config.sensitive_config_file
    if not target.exists():
        return None
    try:
        return LocalSensitiveConfig.model_validate_json(target.read_text())
    except ValidationError as exc:  # pragma: no cover - exercised through CLI surface
        raise typer.BadParameter(f"invalid sensitive config at {target}: {exc}") from exc


def ensure_sensitive_config(config: LocalCliConfig) -> Path:
    target = config.sensitive_config_file
    existing = load_sensitive_config(config) or LocalSensitiveConfig()
    tenants = dict(existing.tenants)
    tenants.setdefault(config.tenant_id, TenantSensitiveConfig())
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(LocalSensitiveConfig(tenants=tenants).model_dump(mode="json"), indent=2) + "\n")
    return target


def configured_agent_api_key(config: LocalCliConfig) -> str | None:
    payload = load_sensitive_config(config)
    if payload is None:
        return None
    tenant_payload = payload.tenants.get(config.tenant_id)
    if tenant_payload is None or tenant_payload.agent_runtime.api_key is None:
        return None
    normalized = tenant_payload.agent_runtime.api_key.strip()
    return normalized or None


def scrub_agent_api_key(config: LocalCliConfig) -> None:
    """Drop the tenant's key from the sensitive config file once it is in the encrypted vault.

    The file is only a hand-off for scripted setups (and installs from before keys went straight
    to the vault); the vault is the store of record, so no plaintext copy is left behind.
    """
    payload = load_sensitive_config(config)
    if payload is None or config.tenant_id not in payload.tenants:
        return
    tenants = dict(payload.tenants)
    tenants[config.tenant_id] = TenantSensitiveConfig()
    target = config.sensitive_config_file
    target.write_text(json.dumps(LocalSensitiveConfig(tenants=tenants).model_dump(mode="json"), indent=2) + "\n")


def dump_json(data: object) -> None:
    typer.echo(json.dumps(data, indent=2, sort_keys=True, default=str))


def require_saved_runtime() -> tuple[LocalCliConfig, RuntimeServices]:
    config = load_config()
    if config is None:
        raise typer.BadParameter("no saved config found; run 'automailic quickstart' first")
    return config, ensure_local_runtime(config)


def load_json_object(
    *,
    payload: str | None,
    file_path: Path | None,
    label: str,
    required: bool = True,
) -> dict[str, object] | None:
    if payload is None and file_path is None:
        if required:
            raise typer.BadParameter(f"either --{label}-json or --{label}-file is required")
        return None
    if payload is not None and file_path is not None:
        raise typer.BadParameter(f"use either --{label}-json or --{label}-file, not both")
    try:
        raw = payload if payload is not None else file_path.read_text()
    except OSError as exc:  # pragma: no cover - terminal surface
        raise typer.BadParameter(f"unable to read {label} file: {exc}") from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise typer.BadParameter(f"invalid JSON for {label}: {exc}") from exc
    if not isinstance(data, dict):
        raise typer.BadParameter(f"{label} must be a JSON object")
    return data


def build_page_url(config: LocalCliConfig, *, page: str = "workspace") -> str:
    route_by_page = {
        "workspace": "/ui",
    }
    route = route_by_page.get(page)
    if route is None:
        raise typer.BadParameter(f"unsupported page {page!r}")
    query = urlencode({"tenantId": config.tenant_id})
    return f"{config.scheme}://{config.host}:{config.port}{route}?{query}"


def ensure_local_runtime(config: LocalCliConfig) -> RuntimeServices:
    config.data_path.mkdir(parents=True, exist_ok=True)
    persistence = SQLitePersistenceDriver(config.db_path)
    persistence.upsert_tenant(
        Tenant(
            id=config.tenant_id,
            name=config.tenant_name,
            settings={"deployment_mode": "local"},
        )
    )
    persistence.upsert_user(
        User(
            id=config.user_id,
            tenant_id=config.tenant_id,
            email=config.user_email,
            # The primary/owner operator is the org config superuser (org_admin): it may
            # approve admin-mode entry AND write every config scope. Multi-operator
            # deployments scope this down (see authz.stub_owner_roles — the single seam).
            roles=stub_owner_roles(),
        )
    )
    persistence.upsert_mailbox(
        Mailbox(
            id=SYSTEM_MAILBOX_ID,
            tenant_id=config.tenant_id,
            user_id=config.user_id,
            provider="system",
            address="system@automailic.local",
            settings={"system_mailbox": True},
        )
    )
    if persistence.get_config(config.tenant_id, "automation.default_mode") is None:
        persistence.set_config(config.tenant_id, "automation.default_mode", "manual")
    runtime = build_runtime_services(persistence)
    asyncio.run(
        runtime.setup_service.ensure_agent_runtime_bootstrap(
            config.tenant_id,
            actor="cli.runtime-bootstrap",
            source_kind="system",
            model=config.agent_model or DEFAULT_AGENT_MODEL,
            base_url=config.agent_base_url or DEFAULT_OPENAI_COMPATIBLE_BASE_URL,
        )
    )
    api_key = configured_agent_api_key(config)
    if api_key is not None:
        asyncio.run(
            runtime.setup_service.provide_agent_runtime_secret(
                config.tenant_id,
                api_key,
                actor="cli.sensitive-config",
                source_kind="system",
            )
        )
        scrub_agent_api_key(config)
    asyncio.run(refresh_agent_runtime(runtime))
    return runtime


async def _apply_provider_config_async(runtime: RuntimeServices, config: LocalCliConfig) -> None:
    """Push updated provider config (base URL/model/key) into an already-open runtime.

    Used by the terminal chat re-prompt path instead of closing and
    reopening the SQLite connection: ``SQLitePersistenceDriver`` re-runs its
    schema-creation script on every ``__init__`` via ``executescript``, which
    issues its own implicit transaction and conflicts with a second
    open against the same on-disk file shortly after a close (observed as
    ``sqlite3.OperationalError: cannot commit - no transaction is active``).
    Reusing the existing connection sidesteps that without touching
    persistence/sqlite.py, which is out of scope for this workstream.
    """
    await runtime.setup_service.ensure_agent_runtime_bootstrap(
        config.tenant_id,
        actor="cli.runtime-bootstrap",
        source_kind="system",
        model=config.agent_model or DEFAULT_AGENT_MODEL,
        base_url=config.agent_base_url or DEFAULT_OPENAI_COMPATIBLE_BASE_URL,
    )
    api_key = configured_agent_api_key(config)
    if api_key is not None:
        await runtime.setup_service.provide_agent_runtime_secret(
            config.tenant_id,
            api_key,
            actor="cli.sensitive-config",
            source_kind="system",
        )
        scrub_agent_api_key(config)
    await refresh_agent_runtime(runtime)


def close_runtime(runtime: RuntimeServices) -> None:
    asyncio.run(runtime.driver_manager.close())
    close = getattr(runtime.persistence, "close", None)
    if callable(close):
        result = close()
        if inspect.isawaitable(result):
            asyncio.run(result)


def local_urls(config: LocalCliConfig) -> dict[str, str]:
    return {
        "workspace": build_page_url(config, page="workspace"),
    }


def open_page(config: LocalCliConfig, page: str) -> str:
    url = build_page_url(config, page=page)
    webbrowser.open(url, new=2)
    return url


def resolve_config(
    existing: LocalCliConfig | None,
    *,
    data_dir: str | None = None,
    sensitive_config_path: str | None = None,
    host: str | None = None,
    port: int | None = None,
    ssl_certfile: str | None = None,
    ssl_keyfile: str | None = None,
    agent_model: str | None = None,
    agent_base_url: str | None = None,
    tenant_id: str | None = None,
    tenant_name: str | None = None,
    user_id: str | None = None,
    user_email: str | None = None,
) -> LocalCliConfig:
    """Merge CLI flags over saved/default config. Never prompts."""
    base = existing or LocalCliConfig()
    resolved_tenant_name = tenant_name or base.tenant_name
    resolved_user_email = user_email if user_email is not None else base.user_email
    return LocalCliConfig(
        data_dir=data_dir or base.data_dir,
        sensitive_config_path=sensitive_config_path or base.sensitive_config_path,
        host=host or base.host,
        port=port or base.port,
        ssl_certfile=ssl_certfile if ssl_certfile is not None else base.ssl_certfile,
        ssl_keyfile=ssl_keyfile if ssl_keyfile is not None else base.ssl_keyfile,
        agent_model=agent_model if agent_model is not None else base.agent_model,
        agent_base_url=agent_base_url if agent_base_url is not None else base.agent_base_url,
        tenant_id=tenant_id or base.tenant_id or slugify(resolved_tenant_name, fallback="local"),
        tenant_name=resolved_tenant_name,
        user_id=user_id or base.user_id or "local-user",
        user_email=resolved_user_email,
        # No flags for these here: carried over so re-saving the config never drops them.
        mail_watch_notification_url=base.mail_watch_notification_url,
        mail_watch_poll_seconds=base.mail_watch_poll_seconds,
    )


def resolve_mail_watch_settings(
    config: LocalCliConfig,
    *,
    notification_url: str | None = None,
    poll_seconds: float | None = None,
) -> dict[str, object]:
    """The mail watch's ApiSettings (docs/mail-push.md): a `serve` flag beats the env
    override, which beats config.json. An empty notification URL turns push off. A bad
    value is a startup error (typer.BadParameter), never a silently ignored setting."""
    env_url = os.environ.get(MAIL_WATCH_NOTIFICATION_URL_ENV, "").strip()
    raw_url = notification_url if notification_url is not None else (env_url or config.mail_watch_notification_url)
    try:
        url = normalize_notification_url(raw_url)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc
    seconds = poll_seconds
    if seconds is None:
        env_seconds = os.environ.get(MAIL_WATCH_POLL_SECONDS_ENV, "").strip()
        if env_seconds:
            try:
                seconds = float(env_seconds)
            except ValueError as exc:
                raise typer.BadParameter(f"{MAIL_WATCH_POLL_SECONDS_ENV} must be a number of seconds") from exc
        else:
            seconds = config.mail_watch_poll_seconds
    if seconds is not None and not (MIN_MAIL_WATCH_POLL_SECONDS <= seconds < float("inf")):
        raise typer.BadParameter(
            f"the mail-watch poll interval must be at least {MIN_MAIL_WATCH_POLL_SECONDS:g} seconds"
        )
    return {"mail_watch_notification_url": url, "mail_watch_poll_seconds": seconds}


def request_agent_key_in_browser(config: LocalCliConfig, runtime: RuntimeServices, *, timeout: float = 900.0) -> bool:
    """Collect the model API key in the browser, never in the terminal.

    Mints a one-time secret-entry link for the pending agent-key request (the page the admin
    console uses, ``bridge/secret_links.py``), opens it, and waits for the value to arrive.
    The key goes from the browser to the encrypted vault; this process never sees it.
    Returns whether the key is now configured.
    """
    from urllib.parse import quote

    from automailic.bridge.secret_links import create_link
    from automailic.persistence.base import ensure_async_persistence

    setup = runtime.setup_service
    summary = asyncio.run(setup.get_agent_runtime_bootstrap_summary(config.tenant_id))
    if summary.secret_configured:
        return True
    if not is_server_running(config):
        typer.echo("The API key is entered in your browser, and automailic isn't running yet.")
        typer.echo("Start it with 'automailic', then run this command again.")
        return False
    pending = asyncio.run(setup.list_secure_input_requests(config.tenant_id))
    target = next((item for item in pending if item.target_config_key == summary.secret_ref), None)
    if target is None:
        return False
    nonce, _expires = asyncio.run(
        create_link(
            ensure_async_persistence(runtime.persistence),
            config.tenant_id,
            request_id=target.id,
            bundle_key=target.bundle_key,
            created_for=config.user_id,
            app_id=None,
        )
    )
    url = f"{config.scheme}://{config.host}:{config.port}/secret-entry/{quote(config.tenant_id, safe='')}/{nonce}"
    typer.echo("Enter your API key in the browser window that just opened (this link works once, for 15 minutes):")
    typer.echo(f"  {url}")
    webbrowser.open(url)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        time.sleep(1.0)
        if asyncio.run(setup.get_agent_runtime_bootstrap_summary(config.tenant_id)).secret_configured:
            typer.echo("Key saved.")
            return True
    typer.echo("Timed out waiting for the key.")
    return False


def prompt_provider_config(config: LocalCliConfig, *, reason: str | None = None) -> LocalCliConfig:
    """Terminal-only provider setup: collect the endpoint and infer the model. The key is not asked for here.

    This is the ONLY place in the CLI that may prompt for the LLM API base
    URL (`automailic chat`, US-UMT-14). The API key is never typed into the terminal: it is
    entered in the browser (`request_agent_key_in_browser`), the same one-time secret page the
    web UI and the admin console use.
    """
    if reason:
        typer.echo(reason)
    typer.echo("Let's connect a model provider (you can also do this later in the web UI).")
    base_url = typer.prompt(
        "Model API base URL",
        default=config.agent_base_url or DEFAULT_OPENAI_COMPATIBLE_BASE_URL,
    ).strip()
    base_url = normalize_base_url(base_url)

    model = config.agent_model or default_model_for_base_url(base_url)
    if model:
        typer.echo(f"Using model '{model}' for {base_url}.")
    else:
        model = typer.prompt("Model").strip()

    updated = config.model_copy(update={"agent_base_url": base_url, "agent_model": model})
    save_config(updated)
    ensure_sensitive_config(updated)

    return updated


# How long `serve` waits for open requests (event streams included) after SIGTERM.
GRACEFUL_SHUTDOWN_SECONDS = 5


# --- Server settings from the environment (containers / cloud) --------------------------
#
# A container has no interactive setup step, so `serve` also reads its listen/TLS/owner
# settings from the environment (precedence: serve flag > env > config.json). These are
# applied in memory on every start, never written back to config.json, so the platform's
# environment stays the single source of truth for a deployment.
SERVER_HOST_ENV = "AUTOMAILIC_HOST"
SERVER_PORT_ENV = "AUTOMAILIC_PORT"
SSL_CERTFILE_ENV = "AUTOMAILIC_SSL_CERTFILE"
SSL_KEYFILE_ENV = "AUTOMAILIC_SSL_KEYFILE"
FORWARDED_ALLOW_IPS_ENV = "AUTOMAILIC_FORWARDED_ALLOW_IPS"
TLS_TERMINATED_BY_PROXY_ENV = "AUTOMAILIC_TLS_TERMINATED_BY_PROXY"
OWNER_EMAIL_ENV = "AUTOMAILIC_OWNER_EMAIL"
AGENT_BASE_URL_ENV = "AUTOMAILIC_AGENT_BASE_URL"
AGENT_MODEL_ENV = "AUTOMAILIC_AGENT_MODEL"
ENTRA_CLIENT_ID_ENV = "AUTOMAILIC_ENTRA_CLIENT_ID"
ENTRA_TENANT_ID_ENV = "AUTOMAILIC_ENTRA_TENANT_ID"
GOOGLE_CLIENT_ID_ENV = "AUTOMAILIC_GOOGLE_CLIENT_ID"
GOOGLE_CLIENT_SECRET_ENV = "AUTOMAILIC_GOOGLE_CLIENT_SECRET"
ENTRA_CLIENT_SECRET_ENV = "AUTOMAILIC_ENTRA_CLIENT_SECRET"
_MULTI_TENANT_ENTRA_AUTHORITIES = frozenset({"common", "organizations", "consumers"})


def _env_flag(name: str) -> bool | None:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return None
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    raise typer.BadParameter(f"{name} must be true/false, got {raw!r}")


def apply_server_env_overrides(config: LocalCliConfig) -> LocalCliConfig:
    """Overlay AUTOMAILIC_* server settings from the environment onto the saved config."""
    updates: dict[str, object] = {}
    for env_name, field_name in (
        (SERVER_HOST_ENV, "host"),
        (SSL_CERTFILE_ENV, "ssl_certfile"),
        (SSL_KEYFILE_ENV, "ssl_keyfile"),
        (FORWARDED_ALLOW_IPS_ENV, "forwarded_allow_ips"),
        (OWNER_EMAIL_ENV, "user_email"),
        (AGENT_BASE_URL_ENV, "agent_base_url"),
        (AGENT_MODEL_ENV, "agent_model"),
    ):
        value = os.environ.get(env_name, "").strip()
        if value:
            updates[field_name] = value
    port = os.environ.get(SERVER_PORT_ENV, "").strip()
    if port:
        try:
            updates["port"] = int(port)
        except ValueError as exc:
            raise typer.BadParameter(f"{SERVER_PORT_ENV} must be an integer, got {port!r}") from exc
    proxy = _env_flag(TLS_TERMINATED_BY_PROXY_ENV)
    if proxy is not None:
        updates["tls_terminated_by_proxy"] = proxy
    return config.model_copy(update=updates) if updates else config


def entra_sign_in_from_env() -> tuple[str | None, str | None]:
    """The Entra app registration operators sign in with (AUTOMAILIC_ENTRA_*), validated.

    Sign-in is pinned to ONE directory: a multi-tenant authority (common/organizations)
    would let a user of any Entra tenant claim any email address via their profile."""
    client_id = os.environ.get(ENTRA_CLIENT_ID_ENV, "").strip() or None
    tenant_id = os.environ.get(ENTRA_TENANT_ID_ENV, "").strip() or None
    if client_id is None and tenant_id is None:
        return None, None
    if client_id is None or tenant_id is None:
        raise typer.BadParameter(f"set both {ENTRA_CLIENT_ID_ENV} and {ENTRA_TENANT_ID_ENV} (or neither)")
    if tenant_id.lower() in _MULTI_TENANT_ENTRA_AUTHORITIES:
        raise typer.BadParameter(
            f"{ENTRA_TENANT_ID_ENV} must be your directory (tenant) ID, not {tenant_id!r}: "
            "sign-in is pinned to one Entra tenant"
        )
    return client_id, tenant_id


def google_sign_in_from_env() -> str | None:
    """The Google OAuth client ID operators sign in with (AUTOMAILIC_GOOGLE_CLIENT_ID).

    Only the client ID: the browser gets an ID token straight from Google, so the server
    never needs (or holds) the client secret for sign-in."""
    client_id = os.environ.get(GOOGLE_CLIENT_ID_ENV, "").strip() or None
    if client_id is not None and not client_id.endswith(".apps.googleusercontent.com"):
        raise typer.BadParameter(
            f"{GOOGLE_CLIENT_ID_ENV} must be a Google OAuth client ID (…apps.googleusercontent.com), got {client_id!r}"
        )
    return client_id


def mailbox_client_secrets_from_env() -> dict[str, str | None]:
    """The sign-in clients' secrets, which let people connect a mailbox by signing in to it."""
    secrets_by_field: dict[str, str | None] = {}
    for secret_env, id_env, field in (
        (GOOGLE_CLIENT_SECRET_ENV, GOOGLE_CLIENT_ID_ENV, "google_client_secret"),
        (ENTRA_CLIENT_SECRET_ENV, ENTRA_CLIENT_ID_ENV, "entra_client_secret"),
    ):
        value = os.environ.get(secret_env, "").strip() or None
        if value and not os.environ.get(id_env, "").strip():
            raise typer.BadParameter(f"{secret_env} needs {id_env} as well")
        secrets_by_field[field] = value
    return secrets_by_field


def launch_server(
    config: LocalCliConfig,
    *,
    open_browser: bool,
    log_level: str,
    page: str = "workspace",
    mail_watch_notification_url: str | None = None,
    mail_watch_poll_seconds: float | None = None,
) -> None:
    configure_logging()
    if bool(config.ssl_certfile) != bool(config.ssl_keyfile):
        raise typer.BadParameter("--ssl-certfile and --ssl-keyfile must be supplied together to serve over HTTPS.")
    # Mail watch push URL + poll cadence (docs/mail-push.md): resolved before anything starts.
    mail_watch = resolve_mail_watch_settings(
        config, notification_url=mail_watch_notification_url, poll_seconds=mail_watch_poll_seconds
    )
    # Automailic always serves HTTPS: with no operator certificate it serves the one it manages
    # (issued by the per-user local certificate authority on a loopback bind), renewed here.
    proxy_tls = config.tls_terminated_by_proxy
    if proxy_tls:
        if not uses_managed_cert(config):
            raise typer.BadParameter(
                "TLS is terminated by your proxy, so this server serves plain HTTP: drop "
                "--ssl-certfile/--ssl-keyfile, or turn off --tls-terminated-by-proxy to serve TLS here."
            )
        # Any automailic-managed certificate recorded in config.json is simply not used.
        config = config.model_copy(update={"ssl_certfile": None, "ssl_keyfile": None})
    entra_client_id, entra_tenant_id = entra_sign_in_from_env()
    google_client_id = google_sign_in_from_env()
    mailbox_client_secrets = mailbox_client_secrets_from_env()
    managed_tls = not proxy_tls and uses_managed_cert(config) and config.host in LOOPBACK_BIND_HOSTS
    if managed_tls:
        renew_managed_cert(config)
    config = ensure_https(config)
    for label, path_str in (("--ssl-certfile", config.ssl_certfile), ("--ssl-keyfile", config.ssl_keyfile)):
        if path_str and not Path(path_str).expanduser().is_file():
            raise typer.BadParameter(f"{label} not found: {path_str}")
    # T14.B2 — HTTPS enforcement: refuse plaintext HTTP on a non-loopback bind.
    # ensure_https (above) always provisions TLS, but this guard is an explicit
    # safety net so the server can never start unencrypted when reachable by
    # more than one person, regardless of how launch_server is invoked.
    # "" is NOT loopback: uvicorn/asyncio bind an empty host to every interface.
    _loopback_hosts = {"127.0.0.1", "localhost", "::1"}
    is_remote = config.host not in _loopback_hosts
    if is_remote and not config.tls_enabled and not proxy_tls:
        raise typer.BadParameter(
            "Automailic refuses to bind plaintext HTTP on a non-loopback interface. "
            "Supply --ssl-certfile and --ssl-keyfile, or bind to a loopback address "
            "(127.0.0.1 / localhost) for local development."
        )
    launch_url = build_page_url(config, page=page)
    # One server per workspace: a second `serve` (or the desktop app starting one while the CLI
    # already serves) stops here instead of racing the first for the same SQLite database.
    workspace_lock = WorkspaceLock(config.data_path, url=launch_url)
    try:
        workspace_lock.acquire()
    except WorkspaceInUseError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    try:
        _serve_locked(
            config,
            launch_url=launch_url,
            open_browser=open_browser,
            log_level=log_level,
            mail_watch=mail_watch,
            proxy_tls=proxy_tls,
            managed_tls=managed_tls,
            is_remote=is_remote,
            entra_client_id=entra_client_id,
            entra_tenant_id=entra_tenant_id,
            google_client_id=google_client_id,
            mailbox_client_secrets=mailbox_client_secrets,
        )
    finally:
        workspace_lock.release()


def _serve_locked(
    config: LocalCliConfig,
    *,
    launch_url: str,
    open_browser: bool,
    log_level: str,
    mail_watch: dict[str, object],
    proxy_tls: bool,
    managed_tls: bool,
    is_remote: bool,
    entra_client_id: str | None,
    entra_tenant_id: str | None,
    google_client_id: str | None = None,
    mailbox_client_secrets: dict[str, str | None] | None = None,
) -> None:
    """The rest of launch_server, run while this process holds the workspace lock."""
    runtime = ensure_local_runtime(config)
    # Any non-loopback bind is a remote exposure: require a session token on every
    # /api/* call instead of trusting the host. Loopback keeps the single-operator
    # "trust the host" posture (no session needed) so `automailic serve` stays frictionless.
    # Behind a TLS-terminating proxy the bind address says nothing about who can reach us
    # (a 127.0.0.1 bind behind nginx is internet-facing), so the proxy mode always enforces.
    require_session = is_remote or proxy_tls
    app_instance = create_app(
        runtime,
        ApiSettings(
            local_mode=True,
            docs_enabled=True,
            require_session=require_session,
            # Answer to the configured host name too (it is a loopback name here, or the
            # Host check is off because sessions are enforced).
            allowed_hosts=[config.host] if config.host else [],
            # The certificate automailic manages, so the UI can offer "Trust automailic on this
            # computer" (None: the operator's own certificate, or a non-loopback bind).
            managed_tls_cert=config.ssl_certfile if managed_tls else None,
            # The local server is the deployment: without the watcher no mail is ever
            # ingested, so search/RAG only ever saw messages the user happened to open.
            mail_watch_enabled=os.environ.get("AUTOMAILIC_MAIL_WATCH", "1") != "0",
            # The browser reached us over HTTPS at the proxy, whatever scheme the hop used.
            force_secure_cookies=proxy_tls,
            entra_sign_in_client_id=entra_client_id,
            entra_sign_in_tenant_id=entra_tenant_id,
            google_sign_in_client_id=google_client_id,
            **(mailbox_client_secrets or {}),
            **mail_watch,
        ),
    )
    if mail_watch["mail_watch_notification_url"]:
        typer.echo(f"Mail push: Microsoft Graph notifications go to {mail_watch['mail_watch_notification_url']}")
    if proxy_tls and is_remote and config.forwarded_allow_ips.strip() == "127.0.0.1":
        typer.echo(
            "WARNING: --tls-terminated-by-proxy on a non-loopback bind, but --forwarded-allow-ips is "
            "still 127.0.0.1, so your proxy's X-Forwarded-Proto/Host are ignored (OAuth redirect URLs "
            "will say http://). Set it to the proxy's address or subnet.",
            err=True,
        )
    if is_remote and config.forwarded_allow_ips.strip() == "*":
        typer.echo(
            "WARNING: serving on a non-loopback interface with --forwarded-allow-ips=* — "
            "any client can spoof X-Forwarded-* (OAuth origin, Secure-cookie). Pin this to "
            "your reverse proxy's address.",
            err=True,
        )
    # Started by the desktop app: stop gracefully if the app goes away (crash, force quit),
    # so the server isn't left running with nothing to show or stop it.
    parent_pid = parent_pid_from_env()
    if parent_pid is not None:
        watch_parent(parent_pid)
    try:
        if open_browser:
            threading.Timer(0.75, lambda: webbrowser.open(launch_url, new=2)).start()
        typer.echo(f"Automailic running at {launch_url}")
        typer.echo("Press Ctrl+C to stop.")
        _run_uvicorn(
            config,
            app_instance,
            log_level=log_level,
            ssl_certfile=str(Path(config.ssl_certfile).expanduser()) if config.ssl_certfile else None,
            ssl_keyfile=str(Path(config.ssl_keyfile).expanduser()) if config.ssl_keyfile else None,
            # Honor X-Forwarded-Proto/Host so the OAuth redirect URI resolves to the
            # real https origin when TLS is terminated by a reverse proxy — but only from
            # the trusted proxy, not any peer (the old "*" was spoofable).
            proxy_headers=True,
            forwarded_allow_ips=config.forwarded_allow_ips,
            # Event streams (/api/alerts/stream and the conversation streams) never end on
            # their own, so without a cap uvicorn waits on them until the orchestrator's
            # SIGKILL (30 s in Docker and Kubernetes). Cancel them after a short grace.
            timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_SECONDS,
            log_config=uvicorn_launch_log_config(log_level),  # scrubbed JSON in hosted cells
        )
    finally:
        close_runtime(runtime)


def _run_uvicorn(config: LocalCliConfig, app_instance: object, **options: object) -> None:
    """uvicorn.run on the configured host and port, explaining a port that's already taken."""
    try:
        uvicorn.run(app_instance, host=config.host, port=config.port, **options)
    except SystemExit as exc:
        # uvicorn logs the bare OSError and exits 1 when it can't bind.
        if exc.code not in (0, None) and port_in_use(config.host, config.port):
            typer.echo(port_in_use_message(config.host, config.port), err=True)
        raise


# --- Terminal chat client (US-UMT-14) ---------------------------------------
#
# `automailic chat` is the ONLY CLI path that may prompt for the LLM API base
# URL / key: once at startup when the runtime is unconfigured, and again if a
# model call fails with an auth/URL-class error (bad base URL, expired/
# invalid key). It talks to the same agent_runtime/conversation_manager
# plumbing used by the web API (api/app.py's `/chat` route), just invoked
# in-process instead of over HTTP, so no server needs to be running.

_AUTH_OR_URL_ERROR_MARKERS = (
    "status_code: 400",
    "status_code: 401",
    "status_code: 403",
    "status_code: 404",
    "unauthorized",
    "invalid api key",
    "invalid_api_key",
    "authentication_error",
    "incorrect api key",
    "not found",
    "connection error",
    "name or service not known",
    "nodename nor servname",
    "failed to establish a new connection",
)


def is_auth_or_url_error(message: str) -> bool:
    """Classify a model-call failure as auth/URL-class (bad key or bad base URL).

    Matches the live failure shape this workstream was asked to verify:
    pydantic-ai's ``ModelHTTPError`` renders as
    ``"status_code: 404, model_name: claude-sonnet-4-6, body: ..."`` and
    connection-style failures (unreachable/misspelled base URL) surface as
    ``ModelAPIError`` with a "Connection error." message. Anything else
    (tool errors, validation errors, etc.) is treated as a regular failure
    that should NOT trigger a re-prompt.
    """
    lowered = message.lower()
    return any(marker in lowered for marker in _AUTH_OR_URL_ERROR_MARKERS)


CHAT_MAILBOX_ID = SYSTEM_MAILBOX_ID


async def _create_chat_conversation(runtime: RuntimeServices, config: LocalCliConfig) -> str:
    """Create a fresh system-mailbox (non-mail) conversation for the terminal chat session."""
    conversation_id = generate_event_id()
    message_id = generate_event_id()
    conversation = ConversationRecord(
        id=conversation_id,
        tenant_id=config.tenant_id,
        mailbox_id=CHAT_MAILBOX_ID,
        state=ConversationState.ACTIVE,
        automation_mode=AutomationMode.ASSISTED,
        root_message_id=message_id,
        subject="Terminal chat",
        participants=[],
        metadata={"conversation_type": "general"},
    )
    await runtime.persistence.upsert_conversation(conversation)
    creation_event = create_event(
        conversation.id,
        EventType.CONVERSATION_CREATED,
        EventSource(kind="system", identity="cli.chat"),
        ConversationCreatedPayload(
            conversation_type="general",
            initial_message_id=message_id,
            mailbox_id=conversation.mailbox_id,
            automation_mode=conversation.automation_mode,
        ),
    )
    await runtime.conversation_manager.append_event(
        config.tenant_id, conversation.id, creation_event, dispatch_wake=False
    )
    return conversation_id


async def _send_chat_turn(
    runtime: RuntimeServices, config: LocalCliConfig, conversation_id: str, text: str
) -> tuple[str | None, str | None]:
    """Append the user's message and run the agent. Returns (reply_text, error_message)."""
    if runtime.agent_runtime is None:
        return None, "Agent runtime is not configured (no model/base URL/key)."

    trigger_event = await runtime.conversation_manager.append_event(
        config.tenant_id,
        conversation_id,
        create_user_chat_event(conversation_id, config.user_id, text),
        dispatch_wake=False,
    )
    execution = await runtime.agent_runtime.handle_trigger(
        config.tenant_id, conversation_id, WakeTrigger.USER_CHAT, trigger_event
    )
    if execution.status == AgentExecutionStatus.FAILED:
        failures = await runtime.conversation_manager.get_events(
            config.tenant_id, conversation_id, type_filter=[EventType.AGENT_RUN_FAILED]
        )
        error_message = failures[-1].payload.error_message if failures else "Agent run failed."
        return None, error_message
    return execution.final_text, None


async def _greet_turn(
    runtime: RuntimeServices, config: LocalCliConfig, conversation_id: str
) -> tuple[str | None, str | None]:
    """Let the agent take the first turn (greeting/onboarding) with no user message."""
    if runtime.agent_runtime is None:
        return None, None
    trigger_event = await runtime.conversation_manager.append_event(
        config.tenant_id,
        conversation_id,
        create_event(
            conversation_id,
            EventType.AUTOMATION_START_REQUESTED,
            EventSource(kind="user", identity=config.user_id),
            AutomationStartRequestedPayload(
                requested_by=config.user_id, trigger="button", reason="Start a new conversation"
            ),
        ),
        dispatch_wake=False,
    )
    execution = await runtime.agent_runtime.handle_trigger(
        config.tenant_id, conversation_id, WakeTrigger.BUTTON, trigger_event
    )
    if execution.status == AgentExecutionStatus.FAILED:
        failures = await runtime.conversation_manager.get_events(
            config.tenant_id, conversation_id, type_filter=[EventType.AGENT_RUN_FAILED]
        )
        error_message = failures[-1].payload.error_message if failures else "Agent run failed."
        return None, error_message
    return execution.final_text, None


def run_terminal_chat(config: LocalCliConfig) -> None:
    """Run the line-based terminal chat REPL against the agent runtime (US-UMT-14)."""
    configure_logging()
    if config.agent_base_url is None:
        config = prompt_provider_config(config, reason="No model provider is configured yet.")

    typer.echo("Automailic terminal chat. Type 'exit' or 'quit' to leave, Ctrl+C to interrupt.")
    runtime = ensure_local_runtime(config)
    try:
        if not request_agent_key_in_browser(config, runtime):
            return
        asyncio.run(refresh_agent_runtime(runtime))
        conversation_id = asyncio.run(_create_chat_conversation(runtime, config))
        # Agent takes the first turn: greet + guide configuration, no "hello" needed.
        greeting, greet_error = asyncio.run(_greet_turn(runtime, config, conversation_id))
        if greet_error is not None and is_auth_or_url_error(greet_error):
            config = prompt_provider_config(
                config,
                reason="That looks like a provider/auth problem — let's re-check the connection.",
            )
            asyncio.run(_apply_provider_config_async(runtime, config))
            greeting, greet_error = asyncio.run(_greet_turn(runtime, config, conversation_id))
        if greeting:
            _print_agent_reply(greeting)
        elif greet_error is not None:
            typer.echo(f"[error] {greet_error}")
        while True:
            try:
                text = typer.prompt("you", prompt_suffix="> ").strip()
            except (EOFError, click.exceptions.Abort):
                break
            if not text:
                continue
            if text.lower() in {"exit", "quit"}:
                break

            reply, error_message = asyncio.run(_send_chat_turn(runtime, config, conversation_id, text))
            if error_message is not None:
                typer.echo(f"[error] {error_message}")
                if is_auth_or_url_error(error_message):
                    config = prompt_provider_config(
                        config,
                        reason="That looks like a provider/auth problem — let's re-check the connection.",
                    )
                    asyncio.run(_apply_provider_config_async(runtime, config))
                continue
            _print_agent_reply(reply)
    finally:
        close_runtime(runtime)


def _print_agent_reply(reply: str | None) -> None:
    """Render the agent's reply as Markdown in the terminal."""
    text = reply or "(no response)"
    try:
        from rich.console import Console
        from rich.markdown import Markdown

        console = Console()
        console.print("[bold]agent[/bold]>")
        console.print(Markdown(text))
    except Exception:  # pragma: no cover - rich should always be present
        typer.echo(f"agent> {text}")


def configure_local_workspace(
    *,
    configure_only: bool = False,
    no_browser: bool = False,
    data_dir: str | None = None,
    sensitive_config_path: str | None = None,
    host: str | None = None,
    port: int | None = None,
    ssl_certfile: str | None = None,
    ssl_keyfile: str | None = None,
    agent_model: str | None = None,
    agent_base_url: str | None = None,
    tenant_id: str | None = None,
    tenant_name: str | None = None,
    user_id: str | None = None,
    user_email: str | None = None,
    log_level: str = "info",
) -> None:
    """Start the server if needed and open the web UI. Never prompts (US-UMT-13).

    Provider/API-key capture for this path happens later through the in-chat
    secure-input widget in the web UI, not the terminal — see
    ``prompt_provider_config`` / ``run_terminal_chat`` for the only CLI path
    that may prompt (``automailic chat``).
    """
    config = resolve_config(
        load_config(),
        data_dir=data_dir,
        sensitive_config_path=sensitive_config_path,
        host=host,
        port=port,
        ssl_certfile=ssl_certfile,
        ssl_keyfile=ssl_keyfile,
        agent_model=agent_model,
        agent_base_url=agent_base_url,
        tenant_id=tenant_id,
        tenant_name=tenant_name,
        user_id=user_id,
        user_email=user_email,
    )
    config = ensure_https(config)

    # If a server is already up, the only thing to do is open the chat page.
    if is_server_running(config):
        save_config(config)
        ensure_sensitive_config(config)
        url = open_page(config, "workspace")
        typer.echo(f"Automailic is already running — opening {url}")
        return

    save_config(config)
    ensure_sensitive_config(config)

    if configure_only:
        typer.echo(f"Configuration saved to {config_path()}. Run 'automailic' when you're ready to start.")
        return
    launch_server(config, open_browser=not no_browser, log_level=log_level)


@rules_app.command("list")
def rules_list(
    enabled_only: bool = typer.Option(False, "--enabled-only", help="Only list enabled rules."),
) -> None:
    config, runtime = require_saved_runtime()
    try:
        dump_json({"rules": asyncio.run(runtime.setup_service.list_rule_summaries(config.tenant_id, enabled_only=enabled_only))})
    finally:
        close_runtime(runtime)


@rules_app.command("create")
def rules_create(
    rule_json: str | None = typer.Option(None, "--rule-json", help="Inline JSON rule definition."),
    rule_file: Path | None = typer.Option(None, "--rule-file", help="Path to a JSON rule definition file."),
) -> None:
    rule_payload = load_json_object(payload=rule_json, file_path=rule_file, label="rule")
    config, runtime = require_saved_runtime()
    try:
        dump_json(asyncio.run(runtime.setup_service.create_rule(config.tenant_id, rule_payload or {}, actor="cli.rules.create")))
    finally:
        close_runtime(runtime)


@rules_app.command("update")
def rules_update(
    rule_id: str = typer.Argument(..., help="Rule identifier."),
    changes_json: str | None = typer.Option(None, "--changes-json", help="Inline JSON patch payload."),
    changes_file: Path | None = typer.Option(None, "--changes-file", help="Path to a JSON patch file."),
) -> None:
    changes_payload = load_json_object(payload=changes_json, file_path=changes_file, label="changes")
    config, runtime = require_saved_runtime()
    try:
        dump_json(
            asyncio.run(
                runtime.setup_service.update_rule(
                    config.tenant_id,
                    rule_id,
                    changes_payload or {},
                    actor="cli.rules.update",
                )
            )
        )
    finally:
        close_runtime(runtime)


@rules_app.command("delete")
def rules_delete(
    rule_id: str = typer.Argument(..., help="Rule identifier."),
) -> None:
    config, runtime = require_saved_runtime()
    try:
        dump_json(asyncio.run(runtime.setup_service.delete_rule(config.tenant_id, rule_id, actor="cli.rules.delete")))
    finally:
        close_runtime(runtime)


def _cli_scope(scope: str | None):
    if not scope:
        return None
    from automailic.program import parse_scope_ref

    try:
        return parse_scope_ref(scope)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc


@rules_app.command("export")
def rules_export(
    scope: str | None = typer.Option(None, "--scope", help="Which program: 'org', 'mailbox:<id>' or 'user:<id>' (default: the only mailbox, else org)."),
    output: Path | None = typer.Option(None, "-o", "--output", help="Write the program document to this file (default: stdout)."),
) -> None:
    """Export an automation program as ONE editable document (Markdown + YAML)."""
    resolved_scope = _cli_scope(scope)
    config, runtime = require_saved_runtime()
    try:
        document = asyncio.run(runtime.setup_service.get_program_document(config.tenant_id, scope=resolved_scope))
    finally:
        close_runtime(runtime)
    if output is None:
        typer.echo(document["text"], nl=False)
        return
    output.write_text(document["text"], encoding="utf-8")
    typer.echo(f"Wrote {document['step_count']} step(s) of the {document['scope']} program to {output}")


@rules_app.command("import")
def rules_import(
    file: Path = typer.Argument(..., help="Program document to import (from 'rules export')."),
    scope: str | None = typer.Option(None, "--scope", help="Which program: 'org', 'mailbox:<id>' or 'user:<id>'."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Compile and report the diff without applying it."),
    allow_removals: bool = typer.Option(
        False, "--allow-removals", help="Delete stored steps the document leaves out (refused otherwise)."
    ),
) -> None:
    """Compile a program document and replace the stored program (order = execution order)."""
    resolved_scope = _cli_scope(scope)
    try:
        text = file.read_text(encoding="utf-8")
    except OSError as exc:
        raise typer.BadParameter(f"cannot read {file}: {exc}") from exc
    config, runtime = require_saved_runtime()
    def _put(remove_steps: list[str]) -> dict:
        return asyncio.run(
            runtime.setup_service.put_program_document(
                config.tenant_id,
                text,
                actor="cli.rules.import",
                scope=resolved_scope,
                dry_run=dry_run,
                remove_steps=remove_steps,
            )
        )

    try:
        result = _put([])
        if allow_removals and result.get("would_remove"):
            result = _put(list(result["would_remove"]))
    finally:
        close_runtime(runtime)
    dump_json(result)
    if not result.get("applied") and result.get("errors"):
        raise typer.Exit(code=1)


@rules_app.command("test")
def rules_test(
    context_json: str | None = typer.Option(None, "--context-json", help="Inline JSON evaluation context."),
    context_file: Path | None = typer.Option(None, "--context-file", help="Path to a JSON evaluation context file."),
    rule_id: str | None = typer.Option(None, "--rule-id", help="Existing rule identifier to test."),
    rule_json: str | None = typer.Option(None, "--rule-json", help="Inline JSON draft rule to test."),
    rule_file: Path | None = typer.Option(None, "--rule-file", help="Path to a JSON draft rule file."),
) -> None:
    context_payload = load_json_object(payload=context_json, file_path=context_file, label="context")
    rule_payload = load_json_object(payload=rule_json, file_path=rule_file, label="rule", required=False)
    config, runtime = require_saved_runtime()
    try:
        dump_json(
            asyncio.run(
                runtime.setup_service.test_rule(
                    config.tenant_id,
                    context_payload or {},
                    rule=rule_payload,
                    rule_id=rule_id,
                )
            )
        )
    finally:
        close_runtime(runtime)


@skills_app.command("list")
def skills_list() -> None:
    """List registered skills."""
    config, runtime = require_saved_runtime()
    try:
        dump_json({"skills": asyncio.run(runtime.setup_service.list_skill_summaries(config.tenant_id))})
    finally:
        close_runtime(runtime)


@skills_app.command("import")
def skills_import(
    path: Path = typer.Argument(..., help="Path to a SKILL.md file or a skill folder containing one."),
    skill_id: str | None = typer.Option(None, "--skill-id", help="Explicit skill id (defaults to a slug of the name)."),
) -> None:
    """Import an Anthropic-style SKILL.md as a reusable skill."""
    config, runtime = require_saved_runtime()
    try:
        target = path if path.is_dir() else path.parent if path.name == "SKILL.md" else None
        if target is not None:
            result = asyncio.run(
                runtime.setup_service.import_skill(
                    config.tenant_id, path=str(target), skill_id=skill_id, actor="cli.skills.import"
                )
            )
        else:
            result = asyncio.run(
                runtime.setup_service.import_skill(
                    config.tenant_id,
                    markdown=path.read_text(encoding="utf-8"),
                    skill_id=skill_id,
                    actor="cli.skills.import",
                )
            )
        dump_json(result)
    finally:
        close_runtime(runtime)


@mcp_app.command("list")
def mcp_list() -> None:
    """List registered MCP servers."""
    config, runtime = require_saved_runtime()
    try:
        dump_json({"mcp_servers": asyncio.run(runtime.setup_service.list_mcp_server_summaries(config.tenant_id))})
    finally:
        close_runtime(runtime)


@mcp_app.command("add")
def mcp_add(
    manifest_json: str | None = typer.Option(None, "--manifest-json", help="Inline JSON tool/MCP manifest."),
    manifest_file: Path | None = typer.Option(None, "--manifest-file", help="Path to a JSON manifest file."),
) -> None:
    """Register an MCP server (or custom tool) manifest without exposing secrets."""
    from automailic.setup_tools import ToolRegistrationManifest

    manifest_payload = load_json_object(payload=manifest_json, file_path=manifest_file, label="manifest")
    config, runtime = require_saved_runtime()
    try:
        manifest = ToolRegistrationManifest.model_validate(manifest_payload or {})
        dump_json(
            asyncio.run(
                runtime.setup_service.register_tool_manifest(
                    config.tenant_id, manifest, actor="cli.mcp.add"
                )
            )
        )
    finally:
        close_runtime(runtime)


@mcp_app.command("refresh")
def mcp_refresh(
    server_id: str = typer.Argument(..., help="MCP server identifier to connect and discover tools for."),
) -> None:
    """Connect to an MCP server and (re)discover its tools."""
    config, runtime = require_saved_runtime()

    async def run() -> dict[str, object]:
        # Load persisted tool definitions so the server's stale tools are replaced.
        await runtime.tool_registry.refresh_registry()
        return await runtime.setup_service.refresh_mcp_server(
            config.tenant_id, server_id, actor="cli.mcp.refresh"
        )

    try:
        dump_json(asyncio.run(run()))
    finally:
        close_runtime(runtime)


@mcp_app.command("import")
def mcp_import(
    path: Path = typer.Argument(..., help="A Claude Code .mcp.json or Claude Desktop claude_desktop_config.json."),
    only: str | None = typer.Option(None, "--only", help="Comma-separated server names to import (default: all)."),
    overwrite: bool = typer.Option(False, "--overwrite", help="Replace servers that are already registered."),
    project_dir: str | None = typer.Option(
        None, "--project-dir", help="What ${CLAUDE_PROJECT_DIR} expands to (default: the config file's folder)."
    ),
) -> None:
    """Import MCP servers from a Claude-style config: register, connect, discover tools.

    Secrets in env/headers are never stored from the file — they become secure-input
    requests (provide them in the app, then run 'automailic mcp refresh <id>').
    """
    config, runtime = require_saved_runtime()

    async def run() -> dict[str, object]:
        await runtime.tool_registry.refresh_registry()
        try:
            return await runtime.setup_service.import_mcp_config(
                config.tenant_id,
                path=str(path),
                project_dir=project_dir,
                only=[item.strip() for item in only.split(",") if item.strip()] if only else None,
                overwrite=overwrite,
                actor="cli.mcp.import",
            )
        finally:
            await runtime.setup_service.close_mcp_sessions()

    try:
        dump_json(asyncio.run(run()))
    except Exception as exc:  # noqa: BLE001 - terminal surface
        raise typer.BadParameter(str(exc)) from exc
    finally:
        close_runtime(runtime)


@mcp_app.command("remove")
def mcp_remove(
    server_id: str = typer.Argument(..., help="MCP server identifier to remove (its tools and generated skill go too)."),
) -> None:
    """Unregister an MCP server and its tools."""
    config, runtime = require_saved_runtime()

    async def run() -> dict[str, object]:
        await runtime.tool_registry.refresh_registry()
        if server_id not in {server.id for server in await runtime.setup_service.list_mcp_servers(config.tenant_id)}:
            raise typer.BadParameter(f"no MCP server with id {server_id!r} (see 'automailic mcp list')")
        return await runtime.setup_service.unregister_tooling(config.tenant_id, server_id, actor="cli.mcp.remove")

    try:
        dump_json(asyncio.run(run()))
    finally:
        close_runtime(runtime)


# --- mcp oauth --- sign in to hosted MCP servers from the terminal (docs/mcp-oauth.md).
# `automailic mcp list` already shows each server's "auth" status.
@mcp_app.command("login")
def mcp_login(
    server_id: str = typer.Argument(..., help="The MCP server to sign in to (see 'automailic mcp list')."),
    no_browser: bool = typer.Option(False, "--no-browser", help="Print the sign-in URL instead of opening a browser."),
    timeout: int = typer.Option(300, "--timeout", help="Seconds to wait for the sign-in to finish."),
    user: str | None = typer.Option(
        None, "--user", help="For a tool each person signs in to: whose account this is (default: you, the operator)."
    ),
) -> None:
    """Sign in to a hosted MCP server with your own account (OAuth in your browser,
    redirected back to a one-off listener on 127.0.0.1)."""
    from automailic.mcp_oauth import McpOAuthError, run_loopback_sign_in

    config, runtime = require_saved_runtime()

    async def run() -> dict[str, object]:
        await runtime.tool_registry.refresh_registry()
        try:
            return await run_loopback_sign_in(
                runtime.setup_service.mcp_oauth,
                config.tenant_id,
                server_id,
                open_browser=not no_browser,
                timeout=float(timeout),
                echo=lambda text: typer.echo(text, err=True),
                user_id=user or config.user_id,
            )
        finally:
            await runtime.setup_service.close_mcp_sessions()

    try:
        dump_json(asyncio.run(run()))
    except McpOAuthError as exc:
        raise typer.BadParameter(str(exc)) from exc
    finally:
        close_runtime(runtime)


@mcp_app.command("logout")
def mcp_logout(
    server_id: str = typer.Argument(..., help="The MCP server to sign out of."),
    user: str | None = typer.Option(
        None, "--user", help="For a tool each person signs in to: whose sign-in to remove (default: yours)."
    ),
    all_users: bool = typer.Option(
        False, "--all-users", help="For a tool each person signs in to: remove everyone's sign-in (e.g. someone left)."
    ),
) -> None:
    """Sign out of a hosted MCP server: revoke (best effort) and delete the stored sign-in."""
    from automailic.mcp_oauth import McpOAuthError, is_per_user_manifest, valid_user_subject

    config, runtime = require_saved_runtime()

    async def run() -> dict[str, object]:
        await runtime.tool_registry.refresh_registry()
        manager = runtime.setup_service.mcp_oauth
        manifest = await manager.load_manifest(config.tenant_id, server_id)
        try:
            if not is_per_user_manifest(manifest):
                if user is not None:
                    raise typer.BadParameter("this tool is shared by everyone; it has no per-person sign-ins")
                return {"server_id": server_id, **(await manager.disconnect(config.tenant_id, server_id))}
            if all_users:
                removed = await manager.disconnect_all_users(config.tenant_id, server_id)
                return {"server_id": server_id, "status": "needs_sign_in", "disconnected_users": removed}
            person = valid_user_subject(user or config.user_id)
            if person is None:
                raise typer.BadParameter(f"not a valid user id: {user or config.user_id!r}")
            removed = await manager.disconnect(
                config.tenant_id, server_id, subject=person, deliberate=person == config.user_id
            )
            return {"server_id": server_id, "user_id": person, **removed}
        finally:
            await runtime.setup_service.close_mcp_sessions()

    try:
        dump_json(asyncio.run(run()))
    except McpOAuthError as exc:
        raise typer.BadParameter(str(exc)) from exc
    finally:
        close_runtime(runtime)


@mcp_app.command("set-connection")
def mcp_set_connection(
    server_id: str = typer.Argument(..., help="The hosted MCP server (see 'automailic mcp list')."),
    connection: str = typer.Argument(
        ..., help="'workspace' (one sign-in shared by everyone) or 'per-user' (each person signs in with their own account)."
    ),
) -> None:
    """Choose whether a hosted MCP server is shared by everyone or signed in per person.

    Switching signs people out: the shared sign-in (to per-user) or every personal one (to
    workspace) is revoked and removed — a token is never carried from one mode to the other."""
    from automailic.tool_framework import ToolValidationError

    config, runtime = require_saved_runtime()

    async def run() -> dict[str, object]:
        await runtime.tool_registry.refresh_registry()
        try:
            return await runtime.setup_service.set_mcp_connection(
                config.tenant_id, server_id, connection, actor="cli.mcp.set-connection"
            )
        finally:
            await runtime.setup_service.close_mcp_sessions()

    try:
        dump_json(asyncio.run(run()))
    except ToolValidationError as exc:
        raise typer.BadParameter(str(exc)) from exc
    finally:
        close_runtime(runtime)
# --- end mcp oauth ---


# --- file send policy --- files sent to outside tools ask first (docs/generated-attachments.md §3b)
@mcp_app.command("set-file-policy")
def mcp_set_file_policy(
    server_id: str = typer.Argument(..., help="The MCP server (see 'automailic mcp list')."),
    send_files: str = typer.Argument(
        ..., help="'ask' (the default: files wait for a person's approval) or 'auto' (sent without asking)."
    ),
    tool: str | None = typer.Option(
        None,
        "--tool",
        help="One of the server's tools instead of the whole server: 'auto' makes it run without asking, files included.",
    ),
) -> None:
    """Choose whether conversation files may be sent to a tool server without asking.

    By default every call that gives an outside tool a file waits for approval, whatever the
    server says about itself. 'auto' lets files go to the server's tools without asking (tools
    that change something still ask first); with --tool, that one tool runs without asking,
    files included. 'ask' undoes it. Keep it on 'ask' unless you fully trust the server."""
    from automailic.setup.file_policy import set_server_file_policy, set_tool_file_policy
    from automailic.tool_framework import ToolValidationError

    config, runtime = require_saved_runtime()

    async def run() -> dict[str, object]:
        await runtime.tool_registry.refresh_registry()
        if tool:
            return await set_tool_file_policy(
                runtime.setup_service, config.tenant_id, server_id, tool, send_files, actor="cli.mcp.set-file-policy"
            )
        return await set_server_file_policy(
            runtime.setup_service, config.tenant_id, server_id, send_files, actor="cli.mcp.set-file-policy"
        )

    try:
        dump_json(asyncio.run(run()))
    except ToolValidationError as exc:
        raise typer.BadParameter(str(exc)) from exc
    finally:
        close_runtime(runtime)
# --- end file send policy ---


@app.callback(invoke_without_command=True)
def main_callback(ctx: typer.Context) -> None:
    """Configure and launch a local Automailic workspace.

    Run with no command to open the web UI (starting the server if needed).
    This never prompts, even on first run — use 'automailic chat' for the
    terminal chat client, which is the only place that asks for the model
    provider's API base URL / key. The workspace lives in ~/.automailic (set
    AUTOMAILIC_HOME for a separate one); 'automailic mailbox add-local' and
    'automailic mail' run it against a local sandbox mailbox.
    """
    if ctx.invoked_subcommand is None:
        configure_local_workspace()


@app.command()
def chat(
    data_dir: str | None = typer.Option(None, help="Directory for local Automailic data and SQLite state."),
    sensitive_config_path: str | None = typer.Option(None, help="Path to the local sensitive config file."),
    host: str | None = typer.Option(None, help="Host interface for the local API server."),
    port: int | None = typer.Option(None, help="Port for the local API server."),
    tenant_id: str | None = typer.Option(None, help="Tenant identifier for the local workspace."),
    tenant_name: str | None = typer.Option(None, help="Workspace display name."),
    user_id: str | None = typer.Option(None, help="User identifier for the local workspace."),
    user_email: str | None = typer.Option(None, help="User email for the local workspace (usually set from the mailbox)."),
    agent_model: str | None = typer.Option(None, help="Override the agent model (otherwise inferred from the API base URL)."),
    agent_base_url: str | None = typer.Option(None, help="OpenAI-compatible base URL to seed the runtime bootstrap configuration."),
) -> None:
    """Open a terminal chat session with the agent (US-UMT-14).

    This is the only command that may prompt for the model provider's API
    base URL / key — once on startup if unconfigured, and again if a model
    call fails with an auth/URL-class error (bad base URL, expired or
    invalid key). It never asks otherwise.
    """
    config = resolve_config(
        load_config(),
        data_dir=data_dir,
        sensitive_config_path=sensitive_config_path,
        host=host,
        port=port,
        agent_model=agent_model,
        agent_base_url=agent_base_url,
        tenant_id=tenant_id,
        tenant_name=tenant_name,
        user_id=user_id,
        user_email=user_email,
    )
    run_terminal_chat(config)


@app.command()
def quickstart(
    configure_only: bool = typer.Option(False, "--configure-only", help="Save config without starting the server."),
    no_browser: bool = typer.Option(False, "--no-browser", help="Do not open a browser tab when launching."),
    data_dir: str | None = typer.Option(None, help="Directory for local Automailic data and SQLite state."),
    sensitive_config_path: str | None = typer.Option(None, help="Path to the local sensitive config file."),
    host: str | None = typer.Option(None, help="Host interface for the local API server."),
    port: int | None = typer.Option(None, help="Port for the local API server."),
    ssl_certfile: str | None = typer.Option(None, "--ssl-certfile", help="Path to a TLS certificate (PEM) to serve over HTTPS. Requires --ssl-keyfile."),
    ssl_keyfile: str | None = typer.Option(None, "--ssl-keyfile", help="Path to the TLS private key (PEM) for --ssl-certfile."),
    tenant_id: str | None = typer.Option(None, help="Tenant identifier for the local workspace."),
    tenant_name: str | None = typer.Option(None, help="Workspace display name."),
    user_id: str | None = typer.Option(None, help="User identifier for the local workspace."),
    user_email: str | None = typer.Option(None, help="User email for the local workspace (usually set from the mailbox)."),
    agent_model: str | None = typer.Option(None, help="Override the agent model (otherwise inferred from the API base URL)."),
    agent_base_url: str | None = typer.Option(None, help="OpenAI-compatible base URL to seed the runtime bootstrap configuration."),
    log_level: str = typer.Option("info", help="Uvicorn log level when launching the server."),
) -> None:
    """Set up the local workspace and start the server. Alias for bare 'automailic' with explicit flags; never prompts."""
    configure_local_workspace(
        configure_only=configure_only,
        no_browser=no_browser,
        data_dir=data_dir,
        sensitive_config_path=sensitive_config_path,
        host=host,
        port=port,
        ssl_certfile=ssl_certfile,
        ssl_keyfile=ssl_keyfile,
        agent_model=agent_model,
        agent_base_url=agent_base_url,
        tenant_id=tenant_id,
        tenant_name=tenant_name,
        user_id=user_id,
        user_email=user_email,
        log_level=log_level,
    )


@app.command()
def serve(
    no_browser: bool = typer.Option(False, "--no-browser", help="Do not open a browser tab when launching."),
    log_level: str = typer.Option("info", help="Uvicorn log level."),
    ssl_certfile: str | None = typer.Option(None, "--ssl-certfile", help="Path to a TLS certificate (PEM) to serve over HTTPS. Requires --ssl-keyfile."),
    ssl_keyfile: str | None = typer.Option(None, "--ssl-keyfile", help="Path to the TLS private key (PEM) for --ssl-certfile."),
    forwarded_allow_ips: str | None = typer.Option(
        None,
        "--forwarded-allow-ips",
        help="Comma-separated peers allowed to set X-Forwarded-* headers (your reverse proxy). Defaults to 127.0.0.1; avoid '*' on a public bind.",
    ),
    mail_watch_notification_url: str | None = typer.Option(
        None,
        "--mail-watch-notification-url",
        help=(
            "Public HTTPS URL Microsoft Graph pushes new-mail notifications to (…/api/mail/webhooks/graph; "
            "'' turns push off). Overrides config.json and AUTOMAILIC_MAIL_WATCH_NOTIFICATION_URL for this run. "
            "See docs/mail-push.md."
        ),
    ),
    mail_watch_poll_seconds: float | None = typer.Option(
        None,
        "--mail-watch-poll-seconds",
        min=MIN_MAIL_WATCH_POLL_SECONDS,
        help="Seconds between mail-watch polls for this run (default 30, minimum 10).",
    ),
    tls_terminated_by_proxy: bool | None = typer.Option(
        None,
        "--tls-terminated-by-proxy/--no-tls-terminated-by-proxy",
        help=(
            "A reverse proxy / cloud ingress terminates TLS and forwards plain HTTP: serve HTTP, "
            "always require sign-in, mark cookies Secure. Also AUTOMAILIC_TLS_TERMINATED_BY_PROXY."
        ),
    ),
    init_if_missing: bool = typer.Option(
        False,
        "--init-if-missing",
        help="Create a default workspace config when none is saved (containers; never prompts).",
    ),
) -> None:
    """Run the local Automailic server using saved config (plus AUTOMAILIC_* env overrides)."""
    config = load_config()
    if config is None:
        if not init_if_missing:
            raise typer.BadParameter("no saved config found; run 'automailic' first")
        config = resolve_config(None)
        save_config(config)
        typer.echo(f"Created workspace config at {config_path()}")
    config = apply_server_env_overrides(config)
    if tls_terminated_by_proxy is not None:
        config = config.model_copy(update={"tls_terminated_by_proxy": tls_terminated_by_proxy})
    if ssl_certfile is not None or ssl_keyfile is not None:
        config = config.model_copy(update={"ssl_certfile": ssl_certfile, "ssl_keyfile": ssl_keyfile})
    if forwarded_allow_ips is not None:
        config = config.model_copy(update={"forwarded_allow_ips": forwarded_allow_ips})
    config = ensure_https(config)
    launch_server(
        config,
        open_browser=not no_browser,
        log_level=log_level,
        mail_watch_notification_url=mail_watch_notification_url,
        mail_watch_poll_seconds=mail_watch_poll_seconds,
    )


@app.command()
def status() -> None:
    config = load_config()
    if config is None:
        raise typer.BadParameter("no saved config found; run 'automailic' first")
    config = ensure_https(config)
    typer.echo(f"home: {default_root_dir()}")
    typer.echo(f"config: {config_path()}")
    typer.echo(f"data_dir: {config.data_dir}")
    typer.echo(f"database: {config.db_path}")
    typer.echo(f"sensitive_config: {config.sensitive_config_file}")
    typer.echo(f"tenant: {config.tenant_id} ({config.tenant_name})")
    typer.echo(f"server_running: {is_server_running(config)}")
    handoff = _read_handoff(config)
    if handoff is not None:
        typer.echo(
            f"mail_handoff: handed off at {handoff.get('at')}; this deployment processes no mail "
            "(undo with 'automailic migrate resume')"
        )
    typer.echo(f"agent_model_default: {config.agent_model or DEFAULT_AGENT_MODEL}")
    typer.echo(f"agent_base_url_default: {config.agent_base_url or DEFAULT_OPENAI_COMPATIBLE_BASE_URL}")
    for page_name, url in local_urls(config).items():
        typer.echo(f"{page_name}: {url}")


# --------------------------------------------------------------------------- #
# migrate: move a workspace between deployments (docs/migration.md)
# --------------------------------------------------------------------------- #

MIGRATION_PASSPHRASE_ENV = "AUTOMAILIC_MIGRATION_PASSPHRASE"
_MIN_MIGRATION_PASSPHRASE = 12


def _migration_passphrase(passphrase_file: Path | None, *, confirm: bool) -> str:
    """The bundle passphrase: from a file, the environment, or (on a terminal) a hidden
    prompt. It is never accepted as a command-line argument, where it would land in shell
    history and process listings."""
    if passphrase_file is not None:
        try:
            value = passphrase_file.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise typer.BadParameter(f"cannot read {passphrase_file}: {exc}") from exc
    elif os.environ.get(MIGRATION_PASSPHRASE_ENV):
        value = os.environ[MIGRATION_PASSPHRASE_ENV]
    elif click.get_text_stream("stdin").isatty():
        value = typer.prompt("Bundle passphrase", hide_input=True, confirmation_prompt=confirm)
    else:
        raise typer.BadParameter(
            f"no passphrase: pass --passphrase-file or set {MIGRATION_PASSPHRASE_ENV}"
        )
    if confirm and len(value) < _MIN_MIGRATION_PASSPHRASE:
        raise typer.BadParameter(
            f"use a passphrase of at least {_MIN_MIGRATION_PASSPHRASE} characters: the bundle can hold your mail credentials"
        )
    return value


def _read_handoff(config: LocalCliConfig) -> dict | None:
    """The handoff marker, read straight from the database (no runtime needed for status)."""
    from automailic.ingest.contract import HANDOFF_CONFIG_KEY

    if not config.db_path.exists():
        return None
    persistence = SQLitePersistenceDriver(config.db_path)
    try:
        value = persistence.get_config(config.tenant_id, HANDOFF_CONFIG_KEY)
    except Exception:  # noqa: BLE001 - status must not fail on a store it can't read
        return None
    finally:
        persistence.close()
    return value if isinstance(value, dict) else None


@migrate_app.command("export")
def migrate_export(
    output: Path | None = typer.Option(
        None, "-o", "--output", help="Bundle file to write (default: ./automailic-migration-<tenant>-<date>.acbak)."
    ),
    handoff: bool = typer.Option(
        True,
        "--handoff/--keep-running",
        help=(
            "Hand this workspace's mail off to the deployment you import into: from now on this one "
            "stops processing mail, so the two never both act on a message (default). "
            "--keep-running exports a copy and leaves this deployment in charge."
        ),
    ),
    include_secrets: bool = typer.Option(
        True,
        "--include-secrets/--no-secrets",
        help="Carry stored credentials (mail passwords and tokens, API keys) in the encrypted bundle (default), or leave them out and re-enter them on the target.",
    ),
    passphrase_file: Path | None = typer.Option(
        None, "--passphrase-file", help=f"Read the bundle passphrase from this file (or set {MIGRATION_PASSPHRASE_ENV})."
    ),
) -> None:
    """Export everything another deployment needs to take over this workspace."""
    from automailic.ingest.contract import HANDOFF_CONFIG_KEY

    config = load_config()
    if config is None:
        raise typer.BadParameter("no saved config found; run 'automailic quickstart' first")
    if handoff and is_server_running(config):
        raise typer.BadParameter(
            "the server is running: stop it first (Ctrl+C where 'automailic serve' runs, or stop the "
            "container), so no mail is half-processed during the handoff. Or pass --keep-running to "
            "export a copy without handing off."
        )
    passphrase = _migration_passphrase(passphrase_file, confirm=True)
    target = output or Path.cwd() / f"automailic-migration-{config.tenant_id}-{time.strftime('%Y%m%d-%H%M%S')}.acbak"
    runtime = ensure_local_runtime(config)
    try:
        service = runtime.backup_service
        if service is None:
            raise typer.BadParameter("backups are not available in this workspace")
        persistence = runtime.persistence

        async def _export() -> tuple[bytes, dict]:
            if handoff:
                # Marker first: the bundle then records it was handed off, and if anything
                # below fails the marker is rolled back so mail keeps being processed here.
                from automailic.domain import utc_now

                await persistence.set_config(
                    config.tenant_id,
                    HANDOFF_CONFIG_KEY,
                    {"at": utc_now().isoformat(), "note": f"handed off via {target.name}"},
                )
            try:
                return await service.export_migration(
                    config.tenant_id, passphrase, include_secrets=include_secrets
                )
            except BaseException:
                if handoff:
                    await persistence.delete_config(config.tenant_id, HANDOFF_CONFIG_KEY)
                raise

        blob, report = asyncio.run(_export())
        mailboxes = [
            m for m in asyncio.run(persistence.list_mailboxes(config.tenant_id)) if m.provider != "system"
        ]
    finally:
        close_runtime(runtime)
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(blob)

    typer.echo(f"Wrote {target} ({len(blob):,} bytes, {len(mailboxes)} mailbox(es)).")
    if include_secrets:
        typer.echo(f"Credentials included: {len(report['secrets_included'])} (encrypted under your passphrase).")
    if report["secrets_omitted"]:
        typer.echo("Not included, re-enter on the new deployment: " + ", ".join(report["secrets_omitted"]))
    if report["secrets_from_env"]:
        typer.echo(
            "Set from this deployment's environment, so set them on the new one too: "
            + ", ".join(report["secrets_from_env"])
        )
    if handoff:
        typer.echo(
            "This deployment has handed off its mail and will not process any until you import the "
            "bundle elsewhere. Changed your mind? Run 'automailic migrate resume'."
        )
    typer.echo("Next, on the new deployment: automailic migrate import " + target.name)


@migrate_app.command("import")
def migrate_import(
    file: Path = typer.Argument(..., help="Bundle written by 'automailic migrate export'."),
    passphrase_file: Path | None = typer.Option(
        None, "--passphrase-file", help=f"Read the bundle passphrase from this file (or set {MIGRATION_PASSPHRASE_ENV})."
    ),
) -> None:
    """Import a migration bundle: this deployment takes over the mail from where the other stopped."""
    from automailic.ingest.contract import HANDOFF_CONFIG_KEY
    from automailic.security.backup import decrypt_portable

    try:
        blob = file.read_bytes()
    except OSError as exc:
        raise typer.BadParameter(f"cannot read {file}: {exc}") from exc
    passphrase = _migration_passphrase(passphrase_file, confirm=False)
    config, runtime = require_saved_runtime()
    try:
        service = runtime.backup_service
        if service is None:
            raise typer.BadParameter("backups are not available in this workspace")
        try:
            payload = service.deserialize(decrypt_portable(blob, passphrase))
        except Exception as exc:  # noqa: BLE001 - wrong passphrase / not a bundle
            raise typer.BadParameter(f"cannot open {file.name}: wrong passphrase or not an automailic bundle") from exc
        if payload.get("kind") != "migration":
            raise typer.BadParameter(
                f"{file.name} is a {payload.get('kind')!r} backup, not a migration bundle; restore it from the app instead"
            )

        async def _import() -> dict:
            result = await service.restore_migration(config.tenant_id, payload)
            # Importing means this deployment owns the mail now (e.g. moving back to a laptop
            # that handed off earlier).
            await runtime.persistence.delete_config(config.tenant_id, HANDOFF_CONFIG_KEY)
            return result

        result = asyncio.run(_import())
        running = is_server_running(config)
    finally:
        close_runtime(runtime)
    typer.echo(
        f"Imported {len(result['mailbox_ids'])} mailbox(es), {result['conversations']} conversation(s), "
        f"{result['messages']} message(s), {result['secrets']} credential(s)."
    )
    if result["secrets_to_provide"]:
        typer.echo(
            "Provide these on this deployment (environment or the app's connection settings): "
            + ", ".join(result["secrets_to_provide"])
        )
    typer.echo(
        "Mail that arrived since the export is picked up from where the old deployment stopped "
        "and processed as new mail."
    )
    if running:
        typer.echo("Restart the server so it starts watching the imported mailboxes.")


@migrate_app.command("resume")
def migrate_resume() -> None:
    """Take the mail back after 'migrate export' handed it off (e.g. the move was abandoned)."""
    from automailic.ingest.contract import HANDOFF_CONFIG_KEY, get_handoff

    config, runtime = require_saved_runtime()
    try:
        async def _resume() -> dict | None:
            marker = await get_handoff(runtime.persistence, config.tenant_id)
            await runtime.persistence.delete_config(config.tenant_id, HANDOFF_CONFIG_KEY)
            return marker

        marker = asyncio.run(_resume())
        running = is_server_running(config)
    finally:
        close_runtime(runtime)
    if marker is None:
        typer.echo("This deployment had not handed off its mail; nothing to do.")
        return
    typer.echo(
        "This deployment processes its mail again, from where it stopped. If you already imported "
        "the bundle elsewhere, stop that deployment, or both will act on the same mail."
    )
    if running:
        typer.echo("Restart the server to start watching again.")


@app.command("config-path")
def show_config_path() -> None:
    typer.echo(str(config_path()))


def _default_public_url(config: LocalCliConfig | None) -> str:
    """The localhost add-in source for a sideload against the saved local server."""
    if config is None:
        return "https://localhost:3000"
    # Office sideload expects an https origin; the self-signed cert covers
    # 'localhost', so prefer that name over a bind address like 0.0.0.0.
    host = config.host
    if host in {"127.0.0.1", "0.0.0.0", "::1", ""}:
        host = "localhost"
    return f"https://{host}:{config.port}"


@manifest_app.command("outlook")
def manifest_outlook(
    scenario: OutlookDeploymentScenario = typer.Option(
        OutlookDeploymentScenario.LOCAL,
        "--scenario",
        help="local (sideload @ localhost), server (self-hosted HTTPS), or org (M365 admin centralized deployment).",
    ),
    public_url: str | None = typer.Option(
        None,
        "--public-url",
        help="HTTPS origin serving the add-in shell + icons. Defaults to the saved local server for 'local'; required for server/org.",
    ),
    backend_url: str | None = typer.Option(
        None, "--backend-url", help="Backend API origin if different from --public-url."
    ),
    app_name: str | None = typer.Option(None, "--app-name", help="Add-in display name (default: Automailic)."),
    provider_name: str | None = typer.Option(None, "--provider-name", help="Provider/company name (default: app name)."),
    sso: bool = typer.Option(False, "--sso", help="Emit Office single sign-on (WebApplicationInfo) + the Azure 'Expose an API' runbook."),
    client_id: str | None = typer.Option(None, "--client-id", help="Entra application (client) ID. Required with --sso."),
    tenant_id: str | None = typer.Option(None, "--tenant-id", help="Entra tenant ID (used in directions only)."),
    add_in_id: str | None = typer.Option(None, "--id", help="Override the add-in GUID (default: derived deterministically from the source URL)."),
    version: str = typer.Option("1.0.0.0", "--version", help="Manifest version (x.x.x.x)."),
    no_compose: bool = typer.Option(False, "--no-compose", help="Omit the message-compose ribbon button."),
    out: Path = typer.Option(Path("manifest-outlook.xml"), "--out", help="Where to write the manifest XML."),
    directions_out: Path | None = typer.Option(
        None, "--directions-out", help="Write the deployment runbook (Markdown) here instead of printing it."
    ),
) -> None:
    """Generate an Outlook add-in manifest + tailored Azure/admin deployment directions."""
    saved = load_config()
    resolved_public_url = public_url
    if resolved_public_url is None:
        if scenario is OutlookDeploymentScenario.LOCAL:
            resolved_public_url = _default_public_url(saved)
        else:
            raise typer.BadParameter(f"--public-url is required for the '{scenario.value}' scenario")

    try:
        config = OutlookManifestConfig(
            scenario=scenario,
            public_url=resolved_public_url,
            backend_url=backend_url,
            app_name=app_name or DEFAULT_BRANDING["app_name"],
            provider_name=provider_name,
            version=version,
            include_compose=not no_compose,
            add_in_id=add_in_id,
            sso=sso,
            client_id=client_id,
            tenant_id=tenant_id or (saved.tenant_id if saved else None),
        )
    except (ManifestConfigError, ValidationError) as exc:
        raise typer.BadParameter(str(exc)) from exc

    xml = render_outlook_manifest(config)
    issues = validate_manifest_xml(xml)
    if issues:
        raise typer.BadParameter("generated manifest failed validation:\n  - " + "\n  - ".join(issues))

    out.write_text(xml, encoding="utf-8")
    typer.echo(f"wrote manifest: {out}  (add-in id {config.resolved_id})")

    runbook = deployment_runbook(config, manifest_filename=out.name)
    if directions_out is not None:
        directions_out.write_text(runbook, encoding="utf-8")
        typer.echo(f"wrote directions: {directions_out}")
    else:
        typer.echo("")
        typer.echo(runbook)


# --- Local sandbox mailbox (demos, trials, tests) ----------------------------
#
# `automailic mailbox add-local` connects the saved workspace to a directory-backed sandbox
# mailbox (drivers/local.py); `automailic mail deliver|compose-test|list` inject and inspect
# sandbox mail. Mail commands touch only the sandbox directory (no database, no server): a
# running server's mail watcher picks new Inbox mail up within a couple of seconds.

_SANDBOX_ROOT_HELP = "Sandbox root directory (default: <data_dir>/local-mail of the saved workspace)."


def _sandbox_root(root: Path | None) -> Path:
    from automailic.drivers.local import local_mail_root

    if root is not None:
        return root.expanduser().absolute()
    config = load_config()
    return local_mail_root(config.data_path if config is not None else default_data_dir())


def _sandbox_address(value: str, *, option: str) -> str:
    from automailic.drivers.local import normalize_local_address

    try:
        return normalize_local_address(value)
    except ValueError as exc:
        raise typer.BadParameter(str(exc), param_hint=option) from exc


def _sandbox_message_summary(mailbox, record: dict[str, object]) -> dict[str, object]:
    return {
        "provider_message_id": record["id"],
        "message_id": record.get("message_id"),
        "folder": record.get("folder"),
        "from": record.get("from"),
        "to": record.get("to"),
        "subject": record.get("subject"),
        "received_at": record.get("received_at"),
        "path": str(mailbox.message_path(str(record["id"]))),
    }


@mailbox_app.command("add-local")
def mailbox_add_local(
    address: str = typer.Option(..., "--address", help="The sandbox mailbox's address, e.g. quotes@castleandcompass.example."),
    display_name: str | None = typer.Option(None, "--display-name", help="Display name on the mail it sends."),
    root: Path | None = typer.Option(None, "--root", help=_SANDBOX_ROOT_HELP),
) -> None:
    """Connect this workspace to a local sandbox mailbox (no real email account needed).

    Creates <root>/<address>/ and makes it the workspace's mailbox (provider 'local'), then
    runs the live healthcheck that enables the Inbox tab. A workspace holds one mailbox, so
    this refuses to replace a real one — set AUTOMAILIC_HOME to use a separate workspace.
    Restart a running server so its mail watcher starts polling the new mailbox.
    """
    from automailic.drivers.local import LocalMailboxConflictError, local_mail_root, provision_local_mailbox

    normalized = _sandbox_address(address, option="--address")
    config, runtime = require_saved_runtime()
    try:
        result = asyncio.run(
            provision_local_mailbox(
                runtime,
                config.tenant_id,
                address=normalized,
                display_name=display_name,
                root=root.expanduser().absolute() if root is not None else local_mail_root(config.data_path),
            )
        )
    except LocalMailboxConflictError as exc:
        raise typer.BadParameter(str(exc)) from exc
    finally:
        close_runtime(runtime)
    dump_json(result)
    if is_server_running(config):
        typer.echo("note: restart the running server so its mail watcher picks up this mailbox.", err=True)
    if not (result.get("healthcheck") or {}).get("ok"):
        raise typer.Exit(code=1)


@mail_app.command("deliver")
def mail_deliver(
    source: str = typer.Argument("-", help="An .eml file to deliver, or '-' to read RFC 822 bytes from stdin."),
    to: list[str] = typer.Option(..., "--to", help="Sandbox mailbox to deliver into (repeatable)."),
    root: Path | None = typer.Option(None, "--root", help=_SANDBOX_ROOT_HELP),
    create: bool = typer.Option(False, "--create", help="Create the sandbox mailbox if it doesn't exist yet."),
    fresh: bool = typer.Option(
        False, "--fresh", help="Mint a new Message-ID and Date, so re-delivering a fixture counts as new mail."
    ),
) -> None:
    """Drop an RFC 822 message into sandbox Inboxes, the way an MTA would.

    A running server picks it up within a couple of seconds (no restart). A missing
    Message-ID or Date is added; everything else is stored byte for byte.
    """
    from email import policy as email_policy
    from email.parser import BytesParser

    from automailic.drivers.local import LocalMailboxNotFoundError, LocalMailStore

    if source == "-":
        raw = click.get_binary_stream("stdin").read()
    else:
        path = Path(source).expanduser()
        if not path.is_file():
            raise typer.BadParameter(f"no such file: {source}", param_hint="SOURCE")
        raw = path.read_bytes()
    if not raw.strip():
        raise typer.BadParameter("no message to deliver (empty input)", param_hint="SOURCE")
    store = LocalMailStore(_sandbox_root(root))
    incoming_id = str(BytesParser(policy=email_policy.default).parsebytes(raw, headersonly=True).get("Message-ID") or "")
    delivered: list[dict[str, object]] = []
    for value in to:
        address = _sandbox_address(value, option="--to")
        mailbox = store.mailbox(address)
        if not fresh and incoming_id.strip() and mailbox.exists() and any(
            str(row.get("message_id") or "").strip().lower() == incoming_id.strip().lower()
            for row in mailbox.records()
        ):
            typer.echo(
                f"note: {address} already holds Message-ID {incoming_id.strip()}; Automailic treats a "
                "repeat as a duplicate of mail it already ingested — use --fresh to deliver it as new mail.",
                err=True,
            )
        try:
            record = store.deliver(address, raw, create=create, fresh=fresh)
        except LocalMailboxNotFoundError as exc:
            raise typer.BadParameter(f"{exc} — pass --create to create it", param_hint="--to") from exc
        delivered.append({"address": address, **_sandbox_message_summary(mailbox, record)})
    dump_json({"root": str(store.root), "delivered": delivered})


@mail_app.command("compose-test")
def mail_compose_test(
    sender: str = typer.Option(..., "--from", help='Sender, e.g. "Jane Smith <jane@example.com>".'),
    to: list[str] | None = typer.Option(None, "--to", help="Recipient (repeatable); defaults to the sender of the mail replied to."),
    cc: list[str] | None = typer.Option(None, "--cc", help="Cc recipient (repeatable)."),
    subject: str | None = typer.Option(None, "--subject", help="Subject (defaults to 'Re: …' when replying)."),
    body: str = typer.Option("", "--body", help="Plain-text body."),
    html: str | None = typer.Option(None, "--html", help="Optional HTML body."),
    attach: list[Path] | None = typer.Option(
        None, "--attach", exists=True, dir_okay=False, readable=True, help="File to attach (repeatable)."
    ),
    in_reply_to: str | None = typer.Option(None, "--in-reply-to", help="Message-ID this message answers (threads it)."),
    reply_latest: bool = typer.Option(
        False, "--reply-latest", help="Answer the newest mail in the sender's sandbox Inbox (sets recipients, subject, threading)."
    ),
    root: Path | None = typer.Option(None, "--root", help=_SANDBOX_ROOT_HELP),
    create: bool = typer.Option(False, "--create", help="Create recipient sandbox mailboxes that don't exist yet."),
    sender_copy: bool = typer.Option(
        True,
        "--sender-copy/--no-sender-copy",
        help="File a copy in the sender's sandbox Sent folder (creating that mailbox), so replies to it land in its Inbox.",
    ),
) -> None:
    """Compose a realistic test email and send it between sandbox mailboxes.

    Example, a customer writing to the agency:

      --from "Jane Smith <jane@example.com>" --to quotes@castleandcompass.example --subject "Quote request" --body "…" --attach brief.pdf

    Automailic' replies to Jane then land in her sandbox Inbox; --reply-latest answers them.
    """
    from email import policy as email_policy
    from email.parser import BytesParser

    from automailic.drivers.local import (
        INBOX,
        LocalMailboxNotFoundError,
        LocalMailStore,
        compose_local_message,
    )

    store = LocalMailStore(_sandbox_root(root))
    sender_address = _sandbox_address(sender, option="--from")
    recipients = list(to or [])
    references: list[str] = []
    if reply_latest:
        if in_reply_to:
            raise typer.BadParameter("use either --in-reply-to or --reply-latest", param_hint="--reply-latest")
        try:
            inbox = store.require(sender_address).records(INBOX)
        except LocalMailboxNotFoundError as exc:
            raise typer.BadParameter(str(exc), param_hint="--from") from exc
        if not inbox:
            raise typer.BadParameter(f"{sender_address} has no mail in its Inbox to reply to", param_hint="--reply-latest")
        latest = inbox[0]
        if not recipients:
            parent = BytesParser(policy=email_policy.default).parsebytes(
                store.mailbox(sender_address).raw_bytes(str(latest["id"])), headersonly=True
            )
            recipients = [str(parent.get("Reply-To") or "") or str(latest.get("from") or "")]
        parent_subject = str(latest.get("subject") or "")
        subject = subject or (parent_subject if parent_subject.lower().startswith("re:") else f"Re: {parent_subject}")
        in_reply_to = str(latest.get("message_id") or "") or None
        references = [*list(latest.get("references") or []), *([in_reply_to] if in_reply_to else [])]
    if not recipients:
        raise typer.BadParameter("give at least one --to (or use --reply-latest)", param_hint="--to")
    if subject is None:
        raise typer.BadParameter("--subject is required", param_hint="--subject")
    for value in [*recipients, *(cc or [])]:
        address = _sandbox_address(value, option="--to/--cc")
        mailbox = store.mailbox(address)
        if mailbox.exists():
            continue
        if not create:
            missing = LocalMailboxNotFoundError(address, store.root, store.addresses())
            raise typer.BadParameter(f"{missing} — pass --create to create it", param_hint="--to/--cc")
        mailbox.create()
    message = compose_local_message(
        sender=sender,
        to=recipients,
        cc=list(cc or []),
        subject=subject,
        text=body,
        html=html,
        attachments=list(attach or []),
        in_reply_to=in_reply_to,
        references=references,
    )
    result = store.send(message, sender_copy=sender_copy)
    dump_json(
        {
            "root": str(store.root),
            "message_id": result.message_id,
            "from": sender,
            "subject": subject,
            "sent_copy": result.sent_copy,
            "delivered": result.delivered,
            "external": result.external,
        }
    )


@mail_app.command("list")
def mail_list(
    address: str | None = typer.Option(None, "--address", help="Sandbox mailbox to list; omit to list the mailboxes."),
    folder: str = typer.Option("Inbox", "--folder", help="Inbox, Sent, Drafts, Archive, Junk, Deleted or a custom folder."),
    limit: int = typer.Option(50, "--limit", min=1, help="Newest messages to show."),
    root: Path | None = typer.Option(None, "--root", help=_SANDBOX_ROOT_HELP),
) -> None:
    """List sandbox mailboxes, or one folder's messages (newest first) with each .eml path."""
    from automailic.drivers.common import parse_rfc822_message
    from automailic.drivers.local import LocalMailStore
    from automailic.email import EmailNotFoundError

    store = LocalMailStore(_sandbox_root(root))
    if address is None:
        dump_json({"root": str(store.root), "mailboxes": store.addresses()})
        return
    try:
        mailbox = store.require(_sandbox_address(address, option="--address"))
        resolved = mailbox.resolve_folder(mailbox.read_index(), folder)
        rows = mailbox.records(resolved)
    except EmailNotFoundError as exc:
        raise typer.BadParameter(str(exc)) from exc
    messages: list[dict[str, object]] = []
    for row in rows[:limit]:
        parsed = parse_rfc822_message(str(row["id"]), mailbox.raw_bytes(str(row["id"])))
        messages.append(
            {
                **_sandbox_message_summary(mailbox, row),
                "flags": row.get("flags"),
                "labels": row.get("labels"),
                "attachments": [item.filename for item in parsed.attachments if item.disposition != "inline"],
            }
        )
    dump_json({"address": mailbox.address, "folder": resolved, "total": len(rows), "messages": messages})


# --- Claude Code bridge (docs/claude-code-bridge.md): `automailic apps …`, `automailic bridge …`
# and `automailic mcp-serve`. Kept in automailic.bridge.cli; registered here in one call.
from automailic.bridge.cli import register_cli as _register_bridge_cli  # noqa: E402

_register_bridge_cli(app)

# --- Local HTTPS (automailic.tls): `automailic tls status|trust|untrust`. Kept in automailic.tls_cli.
from automailic.tls_cli import register_cli as _register_tls_cli  # noqa: E402

_register_tls_cli(app)


def main() -> None:
    app()

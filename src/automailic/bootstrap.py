"""Runtime composition helpers for bootstrapping built-in services and tools."""

from __future__ import annotations

import inspect

import asyncio
import logging
from dataclasses import dataclass
from typing import Any

from automailic.domain import Mailbox

from automailic.agent_runtime import (
    AgentModelRunner,
    AgentRuntime,
    AgentRuntimeConfig,
    ConfiguredPydanticAIModelRunner,
    PydanticAIModelRunner,
)
from automailic.alert_tools import register_builtin_alert_tools
from automailic.url_tools import register_builtin_url_tools
from automailic.artifacts import ArtifactManager, register_builtin_artifact_tools
from automailic.search_tools import SearchService, register_search_tools
from automailic.rag_tools import register_rag_tools
from automailic.attachment_tools import AttachmentToolService, register_builtin_attachment_tools
from automailic.builtin_skills import register_builtin_skills
from automailic.conversation_manager import ConversationManager
from automailic.drivers.manager import AsyncPersistedMailboxDriverManager, PersistedMailboxDriverManager, ensure_async_driver_manager
from automailic.drivers.message_refs import MessageRefRecovery
from automailic.email_tools import EmailToolService, register_builtin_email_tools
from automailic.file_tools import FileToolService, register_builtin_file_tools
from automailic.spreadsheet_tools import SpreadsheetService, register_builtin_spreadsheet_tools
from automailic.persistence.base import AsyncPersistenceDriver, PersistenceDriver, ensure_async_persistence
from automailic.prompt_assembly import PromptAssembler, PromptTemplateStore
from automailic.rag.embedder import Embedder, EmbeddingConfig, build_embedder
from automailic.rag.index import SqliteVectorIndex, VectorIndex
from automailic.rag.indexer import RagIndexer
from automailic.program.migrate import migrate_rule_rows
from automailic.rules import ClassifyFn, RulesEngine
from automailic.conversation_manager.base import SummarizeFn
from automailic.message_digest import MessageDigest
from automailic.security import (
    AsyncEncryptingPersistenceDriver,
    EncryptingPersistenceDriver,
    SecretVault,
    InMemoryKeyProvider,
    resolve_key_provider,
)
from automailic.security.keyprovider import KEY_PROVIDER_ENV, MASTER_KEY_ENV
from automailic.security.backup import BackupService, RateLimitedSnapshotter
from automailic.backup_tools import BackupCoordinator, register_backup_tools
from automailic.security_tools import register_security_tools
from automailic.runtime_bootstrap import (
    AGENT_RUNTIME_CONFIG_KEY,
    EMBEDDING_CONFIG_KEY,
    AgentRuntimeBootstrapConfig,
    EmbeddingBootstrapConfig,
    embedding_secret_required,
)
from automailic.setup_tools import SetupService, register_builtin_setup_tools
from automailic.tool_framework import ToolRegistry
from automailic.vfs import VirtualFileSystem

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class RuntimeServices:
    persistence: AsyncPersistenceDriver
    conversation_manager: ConversationManager
    agent_runtime: AgentRuntime | None
    tool_registry: ToolRegistry
    driver_manager: AsyncPersistedMailboxDriverManager
    rules_engine: RulesEngine
    prompt_template_store: PromptTemplateStore
    prompt_assembler: PromptAssembler
    email_tool_service: EmailToolService
    attachment_tool_service: AttachmentToolService
    vfs: VirtualFileSystem
    file_tool_service: FileToolService
    spreadsheet_tool_service: SpreadsheetService
    artifact_manager: ArtifactManager
    setup_service: SetupService
    search_service: SearchService
    # RAG (Domain 09): the shared vector index + the indexer whose hook fires at ingest.
    # None when no co-located vector store could be built (e.g. in-memory/Postgres until a
    # PostgresVectorIndex lands) — RAG then degrades gracefully (search falls back).
    vector_index: VectorIndex | None = None
    rag_indexer: RagIndexer | None = None
    # Secret confidentiality (Domain 03 T03.E1): the vault behind the encrypting persistence
    # layer; held so per-tenant plaintext migration can run at bootstrap.
    secret_vault: SecretVault | None = None
    # Program backup (Domain 03 T03.E3): rate-limited local snapshots + on-request export/restore.
    backup_service: BackupService | None = None
    # Agentic file-drop import (T03.E5): opens drop-widget requests and fulfils them on upload.
    backup_coordinator: BackupCoordinator | None = None
    # Claude Code bridge (docs/claude-code-bridge.md): app registrations, delegated tasks,
    # headless-worker spawner. Typed loosely to keep this module's imports one-directional.
    bridge: Any | None = None
    # Whole-mailbox header catalog (mail_catalog.py): every message's sender, subject, date,
    # read state and list headers, for questions the ingested store can't answer.
    mail_catalog_service: Any | None = None
    delayed_action_service: Any | None = None
    # The AgentRuntimeConfig the runtime was built with, kept so refresh_agent_runtime
    # rebuilds the agent with the same limits instead of silently reverting to defaults.
    agent_runtime_config: AgentRuntimeConfig | None = None
    # One circuit breaker for decision-model calls (classify steps and policy checks), kept
    # across refresh_agent_runtime so a failing endpoint stays skipped (program_classifier.py).
    decision_breaker: Any | None = None


def build_runtime_services(
    persistence: PersistenceDriver,
    *,
    rules_engine: RulesEngine | None = None,
    driver_manager: PersistedMailboxDriverManager | None = None,
    model_runner: AgentModelRunner | None = None,
    agent_model: Any | None = None,
    agent_runtime_config: AgentRuntimeConfig | None = None,
) -> RuntimeServices:
    # Secret confidentiality (T03.E1): wrap the raw driver so secret-classified config is
    # enveloped at rest and resolves env-first. Everything downstream — sync readiness checks,
    # the driver manager, and the async layer — runs through this wrapper transparently. The
    # vault reads/writes the wrapped DEK on the *raw* driver, below this layer, to avoid recursion.
    # Idempotent: callers that pre-build a driver_manager must wrap first (see
    # build_encrypting_persistence) so the credential provider reads through the same layer.
    persistence = build_encrypting_persistence(persistence)
    secret_vault = persistence.vault
    async_persistence = ensure_async_persistence(persistence)
    active_rules_engine = rules_engine or RulesEngine(async_persistence)
    # Program backup (T03.E3): rate-limited local snapshots on rule changes + on-request export.
    backup_service = BackupService(async_persistence, secret_vault, backup_dir=_backup_dir(persistence))
    _snapshotter = RateLimitedSnapshotter(backup_service.write_snapshot)
    active_rules_engine.set_change_hook(_snapshotter.request)
    conversation_manager = ConversationManager(async_persistence, rules_engine=active_rules_engine)
    backup_coordinator = BackupCoordinator(async_persistence, conversation_manager, backup_service)
    tool_registry = ToolRegistry(async_persistence, conversation_manager, rules_engine=active_rules_engine)
    sync_driver_manager = driver_manager or PersistedMailboxDriverManager(persistence)
    active_driver_manager = ensure_async_driver_manager(sync_driver_manager)
    # A stored provider id is only a cached lookup; the Message-ID header is the identity.
    # Message calls whose id went stale (the message moved) find it again by Message-ID.
    active_driver_manager.set_message_ref_recovery(MessageRefRecovery(async_persistence))
    # A program's `move:` happens as the message arrives, through the mailbox's driver.
    conversation_manager.set_router(_program_router(active_driver_manager))
    conversation_manager.set_copier(_program_copier(active_driver_manager))
    conversation_manager.set_marker(_program_marker(active_driver_manager))
    from automailic.delayed_actions import DelayedActionService, DelayedActionStore, delayed_actions_path_for
    from automailic.ingest.contract import get_handoff

    async def _mail_handed_off(tenant_id: str) -> bool:
        return await get_handoff(async_persistence, tenant_id) is not None

    delayed_action_service = DelayedActionService(
        DelayedActionStore(delayed_actions_path_for(persistence)), active_driver_manager, handed_off=_mail_handed_off
    )
    # What `later:` is still waiting to do moves with the mailbox (docs/migration.md).
    backup_service.set_delayed_actions(delayed_action_service.store)
    conversation_manager.set_delayed_actions(delayed_action_service)
    tool_registry.set_readiness_provider(
        build_tool_readiness(async_persistence, active_driver_manager)
    )
    prompt_template_store = PromptTemplateStore(async_persistence)
    prompt_assembler = PromptAssembler(async_persistence, template_store=prompt_template_store)
    attachment_tool_service = AttachmentToolService(async_persistence, active_driver_manager)
    vfs = VirtualFileSystem(
        async_persistence, active_driver_manager, attachment_service=attachment_tool_service
    )
    file_tool_service = FileToolService(vfs)
    spreadsheet_tool_service = SpreadsheetService(vfs)
    email_tool_service = EmailToolService(
        async_persistence, conversation_manager, active_driver_manager, vfs=vfs
    )
    artifact_manager = ArtifactManager(async_persistence, tool_registry=tool_registry, vfs=vfs)

    # RAG wiring (Domain 09). The embedder is resolved per-tenant from current config at
    # call time (lazy — so an agent's embedding.configure takes effect with no refresh).
    async def embedder_provider(tenant_id: str) -> Embedder | None:
        return await build_tenant_embedder(async_persistence, tenant_id)

    vector_index = _build_vector_index(persistence)
    rag_indexer: RagIndexer | None = None
    if vector_index is not None:
        rag_indexer = RagIndexer(
            embedder_provider=embedder_provider, index=vector_index, persistence=async_persistence
        )
        # Index freshly-ingested mail (best-effort; no-op until embedding is configured).
        conversation_manager.set_message_index_hook(rag_indexer.index_message)
    search_service = SearchService(
        async_persistence,
        conversation_manager,
        active_driver_manager,
        embedder_provider=embedder_provider if vector_index is not None else None,
        vector_index=vector_index,
    )
    setup_service = SetupService(
        async_persistence,
        conversation_manager,
        tool_registry,
        rules_engine=active_rules_engine,
        prompt_template_store=prompt_template_store,
        driver_manager=active_driver_manager,
    )
    # MCP: warm sessions across tool calls (closed by the app lifespan / CLI) and a file sink
    # so documents/images MCP tools return land in the conversation's /workspace.
    setup_service.configure_mcp_runtime(pool=_build_mcp_pool(), artifact_manager=artifact_manager)
    active_model_runner = model_runner
    if active_model_runner is None and agent_model is not None:
        active_model_runner = PydanticAIModelRunner(agent_model, tool_registry)
    if active_model_runner is None and _has_ready_configured_agent_runtime(persistence):
        active_model_runner = ConfiguredPydanticAIModelRunner(async_persistence, tool_registry)
    agent_runtime = None
    if active_model_runner is not None:
        agent_runtime = AgentRuntime(
            async_persistence,
            conversation_manager,
            prompt_assembler,
            tool_registry,
            active_model_runner,
            rules_engine=active_rules_engine,
            config=agent_runtime_config,
            setup_service=setup_service,
        )
        conversation_manager.set_wake_dispatcher(agent_runtime.handle_trigger)
    # Classify steps run on the tenant's decision model when one is connected and checked,
    # else on the assistant's model (so a decision model alone can still classify); policy
    # `check`s are asked of the same decision model at call time.
    from automailic.program_classifier import DecisionBreaker, policy_check_runner

    decision_breaker = DecisionBreaker()
    conversation_manager.set_classifier(_program_classifier(active_model_runner, async_persistence, decision_breaker))
    conversation_manager.set_summarizer(_message_summarizer(active_model_runner))
    tool_registry.set_policy_check_runner(policy_check_runner(async_persistence, breaker=decision_breaker))
    return RuntimeServices(
        persistence=async_persistence,
        conversation_manager=conversation_manager,
        agent_runtime=agent_runtime,
        tool_registry=tool_registry,
        driver_manager=active_driver_manager,
        rules_engine=active_rules_engine,
        prompt_template_store=prompt_template_store,
        prompt_assembler=prompt_assembler,
        email_tool_service=email_tool_service,
        attachment_tool_service=attachment_tool_service,
        vfs=vfs,
        file_tool_service=file_tool_service,
        spreadsheet_tool_service=spreadsheet_tool_service,
        artifact_manager=artifact_manager,
        setup_service=setup_service,
        search_service=search_service,
        vector_index=vector_index,
        rag_indexer=rag_indexer,
        secret_vault=secret_vault,
        backup_service=backup_service,
        backup_coordinator=backup_coordinator,
        # Claude Code bridge (docs/claude-code-bridge.md).
        bridge=_build_bridge_service(persistence, async_persistence, conversation_manager, vfs),
        agent_runtime_config=agent_runtime_config,
        decision_breaker=decision_breaker,
        mail_catalog_service=_build_mail_catalog_service(persistence, active_driver_manager),
        delayed_action_service=delayed_action_service,
    )


def _build_mail_catalog_service(persistence: Any, driver_manager: Any) -> Any:
    from automailic.mail_catalog import MailCatalog, MailCatalogService, catalog_path_for

    return MailCatalogService(MailCatalog(catalog_path_for(persistence)), driver_manager)


def _build_bridge_service(persistence: Any, async_persistence: Any, conversation_manager: Any, vfs: Any) -> Any:
    """The Claude Code bridge; task dirs live beside a file-backed store (``<db dir>/bridge``)."""
    from automailic.bridge.service import BridgeService, default_bridge_dir

    return BridgeService(async_persistence, conversation_manager, vfs, data_dir=default_bridge_dir(persistence))


# --- Tool readiness: hide what cannot work in the current state ------------------
#
# Conservative by design: a requirement is reported UNMET only when we *know* it cannot
# be satisfied (no real mailbox at all, the mailbox's watch died on an auth error, the
# driver class lacks the capability, no embedding model configured). Unknown → met, so a
# probe hiccup never strips an agent of its tools.

_READINESS_CACHE_TTL_S = 20.0
# One cache per built probe (i.e. per runtime) — keyed on (tenant, mailbox) ids, which are
# not unique across runtimes/DBs in one process (tests, multi-runtime hosts). The module
# list only exists so ``invalidate_tool_readiness`` can reach every live cache.
_readiness_caches: list[dict[tuple[str, str], tuple[float, set[str]]]] = []

_CAPABILITY_REQUIREMENTS = {
    "mailbox:calendar": "calendar",
    "mailbox:contacts": "contacts",
    "mailbox:labels": "labels",
    "mailbox:search": "search",
}


def build_tool_readiness(persistence: AsyncPersistenceDriver, driver_manager: Any):
    """Build the ``ToolReadinessProvider`` for a runtime (see ``ToolDefinition.requires``)."""
    from automailic.drivers.manager import _normalize_provider, _resolve_connection_config
    from automailic.ingest.contract import WATCH_STATE_KEY, WATCH_STATE_SCOPE

    _readiness_cache: dict[tuple[str, str], tuple[float, set[str]]] = {}
    _readiness_caches.append(_readiness_cache)

    sync_manager = getattr(driver_manager, "sync_manager", None)
    if callable(sync_manager):
        sync_manager = sync_manager()
    elif sync_manager is None:
        sync_manager = driver_manager

    def _capabilities_for(tenant_id: str, mailbox: Mailbox) -> Any | None:
        """The driver class's static capabilities, from a cached connection when there is
        one, else an unconnected instance (no credentials needed). None = unknown."""
        cached = getattr(sync_manager, "_drivers", {}).get((tenant_id, mailbox.id))
        driver = cached
        if driver is None:
            try:
                sync_persistence = getattr(sync_manager, "_persistence", None)
                if sync_persistence is None:
                    return None
                connection = _resolve_connection_config(sync_persistence, mailbox)
                provider_key = _normalize_provider(connection.provider or mailbox.provider)
                builder = getattr(sync_manager, "_provider_builders", {}).get(provider_key)
                if builder is None:
                    return "unsupported"
                credential_provider = sync_manager._credential_provider_factory(tenant_id)
                driver = builder(mailbox, connection, credential_provider)
            except Exception:  # noqa: BLE001
                return None
        get_caps = getattr(driver, "get_capabilities", None)
        if get_caps is None:
            return None
        try:
            return get_caps()
        except Exception:  # noqa: BLE001
            return None

    async def _mailbox_dead(tenant_id: str, mailbox_id: str) -> bool:
        raw = await persistence.get_config(
            tenant_id, WATCH_STATE_KEY, scope_type=WATCH_STATE_SCOPE, scope_id=mailbox_id
        )
        if not isinstance(raw, dict):
            return False
        return raw.get("enabled") is False and bool(raw.get("last_error"))

    async def probe(tenant_id: str, mailbox: Mailbox) -> set[str]:
        import time

        key = (tenant_id, mailbox.id)
        now = time.monotonic()
        hit = _readiness_cache.get(key)
        if hit is not None and now - hit[0] < _READINESS_CACHE_TTL_S:
            return set(hit[1])

        unmet: set[str] = set()
        if mailbox.provider == "system" or mailbox.settings.get("system_mailbox"):
            candidates = [
                m for m in await persistence.list_mailboxes(tenant_id)
                if m.provider != "system" and not m.settings.get("system_mailbox")
            ]
        else:
            candidates = [mailbox]

        usable: list[Mailbox] = []
        for candidate in candidates:
            if await _mailbox_dead(tenant_id, candidate.id):
                continue
            if _capabilities_for(tenant_id, candidate) == "unsupported":
                continue
            usable.append(candidate)
        if not usable:
            unmet.add("mailbox")
            unmet.update(_CAPABILITY_REQUIREMENTS)
        else:
            caps = [c for c in (_capabilities_for(tenant_id, m) for m in usable) if c is not None and c != "unsupported"]
            if caps:
                for requirement, attribute in _CAPABILITY_REQUIREMENTS.items():
                    values = [getattr(c, attribute, None) for c in caps]
                    if all(v in (False, None, "none") for v in values):
                        unmet.add(requirement)

        if await build_tenant_embedder(persistence, tenant_id) is None:
            unmet.add("embedding")

        _readiness_cache[key] = (now, set(unmet))
        return unmet

    return probe


def invalidate_tool_readiness(tenant_id: str | None = None) -> None:
    """Drop cached readiness (call after a mailbox connects / an embedder is configured)."""
    for cache in _readiness_caches:
        if tenant_id is None:
            cache.clear()
            continue
        for key in [k for k in cache if k[0] == tenant_id]:
            cache.pop(key, None)


def _build_vector_index(persistence: PersistenceDriver) -> SqliteVectorIndex | None:
    """A vector store co-located with the persistence DB. Today only the SQLite-backed
    index exists, so we derive a sibling ``*.rag.db`` from a file-backed SQLite driver.
    For in-memory or Postgres persistence there is no co-located store yet (a
    PostgresVectorIndex is the proper path), so RAG stays disabled and degrades gracefully."""
    db_path = getattr(persistence, "_db_path", None)
    if not isinstance(db_path, str) or db_path == ":memory:":
        return None
    from pathlib import Path

    return SqliteVectorIndex(Path(db_path).with_suffix(".rag.db"))


def _build_key_provider(persistence: PersistenceDriver):
    """The operational root for the vault (§3.1), picked across the KeyProvider tiers:
    env-injected master key → opt-in OS keychain → ``0600`` file → in-memory (T03.E2)."""
    db_path = getattr(persistence, "_db_path", None)
    return resolve_key_provider(db_path if isinstance(db_path, str) else None)


def _backup_dir(persistence: PersistenceDriver):
    """The local snapshot directory beside a file-backed store (``<db dir>/backups``); ``None`` for
    in-memory / Postgres, where the rate-limited local snapshot is skipped (export still works)."""
    from pathlib import Path

    db_path = getattr(persistence, "_db_path", None)
    if not isinstance(db_path, str) or db_path == ":memory:":
        return None
    return Path(db_path).parent / "backups"


def build_encrypting_persistence(persistence: PersistenceDriver) -> EncryptingPersistenceDriver:
    """Wrap a raw sync driver so secret-classified config is enveloped at rest (§3). Idempotent.

    Callers that pre-build a ``driver_manager`` (so its credential provider can read decrypted
    credentials) must wrap the driver with this **before** constructing the manager, then pass the
    same wrapped driver to ``build_runtime_services`` (which detects the wrapper and won't re-wrap).
    """
    if isinstance(persistence, EncryptingPersistenceDriver):
        return persistence
    vault = SecretVault(_build_key_provider(persistence), persistence)
    return EncryptingPersistenceDriver(persistence, vault)


async def build_async_encrypting_persistence(async_driver: Any) -> AsyncEncryptingPersistenceDriver:
    """Wrap a natively-async driver so secret-classified config is enveloped at rest (T14.D1 / G6).

    Use this when deploying against ``PostgresAsyncPersistenceDriver`` instead of SQLite.  The
    returned ``AsyncEncryptingPersistenceDriver`` is already async and can be used directly anywhere
    an ``AsyncPersistenceDriver`` is expected — no further ``ensure_async_persistence`` wrapping is
    needed (``ensure_async_persistence`` detects it as already-async via ``list_tenants`` being a
    coroutine).

    The vault's DEK metadata is managed via ``_AsyncDekStore`` (an in-memory cache pre-loaded
    from the async driver) — the vault itself remains synchronous. The key provider resolves via
    env-key → keychain → file tiers, same as the sync path; async drivers (Postgres) have no
    ``_db_path`` so the env-key or keychain tiers are required.
    Idempotent: a driver already wrapped by ``AsyncEncryptingPersistenceDriver`` is returned as-is.
    """
    if isinstance(async_driver, AsyncEncryptingPersistenceDriver):
        return async_driver
    # The key provider for async drivers falls back to ``resolve_key_provider(None)`` because
    # async drivers (Postgres) have no ``_db_path`` attribute — env-key or keychain tiers are used.
    key_provider = resolve_key_provider(getattr(async_driver, "_db_path", None))
    if isinstance(key_provider, InMemoryKeyProvider) and _is_durable_external_driver(async_driver):
        # A durable database encrypted under a root key that dies with this process would
        # make every stored secret unreadable after the next restart. Refuse to start.
        raise RuntimeError(
            "No durable root key for a Postgres-backed deployment: set "
            f"{MASTER_KEY_ENV} (base64, 32 bytes) or {KEY_PROVIDER_ENV}=keychain. "
            "Refusing to encrypt secrets under an in-memory key that would be lost on restart."
        )
    return await AsyncEncryptingPersistenceDriver.create(async_driver, key_provider)


def _is_durable_external_driver(driver: Any) -> bool:
    # Without psycopg (the "postgres" extra) no Postgres driver can exist to be checked.
    try:
        from automailic.persistence.postgres_async import PostgresAsyncPersistenceDriver  # noqa: PLC0415
    except ImportError:
        return False
    return isinstance(driver, PostgresAsyncPersistenceDriver)


async def build_tenant_embedder(persistence: AsyncPersistenceDriver, tenant_id: str) -> Embedder | None:
    """Resolve the embedder for *tenant_id* from current embedding config, or None when
    embedding isn't configured / lacks its key. (Dimensions need not be locked to embed —
    healthcheck locks them for the column-size contract; embedding itself just needs creds.)"""
    raw = await persistence.get_config(tenant_id, EMBEDDING_CONFIG_KEY)
    if raw is None:
        return None
    try:
        config = EmbeddingBootstrapConfig.model_validate(raw)
    except Exception:
        return None
    if not config.enabled:
        return None
    raw_secret = await persistence.get_config(tenant_id, config.secret_ref)
    secret = raw_secret if isinstance(raw_secret, str) and raw_secret.strip() else None
    if secret is None and embedding_secret_required(config.base_url):
        return None
    return build_embedder(
        EmbeddingConfig(
            base_url=config.base_url,
            model=config.model,
            api_key=secret,
            provider=str(config.provider),
            timeout_s=config.timeout_s,
            input_type=config.input_type,
            dimensions=config.dimensions,
        )
    )


async def reconcile_rag(runtime: RuntimeServices, tenant_id: str | None = None) -> dict[str, object]:
    """Backfill the vector index from the stored corpus (ops / CLI entrypoint). No-op when
    RAG isn't wired or embedding isn't configured. Returns per-tenant index stats."""
    if runtime.rag_indexer is None:
        return {}
    tenant_ids = [tenant_id] if tenant_id else [t.id for t in await runtime.persistence.list_tenants()]
    results: dict[str, object] = {}
    for tid in tenant_ids:
        stats = await runtime.rag_indexer.reconcile(tid)
        results[tid] = {"scanned": stats.scanned, "indexed": stats.indexed, "skipped": stats.skipped, "failed": stats.failed}
    return results


async def rotate_operational_root(runtime: RuntimeServices) -> int:
    """Re-wrap all tenant DEKs under a fresh operational root (T03.E4 ``rotate_kek``; ops/CLI
    entrypoint). Deployment-wide. Returns the number of tenant DEKs re-wrapped (0 if no vault)."""
    if runtime.secret_vault is None:
        return 0
    return await asyncio.to_thread(runtime.secret_vault.rotate_kek)


async def rotate_tenant_dek(runtime: RuntimeServices, tenant_id: str) -> int:
    """Re-encrypt one tenant's secrets under a fresh DEK (T03.E4 ``rotate_dek``; ops/CLI
    entrypoint). Returns the number of secrets re-encrypted (0 if no vault)."""
    if runtime.secret_vault is None:
        return 0
    return await asyncio.to_thread(runtime.secret_vault.rotate_dek, tenant_id)


def _has_ready_configured_agent_runtime(persistence: PersistenceDriver) -> bool:
    for tenant in persistence.list_tenants():
        if _tenant_has_ready_agent_runtime(persistence, tenant.id):
            return True
    return False


def _tenant_has_ready_agent_runtime(persistence: PersistenceDriver, tenant_id: str) -> bool:
    raw_definition = persistence.get_config(tenant_id, AGENT_RUNTIME_CONFIG_KEY)
    if raw_definition is None:
        return False
    try:
        definition = AgentRuntimeBootstrapConfig.model_validate(raw_definition)
    except Exception:
        return False
    if not definition.enabled:
        return False
    raw_secret = persistence.get_config(tenant_id, definition.secret_ref)
    return isinstance(raw_secret, str) and bool(raw_secret.strip())


def _program_router(driver_manager: Any) -> Any:
    """Adapt the driver manager to the conversation manager's router: move one message
    to a folder (by name; drivers resolve names) at the provider."""

    async def route(tenant_id: str, mailbox_id: str, provider_message_id: str, folder: str) -> str | None:
        driver = await driver_manager.get_driver(tenant_id, mailbox_id)
        mapped = getattr(driver, "move_messages_mapped", None)
        if mapped is not None:  # says where the message went, so a `later:` can follow it
            result = mapped(mailbox_id, [provider_message_id], folder)
            mapping = await result if inspect.isawaitable(result) else result
            return (mapping or {}).get(provider_message_id)
        result = driver.move_message(mailbox_id, provider_message_id, folder)
        if inspect.isawaitable(result):
            await result
        return None

    return route


def _program_copier(driver_manager: Any) -> Any:
    """A program's `copy:`: put a copy of one message in a folder at the provider."""

    async def copy(tenant_id: str, mailbox_id: str, provider_message_id: str, folder: str) -> str | None:
        driver = await driver_manager.get_driver(tenant_id, mailbox_id)
        method = getattr(driver, "copy_message", None)
        if method is None:
            raise RuntimeError("this mailbox can't copy messages")
        result = method(mailbox_id, provider_message_id, folder)
        return await result if inspect.isawaitable(result) else result

    return copy


def _program_marker(driver_manager: Any) -> Any:
    """A program's `mark:`: set read/starred on one message at the provider."""

    async def mark(tenant_id: str, mailbox_id: str, provider_message_id: str, flags: dict[str, bool]) -> None:
        driver = await driver_manager.get_driver(tenant_id, mailbox_id)
        result = driver.set_flags(mailbox_id, provider_message_id, flags)
        if inspect.isawaitable(result):
            await result

    return mark


def _program_classifier(model_runner: Any, persistence: Any, breaker: Any = None) -> "ClassifyFn":
    """The program executor's ``(spec, text)`` classify function (the conversation manager
    binds the tenant per call): the tenant's decision model when one is connected and has
    passed its check, else the assistant's model runner ``classify`` (``model_runner`` may be
    None: then only a decision model can run classify steps). See program_classifier.py."""
    from automailic.program_classifier import ProgramClassifier

    return ProgramClassifier(persistence, getattr(model_runner, "classify", None), breaker=breaker)


def _message_summarizer(model_runner: Any) -> "SummarizeFn | None":
    """The conversation manager's ``(tenant_id, prompt)`` summarize function for "smart"
    ingestion (message_digest.py), or None when no model runner can write one."""
    summarize = getattr(model_runner, "summarize_message", None)
    if summarize is None:
        return None

    async def run(tenant_id: str, prompt: str) -> "MessageDigest":
        return await summarize(tenant_id=tenant_id, prompt=prompt)

    return run


async def refresh_agent_runtime(runtime: RuntimeServices) -> None:
    active_model_runner: AgentModelRunner | None = None
    for tenant in await runtime.persistence.list_tenants():
        raw_definition = await runtime.persistence.get_config(tenant.id, AGENT_RUNTIME_CONFIG_KEY)
        if raw_definition is None:
            continue
        try:
            definition = AgentRuntimeBootstrapConfig.model_validate(raw_definition)
        except Exception:
            continue
        if not definition.enabled:
            continue
        raw_secret = await runtime.persistence.get_config(tenant.id, definition.secret_ref)
        if isinstance(raw_secret, str) and raw_secret.strip():
            active_model_runner = ConfiguredPydanticAIModelRunner(runtime.persistence, runtime.tool_registry)
            break

    if active_model_runner is None:
        runtime.agent_runtime = None
        runtime.conversation_manager.set_wake_dispatcher(None)
        runtime.conversation_manager.set_classifier(
            _program_classifier(None, runtime.persistence, runtime.decision_breaker)
        )
        runtime.conversation_manager.set_summarizer(None)
        return

    runtime.agent_runtime = AgentRuntime(
        runtime.persistence,
        runtime.conversation_manager,
        runtime.prompt_assembler,
        runtime.tool_registry,
        active_model_runner,
        rules_engine=runtime.rules_engine,
        config=runtime.agent_runtime_config,
        setup_service=runtime.setup_service,
    )
    runtime.conversation_manager.set_wake_dispatcher(runtime.agent_runtime.handle_trigger)
    runtime.conversation_manager.set_classifier(
        _program_classifier(active_model_runner, runtime.persistence, runtime.decision_breaker)
    )
    runtime.conversation_manager.set_summarizer(_message_summarizer(active_model_runner))


async def bootstrap_tenant(runtime: RuntimeServices, tenant_id: str) -> None:
    # Encrypt any pre-existing plaintext secrets in place (idempotent; no-op once migrated).
    if runtime.secret_vault is not None:
        await asyncio.to_thread(runtime.secret_vault.migrate_tenant, tenant_id)
    await register_builtin_email_tools(runtime.tool_registry, tenant_id, runtime.email_tool_service, persist=False)
    await register_builtin_attachment_tools(runtime.tool_registry, tenant_id, runtime.attachment_tool_service, persist=False)
    await register_builtin_file_tools(runtime.tool_registry, tenant_id, runtime.file_tool_service, persist=False)
    await register_builtin_spreadsheet_tools(runtime.tool_registry, tenant_id, runtime.spreadsheet_tool_service, persist=False)
    await register_builtin_artifact_tools(runtime.tool_registry, tenant_id, runtime.artifact_manager, persist=False)
    await register_builtin_alert_tools(runtime.tool_registry, tenant_id, persist=False)
    await register_builtin_url_tools(runtime.tool_registry, tenant_id, persist=False)
    await register_builtin_setup_tools(runtime.tool_registry, tenant_id, runtime.setup_service, persist=False)
    await register_search_tools(runtime.tool_registry, tenant_id, runtime.search_service, persist=False)
    if runtime.mail_catalog_service is not None:
        from automailic.catalog_tools import CatalogToolService, register_catalog_tools  # noqa: PLC0415

        await register_catalog_tools(
            runtime.tool_registry,
            tenant_id,
            CatalogToolService(runtime.mail_catalog_service, runtime.email_tool_service),
            persist=False,
        )
        from automailic.batch_tools import BatchService, register_batch_tools  # noqa: PLC0415

        batch_service = BatchService(runtime.mail_catalog_service, runtime.driver_manager, runtime.email_tool_service)
        await register_batch_tools(runtime.tool_registry, tenant_id, batch_service, persist=False)
        from automailic.plan_tools import PlanService, register_plan_tools  # noqa: PLC0415

        await register_plan_tools(
            runtime.tool_registry,
            tenant_id,
            PlanService(
                runtime.mail_catalog_service,
                batch_service,
                runtime.rules_engine,
                runtime.email_tool_service,
                runtime.delayed_action_service,
            ),
            persist=False,
        )
    if runtime.delayed_action_service is not None:
        from automailic.delayed_actions import register_delayed_action_tools  # noqa: PLC0415

        await register_delayed_action_tools(
            runtime.tool_registry, tenant_id, runtime.delayed_action_service, runtime.email_tool_service, persist=False
        )
    if runtime.backup_coordinator is not None:
        await register_backup_tools(runtime.tool_registry, tenant_id, runtime.backup_coordinator, persist=False)
    if runtime.secret_vault is not None:
        await register_security_tools(runtime.tool_registry, tenant_id, runtime.secret_vault, persist=False)
    if runtime.rag_indexer is not None:
        await register_rag_tools(runtime.tool_registry, tenant_id, runtime.rag_indexer, persist=False)
    # Register built-in skill bundles (idempotent) so secondary built-in tool groups
    # are progressively disclosed via skill activation rather than injected every turn.
    await register_builtin_skills(runtime.setup_service, tenant_id)
    # Claude Code bridge: claude_code.* + apps.* tools behind the builtin.claude_code skill.
    if runtime.bridge is not None:
        from automailic.bridge.tools import register_bridge_tools

        await register_bridge_tools(
            runtime.tool_registry, tenant_id, runtime.bridge, runtime.setup_service, persist=False
        )
    # --- mcp oauth --- mcp.sign_in / mcp.sign_out / mcp.auth_status (Integrations skill)
    from automailic.setup.mcp_oauth_tools import register_mcp_oauth_tools

    await register_mcp_oauth_tools(runtime.tool_registry, tenant_id, runtime.setup_service, persist=False)
    # --- end mcp oauth ---
    # --- file send policy --- files sent to outside tools ask first: the gate's policy reader
    # and mcp.set_file_policy (setup/file_policy.py); connections.list / connections.check give
    # the assistant everything the Connections screen does (setup/connection_tools.py).
    from automailic.setup.connection_tools import register_connection_tools
    from automailic.setup.file_policy import register_file_policy_tools

    await register_file_policy_tools(runtime.tool_registry, tenant_id, runtime.setup_service, persist=False)
    await register_connection_tools(runtime.tool_registry, tenant_id, runtime, persist=False)
    # --- end file send policy ---
    # Decision models: decision.configure / decision.healthcheck (builtin.connect_decision_model).
    from automailic.setup.decision_model import register_decision_model_tools

    await register_decision_model_tools(runtime.tool_registry, tenant_id, runtime.setup_service, persist=False)
    # Re-bind executors for any persisted MCP-server tools (executors are in-memory only).
    await runtime.setup_service.reattach_mcp_executors(tenant_id)
    # One-time: fold priority-cascade rule rows (and persisted classifier specs) into
    # the org / mailbox programs. Idempotent; never overwrites an existing program.
    try:
        await migrate_rule_rows(runtime.persistence, tenant_id)
    except Exception:  # noqa: BLE001 - a migration hiccup must not block startup
        logger.exception("rule -> program migration failed for tenant %s", tenant_id)
    # And for generated (template/constant) custom tools, including ones registered via
    # tools.register with a declarative body.
    await runtime.setup_service.reattach_generated_tool_executors(tenant_id)
    # Operator approval decisions (apply_approval_default / change-sets) outlive the
    # in-memory re-registration of built-in tools above.
    await runtime.setup_service.reapply_approval_overrides(tenant_id)


def _build_mcp_pool() -> Any | None:
    """The shared MCP session pool (None when the MCP client stack isn't installed —
    MCP tools then fall back to one-shot connections)."""
    try:
        from automailic.mcp_runtime import McpConnectionPool
    except ImportError:  # pragma: no cover - mcp is a pydantic-ai[mcp] dependency
        return None
    return McpConnectionPool()


async def bootstrap_all_tenants(runtime: RuntimeServices) -> None:
    await runtime.tool_registry.refresh_registry()
    for tenant in await runtime.persistence.list_tenants():
        await bootstrap_tenant(runtime, tenant.id)
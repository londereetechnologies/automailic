"""HTTP routes for the config surface (split out of api/app.py)."""

from __future__ import annotations

import logging
import base64

import automailic.audit as _audit  # T14.C1 — config-write audit hook
from automailic.alerts import AggregateRule, AudienceSpec
from automailic.api.visibility import ConversationVisibility  # Domain 14 — org_admin gate for the admin overview
from automailic.api.config_authority import require_mailbox_setup_authority, require_secure_input_authority  # Wave 2
from automailic.api.models import AgentRuntimeBootstrapRequest, AggregateRuleRequest, BackupExportRequest, BackupImportRequest, BrandingUpdateRequest, DecisionBootstrapRequest, DecisionSecretRequest, EmbeddingBootstrapRequest, EmbeddingSecretRequest, McpServerRegisterRequest, RuleCreateRequest, RuleTestRequest, RuleUpdateRequest, SecureInputBundleRequest, SecureInputProvisionRequest, SkillCreateRequest, ToolRegisterRequest, ToolScopeRequest
from automailic.bootstrap import refresh_agent_runtime
from automailic.branding import BRANDING_CONFIG_KEY, merge_branding, sanitize_branding_update
from automailic.contacts import ContactService
from automailic.events import generate_event_id
from automailic.ingest.contract import HANDOFF_CONFIG_KEY
from automailic.program import parse_scope_ref
from automailic.rules import RuleEvaluationContext
from automailic.setup_tools import MailboxConfigurationRequest, SetupStatus, SkillDefinition, ToolRegistrationManifest
from automailic.tool_framework import ToolUnavailableError, ToolValidationError
from fastapi import HTTPException, Header, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field

logger = logging.getLogger(__name__)


class ProgramPutRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str
    scope: str | None = None
    dry_run: bool = False
    # Steps this save deletes on purpose; a save that drops unlisted steps is refused.
    remove_steps: list[str] = Field(default_factory=list)


class ProgramStepRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    step: str | dict[str, object]
    scope: str | None = None
    after: str | None = None
    before: str | None = None
    dry_run: bool = False


class SetupCompletionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    complete: bool


class ProgramExplainRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message_id: str | None = None
    conversation_id: str | None = None
    context: dict[str, object] | None = None
    scope: str | None = None


class McpImportRequest(BaseModel):
    """A Claude Code .mcp.json / Claude Desktop config: inline (object or JSON text) or a
    server-local file path."""

    model_config = ConfigDict(extra="forbid")

    config: dict[str, object] | str | None = None
    path: str | None = None
    project_dir: str | None = None
    only: list[str] | None = None
    overwrite: bool = False


def _parse_optional_scope(scope: str | None):
    if scope in (None, ""):
        return None
    try:
        return parse_scope_ref(scope)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


def register(app, deps):
    @app.get("/api/aggregate-rules")
    async def list_aggregate_rules(
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        rules = await deps.aggregate_monitor.list_rules(resolved_tenant_id)
        return {"aggregate_rules": [r.model_dump(mode="json") for r in rules]}

    @app.post("/api/aggregate-rules")
    async def create_aggregate_rule(
        payload: AggregateRuleRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        await ConversationVisibility(deps).require_workspace_manager(request, resolved_tenant_id)  # Wave 2: workspace managers only
        try:
            rule = AggregateRule(
                id=f"agg_{generate_event_id()}",
                name=payload.name,
                category=payload.category,
                metric=payload.metric,
                threshold=payload.threshold,
                severity=payload.severity,
                audience=AudienceSpec(kind=payload.audience_kind, ref=payload.audience_ref),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        created = await deps.aggregate_monitor.upsert_rule(resolved_tenant_id, rule)
        return {"aggregate_rule": created.model_dump(mode="json")}

    @app.delete("/api/aggregate-rules/{rule_id}")
    async def delete_aggregate_rule(
        rule_id: str,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        await ConversationVisibility(deps).require_workspace_manager(request, resolved_tenant_id)  # Wave 2: workspace managers only
        deleted = await deps.aggregate_monitor.delete_rule(resolved_tenant_id, rule_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="aggregate rule not found")
        return {"deleted": True}

    @app.get("/api/admin/overview")
    async def get_admin_overview(
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        # Domain 14: tenant-wide approvals + recent conversations — org_admin (or the trusted host) only.
        await ConversationVisibility(deps).require_org_admin(request, resolved_tenant_id)
        return await deps.admin_overview_payload(resolved_tenant_id)

    @app.get("/api/config/status")
    async def config_status(request: Request, tenant_id: str = Header(default=None, alias="X-Tenant-Id")) -> dict[str, object] | SetupStatus:  # type: ignore[assignment]
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        return (await deps.get_runtime(request).setup_service.get_status(resolved_tenant_id)).model_dump(mode="json")

    @app.get("/api/setup/status")
    async def setup_status(request: Request, tenant_id: str = Header(default=None, alias="X-Tenant-Id")) -> dict[str, object] | SetupStatus:  # type: ignore[assignment]
        return await config_status(request, tenant_id)

    # --- The "setup complete" switch (setup/onboarding.py, docs/claude-admin-console.md §7):
    # a person flips it here or through the assistant's approval-gated tool; apps never can
    # (no bridge route reaches /api/setup). Reopening works the same way.
    @app.get("/api/setup/completion")
    async def get_setup_completion(request: Request, tenant_id: str = Header(default=None, alias="X-Tenant-Id")) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        return (await deps.get_runtime(request).setup_service.get_onboarding(resolved_tenant_id)).summary()

    @app.post("/api/setup/completion")
    async def set_setup_completion(
        payload: SetupCompletionRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        await ConversationVisibility(deps).require_workspace_manager(request, resolved_tenant_id)
        session = getattr(request.state, "session_record", None)
        user_id = session.user_id if session is not None else await deps._acting_user_id(resolved_tenant_id)
        state = await deps.get_runtime(request).setup_service.set_setup_complete(
            resolved_tenant_id, payload.complete, actor_user_id=user_id
        )
        return state.summary()

    @app.get("/api/config/branding")
    async def get_branding(
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        stored = await deps.async_persistence.get_config(resolved_tenant_id, BRANDING_CONFIG_KEY)
        return {"branding": merge_branding(stored)}

    @app.post("/api/config/branding")
    async def update_branding(
        payload: BrandingUpdateRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        await ConversationVisibility(deps).require_workspace_manager(request, resolved_tenant_id)  # Wave 2: workspace managers only
        stored = await deps.async_persistence.get_config(resolved_tenant_id, BRANDING_CONFIG_KEY)
        merged = merge_branding(stored)
        merged.update(sanitize_branding_update(payload.model_dump(exclude_none=True)))
        await deps.async_persistence.set_config(resolved_tenant_id, BRANDING_CONFIG_KEY, merged)
        # T14.C1 — audit config write
        _audit.get_writer().config_write(resolved_tenant_id, "api", BRANDING_CONFIG_KEY)
        return {"branding": merged}

    @app.get("/api/contacts/autocomplete")
    async def contacts_autocomplete(
        request: Request,
        mailbox_id: str = Query(...),
        q: str = Query(default=""),
        limit: int = Query(default=10, ge=1, le=50),
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        """T05.B1: ranked address-book autocomplete (provider + local history)."""
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        service = ContactService(deps.async_persistence, deps.async_driver_manager)
        contacts = await service.search(resolved_tenant_id, mailbox_id, q, limit=limit)
        return {"contacts": [contact.model_dump(mode="json") for contact in contacts]}

    @app.get("/api/setup/secure-input-requests")
    async def list_secure_input_requests(
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        return {
            "requests": await deps.get_runtime(request).setup_service.list_secure_input_request_summaries(resolved_tenant_id)
        }

    @app.get("/api/config/agent-runtime")
    async def get_agent_runtime_bootstrap(
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        return (
            await deps.get_runtime(request).setup_service.get_agent_runtime_bootstrap_summary(resolved_tenant_id)
        ).model_dump(mode="json")

    @app.get("/api/setup/agent-runtime")
    async def get_setup_agent_runtime_bootstrap(
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        return await get_agent_runtime_bootstrap(request, tenant_id)

    @app.post("/api/config/agent-runtime")
    async def configure_agent_runtime_bootstrap(
        payload: AgentRuntimeBootstrapRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        await ConversationVisibility(deps).require_workspace_manager(request, resolved_tenant_id)  # Wave 2: workspace managers only
        summary = await deps.get_runtime(request).setup_service.configure_agent_runtime_bootstrap(
            resolved_tenant_id,
            enabled=payload.enabled,
            provider=payload.provider,
            model=payload.model,
            base_url=payload.base_url,
            actor="api.config.agent-runtime",
            source_kind="user",
        )
        await refresh_agent_runtime(deps.get_runtime(request))
        return summary.model_dump(mode="json")

    @app.post("/api/setup/agent-runtime")
    async def configure_setup_agent_runtime_bootstrap(
        payload: AgentRuntimeBootstrapRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        return await configure_agent_runtime_bootstrap(payload, request, tenant_id)

    @app.get("/api/config/embedding")
    async def get_embedding_bootstrap(
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        runtime = deps.get_runtime(request)
        payload = (
            await runtime.setup_service.get_embedding_bootstrap_summary(resolved_tenant_id)
        ).model_dump(mode="json")
        # Index health (T09.7): how many vector rows exist for this tenant, and whether a
        # vector store is even wired. Surfaced here so the embedding status UI can show
        # "N chunks indexed" alongside the config — the operator's window into RAG health.
        index = runtime.vector_index
        payload["index_wired"] = index is not None
        payload["indexed_count"] = (await index.count(resolved_tenant_id)) if index is not None else 0
        return payload

    @app.post("/api/config/embedding")
    async def configure_embedding_bootstrap(
        payload: EmbeddingBootstrapRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        await ConversationVisibility(deps).require_workspace_manager(request, resolved_tenant_id)  # Wave 2: workspace managers only
        summary = await deps.get_runtime(request).setup_service.configure_embedding_bootstrap(
            resolved_tenant_id,
            enabled=payload.enabled,
            provider=payload.provider,
            model=payload.model,
            base_url=payload.base_url,
            dimensions=payload.dimensions,
            input_type=payload.input_type,
            timeout_s=payload.timeout_s,
            actor="api.config.embedding",
            source_kind="user",
        )
        return summary.model_dump(mode="json")

    @app.post("/api/config/embedding/secret")
    async def provide_embedding_secret(
        payload: EmbeddingSecretRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        await ConversationVisibility(deps).require_workspace_manager(request, resolved_tenant_id)  # Wave 2: workspace managers only
        summary = await deps.get_runtime(request).setup_service.provide_embedding_secret(
            resolved_tenant_id,
            payload.value,
            actor="api.config.embedding",
            source_kind="user",
        )
        return summary.model_dump(mode="json")

    # Decision models (setup/decision_model.py): the small classifier that runs classify steps
    # and policy checks. Same shape as the embedding endpoints; writes are workspace managers only.
    @app.get("/api/config/decision")
    async def get_decision_bootstrap(
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        summary = await deps.get_runtime(request).setup_service.get_decision_bootstrap_summary(resolved_tenant_id)
        return summary.model_dump(mode="json")

    @app.post("/api/config/decision")
    async def configure_decision_bootstrap(
        payload: DecisionBootstrapRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        await ConversationVisibility(deps).require_workspace_manager(request, resolved_tenant_id)
        try:
            summary = await deps.get_runtime(request).setup_service.configure_decision_bootstrap(
                resolved_tenant_id,
                enabled=payload.enabled,
                provider=payload.provider,
                model=payload.model,
                base_url=payload.base_url,
                timeout_s=payload.timeout_s,
                actor="api.config.decision",
                source_kind="user",
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return summary.model_dump(mode="json")

    @app.post("/api/config/decision/secret")
    async def provide_decision_secret(
        payload: DecisionSecretRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        await ConversationVisibility(deps).require_workspace_manager(request, resolved_tenant_id)
        summary = await deps.get_runtime(request).setup_service.provide_decision_secret(
            resolved_tenant_id, payload.value, actor="api.config.decision", source_kind="user"
        )
        return summary.model_dump(mode="json")

    @app.post("/api/config/decision/check")
    async def check_decision_model(
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        await ConversationVisibility(deps).require_workspace_manager(request, resolved_tenant_id)
        summary = await deps.get_runtime(request).setup_service.healthcheck_decision(resolved_tenant_id)
        return summary.model_dump(mode="json")

    @app.get("/api/backups/requests")
    async def list_backup_requests(
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        """Pending file-drop requests so the UI can render drop widgets on (re)load (T03.E5)."""
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        coordinator = deps.get_runtime(request).backup_coordinator
        if coordinator is None:
            return {"requests": []}
        pending = await coordinator.list_pending(resolved_tenant_id)
        return {"requests": [item.model_dump(mode="json") for item in pending]}

    @app.post("/api/backups/import")
    async def import_backup(
        payload: BackupImportRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        """Fulfil a file-drop import: decode the dropped file, restore it, wake the agent."""
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        await ConversationVisibility(deps).require_workspace_manager(request, resolved_tenant_id)  # Wave 2: workspace managers only
        coordinator = deps.get_runtime(request).backup_coordinator
        if coordinator is None:
            raise ToolUnavailableError("backup import is not available on this deployment")
        try:
            data = base64.b64decode(payload.file_base64)
        except Exception as exc:  # noqa: BLE001
            raise ToolValidationError("file_base64 is not valid base64") from exc
        outcome = await coordinator.fulfil_import(
            resolved_tenant_id,
            payload.request_id,
            data=data,
            passphrase=payload.passphrase,
            filename=payload.filename,
            actor="api.backups.import",
        )
        result = outcome.get("result") or {}
        if outcome.get("ok") and result.get("kind") == "migration":
            # This deployment takes the mail over: drop a handoff marker of its own (moving
            # back to a deployment that handed off earlier) and start watching the imported
            # mailboxes from the cursors the bundle carried.
            supervisor = getattr(deps, "mail_watch_supervisor", None)
            if supervisor is not None:
                outcome["watching"] = await supervisor.resume_after_handoff(resolved_tenant_id)
            else:
                await deps.get_runtime(request).persistence.delete_config(resolved_tenant_id, HANDOFF_CONFIG_KEY)
        return outcome

    @app.post("/api/backups/export")
    async def export_backup(
        payload: BackupExportRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> Response:
        """Build an encrypted, passphrase-protected backup archive for download/migration."""
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        await ConversationVisibility(deps).require_workspace_manager(request, resolved_tenant_id)  # Wave 2: workspace managers only
        service = deps.get_runtime(request).backup_service
        if service is None:
            raise ToolUnavailableError("backup export is not available on this deployment")
        if payload.scope != "migration":
            try:
                blob = await service.export_archive(resolved_tenant_id, payload.passphrase, scope=payload.scope)
            except ValueError as exc:  # unknown scope
                raise ToolValidationError(str(exc)) from exc
            filename = f"automailic-{payload.scope}-backup.acbak"
            return Response(
                content=blob,
                media_type="application/octet-stream",
                headers={"Content-Disposition": f'attachment; filename="{filename}"'},
            )
        # Migration bundle (docs/migration.md). With handoff, mail processing stops here first
        # and waits out any poll round in flight, so the bundle holds the final cursors.
        supervisor = getattr(deps, "mail_watch_supervisor", None)
        if payload.handoff and supervisor is None:
            raise ToolUnavailableError("mail handoff is not available on this deployment")
        if payload.handoff:
            await supervisor.hand_off(resolved_tenant_id, note="handed off via api.backups.export")
        try:
            blob, report = await service.export_migration(
                resolved_tenant_id, payload.passphrase, include_secrets=payload.include_secrets
            )
        except BaseException:
            if payload.handoff:
                await supervisor.resume_after_handoff(resolved_tenant_id)
            raise
        return Response(
            content=blob,
            media_type="application/octet-stream",
            headers={
                "Content-Disposition": 'attachment; filename="automailic-migration.acbak"',
                # Names only, never values: what the operator must provide on the target.
                "X-Automailic-Secrets-To-Provide": ",".join(
                    sorted(set(report["secrets_omitted"]) | set(report["secrets_from_env"]))
                ),
                "X-Automailic-Handoff": "1" if payload.handoff else "0",
            },
        )

    @app.post("/api/backups/handoff/resume")
    async def resume_after_handoff(
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        """Undo a migration handoff: this deployment processes its mail again."""
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        await ConversationVisibility(deps).require_workspace_manager(request, resolved_tenant_id)
        supervisor = getattr(deps, "mail_watch_supervisor", None)
        if supervisor is None:
            await deps.get_runtime(request).persistence.delete_config(resolved_tenant_id, HANDOFF_CONFIG_KEY)
            return {"watching": []}
        return {"watching": await supervisor.resume_after_handoff(resolved_tenant_id)}

    @app.post("/api/config/mailboxes/{mailbox_id}")
    async def configure_mailbox(
        mailbox_id: str,
        payload: MailboxConfigurationRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        await require_mailbox_setup_authority(ConversationVisibility(deps), deps, request, resolved_tenant_id, mailbox_id)  # Wave 2
        normalized = payload.model_copy(update={"mailbox_id": mailbox_id})
        return await deps.get_runtime(request).setup_service.configure_mailbox(
            resolved_tenant_id,
            normalized,
            conversation_id=None,
            actor="api.config.mailboxes",
            source_kind="user",
            actor_user_id=session.user_id if (session := getattr(request.state, "session_record", None)) else None,
        )

    @app.post("/api/setup/mailboxes/{mailbox_id}")
    async def setup_mailbox(
        mailbox_id: str,
        payload: MailboxConfigurationRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        return await configure_mailbox(mailbox_id, payload, request, tenant_id)

    @app.post("/api/config/secure-input/{request_id}")
    async def provide_secure_input(
        request_id: str,
        payload: SecureInputProvisionRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        await require_secure_input_authority(ConversationVisibility(deps), deps, request, resolved_tenant_id, request_id=request_id)  # Wave 2
        result = await deps.get_runtime(request).setup_service.provide_secure_input(
            resolved_tenant_id,
            request_id,
            payload.value,
            actor="api.config.secure-input",
            source_kind="user",
        )
        await refresh_agent_runtime(deps.get_runtime(request))
        return result

    @app.post("/api/setup/secure-input-requests/{request_id}")
    async def provide_setup_secure_input(
        request_id: str,
        payload: SecureInputProvisionRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        return await provide_secure_input(request_id, payload, request, tenant_id)

    @app.post("/api/setup/secure-input-bundles/{bundle_key}")
    async def provide_setup_secure_input_bundle(
        bundle_key: str,
        payload: SecureInputBundleRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        await require_secure_input_authority(ConversationVisibility(deps), deps, request, resolved_tenant_id, bundle_key=bundle_key)  # Wave 2
        result = await deps.get_runtime(request).setup_service.provide_secure_input_bundle(
            resolved_tenant_id,
            bundle_key,
            payload.values,
            actor="api.config.secure-input",
            source_kind="user",
        )
        await refresh_agent_runtime(deps.get_runtime(request))
        return result

    @app.get("/api/tools")
    async def list_tools(
        request: Request,
        include_health: bool = False,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        return {"tools": deps.get_runtime(request).setup_service.list_tools(resolved_tenant_id, include_health=include_health)}

    @app.post("/api/tools/register")
    async def register_tool(
        payload: ToolRegisterRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        await ConversationVisibility(deps).require_workspace_manager(request, resolved_tenant_id)  # Wave 2: workspace managers only
        return await deps.get_runtime(request).setup_service.register_tool_manifest(
            resolved_tenant_id,
            payload.manifest,
            actor="api.tools.register",
            conversation_id=None,
        )

    @app.get("/api/mcp/servers")
    async def list_mcp_servers(
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        # Wave 2: a per-user server's `auth` is the caller's own (the trusted host: the operator's).
        session = getattr(request.state, "session_record", None)
        runtime = deps.get_runtime(request)
        viewer = session.user_id if session is not None else await runtime.setup_service.mcp_oauth.workspace_owner_id(resolved_tenant_id)
        return {"servers": await runtime.setup_service.list_mcp_server_summaries(resolved_tenant_id, user_id=viewer)}

    @app.post("/api/mcp/servers")
    async def register_mcp_server(
        payload: McpServerRegisterRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        await ConversationVisibility(deps).require_workspace_manager(request, resolved_tenant_id)  # Wave 2: workspace managers only
        return await deps.get_runtime(request).setup_service.register_tool_manifest(
            resolved_tenant_id,
            ToolRegistrationManifest(type="mcp_server", server=payload.server),
            actor="api.mcp.register",
            conversation_id=None,
        )

    @app.delete("/api/mcp/servers/{server_id}")
    async def unregister_mcp_server(
        server_id: str,
        request: Request,
        reason: str | None = None,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        await ConversationVisibility(deps).require_workspace_manager(request, resolved_tenant_id)  # Wave 2: workspace managers only
        return await deps.get_runtime(request).setup_service.unregister_tooling(
            resolved_tenant_id,
            server_id,
            actor="api.mcp.unregister",
            conversation_id=None,
            reason=reason,
        )

    @app.post("/api/mcp/import")
    async def import_mcp_config(
        payload: McpImportRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        await ConversationVisibility(deps).require_workspace_manager(request, resolved_tenant_id)  # Wave 2: workspace managers only
        if (payload.config is None) == (payload.path is None):
            raise HTTPException(status_code=400, detail="provide exactly one of 'config' or 'path'")
        try:
            return await deps.get_runtime(request).setup_service.import_mcp_config(
                resolved_tenant_id,
                payload.config,
                path=payload.path,
                project_dir=payload.project_dir,
                only=payload.only,
                overwrite=payload.overwrite,
                actor="api.mcp.import",
            )
        except ToolValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/api/tools/{identifier}")
    async def unregister_tool(
        identifier: str,
        request: Request,
        reason: str | None = None,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        await ConversationVisibility(deps).require_workspace_manager(request, resolved_tenant_id)  # Wave 2: workspace managers only
        return await deps.get_runtime(request).setup_service.unregister_tooling(
            resolved_tenant_id,
            identifier,
            actor="api.tools.unregister",
            conversation_id=None,
            reason=reason,
        )

    @app.post("/api/tools/{tool_id}/enable")
    async def enable_tool(
        tool_id: str,
        payload: ToolScopeRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        await ConversationVisibility(deps).require_workspace_manager(request, resolved_tenant_id)  # Wave 2: workspace managers only
        return await deps.get_runtime(request).setup_service.enable_tool(
            resolved_tenant_id,
            tool_id,
            scope_type=payload.scope_type,
            scope_id=payload.scope_id,
            actor="api.tools.enable",
            conversation_id=None,
        )

    @app.post("/api/tools/{tool_id}/disable")
    async def disable_tool(
        tool_id: str,
        payload: ToolScopeRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        await ConversationVisibility(deps).require_workspace_manager(request, resolved_tenant_id)  # Wave 2: workspace managers only
        return await deps.get_runtime(request).setup_service.disable_tool(
            resolved_tenant_id,
            tool_id,
            scope_type=payload.scope_type,
            scope_id=payload.scope_id,
            actor="api.tools.disable",
            conversation_id=None,
            reason=payload.reason,
        )

    # --- Domain 14: who may read and change rules, programs and skills ------------------------
    # With a session the caller is the session's user, checked the way the agent's tools are:
    # their own mailbox and personal scope directly, the org program and other mailboxes only with
    # the matching role, and reads limited to what they may see. With no session (the trusted
    # local host) the caller is the operator, as before.
    program_visibility = ConversationVisibility(deps)

    def _session_user_id(request: Request) -> str | None:
        record = getattr(request.state, "session_record", None)
        return getattr(record, "user_id", None) if record is not None else None

    async def _program_actor_id(request: Request, resolved_tenant_id: str) -> str:
        return _session_user_id(request) or await deps._acting_user_id(resolved_tenant_id)

    async def _program_scope_filter(request: Request, resolved_tenant_id: str):
        """A predicate over program scopes (RuleScope or ref) the caller may read."""
        from automailic.bridge.admin import scope_visible  # noqa: PLC0415

        access = await program_visibility.access(request, resolved_tenant_id)
        return lambda scope: scope_visible(scope, access)

    async def _require_program_writer(request: Request, resolved_tenant_id: str, scope, user_id: str):
        """403 unless ``user_id`` may change the program at ``scope``; returns the resolved scope."""
        from automailic.domain import RuleScope  # noqa: PLC0415

        service = deps.get_runtime(request).setup_service
        if isinstance(scope, dict):
            scope = RuleScope.model_validate(scope)
        try:
            resolved = await service.resolve_program_scope(resolved_tenant_id, scope, actor_user_id=user_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if not await service.can_write_program_scope(resolved_tenant_id, resolved, user_id):
            raise HTTPException(status_code=403, detail="you can't change that program: it needs an org or mailbox admin")
        return resolved

    async def _require_visible_rule(request: Request, resolved_tenant_id: str, rule_id: str):
        rule = await deps.get_runtime(request).rules_engine.get_rule(resolved_tenant_id, rule_id)
        if not (await _program_scope_filter(request, resolved_tenant_id))(rule.scope):
            raise HTTPException(status_code=404, detail="rule not found")
        return rule

    async def _require_org_config_writer(request: Request, resolved_tenant_id: str, what: str) -> None:
        """Tenant-wide configuration (skills) needs org-wide authority when a session is present."""
        user_id = _session_user_id(request)
        if user_id is None:
            return
        from automailic.authz import can_write_scope  # noqa: PLC0415
        from automailic.domain import RuleScope  # noqa: PLC0415
        from automailic.visibility import live_roles  # noqa: PLC0415

        roles = await live_roles(deps.async_persistence, resolved_tenant_id, user_id)
        if not can_write_scope(roles, RuleScope.global_(), actor_user_id=user_id):
            raise HTTPException(status_code=403, detail=f"only an org admin can {what}")

    async def _check_explain_target(request: Request, resolved_tenant_id: str, payload, user_id: str) -> None:
        """Explain only messages and mailboxes the caller may see. A message id resolves
        tenant-wide, so it is pinned to a conversation the caller can see."""
        from automailic.persistence.base import PersistenceNotFoundError  # noqa: PLC0415

        if payload.message_id:
            try:
                message = await deps.async_persistence.get_message(resolved_tenant_id, payload.message_id)
            except PersistenceNotFoundError:
                message = None
            if message is not None:
                if payload.conversation_id and message.conversation_id != payload.conversation_id:
                    raise HTTPException(status_code=404, detail="no such message in that conversation")
                await program_visibility.require_visible(request, resolved_tenant_id, message.conversation_id)
                return
            if not payload.conversation_id:
                raise HTTPException(status_code=404, detail="no such message")
        if payload.conversation_id:
            await program_visibility.require_visible(request, resolved_tenant_id, payload.conversation_id)
            return
        if payload.context is not None:
            from automailic.domain import RuleScopeKind  # noqa: PLC0415

            mailbox_id = payload.context.get("mailbox_id")
            if not mailbox_id:
                service = deps.get_runtime(request).setup_service
                try:
                    default = await service.resolve_program_scope(resolved_tenant_id, payload.scope, actor_user_id=user_id)
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail=str(exc))
                mailbox_id = default.ref if default.kind == RuleScopeKind.MAILBOX else None
            access = await program_visibility.access(request, resolved_tenant_id)
            if mailbox_id and not access.can_see_mailbox(str(mailbox_id)):
                raise HTTPException(status_code=403, detail="that mailbox isn't one you can see")
    # --- end Domain 14

    @app.get("/api/skills")
    async def list_skills(request: Request, tenant_id: str = Header(default=None, alias="X-Tenant-Id")) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        skills = await deps.get_runtime(request).setup_service.list_skill_summaries(resolved_tenant_id)
        return {"skills": skills}

    @app.get("/api/rules")
    async def list_rules(
        request: Request,
        enabled_only: bool = False,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        visible = await _program_scope_filter(request, resolved_tenant_id)  # Domain 14
        summaries = await deps.get_runtime(request).setup_service.list_rule_summaries(
            resolved_tenant_id,
            enabled_only=enabled_only,
        )
        return {"rules": [summary for summary in summaries if visible(str(summary.get("program") or ""))]}

    @app.get("/api/rules/{rule_id}")
    async def get_rule(
        rule_id: str,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        await _require_visible_rule(request, resolved_tenant_id, rule_id)  # Domain 14
        return await deps.get_runtime(request).setup_service.get_rule(resolved_tenant_id, rule_id)

    @app.post("/api/rules")
    async def create_rule(
        payload: RuleCreateRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        body = payload.model_dump(mode="json")
        user_id = _session_user_id(request)  # Domain 14: None on the trusted local host
        if user_id is not None:
            # A rule with no scope goes to the caller's personal scope, as create_rule does.
            target = body.get("scope") or {"kind": "user", "ref": user_id}
            await _require_program_writer(request, resolved_tenant_id, target, user_id)
        return await deps.get_runtime(request).setup_service.create_rule(
            resolved_tenant_id,
            body,
            actor="api.rules.create",
            actor_user_id=user_id,
            conversation_id=None,
        )

    @app.patch("/api/rules/{rule_id}")
    async def update_rule(
        rule_id: str,
        payload: RuleUpdateRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        changes = payload.model_dump(mode="json", exclude_none=True)
        user_id = _session_user_id(request)  # Domain 14: None on the trusted local host
        if user_id is not None:
            rule = await _require_visible_rule(request, resolved_tenant_id, rule_id)
            await _require_program_writer(request, resolved_tenant_id, rule.scope, user_id)
        return await deps.get_runtime(request).setup_service.update_rule(
            resolved_tenant_id,
            rule_id,
            changes,
            actor="api.rules.update",
            actor_user_id=user_id,
            conversation_id=None,
        )

    @app.delete("/api/rules/{rule_id}")
    async def delete_rule(
        rule_id: str,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        user_id = _session_user_id(request)  # Domain 14: None on the trusted local host
        if user_id is not None:
            rule = await _require_visible_rule(request, resolved_tenant_id, rule_id)
            await _require_program_writer(request, resolved_tenant_id, rule.scope, user_id)
        return await deps.get_runtime(request).setup_service.delete_rule(
            resolved_tenant_id,
            rule_id,
            actor="api.rules.delete",
            actor_user_id=user_id,
            conversation_id=None,
        )

    @app.get("/api/programs")
    async def list_programs(
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        visible = await _program_scope_filter(request, resolved_tenant_id)  # Domain 14
        programs = await deps.get_runtime(request).setup_service.list_program_scopes(resolved_tenant_id)
        return {"programs": [entry for entry in programs if visible(str(entry.get("scope") or ""))]}

    @app.get("/api/program")
    async def get_program(
        request: Request,
        scope: str | None = None,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        user_id = await _program_actor_id(request, resolved_tenant_id)  # Domain 14
        service = deps.get_runtime(request).setup_service
        visible = await _program_scope_filter(request, resolved_tenant_id)
        try:
            resolved_scope = await service.resolve_program_scope(resolved_tenant_id, scope, actor_user_id=user_id)
            if not visible(resolved_scope):
                raise HTTPException(status_code=403, detail="that program belongs to a mailbox you can't see")
            document = await service.get_program_document(resolved_tenant_id, scope=resolved_scope, actor_user_id=user_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        document["programs"] = [entry for entry in document.get("programs") or [] if visible(str(entry.get("scope") or ""))]
        return document

    @app.put("/api/program")
    async def put_program(
        payload: ProgramPutRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        user_id = await _program_actor_id(request, resolved_tenant_id)  # Domain 14
        if _session_user_id(request) is not None:  # refuse before any compile work (folder names)
            await _require_program_writer(request, resolved_tenant_id, payload.scope, user_id)
        try:
            return await deps.get_runtime(request).setup_service.put_program_document(
                resolved_tenant_id,
                payload.text,
                actor="api.program.put",
                scope=payload.scope,
                actor_user_id=user_id,
                conversation_id=None,
                dry_run=payload.dry_run,
                remove_steps=payload.remove_steps,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except ToolValidationError as exc:
            raise HTTPException(status_code=403, detail=str(exc))

    @app.post("/api/program/step")
    async def upsert_program_step(
        payload: ProgramStepRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        user_id = await _program_actor_id(request, resolved_tenant_id)  # Domain 14
        if _session_user_id(request) is not None:  # refuse before any compile work (folder names)
            await _require_program_writer(request, resolved_tenant_id, payload.scope, user_id)
        try:
            return await deps.get_runtime(request).setup_service.upsert_program_step(
                resolved_tenant_id,
                name=payload.name,
                step=payload.step,
                actor="api.program.upsert_step",
                scope=payload.scope,
                after=payload.after,
                before=payload.before,
                actor_user_id=user_id,
                conversation_id=None,
                dry_run=payload.dry_run,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except ToolValidationError as exc:
            raise HTTPException(status_code=403, detail=str(exc))

    @app.delete("/api/program/step")
    async def remove_program_step(
        request: Request,
        name: str,
        scope: str | None = None,
        dry_run: bool = False,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        user_id = await _program_actor_id(request, resolved_tenant_id)  # Domain 14
        if _session_user_id(request) is not None:
            await _require_program_writer(request, resolved_tenant_id, scope, user_id)
        try:
            return await deps.get_runtime(request).setup_service.remove_program_step(
                resolved_tenant_id,
                name=name,
                actor="api.program.remove_step",
                scope=scope,
                actor_user_id=user_id,
                conversation_id=None,
                dry_run=dry_run,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except ToolValidationError as exc:
            raise HTTPException(status_code=403, detail=str(exc))

    @app.post("/api/program/explain")
    async def explain_program(
        payload: ProgramExplainRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        user_id = await _program_actor_id(request, resolved_tenant_id)  # Domain 14
        await _check_explain_target(request, resolved_tenant_id, payload, user_id)
        try:
            return await deps.get_runtime(request).setup_service.explain_program(
                resolved_tenant_id,
                message_id=payload.message_id,
                conversation_id=payload.conversation_id,
                context=payload.context,
                scope=payload.scope,
                actor_user_id=user_id,
            )
        except (ValueError, ToolValidationError) as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/rules/test")
    async def test_rule(
        payload: RuleTestRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        if payload.rule_id:
            await _require_visible_rule(request, resolved_tenant_id, payload.rule_id)  # Domain 14
        return await deps.get_runtime(request).setup_service.test_rule(
            resolved_tenant_id,
            RuleEvaluationContext.model_validate({**payload.context, "tenant_id": resolved_tenant_id}),
            rule=payload.rule,
            rule_id=payload.rule_id,
        )

    @app.get("/api/setup/skills")
    async def list_setup_skills(request: Request, tenant_id: str = Header(default=None, alias="X-Tenant-Id")) -> dict[str, object]:
        return await list_skills(request, tenant_id)

    @app.post("/api/skills")
    async def register_skill(
        payload: SkillCreateRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        await _require_org_config_writer(request, resolved_tenant_id, "add or change skills")  # Domain 14
        skill = SkillDefinition.model_validate({**payload.model_dump(mode="json"), "tenant_id": resolved_tenant_id})
        return await deps.get_runtime(request).setup_service.register_skill(
            resolved_tenant_id,
            skill,
            actor="api.skills.register",
            conversation_id=None,
        )

    @app.get("/api/skills/{skill_id}")
    async def get_skill(
        skill_id: str,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        skill = await deps.get_runtime(request).setup_service.get_skill(resolved_tenant_id, skill_id)
        return skill.model_dump(mode="json")

    @app.delete("/api/skills/{skill_id}")
    async def delete_skill(
        skill_id: str,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        await _require_org_config_writer(request, resolved_tenant_id, "delete skills")  # Domain 14
        return await deps.get_runtime(request).setup_service.delete_skill(
            resolved_tenant_id,
            skill_id,
            actor="api.skills.delete",
            conversation_id=None,
        )

"""Shared state, lifecycle, and cross-cutting helpers for SetupService."""

from __future__ import annotations

import logging

from automailic.conversation_manager import ConversationManager
from automailic.domain import Mailbox
from automailic.drivers.manager import AsyncPersistedMailboxDriverManager, MailboxConnectionConfig
from automailic.events import EventSource, EventType, RuleCreatedPayload, RuleDeletedPayload, RuleUpdatedPayload, ToolRegisteredPayload, ToolUnregisteredPayload, create_event
from automailic.persistence.base import AsyncPersistenceDriver, PersistenceNotFoundError
from automailic.prompt_assembly import PromptTemplateStore
from automailic.rules import RuleDefinition, RulesEngine
from automailic.runtime_bootstrap import AgentRuntimeStatus
from automailic.tool_framework import ToolDefinition, ToolRegistry, ToolValidationError
from typing import Any
from automailic.setup.models import AutomationChangeSet, ExampleCorpus, McpServerManifest, RequirementsArtifact, SENSITIVE_FIELD_RE, SecureInputRequestRecord, SetupStatus, SkillDefinition

logger = logging.getLogger(__name__)

class SetupServiceBase:
    def __init__(
        self,
        persistence: AsyncPersistenceDriver,
        conversation_manager: ConversationManager,
        tool_registry: ToolRegistry,
        *,
        rules_engine: RulesEngine | None = None,
        prompt_template_store: PromptTemplateStore | None = None,
        driver_manager: AsyncPersistedMailboxDriverManager | None = None,
        mcp_pool: Any | None = None,
    ) -> None:
        self._persistence = persistence
        self._conversation_manager = conversation_manager
        self._tool_registry = tool_registry
        self._rules_engine = rules_engine or RulesEngine(persistence)
        self._prompt_template_store = prompt_template_store or PromptTemplateStore(persistence)
        self._driver_manager = driver_manager
        # T03.M1 — optional connection pool; when provided, MCP executors reuse warm
        # sessions instead of spawning a new subprocess per tool call.
        self._mcp_pool = mcp_pool

    async def get_status(self, tenant_id: str) -> SetupStatus:
        pending_secure_inputs = await self.list_secure_input_requests(tenant_id)
        agent_runtime_bootstrap = await self.get_agent_runtime_bootstrap_summary(tenant_id)
        mailboxes: list[dict[str, Any]] = []
        pending_by_mailbox: dict[str, list[SecureInputRequestRecord]] = {}
        for request in pending_secure_inputs:
            mailbox_id = request.metadata.get("mailbox_id")
            if isinstance(mailbox_id, str):
                pending_by_mailbox.setdefault(mailbox_id, []).append(request)
        for mailbox in await self._persistence.list_mailboxes(tenant_id):
            connection = await self._resolve_mailbox_connection(mailbox)
            credential_ref = connection.credential_ref or mailbox.settings.get("credential_ref")
            credential_configured = bool(
                isinstance(credential_ref, str)
                and await self._persistence.get_config(tenant_id, credential_ref) is not None
            )
            mailboxes.append(
                {
                    "mailbox_id": mailbox.id,
                    "provider": connection.provider or mailbox.provider,
                    "connection_config_ref": mailbox.connection_config_ref,
                    "credential_ref": credential_ref,
                    "configured": credential_configured,
                    "pending_secure_inputs": [self._request_summary(item) for item in pending_by_mailbox.get(mailbox.id, [])],
                }
            )
        registered_tools = [self._tool_summary(definition) for definition in self._tool_registry.list_tools(tenant_id)]
        return SetupStatus(
            setup_complete=(
                all(item["configured"] for item in mailboxes)
                and not pending_secure_inputs
                and agent_runtime_bootstrap.status in {AgentRuntimeStatus.READY, AgentRuntimeStatus.DISABLED}
            ),
            agent_runtime_bootstrap=agent_runtime_bootstrap,
            mailboxes=mailboxes,
            pending_secure_inputs=await self.list_secure_input_request_summaries(tenant_id),
            skills=await self.list_skill_summaries(tenant_id),
            mcp_servers=await self.list_mcp_server_summaries(tenant_id),
            registered_tools=registered_tools,
            rules=await self.list_rule_summaries(tenant_id, enabled_only=True),
            onboarding=(await self.get_onboarding(tenant_id)).summary(),
        )

    async def _emit_tool_registered(
        self,
        tenant_id: str,
        conversation_id: str | None,
        definition: ToolDefinition,
        actor: str,
    ) -> None:
        if conversation_id is None:
            return
        await self._conversation_manager.append_event(
            tenant_id,
            conversation_id,
            create_event(
                conversation_id,
                EventType.TOOL_REGISTERED,
                EventSource(kind="tool", identity=actor),
                ToolRegisteredPayload(
                    tool_id=definition.id,
                    tool_name=definition.name,
                    source_type=definition.source,
                    registered_by=actor,
                ),
            ),
            dispatch_wake=False,
        )

    async def _emit_tool_unregistered(
        self,
        tenant_id: str,
        conversation_id: str | None,
        tool_id: str,
        tool_name: str,
        reason: str | None,
    ) -> None:
        if conversation_id is None:
            return
        await self._conversation_manager.append_event(
            tenant_id,
            conversation_id,
            create_event(
                conversation_id,
                EventType.TOOL_UNREGISTERED,
                EventSource(kind="tool", identity="tools.unregister"),
                ToolUnregisteredPayload(tool_id=tool_id, tool_name=tool_name, reason=reason),
            ),
            dispatch_wake=False,
        )

    async def _emit_rule_created(
        self,
        tenant_id: str,
        conversation_id: str | None,
        rule: RuleDefinition,
        actor: str,
    ) -> None:
        if conversation_id is None:
            return
        await self._conversation_manager.append_event(
            tenant_id,
            conversation_id,
            create_event(
                conversation_id,
                EventType.RULE_CREATED,
                EventSource(kind="tool", identity=actor),
                RuleCreatedPayload(
                    rule_id=rule.id,
                    rule_name=rule.name,
                    rule_summary=self._rule_summary_text(rule),
                    created_by=actor,
                ),
            ),
            dispatch_wake=False,
        )

    async def _emit_rule_updated(
        self,
        tenant_id: str,
        conversation_id: str | None,
        rule: RuleDefinition,
        actor: str,
        changed_fields: list[str],
    ) -> None:
        if conversation_id is None:
            return
        summary = ", ".join(changed_fields) or rule.name
        await self._conversation_manager.append_event(
            tenant_id,
            conversation_id,
            create_event(
                conversation_id,
                EventType.RULE_UPDATED,
                EventSource(kind="tool", identity=actor),
                RuleUpdatedPayload(rule_id=rule.id, changes_summary=summary),
            ),
            dispatch_wake=False,
        )

    async def _emit_rule_deleted(
        self,
        tenant_id: str,
        conversation_id: str | None,
        rule: RuleDefinition,
        actor: str,
    ) -> None:
        if conversation_id is None:
            return
        await self._conversation_manager.append_event(
            tenant_id,
            conversation_id,
            create_event(
                conversation_id,
                EventType.RULE_DELETED,
                EventSource(kind="tool", identity=actor),
                RuleDeletedPayload(rule_id=rule.id, rule_name=rule.name),
            ),
            dispatch_wake=False,
        )

    async def _get_secure_input_request(self, tenant_id: str, request_id: str) -> SecureInputRequestRecord:
        raw = await self._persistence.get_config(tenant_id, self._secure_input_request_key(request_id))
        if raw is None:
            raise PersistenceNotFoundError("SecureInputRequest")
        return SecureInputRequestRecord.model_validate(raw)

    async def _resolve_mailbox_connection(self, mailbox: Mailbox) -> MailboxConnectionConfig:
        raw = (
            await self._persistence.get_config(mailbox.tenant_id, mailbox.connection_config_ref)
            if mailbox.connection_config_ref is not None
            else None
        )
        if raw is None:
            return MailboxConnectionConfig(provider=mailbox.provider, credential_ref=mailbox.settings.get("credential_ref"))
        return MailboxConnectionConfig.model_validate(raw)

    def _tool_summary(self, definition: ToolDefinition, *, include_health: bool = True) -> dict[str, Any]:
        summary = {
            "id": definition.id,
            "name": definition.name,
            "description": definition.description,
            "source": definition.source,
            "enabled": definition.enabled,
            "category": definition.category,
            "tags": list(definition.tags),
        }
        if include_health:
            summary["health"] = definition.health
        return summary

    def _skill_summary(self, skill: SkillDefinition) -> dict[str, Any]:
        return {
            "skill_id": skill.id,
            "name": skill.name,
            "description": skill.description,
            "enabled": skill.enabled,
            "trigger_count": len(skill.triggers),
            "step_count": len(skill.steps),
        }

    def _mcp_summary(self, server: McpServerManifest) -> dict[str, Any]:
        # Count what discovery registered (a hosted server declares no tools in its manifest,
        # so len(server.tools) read 0 even when connected); fall back to the declared list.
        registered = self._tool_registry.list_tools(server.tenant_id, tags=[f"mcp_server:{server.id}"])
        return {
            "server_id": server.id,
            "name": server.name,
            "transport": server.transport,
            "enabled": server.enabled,
            "tool_count": len(registered) or len(server.tools),
            "available_tool_count": sum(1 for tool in registered if tool.health == "healthy"),
            # --- mcp oauth: per-user connections --- "workspace" (one shared sign-in) or
            # "per_user" (each person signs in; tools use the conversation owner's account).
            "connection": getattr(server, "connection", "workspace"),
            "env": {
                key: {
                    "uses_secret_ref": spec.secret_ref is not None,
                    "has_static_value": spec.value is not None,
                }
                for key, spec in server.env.items()
            },
        }

    def _request_summary(self, request: SecureInputRequestRecord) -> dict[str, Any]:
        return {
            "request_id": request.id,
            "field_name": request.field_name,
            "description": request.description,
            "required": request.required,
            # Fields sharing a bundle_key are collected together (e.g. tenant/client/secret),
            # so the UI can render one form and submit them atomically.
            "bundle_key": request.bundle_key,
            "metadata": dict(request.metadata),
        }

    async def _list_pending_secure_input_requests_for_target(
        self,
        tenant_id: str,
        target_config_key: str,
    ) -> list[SecureInputRequestRecord]:
        return [
            request
            for request in await self.list_secure_input_requests(tenant_id)
            if request.target_config_key == target_config_key
        ]

    def _rule_summary(self, rule: RuleDefinition) -> dict[str, Any]:
        payload = rule.model_dump(mode="json")
        payload["match_keys"] = list(rule.match.model_dump(exclude_none=True).keys())
        payload["effect_keys"] = [
            key
            for key, value in rule.effects.model_dump(exclude_none=True).items()
            if value not in (None, [], {})
        ]
        return payload

    def _rule_summary_text(self, rule: RuleDefinition) -> str:
        match_keys = list(rule.match.model_dump(exclude_none=True).keys())
        effect_keys = [
            key
            for key, value in rule.effects.model_dump(exclude_none=True).items()
            if value not in (None, [], {})
        ]
        return f"match={','.join(match_keys) or 'none'} effects={','.join(effect_keys) or 'none'}"

    def _ensure_no_sensitive_values(self, values: dict[str, Any], *, source: str) -> None:
        for key in values:
            self._ensure_non_sensitive_name(key, source=source)

    def _ensure_non_sensitive_name(self, key: str, *, source: str) -> None:
        if SENSITIVE_FIELD_RE.search(key):
            raise ToolValidationError(
                f"{source} field {key!r} looks sensitive and must be collected through secure input"
            )

    def _secure_input_request_key(self, request_id: str) -> str:
        return f"secure_input.request.{request_id}"

    def _skill_key(self, skill_id: str) -> str:
        return f"skill.definition.{skill_id}"

    def _mcp_server_key(self, server_id: str) -> str:
        return f"mcp.server.{server_id}"

    def _tool_approval_audit_key(self, tool_id: str) -> str:
        return f"tool.approval_audit.{tool_id}"

    def _generated_tool_key(self, tool_id: str) -> str:
        return f"tool.generated.{tool_id}"

    def _example_key(self, example_id: str) -> str:
        return f"example.{example_id}"

    def _example_summary(self, corpus: ExampleCorpus) -> dict[str, Any]:
        return {
            "example_id": corpus.id,
            "conversation_id": corpus.conversation_id,
            "subject": corpus.subject,
            "participants": list(corpus.participants),
            "message_count": corpus.message_count,
            "event_types": list(corpus.event_types),
        }

    def _requirements_key(self, requirements_id: str) -> str:
        return f"requirements.{requirements_id}"

    def _requirements_summary(self, artifact: RequirementsArtifact) -> dict[str, Any]:
        return {
            "requirements_id": artifact.id,
            "name": artifact.name,
            "version": artifact.version,
            "field_keys": sorted(artifact.fields.keys()),
            "source": dict(artifact.source),
        }

    def _document_key(self, document_id: str) -> str:
        return f"document.{document_id}"

    def _change_set_key(self, change_set_id: str) -> str:
        return f"changeset.{change_set_id}"

    def _change_set_commit_key(self, change_set_id: str) -> str:
        return f"changeset.commit.{change_set_id}"

    def _change_set_summary(self, change_set: AutomationChangeSet) -> dict[str, Any]:
        return {
            "change_set_id": change_set.id,
            "name": change_set.name,
            "description": change_set.description,
            "status": change_set.status,
            "provenance": dict(change_set.provenance),
            "rule_ids": [rule.id for rule in change_set.rules],
            "skill_ids": [draft.skill.id for draft in change_set.skills],
            "activation_rule_ids": [
                draft.activation_rule.id for draft in change_set.skills if draft.activation_rule is not None
            ],
            "prompt_overlay_ids": [overlay.id for overlay in change_set.prompt_overlays],
            "tool_bindings": [
                {"tool_id": binding.tool_id, "scope": f"{binding.scope_type}:{binding.scope_id}", "enabled": binding.enabled}
                for binding in change_set.tool_bindings
            ],
            "approval_defaults": [
                {"tool_id": item.tool_id, "requires_approval": item.requires_approval}
                for item in change_set.approval_defaults
            ],
        }

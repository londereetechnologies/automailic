"""Tool-input models and registration of the built-in config/setup tools."""

from __future__ import annotations

import json
import logging
import re

from automailic.custom_tools import SimpleToolSpec
from automailic.rules import RuleEvaluationContext
from automailic.runtime_bootstrap import AgentRuntimeProvider, EmbeddingProvider
from automailic.authz import PERMISSION_CONFIG_GLOBAL
from automailic.conversation_manager import USER_INITIATED_WAKE_TRIGGERS
from automailic.tool_framework import ADMIN_HANDOFF_TAG, ADMIN_TOOL_TAG, SKILL_GATED_TAG, ToolCategory, ToolDefinition, ToolExecutionContext, ToolRegistry, ToolSource, ToolValidationError
from automailic.tool_schema import ToolInput
from pydantic import BaseModel, Field
from typing import Any, Literal
from automailic.setup.models import AutomationChangeSet, MAIL_THREAD_CONFIG_TOOLS, MailboxConfigurationRequest, SkillDefinition, ToolRegistrationManifest
from automailic.setup.service import SetupService

logger = logging.getLogger(__name__)

class _NoArgsInput(ToolInput):
    """Tool that takes no arguments — advertises an explicit empty object schema."""


class OnboardingTutorialInput(ToolInput):
    outcome: Literal["completed", "declined"] = Field(
        description="'completed' once the spam/scam filter is set up; 'declined' when the user says no."
    )


class SetupCompleteInput(ToolInput):
    complete: bool = Field(description="true marks setup complete; false reopens it.")


class DebriefProposeInput(ToolInput):
    rule_updates: list[dict[str, Any]] = Field(
        description="Rule create/update payloads scoped to the rules that drove this run."
    )
    prompt_overlays: list[dict[str, Any]] | None = Field(
        default=None, description="Optional prompt-overlay drafts to include in the change-set."
    )
    change_set_id: str | None = Field(
        default=None, description="Optional id for the proposed change-set."
    )


class RequirementsSaveInput(ToolInput):
    name: str = Field(description="Human-readable name for this requirements capture.")
    fields: dict[str, Any] = Field(
        description="Structured capture of the operator's process (free-form key/value map)."
    )
    requirements_id: str | None = Field(
        default=None, description="Existing requirements id to version; omit to create new."
    )
    source: dict[str, Any] | None = Field(
        default=None, description="Provenance of this capture (e.g. conversation/document refs)."
    )


class ToolsAssessRiskInput(ToolInput):
    tool_ids: list[str] | None = Field(
        default=None, description="Tool ids to assess; omit to assess all registered tools."
    )


class ToolsGenerateCustomInput(ToolInput):
    spec: SimpleToolSpec = Field(description="Declarative spec for a template/constant custom tool.")
    auto_register: bool = Field(
        default=False, description="Register immediately (True) or return a draft for review (False)."
    )


class ToolsRegisterInput(ToolInput):
    manifest: ToolRegistrationManifest = Field(
        description="Tool registration manifest: an MCP server or a custom managed tool."
    )


class SkillsRegisterInput(ToolInput):
    id: str = Field(description="Stable skill id.")
    name: str = Field(description="Skill name.")
    instructions: str = Field(description="The skill's instructions injected when active.")
    description: str | None = Field(default=None, description="Short description of the skill.")
    triggers: list[dict[str, Any] | str] = Field(
        default_factory=list, description="Activation triggers (match dicts or shorthand strings)."
    )
    steps: list[dict[str, Any]] = Field(
        default_factory=list, description="Optional ordered step definitions."
    )
    activates: list[str] = Field(
        default_factory=list, description="Tool-name globs / MCP server ids this skill enables when active."
    )
    enabled: bool = Field(default=True, description="Whether the skill is active.")
    metadata: dict[str, Any] = Field(
        default_factory=dict, description="Free-form metadata for the skill."
    )


class SkillsSynthesizeInput(ToolInput):
    skill_id: str = Field(description="Stable id for the synthesized skill draft.")
    name: str = Field(description="Skill name.")
    instructions: str = Field(description="Instructions the skill injects when active.")
    activation_match: dict[str, Any] = Field(
        description="Rule match conditions that activate the skill (RuleMatchConditions shape)."
    )
    description: str | None = Field(default=None, description="Short description of the skill.")
    triggers: list[dict[str, Any]] | None = Field(
        default=None, description="Optional activation triggers."
    )
    steps: list[dict[str, Any]] | None = Field(
        default=None, description="Optional ordered step definitions."
    )
    source: dict[str, Any] | None = Field(
        default=None, description="Provenance of this draft."
    )


def _model_object_schema(
    model: type[BaseModel],
    *,
    drop: tuple[str, ...] = (),
    optional: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return (schema, defs) for a Pydantic model, ready to embed as a tool parameter.

    Pydantic emits nested-model references as ``#/$defs/...`` which resolve from the
    document root, so the caller must hoist the returned ``defs`` to the top level of
    the tool ``parameters`` for the ``$ref``s to resolve. Server-supplied fields can be
    dropped from ``properties``/``required`` via ``drop``; ``optional=True`` clears
    ``required`` entirely (for partial-update payloads).
    """
    schema = model.model_json_schema(ref_template="#/$defs/{model}")
    defs = schema.pop("$defs", {})
    properties = schema.get("properties", {})
    required = schema.get("required", [])
    for field in drop:
        properties.pop(field, None)
    schema["required"] = [] if optional else [r for r in required if r not in drop]
    schema["additionalProperties"] = False
    return schema, defs


# --- Domain 14: replay/test tools read the conversation or message they are pointed at, so
# it must be one the calling conversation's owner may see (automailic.visibility): a mail
# thread reaches its own mailbox, a chat its owner's mail — never another user's thread.
async def _require_reachable(
    context: ToolExecutionContext, *, conversation_id: Any = None, message_id: Any = None
) -> None:
    if not conversation_id and not message_id:
        return
    from automailic.persistence.base import PersistenceNotFoundError  # noqa: PLC0415
    from automailic.visibility import access_for_tool_context  # noqa: PLC0415

    access = await access_for_tool_context(context)
    if access is None or access.unrestricted:
        return
    targets = [str(conversation_id)] if conversation_id else []
    if message_id:
        try:  # a full Message-ID; an agent id only resolves inside `conversation_id`, checked above
            targets.append((await context.persistence.get_message(context.tenant_id, str(message_id))).conversation_id)
        except PersistenceNotFoundError:
            pass
    for target in targets:
        try:
            conversation = await context.persistence.get_conversation(context.tenant_id, target)
        except PersistenceNotFoundError:
            continue  # the tool reports the missing conversation itself
        if not await access.can_see(conversation):
            raise ToolValidationError(f"conversation {target!r} is not reachable from this conversation")
# --- end Domain 14


async def register_builtin_setup_tools(
    tool_registry: ToolRegistry,
    tenant_id: str,
    service: SetupService,
    *,
    persist: bool = False,
) -> list[ToolDefinition]:
    async def config_get_status(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        del args, context
        return (await service.get_status(tenant_id)).model_dump(mode="json")

    async def config_set_branding(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        return {"branding": await service.set_branding(context.tenant_id, args)}

    async def onboarding_first_rule_tutorial(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        try:
            state = await service.record_first_rule_tutorial(context.tenant_id, str(args.get("outcome") or ""))
        except ValueError as exc:
            raise ToolValidationError(str(exc)) from exc
        return {"onboarding": state.summary()}

    async def setup_set_complete(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        complete = args.get("complete")
        if not isinstance(complete, bool):
            raise ToolValidationError("complete must be true (mark setup complete) or false (reopen it)")
        state = await service.set_setup_complete(context.tenant_id, complete, actor_user_id=context.actor_user_id)
        return {"onboarding": state.summary()}

    async def runtime_set_model(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        model = args.get("model")
        if not isinstance(model, str) or not model.strip():
            raise ToolValidationError("model is required (e.g. 'claude-sonnet-5')")
        current = await service.get_agent_runtime_bootstrap_summary(context.tenant_id)
        provider_raw = args.get("provider") or (current.provider.value if current.provider else "openai_compatible")
        try:
            provider = AgentRuntimeProvider(str(provider_raw))
        except ValueError as exc:
            raise ToolValidationError(f"provider must be one of {[p.value for p in AgentRuntimeProvider]}") from exc
        base_url = args.get("base_url") or current.base_url
        summary = await service.configure_agent_runtime_bootstrap(
            context.tenant_id,
            enabled=True,
            provider=provider,
            model=model.strip(),
            base_url=str(base_url) if base_url else None,
            actor=context.tool_name,
            source_kind="user",
        )
        result = summary.model_dump(mode="json")
        result["previous_model"] = current.model
        result["note"] = (
            "Takes effect from the next agent turn. The existing API key is kept; if you switched "
            "providers the key must be replaced through the secure form (never paste it in chat)."
        )
        return result

    async def signatures_get(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        mailbox_id = args.get("mailbox_id")
        if not isinstance(mailbox_id, str) or not mailbox_id:
            raise ToolValidationError("mailbox_id is required")
        return {"signature": await service.get_mailbox_signature(context.tenant_id, mailbox_id)}

    async def signatures_set(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        mailbox_id = args.get("mailbox_id")
        if not isinstance(mailbox_id, str) or not mailbox_id:
            raise ToolValidationError("mailbox_id is required")
        signature = {"text": args.get("text", ""), "html": args.get("html")}
        return {"signature": await service.set_mailbox_signature(context.tenant_id, mailbox_id, signature)}

    async def mail_get_remote_images(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        mailbox_id = args.get("mailbox_id")
        mailbox_id = mailbox_id if isinstance(mailbox_id, str) and mailbox_id else None
        return {"mode": await service.get_remote_image_mode(context.tenant_id, mailbox_id=mailbox_id)}

    async def mail_set_remote_images(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        mode = args.get("mode")
        if mode not in ("block", "proxy"):
            raise ToolValidationError("mode must be 'proxy' (show images via the privacy proxy) or 'block' (no remote images)")
        mailbox_id = args.get("mailbox_id")
        mailbox_id = mailbox_id if isinstance(mailbox_id, str) and mailbox_id else None
        return await service.set_remote_image_mode(context.tenant_id, mode, mailbox_id=mailbox_id)

    async def mcp_refresh(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        server_id = args.get("server_id")
        if not isinstance(server_id, str) or not server_id:
            raise ToolValidationError("server_id is required")
        return await service.refresh_mcp_server(
            context.tenant_id,
            server_id,
            actor=context.tool_name,
            conversation_id=context.conversation_id,
        )

    async def mcp_import_config(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        config_json = args.get("config_json")
        path = args.get("path")
        config_json = config_json if isinstance(config_json, str) and config_json.strip() else None
        path = path if isinstance(path, str) and path.strip() else None
        if (config_json is None) == (path is None):
            raise ToolValidationError("provide exactly one of config_json (the file's JSON text) or path")
        only = args.get("only")
        if isinstance(only, str):
            only = [item.strip() for item in only.split(",") if item.strip()]
        project_dir = args.get("project_dir")
        return await service.import_mcp_config(
            context.tenant_id,
            config_json,
            path=path,
            project_dir=project_dir if isinstance(project_dir, str) and project_dir.strip() else None,
            only=only if isinstance(only, list) else None,
            overwrite=bool(args.get("overwrite", False)),
            actor=context.tool_name,
            conversation_id=context.conversation_id,
        )

    async def drivers_configure_mailbox(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        normalized = dict(args)
        # Models commonly pass "driver" instead of "provider"; accept it as an alias.
        if "driver" in normalized:
            normalized.setdefault("provider", normalized.pop("driver"))
        request = MailboxConfigurationRequest.model_validate(normalized)
        return await service.configure_mailbox(
            context.tenant_id,
            request,
            conversation_id=context.conversation_id,
            actor=context.tool_name,
            actor_user_id=context.actor_user_id,
        )

    async def drivers_healthcheck_mailbox(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        mailbox_id = args.get("mailbox_id")
        return await service.healthcheck_mailbox(
            context.tenant_id,
            mailbox_id if isinstance(mailbox_id, str) and mailbox_id else None,
        )

    def _opt_str(value: Any) -> str | None:
        return value.strip() if isinstance(value, str) and value.strip() else None

    async def embedding_configure(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        provider_value = _opt_str(args.get("provider")) or EmbeddingProvider.OPENAI_COMPATIBLE.value
        summary = await service.configure_embedding_bootstrap(
            context.tenant_id,
            enabled=bool(args.get("enabled", True)),
            provider=EmbeddingProvider(provider_value),
            model=_opt_str(args.get("model")),
            base_url=_opt_str(args.get("base_url")),
            dimensions=args.get("dimensions") if isinstance(args.get("dimensions"), int) else None,
            input_type=_opt_str(args.get("input_type")),
            actor=context.tool_name,
            source_kind="agent",
        )
        return summary.model_dump(mode="json")

    async def embedding_healthcheck(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        del args
        return (await service.healthcheck_embedding(context.tenant_id)).model_dump(mode="json")

    async def skills_register(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        skill = SkillDefinition.model_validate({**args, "tenant_id": context.tenant_id})
        return await service.register_skill(
            context.tenant_id,
            skill,
            actor=context.tool_name,
            conversation_id=context.conversation_id,
        )

    async def skills_import(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        return await service.import_skill(
            context.tenant_id,
            markdown=args.get("markdown"),
            path=args.get("path"),
            skill_id=args.get("skill_id"),
            actor=context.tool_name,
            conversation_id=context.conversation_id,
        )

    async def skills_list(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        del args
        return {"skills": [service._skill_summary(skill) for skill in await service.list_skills(context.tenant_id)]}

    async def skills_activate(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        skill_id = args.get("skill_id")
        if not isinstance(skill_id, str) or not skill_id:
            raise ToolValidationError("skill_id is required")
        return await service.activate_skill(
            context.tenant_id,
            context.conversation_id,
            skill_id,
            actor=context.tool_name,
        )

    async def tools_register(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        manifest = ToolRegistrationManifest.model_validate(args.get("manifest"))
        return await service.register_tool_manifest(
            context.tenant_id,
            manifest,
            actor=context.tool_name,
            conversation_id=context.conversation_id,
        )

    async def tools_unregister(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        identifier = args.get("identifier")
        if not isinstance(identifier, str) or not identifier:
            raise ToolValidationError("identifier is required")
        reason = args.get("reason")
        return await service.unregister_tooling(
            context.tenant_id,
            identifier,
            actor=context.tool_name,
            conversation_id=context.conversation_id,
            reason=str(reason) if reason is not None else None,
        )

    def tools_list(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        include_health = bool(args.get("include_health", False))
        return {"tools": service.list_tools(context.tenant_id, include_health=include_health)}

    async def tools_enable(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        tool_id = args.get("tool_id")
        scope_type = args.get("scope_type", "conversation")
        scope_id = args.get("scope_id", context.conversation_id)
        if not isinstance(tool_id, str) or not tool_id:
            raise ToolValidationError("tool_id is required")
        if not isinstance(scope_type, str) or not isinstance(scope_id, str):
            raise ToolValidationError("scope_type and scope_id must be strings")
        return await service.enable_tool(
            context.tenant_id,
            tool_id,
            scope_type=scope_type,
            scope_id=scope_id,
            actor=context.tool_name,
            conversation_id=context.conversation_id,
        )

    async def tools_disable(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        tool_id = args.get("tool_id")
        scope_type = args.get("scope_type", "conversation")
        scope_id = args.get("scope_id", context.conversation_id)
        if not isinstance(tool_id, str) or not tool_id:
            raise ToolValidationError("tool_id is required")
        if not isinstance(scope_type, str) or not isinstance(scope_id, str):
            raise ToolValidationError("scope_type and scope_id must be strings")
        reason = args.get("reason")
        return await service.disable_tool(
            context.tenant_id,
            tool_id,
            scope_type=scope_type,
            scope_id=scope_id,
            actor=context.tool_name,
            conversation_id=context.conversation_id,
            reason=str(reason) if reason is not None else None,
        )

    def _program_scope(args: dict[str, Any]) -> str | None:
        scope = args.get("scope")
        return scope if isinstance(scope, str) and scope.strip() else None

    async def program_get(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        document = await service.get_program_document(
            context.tenant_id, scope=_program_scope(args), actor_user_id=context.actor_user_id
        )
        # The agent reads the document itself; the structured step list is for the UI.
        result = {key: document[key] for key in ("scope", "title", "can_edit", "text", "errors", "warnings", "programs")}
        if not args.get("reference"):
            # The language reference opens every document; the Automation Program skill already
            # gives the agent the same text, so leave it out unless asked for.
            result["text"] = _without_reference(str(result.get("text") or ""))
        return result

    def _names(value: Any) -> list[str]:
        if isinstance(value, str):
            return [value]
        return [str(item) for item in value or []]

    async def program_put(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        text = args.get("text")
        if not isinstance(text, str):
            raise ToolValidationError("text (the full program document) is required")
        return await service.put_program_document(
            context.tenant_id,
            text,
            actor=context.tool_name,
            scope=_program_scope(args),
            actor_user_id=context.actor_user_id,
            conversation_id=context.conversation_id,
            dry_run=bool(args.get("dry_run", False)),
            remove_steps=_names(args.get("remove_steps")),
        )

    async def program_upsert_step(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        name = args.get("name")
        step = args.get("step")
        if not isinstance(name, str) or not name.strip():
            raise ToolValidationError("name (the step's heading) is required")
        if not isinstance(step, (str, dict)):
            raise ToolValidationError("step (the step body: {when, unless, do, description, ...}) is required")
        return await service.upsert_program_step(
            context.tenant_id,
            name=name.strip(),
            step=step,
            actor=context.tool_name,
            scope=_program_scope(args),
            after=args.get("after") or None,
            before=args.get("before") or None,
            actor_user_id=context.actor_user_id,
            conversation_id=context.conversation_id,
            dry_run=bool(args.get("dry_run", False)),
        )

    async def program_remove_step(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        name = args.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ToolValidationError("name (the step's heading) is required")
        return await service.remove_program_step(
            context.tenant_id,
            name=name.strip(),
            actor=context.tool_name,
            scope=_program_scope(args),
            actor_user_id=context.actor_user_id,
            conversation_id=context.conversation_id,
            dry_run=bool(args.get("dry_run", False)),
        )

    async def program_explain(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        message_id = args.get("message_id")
        explicit_context = args.get("context") if isinstance(args.get("context"), dict) else None
        await _require_reachable(context, conversation_id=args.get("conversation_id"), message_id=message_id)  # Domain 14
        return await service.explain_program(
            context.tenant_id,
            message_id=message_id if isinstance(message_id, str) and message_id else None,
            conversation_id=args.get("conversation_id") or (None if explicit_context else context.conversation_id),
            context=explicit_context,
            scope=_program_scope(args),
            actor_user_id=context.actor_user_id,
        )

    async def tools_assess_risk(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        tool_ids = args.get("tool_ids")
        if tool_ids is not None and not isinstance(tool_ids, list):
            raise ToolValidationError("tool_ids must be an array")
        return {"assessments": await service.assess_tool_risk(context.tenant_id, tool_ids=tool_ids)}

    async def tools_apply_approval_defaults(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        return await service.apply_risk_approval_defaults(
            context.tenant_id,
            actor=context.tool_name,
            dry_run=bool(args.get("dry_run", False)),
        )

    async def examples_load(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        return await service.load_example_conversation(
            context.tenant_id,
            conversation_id=args.get("conversation_id"),
            subject=args.get("subject"),
            actor=context.tool_name,
        )

    async def requirements_save(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        name = args.get("name")
        fields = args.get("fields")
        if not isinstance(name, str):
            raise ToolValidationError("name is required")
        if not isinstance(fields, dict):
            raise ToolValidationError("fields must be an object")
        return await service.save_requirements(
            context.tenant_id,
            name,
            fields,
            requirements_id=args.get("requirements_id"),
            source=args.get("source"),
            actor=context.tool_name,
        )

    async def documents_ingest(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        content = args.get("content")
        if not isinstance(content, str):
            raise ToolValidationError("content is required")
        return await service.ingest_document(
            context.tenant_id,
            content=content,
            document_id=args.get("document_id"),
            filename=args.get("filename"),
            mime_type=args.get("mime_type", "text/plain"),
            actor=context.tool_name,
        )

    def skills_synthesize(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        activation_match = args.get("activation_match")
        if not isinstance(activation_match, dict):
            raise ToolValidationError("activation_match is required")
        return service.synthesize_skill_proposal(
            context.tenant_id,
            skill_id=args["skill_id"],
            name=args["name"],
            instructions=args["instructions"],
            activation_match=activation_match,
            description=args.get("description"),
            triggers=args.get("triggers"),
            steps=args.get("steps"),
            source=args.get("source"),
            actor=context.tool_name,
        )

    async def changeset_propose(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        change_set = args.get("change_set")
        if not isinstance(change_set, dict):
            raise ToolValidationError("change_set is required")
        return await service.propose_change_set(
            context.tenant_id, change_set, actor=context.tool_name, actor_user_id=context.actor_user_id
        )

    async def changeset_list(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        del args
        return {"change_sets": await service.list_change_set_summaries(context.tenant_id)}

    async def changeset_get(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        change_set_id = args.get("change_set_id")
        if not isinstance(change_set_id, str):
            raise ToolValidationError("change_set_id is required")
        return (await service.get_change_set(context.tenant_id, change_set_id)).model_dump(mode="json")

    async def changeset_practice(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        change_set = args.get("change_set", args.get("change_set_id"))
        if change_set is None:
            raise ToolValidationError("change_set or change_set_id is required")
        await _require_reachable(context, conversation_id=args.get("conversation_id"))  # Domain 14
        return await service.practice_change_set(
            context.tenant_id,
            change_set,
            context=args.get("context"),
            conversation_id=args.get("conversation_id"),
            include_live_rules=bool(args.get("include_live_rules", False)),
            expected=args.get("expected"),
        )

    async def changeset_commit(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        change_set_id = args.get("change_set_id")
        if not isinstance(change_set_id, str):
            raise ToolValidationError("change_set_id is required")
        approved_by, request_id = await _approval_of(context, change_set_id)  # workflow bundles
        return await service.commit_change_set(
            context.tenant_id, change_set_id, actor=context.tool_name, actor_user_id=context.actor_user_id,
            conversation_id=context.conversation_id, approved_by=approved_by, approval_request_id=request_id,
        )

    async def changeset_rollback(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        change_set_id = args.get("change_set_id")
        if not isinstance(change_set_id, str):
            raise ToolValidationError("change_set_id is required")
        return await service.rollback_change_set(
            context.tenant_id, change_set_id, actor=context.tool_name, actor_user_id=context.actor_user_id,
            conversation_id=context.conversation_id,
        )

    # --- workflow bundles (setup/workflows.py): the workflow.* tools ------------------------
    # A workflow = a skill + program steps, proposed as one draft change-set and switched on
    # with ONE operator approval (workflow.activate is approval-gated; its card is built by
    # the approval-preview hook). Reached through the builtin.workflow_automation skill.
    def _change_set_id(args: dict[str, Any]) -> str:
        value = args.get("change_set_id")
        if not isinstance(value, str) or not value.strip():
            raise ToolValidationError("change_set_id is required (workflow.list shows them)")
        return value.strip()

    async def _approval_of(context: ToolExecutionContext, change_set_id: str) -> tuple[str | None, str | None]:
        """(approved_by, approval_request_id) of the approval that let this call run."""
        return await service.find_tool_approval(
            context.tenant_id,
            context.conversation_id,
            tool_name=context.tool_name,
            change_set_id=change_set_id,
            approval_request_id=context.metadata.get("approval_request_id"),
        )

    def _preview(hook: Any) -> dict[str, Any]:
        """ToolDefinition kwargs installing an approval-card hook (when the framework has one)."""
        return {"approval_preview": hook} if "approval_preview" in ToolDefinition.model_fields else {}

    def _card_hook(action: str) -> Any:
        async def hook(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
            card = await service.workflow_approval_summary(context.tenant_id, _change_set_id(args), action=action)
            return {"preview": card, "description": card["title"]}

        return hook

    async def workflow_propose(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        return await service.propose_workflow(
            context.tenant_id,
            name=args.get("name"),
            summary=args.get("summary"),
            skill=args.get("skill"),
            steps=args.get("steps"),
            scope=_program_scope(args),
            reply_mode=args.get("reply_mode") or None,
            change_set_id=args.get("change_set_id") or None,
            actor=context.tool_name,
            actor_user_id=context.actor_user_id,
        )

    async def workflow_activate(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        change_set_id = _change_set_id(args)
        approved_by, request_id = await _approval_of(context, change_set_id)
        return await service.activate_workflow(
            context.tenant_id,
            change_set_id,
            actor=context.tool_name,
            actor_user_id=context.actor_user_id,
            conversation_id=context.conversation_id,
            approved_by=approved_by,
            approval_request_id=request_id,
        )

    async def workflow_list(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        del args
        return {"workflows": await service.list_workflows(context.tenant_id)}

    async def workflow_get(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        return await service.get_workflow(context.tenant_id, _change_set_id(args))

    async def workflow_test(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        described = args.get("context") if isinstance(args.get("context"), dict) else None
        if not described:
            await _require_reachable(context, conversation_id=args.get("conversation_id"))  # Domain 14
        return await service.test_change_set(
            context.tenant_id,
            _change_set_id(args),
            context=described,
            conversation_id=None if described else (args.get("conversation_id") or context.conversation_id),
            actor_user_id=context.actor_user_id,
        )

    async def _set_paused(args: dict[str, Any], context: ToolExecutionContext, *, paused: bool) -> dict[str, Any]:
        return await service.set_change_set_paused(
            context.tenant_id,
            _change_set_id(args),
            paused=paused,
            actor=context.tool_name,
            actor_user_id=context.actor_user_id,
            conversation_id=context.conversation_id,
        )

    async def workflow_pause(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        return await _set_paused(args, context, paused=True)

    async def workflow_resume(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        return await _set_paused(args, context, paused=False)

    async def workflow_rollback(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        change_set_id = _change_set_id(args)
        result = await service.rollback_change_set(
            context.tenant_id,
            change_set_id,
            actor=context.tool_name,
            actor_user_id=context.actor_user_id,
            conversation_id=context.conversation_id,
        )
        brief = service.workflow_brief(await service.get_change_set(context.tenant_id, change_set_id))
        return {**brief, "programs_restored": result.get("programs_restored", [])}

    _workflow_id_params = {
        "type": "object",
        "properties": {
            "change_set_id": {"type": "string", "description": "The workflow's id (from workflow.propose or workflow.list)."}
        },
        "required": ["change_set_id"],
        "additionalProperties": False,
    }
    workflow_tools: list[tuple[ToolDefinition, Any]] = [
        (
            ToolDefinition(
                id="builtin_workflow_propose",
                tenant_id=tenant_id,
                name="workflow.propose",
                description=(
                    "Draft a WORKFLOW the user described: ONE bundle of a skill (the procedure and the tools it "
                    "uses) and program steps (when it runs), switched on together by workflow.activate. Nothing "
                    "goes live here. The steps are compiled in order against the live program (a later step may "
                    "read a tag an earlier classify step in `steps` declares); the result shows each step exactly "
                    "as it will be written (`compiled_steps`) plus `warnings`. On `proposed: false`, fix the "
                    "`errors` and propose again with the same name. The step that loads the skill (e.g. do: "
                    "[{set: {skills: [<skill id>], auto_approve_tools: [...]}}]) gets `assistant: on-arrival` "
                    "and `replies: draft` (reply_mode approve_each, the default) or `replies: send` (automatic) "
                    "unless it already says. Do not use `approval:` in a workflow step: list the tools that may "
                    "run without asking in auto_approve_tools."
                ),
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                side_effects=True,
                requires_approval=False,
                tags=[SKILL_GATED_TAG],
                parameters={
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "description": "What the user calls it, e.g. 'Quote requests'."},
                        "summary": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": (
                                "3-6 plain-language bullets for the user's approval card: when it runs, what it "
                                "does, what it updates on its own, what waits for their approval."
                            ),
                        },
                        "skill": {
                            "type": "object",
                            "description": "The procedure the assistant follows on each matching email.",
                            "properties": {
                                "id": {"type": "string", "description": "Stable id, e.g. 'travel-quote'."},
                                "name": {"type": "string"},
                                "description": {"type": "string", "description": "One line: what it handles."},
                                "instructions": {
                                    "type": "string",
                                    "description": "Numbered steps in the user's terms, naming the exact tools.",
                                },
                                "activates": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                    "description": "Tool-name globs the procedure uses, e.g. ['pricing.*', 'pdf.render_quote'].",
                                },
                            },
                            "required": ["id", "name", "instructions"],
                            "additionalProperties": False,
                        },
                        "steps": {
                            "type": "array",
                            "description": (
                                "Program steps in order. `step` is the body as for program.upsert_step "
                                "(when, unless, do, description); a step named like an existing one replaces it."
                            ),
                            "items": {
                                "type": "object",
                                "properties": {
                                    "name": {"type": "string", "description": "The step's name (its ## heading)."},
                                    "step": {
                                        "type": "object",
                                        "additionalProperties": True,
                                        "description": (
                                            "e.g. {\"when\": {\"tag\": \"quote_request\"}, \"do\": [{\"set\": "
                                            "{\"skills\": [\"travel-quote\"], \"auto_approve_tools\": [\"pricing.*\"]}}]}"
                                        ),
                                    },
                                    "after": {"type": "string", "description": "Place it right after this step."},
                                    "before": {"type": "string", "description": "Place it right before this step."},
                                },
                                "required": ["name", "step"],
                                "additionalProperties": False,
                            },
                        },
                        "reply_mode": {
                            "type": "string",
                            "enum": ["approve_each", "automatic"],
                            "description": (
                                "approve_each (default): every reply waits for the user's approval. automatic: "
                                "replies go out on their own (only when the user asked for that)."
                            ),
                        },
                        "scope": {
                            "type": "string",
                            "description": "Omit for your own mailbox's program; 'org' for the organization program; 'mailbox:<id>' for another mailbox.",
                        },
                        "change_set_id": {"type": "string", "description": "Revise this draft (omit for a new workflow)."},
                    },
                    "required": ["name", "summary", "skill", "steps"],
                    "additionalProperties": False,
                },
            ),
            workflow_propose,
        ),
        (
            ToolDefinition(
                id="builtin_workflow_activate",
                tenant_id=tenant_id,
                name="workflow.activate",
                description=(
                    "Switch a drafted workflow on: registers its skill and writes its steps into the program, all "
                    "or nothing. The user approves this call on a card that says, in plain words, when it runs, "
                    "how replies go out, what runs without asking and which tools it uses; that approval IS the "
                    "go-live decision, so call it right after explaining the workflow (do not ask in text first). "
                    "The result says who approved it and when it went live."
                ),
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                side_effects=True,
                tags=[SKILL_GATED_TAG],
                parameters=_workflow_id_params,
                **_preview(_card_hook("activate")),
            ),
            workflow_activate,
        ),
        (
            ToolDefinition(
                id="builtin_workflow_list",
                tenant_id=tenant_id,
                name="workflow.list",
                description=(
                    "List the workflows (draft, live, paused, rolled_back) with their plain-language summary, who "
                    "approved each and when it went live."
                ),
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                tags=[SKILL_GATED_TAG],
                parameters={"type": "object", "properties": {}, "additionalProperties": False},
            ),
            workflow_list,
        ),
        (
            ToolDefinition(
                id="builtin_workflow_get",
                tenant_id=tenant_id,
                name="workflow.get",
                description=(
                    "One workflow in full: summary, skill (instructions and tools), its steps as written, and, "
                    "when live, each step's state in the program."
                ),
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                tags=[SKILL_GATED_TAG],
                parameters=_workflow_id_params,
            ),
            workflow_get,
        ),
        (
            ToolDefinition(
                id="builtin_workflow_test",
                tenant_id=tenant_id,
                name="workflow.test",
                description=(
                    "Dry-run a workflow (a draft, as if it were live; or a live one) against an email you "
                    "describe in `context` (sender, subject, tags, has_attachment, ...). Classifiers are not "
                    "run: put the tag the classifier would give in `context.tags`. Returns `workflow_runs`, the "
                    "per-step `trace` and the `outcome`. Test a matching email AND a look-alike that must not "
                    "match. Nothing is changed."
                ),
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                tags=[SKILL_GATED_TAG],
                parameters={
                    "type": "object",
                    "properties": {
                        "change_set_id": {"type": "string"},
                        "context": {
                            "type": "object",
                            "additionalProperties": True,
                            "description": "A described email: sender, subject, tags, labels, folder, has_attachment, thread_length, ...",
                        },
                        "conversation_id": {"type": "string", "description": "Or test against this conversation's latest email."},
                    },
                    "required": ["change_set_id"],
                    "additionalProperties": False,
                },
            ),
            workflow_test,
        ),
        (
            ToolDefinition(
                id="builtin_workflow_pause",
                tenant_id=tenant_id,
                name="workflow.pause",
                description=(
                    "Stop a live workflow for now without removing it: the steps it added are disabled (it shows "
                    "as paused); workflow.resume switches them back on."
                ),
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                side_effects=True,
                requires_approval=False,
                tags=[SKILL_GATED_TAG],
                parameters=_workflow_id_params,
            ),
            workflow_pause,
        ),
        (
            ToolDefinition(
                id="builtin_workflow_resume",
                tenant_id=tenant_id,
                name="workflow.resume",
                description="Switch a paused workflow back on (re-enables exactly the steps workflow.pause disabled).",
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                side_effects=True,
                requires_approval=False,
                tags=[SKILL_GATED_TAG],
                parameters=_workflow_id_params,
            ),
            workflow_resume,
        ),
        (
            ToolDefinition(
                id="builtin_workflow_rollback",
                tenant_id=tenant_id,
                name="workflow.rollback",
                description=(
                    "Take a live (or paused) workflow out completely: the program gets its exact earlier text back "
                    "when nothing else changed it since (otherwise only the workflow's steps are removed, keeping "
                    "later edits), and its skill is deleted or restored to its earlier version. The user approves "
                    "this on a card."
                ),
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                side_effects=True,
                tags=[SKILL_GATED_TAG],
                parameters=_workflow_id_params,
                **_preview(_card_hook("rollback")),
            ),
            workflow_rollback,
        ),
    ]
    # --- end workflow bundles -----------------------------------------------------------------


    async def entity_author_resolution(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        resolver_tool = args.get("resolver_tool")
        if not isinstance(resolver_tool, str):
            raise ToolValidationError("resolver_tool is required")
        search_tool = args.get("search_tool")
        if search_tool is not None and not isinstance(search_tool, str):
            raise ToolValidationError("search_tool must be a string")
        return await service.author_entity_resolution_changeset(
            context.tenant_id,
            resolver_tool=resolver_tool,
            search_tool=search_tool,
            capture_as=args.get("capture_as", "customer"),
            change_set_id=args.get("change_set_id", "cs_entity_resolution"),
            actor=context.tool_name,
        )

    async def tools_generate_custom(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        spec = args.get("spec")
        if not isinstance(spec, dict):
            raise ToolValidationError("spec is required")
        return await service.generate_simple_tool(
            context.tenant_id,
            spec,
            register=bool(args.get("auto_register", False)),
            actor=context.tool_name,
        )

    async def debrief_summarize(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        del args
        return await service.summarize_run_provenance(context.tenant_id, context.conversation_id)

    async def debrief_propose(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        rule_updates = args.get("rule_updates")
        if not isinstance(rule_updates, list):
            raise ToolValidationError("rule_updates must be an array")
        return await service.propose_debrief_changeset(
            context.tenant_id,
            context.conversation_id,
            rule_updates=rule_updates,
            prompt_overlays=args.get("prompt_overlays"),
            change_set_id=args.get("change_set_id"),
            actor=context.tool_name,
        )

    async def admin_enter(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        return await service.enter_admin_mode(
            context.tenant_id,
            context.conversation_id,
            actor=context.tool_name,
            reason=args.get("reason"),
        )

    async def admin_exit(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        del args
        return await service.exit_admin_mode(
            context.tenant_id, context.conversation_id, actor=context.tool_name
        )

    # T14.G2 — Audit mode executors (config-proposal-first, authority-bounded).
    async def audit_enter(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        return await service.enter_audit_mode(
            context.tenant_id,
            context.conversation_id,
            actor=context.tool_name,
            actor_user_id=context.metadata.get("actor_user_id"),
            reason=args.get("reason"),
        )

    async def audit_exit(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        del args
        return await service.exit_audit_mode(
            context.tenant_id, context.conversation_id, actor=context.tool_name
        )

    # A step's `when` / `unless` entries: the program's condition vocabulary.
    _CONDITIONS_SCHEMA = {
        "type": "object",
        "properties": {
            "sender": {"description": "Sender address or '*@domain'; a list means any of them."},
            "sender_domain": {"description": "Sender's domain, e.g. 'example.com'."},
            "recipient": {"description": "Any To/Cc address."},
            "subject": {"description": "Text the subject contains (case-insensitive)."},
            "folder": {"description": "The folder the message is in now, e.g. 'Inbox'."},
            "label": {"description": "A label the message has."},
            "tag": {"description": "A tag from a classify step above; a list means any of them."},
            "missing_tag": {"description": "A tag the message must NOT have."},
            "fired": {"description": "Name of a step above that must have run for this message."},
            "has_attachment": {"type": "boolean"},
            "attachment_type": {"description": "MIME type, e.g. 'application/pdf'."},
            "thread_length": {"description": "A number, or {\"gte\": 3} / {\"lte\": 1}."},
            "day_of_week": {"type": "array", "items": {"type": "string"}, "description": "e.g. [\"sat\", \"sun\"] (local time)."},
            "time_of_day": {"type": "object", "properties": {"between": {"type": "array", "items": {"type": "string"}}}, "description": "{\"between\": [\"18:00\", \"08:00\"]} (local time)."},
        },
        "additionalProperties": True,
    }

    # The changeset.practice context: the RuleEvaluationContext shape (server fills tenant_id).
    eval_context_schema, ctx_defs = _model_object_schema(RuleEvaluationContext, drop=("tenant_id",))
    # Change-set payloads embed a full AutomationChangeSet (nested rules/skills/overlays)
    # and inject tenant_id server-side, so they're advertised from the model schema rather
    # than routed through a ToolInput (which would demand tenant_id and re-validate nested).
    change_set_schema, cs_defs = _model_object_schema(AutomationChangeSet, drop=("tenant_id",))
    changeset_propose_params = {
        "type": "object",
        "properties": {"change_set": change_set_schema},
        "required": ["change_set"],
        "additionalProperties": False,
        "$defs": cs_defs,
    }
    changeset_practice_params = {
        "type": "object",
        "properties": {
            "change_set": change_set_schema,
            "change_set_id": {"type": "string"},
            "context": eval_context_schema,
            "conversation_id": {"type": "string"},
            "include_live_rules": {"type": "boolean"},
            "expected": {
                "type": "object",
                "additionalProperties": True,
                "description": "Target outcome to diff the predicted effects against.",
            },
        },
        "additionalProperties": False,
        "$defs": {**cs_defs, **ctx_defs},
    }

    input_models: dict[str, type[ToolInput]] = {
        "config.get_status": _NoArgsInput,
        "onboarding.first_rule_tutorial": OnboardingTutorialInput,
        "setup.set_complete": SetupCompleteInput,
        "skills.list": _NoArgsInput,
        "debrief.propose": DebriefProposeInput,
        "requirements.save": RequirementsSaveInput,
        "tools.assess_risk": ToolsAssessRiskInput,
        "tools.generate_custom": ToolsGenerateCustomInput,
        "tools.register": ToolsRegisterInput,
        "skills.register": SkillsRegisterInput,
        "skills.synthesize": SkillsSynthesizeInput,
    }

    definitions_and_executors = [
        (
            ToolDefinition(
                id="builtin_config_get_status",
                tenant_id=tenant_id,
                name="config.get_status",
                description="Return setup status for mailboxes, tools, skills, and pending secure inputs.",
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
            ),
            config_get_status,
        ),
        (
            ToolDefinition(
                id="builtin_config_set_branding",
                tenant_id=tenant_id,
                name="config.set_branding",
                description=(
                    "Update the UI branding/theme. Accepts any of: app_name, accent, "
                    "accent_contrast, user_bubble, user_bubble_text. Colors must be hex "
                    "(e.g. #0b7285), rgb()/rgba(), or a CSS color keyword. Use this when the "
                    "user asks to change the app's colors or name."
                ),
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                side_effects=True,
                requires_approval=False,
                parameters={
                    "type": "object",
                    "properties": {
                        "app_name": {"type": "string"},
                        "accent": {"type": "string"},
                        "accent_contrast": {"type": "string"},
                        "user_bubble": {"type": "string"},
                        "user_bubble_text": {"type": "string"},
                    },
                },
            ),
            config_set_branding,
        ),
        (
            ToolDefinition(
                id="builtin_onboarding_first_rule_tutorial",
                tenant_id=tenant_id,
                name="onboarding.first_rule_tutorial",
                description=(
                    "Record how the first-rule tutorial (the spam/scam filter offer) ended: 'completed' once "
                    "the filter is set up, 'declined' when the user says no. From then on, recommend marking "
                    "setup complete (setup.set_complete) until it is."
                ),
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                side_effects=True,
                requires_approval=False,
            ),
            onboarding_first_rule_tutorial,
        ),
        (
            ToolDefinition(
                id="builtin_setup_set_complete",
                tenant_id=tenant_id,
                name="setup.set_complete",
                description=(
                    "Mark the workspace's initial setup complete (complete=true) or reopen it (false). Once it "
                    "is complete, configuration changes from connected apps such as Claude Code need the "
                    "user's approval in automailic. Call it only when the user says so: it always waits for "
                    "their approval."
                ),
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                side_effects=True,
                requires_approval=True,
                required_permission=PERMISSION_CONFIG_GLOBAL,
            ),
            setup_set_complete,
        ),
        (
            ToolDefinition(
                id="builtin_runtime_set_model",
                tenant_id=tenant_id,
                name="runtime.set_model",
                description=(
                    "Change the LLM the agent runs on (and optionally its provider/base_url). Call "
                    "this when the user asks to switch, upgrade, or change the model — it is a "
                    "one-call config change, not a deployment task. Current Anthropic models: "
                    "claude-sonnet-5 (default), claude-opus-5, claude-fable-5-1, claude-haiku-4-5-20251001. "
                    "OpenAI: gpt-5.4-mini. Anthropic models work with base_url "
                    "https://api.anthropic.com/v1 (native transport is selected automatically). "
                    "The API key is kept unless the provider changes."
                ),
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                side_effects=True,
                requires_approval=False,
                parameters={
                    "type": "object",
                    "properties": {
                        "model": {"type": "string", "description": "Model id, e.g. 'claude-sonnet-5'."},
                        "base_url": {"type": "string", "description": "Optional API base URL; defaults to the current one."},
                        "provider": {
                            "type": "string",
                            "enum": ["openai_compatible", "anthropic"],
                            "description": "Optional; defaults to the current provider.",
                        },
                    },
                    "required": ["model"],
                    "additionalProperties": False,
                },
            ),
            runtime_set_model,
        ),
        (
            ToolDefinition(
                id="builtin_mcp_refresh",
                tenant_id=tenant_id,
                name="mcp.refresh",
                description=(
                    "Connect to a registered MCP server and (re)discover its tools so they "
                    "become callable. Call this after the server's required secrets have been "
                    "provided, or to refresh a server's tool list."
                ),
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                tags=[SKILL_GATED_TAG],
                parameters={
                    "type": "object",
                    "properties": {"server_id": {"type": "string", "description": "The registered MCP server id."}},
                    "required": ["server_id"],
                    "additionalProperties": False,
                },
            ),
            mcp_refresh,
        ),
        (
            ToolDefinition(
                id="builtin_mcp_import_config",
                tenant_id=tenant_id,
                name="mcp.import_config",
                description=(
                    "Import MCP servers from a Claude Code .mcp.json or Claude Desktop "
                    "claude_desktop_config.json ({\"mcpServers\": {...}}): registers each server, "
                    "connects it and discovers its tools. ${CLAUDE_PROJECT_DIR} expands to project_dir "
                    "(default: the config file's folder). Secrets in env/headers are never stored "
                    "from the file — they become secure-input requests. Returns a per-server report "
                    "(tools discovered, which run without approval, pending secrets, errors). Stdio "
                    "servers spawn OS subprocesses — requires elevated admin approval."
                ),
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                side_effects=True,
                # Same posture as tools.register: registering stdio servers is an RCE surface.
                required_permission="admin",
                tags=[SKILL_GATED_TAG],
                parameters={
                    "type": "object",
                    "properties": {
                        "config_json": {
                            "type": "string",
                            "description": "The config file's JSON text. Give this or path.",
                        },
                        "path": {
                            "type": "string",
                            "description": "Path to a local .mcp.json / claude_desktop_config.json. Give this or config_json.",
                        },
                        "project_dir": {
                            "type": "string",
                            "description": "Directory ${CLAUDE_PROJECT_DIR} expands to (default: the config file's folder).",
                        },
                        "only": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Import only these server names (default: all).",
                        },
                        "overwrite": {
                            "type": "boolean",
                            "description": "Replace servers that are already registered (default false).",
                        },
                    },
                    "additionalProperties": False,
                },
            ),
            mcp_import_config,
        ),
        (
            ToolDefinition(
                id="builtin_drivers_configure_mailbox",
                tenant_id=tenant_id,
                name="drivers.configure_mailbox",
                description=(
                    "Configure a mailbox's email connection (non-secret settings) and request its "
                    "secrets via secure input — never accept a secret in chat. For a standard "
                    "IMAP/SMTP host (e.g. GoDaddy) use provider='imap_smtp' and put hosts/ports in "
                    "driver_config, then set credential_kind='password' and list the password in "
                    "secret_fields so the user enters it securely. "
                    "For Microsoft 365 / Outlook, first ask the user whether they want an application "
                    "connection with application credentials (system/background access to the mailbox) "
                    "or simply to sign into their own inbox (delegated). Both use "
                    "provider='microsoft_graph'. The tenant id and application (client) id are NOT "
                    "secrets — put them directly in driver_config "
                    "({\"tenant_id\": ..., \"client_id\": ..., \"email_address\": ...}); you may collect "
                    "them in chat. Only the client secret is sensitive. "
                    "Application path: also set credential_kind='microsoft_graph' and list ONLY "
                    "client_secret in secret_fields (the user enters it in a secure form). "
                    "Delegated path: no secret_fields at all — just driver_config. "
                    "After configuring, tell the user to click 'Sign in' / 'Connect Outlook' in the UI "
                    "to complete the Microsoft sign-in (the popup cannot run from chat; delegated access "
                    "requires it). "
                    "For Gmail / Google Workspace, activate the 'Connect Gmail / Google Workspace' skill first: "
                    "the simplest route is provider='imap_smtp' with a Gmail app password "
                    "(imap.gmail.com:993 / smtp.gmail.com:465, credential_kind='password'). "
                    "For the Gmail API route, use provider='gmail_api' and credential_kind='gmail_api'. "
                    "The mode is chosen by which credentials you supply; each secret is stored flat (list it "
                    "in secret_fields — no nesting needed). Single user (delegated): put the NON-secret OAuth "
                    "client id and email_address in driver_config ({\"client_id\": ..., \"email_address\": ...}) "
                    "and list client_secret AND refresh_token in secret_fields. The refresh token is what gives "
                    "durable access — a bare access_token expires in about an hour. Organization-wide "
                    "(domain-wide delegation): put email_address in driver_config (it becomes the impersonated "
                    "subject automatically), put the NON-secret service-account client_email in "
                    "credential_values, and list the service account's private_key in secret_fields; this "
                    "ALSO requires the customer's Google Workspace super-admin to authorize the service account "
                    "in the Admin Console (Domain-wide delegation). Gmail has no in-app sign-in popup yet, so the "
                    "refresh token or service-account key is created in the Google Cloud Console — activate the "
                    "'Connect Gmail / Google Workspace' skill for the step-by-step runbook. "
                    "When the secure form is shown, STOP and wait — you'll be notified "
                    "automatically once the secret is provided."
                ),
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                side_effects=True,
                parameters={
                    "type": "object",
                    "properties": {
                        "mailbox_id": {"type": "string", "description": "The mailbox id to configure."},
                        "provider": {
                            "type": "string",
                            "enum": ["imap_smtp", "microsoft_graph", "gmail_api"],
                            "description": "Driver type. Use 'imap_smtp' for standard IMAP/SMTP hosts.",
                        },
                        "driver_config": {
                            "type": "object",
                            "description": (
                                "Non-secret connection settings. For imap_smtp: "
                                '{"email_address": "user@example.com", '
                                '"imap": {"host": "imap.host", "port": 993, "use_tls": true}, '
                                '"smtp": {"host": "smtp.host", "port": 465, "use_tls": true}}. '
                                "Never put passwords here."
                            ),
                            "properties": {
                                "email_address": {"type": "string"},
                                "client_id": {
                                    "type": "string",
                                    "description": (
                                        "Non-secret OAuth client id. For gmail_api (delegated) and "
                                        "microsoft_graph; the matching client secret goes in secret_fields."
                                    ),
                                },
                                "imap": {
                                    "type": "object",
                                    "properties": {
                                        "host": {"type": "string"},
                                        "port": {"type": "integer"},
                                        "use_tls": {"type": "boolean"},
                                    },
                                },
                                "smtp": {
                                    "type": "object",
                                    "properties": {
                                        "host": {"type": "string"},
                                        "port": {"type": "integer"},
                                        "use_tls": {"type": "boolean"},
                                    },
                                },
                            },
                        },
                        "credential_kind": {
                            "type": "string",
                            "description": "Credential type, e.g. 'password' for IMAP/SMTP.",
                        },
                        "credential_values": {
                            "type": "object",
                            "description": "Non-secret credential fields only. NEVER include a password.",
                            "additionalProperties": True,
                        },
                        "secret_fields": {
                            "type": "array",
                            "description": (
                                "Secret fields to collect out-of-band via secure input, e.g. "
                                '[{"name": "password", "description": "Email password"}]. The password is '
                                "requested securely and never passed through chat."
                            ),
                            "items": {
                                "type": "object",
                                "properties": {
                                    "name": {"type": "string", "description": "Field key (e.g. 'password')."},
                                    "description": {
                                        "type": "string",
                                        "description": "User-facing caption shown on the secure form.",
                                    },
                                },
                                "required": ["name", "description"],
                                "additionalProperties": True,
                            },
                        },
                        "credential_ref": {"type": "string"},
                        "driver": {"type": "string", "description": "Deprecated alias for 'provider'."},
                    },
                    "required": ["mailbox_id"],
                    "additionalProperties": False,
                },
            ),
            drivers_configure_mailbox,
        ),
        (
            ToolDefinition(
                id="builtin_drivers_healthcheck_mailbox",
                tenant_id=tenant_id,
                name="drivers.healthcheck_mailbox",
                requires=["mailbox"],
                description=(
                    "Verify that the connected mailbox actually works by opening a live "
                    "connection and authenticating (IMAP login + SMTP login for imap_smtp). "
                    "Call this after the password has been provided to confirm the connection "
                    "is live. Returns {ok, reason, error}; ok=false with reason 'no_credential' "
                    "means the password hasn't been entered yet, 'connect_failed' means the "
                    "host/port/credentials were rejected. Operates on the active user's mailbox; "
                    "mailbox_id is optional in single-user deployments."
                ),
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                parameters={
                    "type": "object",
                    "properties": {
                        "mailbox_id": {
                            "type": "string",
                            "description": "Optional mailbox id; defaults to the active user's mailbox.",
                        },
                    },
                    "additionalProperties": False,
                },
            ),
            drivers_healthcheck_mailbox,
        ),
        (
            ToolDefinition(
                id="builtin_embedding_configure",
                tenant_id=tenant_id,
                name="embedding.configure",
                description=(
                    "Configure the embedding (vector) model that powers semantic search and "
                    "RAG — the non-secret settings; the API key is requested via secure input, "
                    "never accepted in chat. Use provider='openai_compatible' (the default, which "
                    "covers OpenAI, Voyage, Together, and local servers like Ollama / "
                    "text-embeddings-inference / vLLM / LM Studio). Put the endpoint in base_url "
                    "(e.g. 'https://api.openai.com/v1', or 'http://localhost:11434/v1' for a local "
                    "server) and the model in model (e.g. 'text-embedding-3-small', "
                    "'nomic-embed-text'). LOCAL endpoints (localhost / .local) need NO key — "
                    "nothing further is requested. For a REMOTE endpoint a secure form is shown to "
                    "collect the API key; when it is, STOP and wait — you'll be notified once it's "
                    "provided. After the key is in (or immediately, for local), call "
                    "embedding.healthcheck to verify the endpoint and lock the vector dimension. "
                    "Changing the model or base_url resets the dimension and requires another "
                    "healthcheck."
                ),
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                side_effects=True,
                requires_approval=False,
                tags=[SKILL_GATED_TAG],
                parameters={
                    "type": "object",
                    "properties": {
                        "provider": {
                            "type": "string",
                            "enum": ["openai_compatible"],
                            "description": "Embedding API protocol. 'openai_compatible' covers remote and local.",
                        },
                        "model": {"type": "string", "description": "Embedding model id, e.g. 'text-embedding-3-small'."},
                        "base_url": {
                            "type": "string",
                            "description": "API root, e.g. 'https://api.openai.com/v1' or 'http://localhost:11434/v1'.",
                        },
                        "dimensions": {
                            "type": "integer",
                            "description": "Optional output dimension override; normally left unset and discovered by healthcheck.",
                        },
                        "input_type": {
                            "type": "string",
                            "enum": ["none", "query_document"],
                            "description": "Set 'query_document' only for providers (Voyage/Cohere) that distinguish query vs document embeddings.",
                        },
                        "enabled": {"type": "boolean", "description": "Whether the embedding runtime is enabled (default true)."},
                    },
                    "additionalProperties": False,
                },
            ),
            embedding_configure,
        ),
        (
            ToolDefinition(
                id="builtin_embedding_healthcheck",
                tenant_id=tenant_id,
                name="embedding.healthcheck",
                description=(
                    "Verify the configured embedding model by running a one-input test embed, and "
                    "lock the model's output dimension so the vector index is sized correctly. Call "
                    "this after embedding.configure (and, for a remote endpoint, after the API key "
                    "has been entered in the secure form). Returns the embedding status; "
                    "status='ready' with a dimension means it works, 'awaiting_secret' means the key "
                    "hasn't been entered yet, 'needs_probe' means the endpoint could not be reached."
                ),
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                parameters={"type": "object", "properties": {}, "additionalProperties": False},
            ),
            embedding_healthcheck,
        ),
        (
            ToolDefinition(
                id="builtin_skills_register",
                tenant_id=tenant_id,
                name="skills.register",
                description="Register a reusable skill and its prompt instructions.",
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                side_effects=True,
                requires_approval=False,
                tags=[SKILL_GATED_TAG],
                # parameters advertised from SkillsRegisterInput (input_model below).
            ),
            skills_register,
        ),
        (
            ToolDefinition(
                id="builtin_skills_import",
                tenant_id=tenant_id,
                name="skills.import",
                description=(
                    "Import an Anthropic-style SKILL.md (YAML frontmatter + markdown body) as a "
                    "reusable skill. Provide either 'markdown' (the file contents) or 'path' (a "
                    "skill folder containing SKILL.md). The skill's 'activates' list enables its "
                    "tools when the skill is activated."
                ),
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                side_effects=True,
                requires_approval=False,
                tags=[SKILL_GATED_TAG],
                parameters={
                    "type": "object",
                    "properties": {
                        "markdown": {"type": "string", "description": "Full SKILL.md text (frontmatter + body)."},
                        "path": {"type": "string", "description": "Path to a skill folder containing SKILL.md."},
                        "skill_id": {"type": "string", "description": "Optional explicit skill id; defaults to a slug of the name."},
                    },
                    "additionalProperties": False,
                },
            ),
            skills_import,
        ),
        (
            ToolDefinition(
                id="builtin_skills_list",
                tenant_id=tenant_id,
                name="skills.list",
                description="List registered skills for the tenant.",
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
            ),
            skills_list,
        ),
        (
            ToolDefinition(
                id="builtin_skills_activate",
                tenant_id=tenant_id,
                name="skills.activate",
                description="Activate a registered skill for the current conversation.",
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                side_effects=True,
                # Activation only merges the skill's `activates` globs into the
                # conversation's active_tools — a purely internal state change that touches
                # nothing external. The mail actions it unlocks (e.g. web.call_url,
                # rules.block_sender) carry their own approval, so gating activation itself just
                # adds a tedious extra prompt. Auto-approve it.
                requires_approval=False,
                parameters={
                    "type": "object",
                    "properties": {"skill_id": {"type": "string"}},
                    "required": ["skill_id"],
                    "additionalProperties": False,
                },
            ),
            skills_activate,
        ),
        (
            ToolDefinition(
                id="builtin_tools_register",
                tenant_id=tenant_id,
                name="tools.register",
                description=(
                    "Register a custom tool or MCP server manifest. "
                    "Registering an MCP stdio server spawns an OS subprocess — "
                    "requires elevated admin approval (T03.S1 security gate)."
                ),
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                side_effects=True,
                # T03.S1: stdio servers are OS-level RCE surfaces; require admin
                # approval for all tool registration (the gateway checks this field).
                required_permission="admin",
                tags=[SKILL_GATED_TAG],
                # parameters advertised from ToolsRegisterInput (input_model below).
            ),
            tools_register,
        ),
        (
            ToolDefinition(
                id="builtin_tools_unregister",
                tenant_id=tenant_id,
                name="tools.unregister",
                description="Unregister a managed tool or MCP server manifest.",
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                side_effects=True,
                tags=[SKILL_GATED_TAG],
                parameters={
                    "type": "object",
                    "properties": {
                        "identifier": {"type": "string"},
                        "reason": {"type": "string"},
                    },
                    "required": ["identifier"],
                    "additionalProperties": False,
                },
            ),
            tools_unregister,
        ),
        (
            ToolDefinition(
                id="builtin_tools_list",
                tenant_id=tenant_id,
                name="tools.list",
                description="List registered tools and optional health information.",
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                tags=[SKILL_GATED_TAG],
                parameters={
                    "type": "object",
                    "properties": {"include_health": {"type": "boolean"}},
                    "additionalProperties": False,
                },
            ),
            tools_list,
        ),
        (
            ToolDefinition(
                id="builtin_tools_enable",
                tenant_id=tenant_id,
                name="tools.enable",
                description="Enable a tool at a scope.",
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                side_effects=True,
                requires_approval=False,
                tags=[SKILL_GATED_TAG],
                parameters={
                    "type": "object",
                    "properties": {
                        "tool_id": {"type": "string"},
                        "scope_type": {"type": "string"},
                        "scope_id": {"type": "string"},
                    },
                    "required": ["tool_id"],
                    "additionalProperties": False,
                },
            ),
            tools_enable,
        ),
        (
            ToolDefinition(
                id="builtin_tools_disable",
                tenant_id=tenant_id,
                name="tools.disable",
                description="Disable a tool at a scope.",
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                side_effects=True,
                requires_approval=False,
                tags=[SKILL_GATED_TAG],
                parameters={
                    "type": "object",
                    "properties": {
                        "tool_id": {"type": "string"},
                        "scope_type": {"type": "string"},
                        "scope_id": {"type": "string"},
                        "reason": {"type": "string"},
                    },
                    "required": ["tool_id"],
                    "additionalProperties": False,
                },
            ),
            tools_disable,
        ),
        (
            ToolDefinition(
                id="builtin_program_get",
                tenant_id=tenant_id,
                name="program.get",
                description=(
                    "Read an automation program: the ordered steps that run for every arriving message. "
                    "Returns the program as ONE readable document: a `## Name` heading plus one yaml block "
                    "per step, run top to bottom (position is the order; there is no priority). For a "
                    "mailbox program it notes what the organization program does BEFORE it and which model "
                    "classify steps run on. Status lines above it give errors, warnings, whether you can "
                    "edit it, and every program there is. The language reference is in the skill; pass "
                    "reference=true to include it. Change a program with program.upsert_step (one step), program.remove_step, "
                    "or program.put (the whole document)."
                ),
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                tags=[SKILL_GATED_TAG],
                parameters={
                    "type": "object",
                    "properties": {
                        "scope": {"type": "string", "description": "Omit for your own mailbox's program; 'org' for the organization program; 'mailbox:<id>' for another mailbox."},
                        "reference": {"type": "boolean", "description": "Include the language reference comment that opens the document (it is already in the Automation Program skill). Default false."},
                    },
                    "additionalProperties": False,
                },
            ),
            program_get,
        ),
        (
            ToolDefinition(
                id="builtin_program_upsert_step",
                tenant_id=tenant_id,
                name="program.upsert_step",
                description=(
                    "Add or replace ONE step, by name (matching ignores case). `step` is the whole step "
                    "body; it REPLACES the step, so copy the current step from program.get and change what "
                    "you need. A new step goes at the end unless `after` or `before` names a step; for an "
                    "existing step, `after`/`before` moves it. Compiled with the whole program: nothing is "
                    "applied on an error, and each error says how to fix it. The result lists what changed "
                    "(`changes`), so check nothing was dropped by mistake. The one-call way to block a "
                    "sender (extend the sender-list step), add a sorting step, or retune a classifier."
                ),
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                side_effects=True,
                requires_approval=False,
                tags=[SKILL_GATED_TAG],
                parameters={
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "description": "The step's name (its ## heading)."},
                        "step": {
                            "type": "object",
                            "description": (
                                "The step body, e.g. {\"when\": {\"sender\": [\"*@spam.example\"]}, "
                                "\"do\": [{\"move\": \"Junk Email\"}, \"stop\"], \"description\": \"why\"}. "
                                "Keys: when, unless, do, description, enabled, dry_run, one_shot, expires_at, meta."
                            ),
                            "properties": {
                                "when": {**_CONDITIONS_SCHEMA, "description": "Conditions that must all hold; omit for every message."},
                                "unless": {
                                    "type": "array",
                                    "items": _CONDITIONS_SCHEMA,
                                    "description": "Condition sets; if any one holds, the step is skipped.",
                                },
                                "do": {
                                    "type": "array",
                                    "items": {
                                        "description": (
                                            "One action: {\"move\": folder}, {\"label\": [..]}, {\"classify\": {\"name\": .., "
                                            "\"classes\": {tag: meaning}}}, {\"set\": {\"assistant\": \"off\", ...}}, "
                                            "{\"notify\": {\"message\": ..}}, {\"forward\": address}, {\"run\": {\"tool\": ..}}, "
                                            "\"stop\" or \"contain\"."
                                        )
                                    },
                                    "description": "Actions, carried out in order.",
                                },
                                "description": {"type": "string", "description": "Why the step exists."},
                                "enabled": {"type": "boolean"},
                                "dry_run": {"type": "boolean", "description": "Record what it would do, act never."},
                                "one_shot": {"type": "boolean"},
                                "expires_at": {"type": "string", "description": "ISO-8601 time after which the step stops running."},
                            },
                            "additionalProperties": True,
                        },
                        "after": {"type": "string", "description": "Put the step right after this step (moves an existing step)."},
                        "before": {"type": "string", "description": "Put the step right before this step (moves an existing step)."},
                        "scope": {"type": "string", "description": "Omit for your own mailbox's program; 'org' for the organization program; 'mailbox:<id>' for another mailbox."},
                        "dry_run": {"type": "boolean", "description": "Compile and report the changes without applying."},
                    },
                    "required": ["name", "step"],
                    "additionalProperties": False,
                },
            ),
            program_upsert_step,
        ),
        (
            ToolDefinition(
                id="builtin_program_remove_step",
                tenant_id=tenant_id,
                name="program.remove_step",
                description=(
                    "Delete ONE step by name (matching ignores case). Refused, with the reason, if a step "
                    "below it depends on it (reads a tag only it declares, or names it in `fired:`)."
                ),
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                side_effects=True,
                requires_approval=False,
                tags=[SKILL_GATED_TAG],
                parameters={
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "description": "The step's name (its ## heading)."},
                        "scope": {"type": "string", "description": "Omit for your own mailbox's program; 'org' for the organization program; 'mailbox:<id>' for another mailbox."},
                        "dry_run": {"type": "boolean"},
                    },
                    "required": ["name"],
                    "additionalProperties": False,
                },
            ),
            program_remove_step,
        ),
        (
            ToolDefinition(
                id="builtin_program_put",
                tenant_id=tenant_id,
                name="program.put",
                description=(
                    "Replace a WHOLE program with an edited copy of the `text` from program.get (the "
                    "reference comment at the top may stay or go). Use it for several changes at once or to "
                    "reorder steps. Compiled first: nothing is applied on an error, and each error names the "
                    "line, the step and the fix. Steps you leave out are deleted, so a put that drops steps "
                    "is refused unless you list them in `remove_steps`. Comments are not kept: say why a step "
                    "exists in its `description`. Returns per-step `changes` and warnings. The org program "
                    "needs the org_admin role; your own mailbox program is always yours to write."
                ),
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                side_effects=True,
                requires_approval=False,
                tags=[SKILL_GATED_TAG],
                parameters={
                    "type": "object",
                    "properties": {
                        "text": {"type": "string", "description": "The full program document."},
                        "scope": {"type": "string", "description": "Omit for your own mailbox's program; 'org' for the organization program; 'mailbox:<id>' for another mailbox."},
                        "remove_steps": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Names of steps this edit deletes on purpose.",
                        },
                        "dry_run": {"type": "boolean", "description": "Compile and report the changes without applying."},
                    },
                    "required": ["text"],
                    "additionalProperties": False,
                },
            ),
            program_put,
        ),
        (
            ToolDefinition(
                id="builtin_program_explain",
                tenant_id=tenant_id,
                name="program.explain",
                description=(
                    "Show what the programs do to one message, step by step: each step `ran`, `ran, then "
                    "stopped this program`, `skipped` (with the condition that failed), `not reached`, "
                    "`disabled` or `dry run`. Also returns `outcome` (the actions the message ends up with, "
                    "in program words), `final_folder` and `model_calls` (the classify steps it costs). "
                    "Nothing is changed and classifiers are not re-run: a real message keeps the tags it got "
                    "when it arrived. Pass `message_id` (any message id or a handle from this thread), omit "
                    "it for the latest message of this thread, or pass `context` (sender, subject, folder, "
                    "tags, labels, has_attachment, event_timestamp...) to test mail that has not arrived."
                ),
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                tags=[SKILL_GATED_TAG],
                parameters={
                    "type": "object",
                    "properties": {
                        "message_id": {"type": "string", "description": "A message id, or a handle from this thread."},
                        "conversation_id": {"type": "string"},
                        "context": {
                            "type": "object",
                            "description": "A described message: sender, subject, folder, tags, labels, has_attachment, event_timestamp, ...",
                            "additionalProperties": True,
                        },
                        "scope": {"type": "string", "description": "Omit for your own mailbox's program; 'org' for the organization program; 'mailbox:<id>' for another mailbox."},
                    },
                    "additionalProperties": False,
                },
            ),
            program_explain,
        ),
        (
            ToolDefinition(
                id="builtin_tools_assess_risk",
                tenant_id=tenant_id,
                name="tools.assess_risk",
                description="Assess registered tools for consequential actions and recommend approval defaults.",
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                tags=[SKILL_GATED_TAG],
                # parameters advertised from ToolsAssessRiskInput (input_model below).
            ),
            tools_assess_risk,
        ),
        (
            ToolDefinition(
                id="builtin_tools_apply_approval_defaults",
                tenant_id=tenant_id,
                name="tools.apply_approval_defaults",
                description="Require operator approval by default for tools flagged as consequential.",
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                side_effects=True,
                tags=[SKILL_GATED_TAG],
                parameters={
                    "type": "object",
                    "properties": {"dry_run": {"type": "boolean"}},
                    "additionalProperties": False,
                },
            ),
            tools_apply_approval_defaults,
        ),
        (
            ToolDefinition(
                id="builtin_examples_load",
                tenant_id=tenant_id,
                name="examples.load",
                description="Load a real conversation into the config context as a teaching corpus.",
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                tags=[SKILL_GATED_TAG],
                parameters={
                    "type": "object",
                    "properties": {
                        "conversation_id": {"type": "string"},
                        "subject": {"type": "string"},
                    },
                    "additionalProperties": False,
                },
            ),
            examples_load,
        ),
        (
            ToolDefinition(
                id="builtin_requirements_save",
                tenant_id=tenant_id,
                name="requirements.save",
                description="Save or version a structured requirements artifact capturing the operator's process.",
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                side_effects=True,
                requires_approval=False,
                tags=[SKILL_GATED_TAG],
                # parameters advertised from RequirementsSaveInput (input_model below).
            ),
            requirements_save,
        ),
        (
            ToolDefinition(
                id="builtin_documents_ingest",
                tenant_id=tenant_id,
                name="documents.ingest",
                description="Ingest a document's extracted text into a config session as a source artifact.",
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                side_effects=True,
                requires_approval=False,
                tags=[SKILL_GATED_TAG],
                parameters={
                    "type": "object",
                    "properties": {
                        "content": {"type": "string"},
                        "document_id": {"type": "string"},
                        "filename": {"type": "string"},
                        "mime_type": {"type": "string"},
                    },
                    "required": ["content"],
                    "additionalProperties": False,
                },
            ),
            documents_ingest,
        ),
        (
            ToolDefinition(
                id="builtin_skills_synthesize",
                tenant_id=tenant_id,
                name="skills.synthesize",
                description="Draft a {skill, activation_rule} proposal from instructions and an activation match.",
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                tags=[SKILL_GATED_TAG],
                # parameters advertised from SkillsSynthesizeInput (input_model below).
            ),
            skills_synthesize,
        ),
        (
            ToolDefinition(
                id="builtin_changeset_propose",
                tenant_id=tenant_id,
                name="changeset.propose",
                description="Validate and persist a draft change-set bundle without applying it.",
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                side_effects=True,
                requires_approval=False,
                tags=[SKILL_GATED_TAG],
                parameters=changeset_propose_params,
            ),
            changeset_propose,
        ),
        (
            ToolDefinition(
                id="builtin_changeset_list",
                tenant_id=tenant_id,
                name="changeset.list",
                description="List draft and committed change-sets for the tenant.",
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                tags=[SKILL_GATED_TAG],
                parameters={"type": "object", "properties": {}, "additionalProperties": False},
            ),
            changeset_list,
        ),
        (
            ToolDefinition(
                id="builtin_changeset_get",
                tenant_id=tenant_id,
                name="changeset.get",
                description="Return the full draft of a change-set by id.",
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                tags=[SKILL_GATED_TAG],
                parameters={
                    "type": "object",
                    "properties": {"change_set_id": {"type": "string"}},
                    "required": ["change_set_id"],
                    "additionalProperties": False,
                },
            ),
            changeset_get,
        ),
        (
            ToolDefinition(
                id="builtin_changeset_practice",
                tenant_id=tenant_id,
                name="changeset.practice",
                description="Simulate a draft change-set against an example, side-effect-free, and compare to a target.",
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                tags=[SKILL_GATED_TAG],
                parameters=changeset_practice_params,
            ),
            changeset_practice,
        ),
        (
            ToolDefinition(
                id="builtin_signatures_get",
                tenant_id=tenant_id,
                name="signatures.get",
                description="Return the configured outbound signature (text + HTML) for a mailbox.",
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                tags=[],
                parameters={
                    "type": "object",
                    "properties": {"mailbox_id": {"type": "string"}},
                    "required": ["mailbox_id"],
                    "additionalProperties": False,
                },
            ),
            signatures_get,
        ),
        (
            ToolDefinition(
                id="builtin_signatures_set",
                tenant_id=tenant_id,
                name="signatures.set",
                description="Set the outbound signature (text + HTML) injected on a mailbox's sent mail.",
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                side_effects=True,
                requires_approval=False,
                tags=[],
                parameters={
                    "type": "object",
                    "properties": {
                        "mailbox_id": {"type": "string"},
                        "text": {"type": "string", "description": "Plain-text signature body."},
                        "html": {"type": "string", "description": "Optional HTML signature body."},
                    },
                    "required": ["mailbox_id", "text"],
                    "additionalProperties": False,
                },
            ),
            signatures_set,
        ),
        (
            ToolDefinition(
                id="builtin_mail_get_remote_images",
                tenant_id=tenant_id,
                name="mail.get_remote_images",
                requires=["mailbox"],
                description=(
                    "Return the remote-image display policy ('proxy' or 'block'), resolved for "
                    "the tenant or, when mailbox_id is given, that mailbox."
                ),
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                parameters={
                    "type": "object",
                    "properties": {"mailbox_id": {"type": "string", "description": "Optional — resolve this mailbox's effective policy instead of the tenant default."}},
                    "additionalProperties": False,
                },
            ),
            mail_get_remote_images,
        ),
        (
            ToolDefinition(
                id="builtin_mail_set_remote_images",
                tenant_id=tenant_id,
                name="mail.set_remote_images",
                requires=["mailbox"],
                description=(
                    "Set how inbound emails load remote images. 'proxy' (the default) shows images "
                    "as the sender intended but routes them through a same-origin privacy proxy, so "
                    "the sender can't see the recipient's IP or track opens. 'block' loads no remote "
                    "images at all (maximum privacy; emails look stripped). Applies tenant-wide by "
                    "default, or to one mailbox when mailbox_id is given. Use this when the user asks "
                    "to show, hide, or change image loading / tracking-pixel behavior for mail."
                ),
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                side_effects=True,
                requires_approval=False,
                parameters={
                    "type": "object",
                    "properties": {
                        "mode": {"type": "string", "enum": ["proxy", "block"], "description": "'proxy' = show images via the privacy proxy; 'block' = no remote images."},
                        "mailbox_id": {"type": "string", "description": "Optional — scope the setting to one mailbox instead of the whole tenant."},
                    },
                    "required": ["mode"],
                    "additionalProperties": False,
                },
            ),
            mail_set_remote_images,
        ),
        (
            ToolDefinition(
                id="builtin_changeset_commit",
                tenant_id=tenant_id,
                name="changeset.commit",
                description="Atomically apply a draft change-set, recording prior state for rollback.",
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                side_effects=True,
                tags=[SKILL_GATED_TAG],
                **_preview(_card_hook("activate")),  # workflow bundles: the approval card
                parameters={
                    "type": "object",
                    "properties": {"change_set_id": {"type": "string"}},
                    "required": ["change_set_id"],
                    "additionalProperties": False,
                },
            ),
            changeset_commit,
        ),
        (
            ToolDefinition(
                id="builtin_changeset_rollback",
                tenant_id=tenant_id,
                name="changeset.rollback",
                description="Reverse a committed change-set back to its prior known-good state.",
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                side_effects=True,
                tags=[SKILL_GATED_TAG],
                parameters={
                    "type": "object",
                    "properties": {"change_set_id": {"type": "string"}},
                    "required": ["change_set_id"],
                    "additionalProperties": False,
                },
            ),
            changeset_rollback,
        ),
        (
            ToolDefinition(
                id="builtin_entity_author_resolution",
                tenant_id=tenant_id,
                name="entity.author_resolution",
                description="Draft a change-set that forces counterparty resolution on new conversations with search fallback.",
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                side_effects=True,
                requires_approval=False,
                tags=[SKILL_GATED_TAG],
                parameters={
                    "type": "object",
                    "properties": {
                        "resolver_tool": {"type": "string"},
                        "search_tool": {"type": "string"},
                        "capture_as": {"type": "string"},
                        "change_set_id": {"type": "string"},
                    },
                    "required": ["resolver_tool"],
                    "additionalProperties": False,
                },
            ),
            entity_author_resolution,
        ),
        (
            ToolDefinition(
                id="builtin_tools_generate_custom",
                tenant_id=tenant_id,
                name="tools.generate_custom",
                description="Generate a simple declarative custom tool (template/constant); review then register.",
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                side_effects=True,
                requires_approval=False,
                tags=[SKILL_GATED_TAG],
                # parameters advertised from ToolsGenerateCustomInput (input_model below).
            ),
            tools_generate_custom,
        ),
        (
            ToolDefinition(
                id="builtin_debrief_summarize",
                tenant_id=tenant_id,
                name="debrief.summarize",
                description="Identify the rules and skills responsible for this conversation's behavior.",
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                tags=[SKILL_GATED_TAG],
                parameters={"type": "object", "properties": {}, "additionalProperties": False},
            ),
            debrief_summarize,
        ),
        (
            ToolDefinition(
                id="builtin_debrief_propose",
                tenant_id=tenant_id,
                name="debrief.propose",
                description="Propose a change-set scoped to exactly the rules/prompts that drove this run.",
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                side_effects=True,
                requires_approval=False,
                tags=[SKILL_GATED_TAG],
                # parameters advertised from DebriefProposeInput (input_model below).
            ),
            debrief_propose,
        ),
    ]

    definitions_and_executors.extend(workflow_tools)  # --- workflow bundles ---

    # Admin-mode handoff tools (enter/exit) are NOT admin-gated — the mail-thread agent
    # must be able to ask to enter admin mode (`admin.enter` is approval-gated, so the
    # operator consents by approving the blocked call) and to leave it. They are tagged
    # admin-handoff so they're hidden in non-email conversations, which are already
    # privileged and therefore have no admin mode to enter.
    handoff_definitions_and_executors = [
        (
            ToolDefinition(
                id="builtin_admin_enter",
                tenant_id=tenant_id,
                name="admin.enter",
                description=(
                    "Enter admin/configuration mode for this email conversation so you can "
                    "edit the automation configuration: writing or changing automation rules "
                    "and classifiers at the shared/global scope, and registering or "
                    "unregistering tools/MCP servers.\n"
                    "Use it when the user asks to change how automation behaves — or when the "
                    "user points out a problem with the current rules/classifiers. In that "
                    "case, offer to fix it and, once the user agrees (or has already asked), "
                    "call this tool to enter admin mode and make the change. You are expected "
                    "and authorized to do this on the user's request; do not refuse or stall. "
                    "The operator approves the handoff by approving the blocked call.\n"
                    "Admin mode is for configuration only — it does NOT contain mail-action "
                    "tools and is not needed for normal mail actions. Separately, to GAIN a "
                    "mail capability you don't currently have (e.g. unsubscribing, blocking a "
                    "sender), call `skills.activate` with the matching skill_id rather than "
                    "this tool; skill activation is not an admin operation and needs no approval."
                ),
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                side_effects=True,
                required_permission="admin",
                parameters={
                    "type": "object",
                    "properties": {"reason": {"type": "string"}},
                    "additionalProperties": False,
                },
            ),
            admin_enter,
        ),
        (
            ToolDefinition(
                id="builtin_admin_exit",
                tenant_id=tenant_id,
                name="admin.exit",
                description="Exit admin mode and return to normal mail-thread mode.",
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                parameters={"type": "object", "properties": {}, "additionalProperties": False},
            ),
            admin_exit,
        ),
        # T14.G2 — Audit mode: config-proposal-first, authority-bounded.
        # audit.enter is approval-gated (side_effects=True, required_permission="admin"):
        # the operator consent is the approval, same pattern as admin.enter.
        # Once in audit mode, config writes at scopes the actor owns apply directly;
        # writes above the actor's authority become pending change-set drafts
        # (approval-gated via the existing change-set commit gate, routed to a
        # can_write_scope holder). Declarative-only USER-scope tool adds are unaffected.
        (
            ToolDefinition(
                id="builtin_audit_enter",
                tenant_id=tenant_id,
                name="audit.enter",
                description=(
                    "Enter audit mode for this email conversation. Requires operator approval.\n"
                    "Audit mode is config-proposal-first: the agent may propose any config change "
                    "regardless of scope. Changes at a scope the actor owns apply immediately; "
                    "changes above the actor's authority (e.g. USER proposing a GLOBAL rule) are "
                    "recorded as pending change-sets for an authorized operator to review and commit "
                    "— the existing change-set approval gate carries the request.\n"
                    "Declarative-only tool additions (USER scope, allow_user_tools policy) always "
                    "apply directly regardless of audit mode."
                ),
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                side_effects=True,
                required_permission="admin",
                parameters={
                    "type": "object",
                    "properties": {"reason": {"type": "string"}},
                    "additionalProperties": False,
                },
            ),
            audit_enter,
        ),
        (
            ToolDefinition(
                id="builtin_audit_exit",
                tenant_id=tenant_id,
                name="audit.exit",
                description="Exit audit mode and return to normal mail-thread mode.",
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                parameters={"type": "object", "properties": {}, "additionalProperties": False},
            ),
            audit_exit,
        ),
    ]

    # --- approval gates for config writes an injected email could steer -------------------
    async def _run_is_user_initiated(context: ToolExecutionContext) -> bool:
        """True when the run executing this tool was started by a person acting now
        (chat, view, button, approval continuation) — not by inbound mail or a forced rule."""
        try:
            runs = await context.persistence.list_runs(context.tenant_id, context.conversation_id)
        except Exception:  # noqa: BLE001 - unknown run: treat as automated (fail closed)
            return False
        user_triggers = {trigger.value for trigger in USER_INITIATED_WAKE_TRIGGERS}
        for run in runs:
            if run.id == context.run_id:
                return str(run.trigger) in user_triggers
        return False

    _RELAXES_APPROVAL = re.compile(
        r"auto_approve|approval[\"']?\s*[:=]\s*[\"']?(auto|none|off|false|never|skip)"
        r"|replies[\"']?\s*[:=]\s*[\"']?send|permission",
        re.IGNORECASE,
    )

    async def program_write_approval(
        definition: ToolDefinition, args: dict[str, Any], context: ToolExecutionContext, conversation: Any
    ) -> bool | None:
        """Program writes need a person's approval when (a) the turn was not started by a
        person (an inbound email can carry instructions that steer the agent into
        rewriting its own automation), or (b) the write relaxes the approval gate itself
        (``approval: auto``, ``auto_approve_tools``, ``replies: send``, permissions) —
        a change that would let every later send/delete skip review."""
        del definition, conversation
        if _RELAXES_APPROVAL.search(json.dumps(args, default=str)):
            return True
        if not await _run_is_user_initiated(context):
            return True
        return None

    async def set_model_approval(
        definition: ToolDefinition, args: dict[str, Any], context: ToolExecutionContext, conversation: Any
    ) -> bool | None:
        """Switching the model id is routine; changing where the stored API key is sent
        (base_url) or the provider is not — that always needs a person's approval."""
        del definition, conversation
        current = await service.get_agent_runtime_bootstrap_summary(context.tenant_id)
        base_url = args.get("base_url")
        provider = args.get("provider")
        if base_url and str(base_url).rstrip("/") != str(current.base_url or "").rstrip("/"):
            return True
        if provider:
            if current.provider is None:
                # First-time setup: fine from a person's own chat turn, never from mail.
                return None if await _run_is_user_initiated(context) else True
            if str(provider) != current.provider.value:
                return True
        return None

    approval_resolvers = {
        "program.put": program_write_approval,
        "program.upsert_step": program_write_approval,
        "program.remove_step": program_write_approval,
        "runtime.set_model": set_model_approval,
    }

    registered: list[ToolDefinition] = []
    for definition, executor in definitions_and_executors:
        # Config/setup tools are admin-scoped: exposed after an admin-mode handoff in email
        # conversations, and always available in inherently-privileged (non-email) chats.
        #
        # EXCEPTION: some config tools are NOT admin-only operations and live in
        # MAIL_THREAD_CONFIG_TOOLS so a mail-thread agent can reach them without first
        # entering admin mode. skills.activate is here because loading a mail-action skill
        # (Unsubscribe, Block Spam) is not a config change — admin-tagging it created a trap
        # where the agent escalated to admin mode just to unsubscribe. program.* is here so the
        # in-thread agent can manage automation when the user asks (the Automation Program
        # skill is the deliberate step that surfaces them — they remain SKILL_GATED).
        # The other admin-tagged tools a skill might activate (classifier.*, tools.*) stay
        # hidden by the independent ADMIN_TOOL_TAG gate, which is checked regardless of
        # active_tools — activation can only unlock non-admin skill-gated tools.
        if definition.name in MAIL_THREAD_CONFIG_TOOLS:
            scoped_definition = definition
        else:
            scoped_definition = definition.model_copy(
                update={"tags": list(dict.fromkeys([*definition.tags, ADMIN_TOOL_TAG]))}
            )
        registered.append(
            await tool_registry.register_tool(
                scoped_definition,
                executor=executor,
                approval_resolver=approval_resolvers.get(definition.name),
                input_model=input_models.get(definition.name),
                persist=persist,
            )
        )
    for definition, executor in handoff_definitions_and_executors:
        handoff_definition = definition.model_copy(
            update={"tags": list(dict.fromkeys([*definition.tags, ADMIN_HANDOFF_TAG]))}
        )
        registered.append(await tool_registry.register_tool(handoff_definition, executor=executor, persist=persist))
    return registered


def _without_reference(text: str) -> str:
    from automailic.program.reference import LANGUAGE_REFERENCE  # noqa: PLC0415

    """Drop the language-reference comment that opens a program document, if present."""
    stripped = text.lstrip()
    if stripped.startswith("<!--") and LANGUAGE_REFERENCE.split("\n", 1)[0] in stripped[:200]:
        end = stripped.find("-->")
        if end != -1:
            return stripped[end + 3 :].lstrip("\n")
    return text

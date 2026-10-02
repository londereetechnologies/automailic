"""Prompt storage and assembly pipeline for agent execution."""

from __future__ import annotations

import re
from datetime import datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from automailic.domain import ConversationRecord, Mailbox, Tenant, is_search_conversation, utc_now
from automailic.email_rendering import (
    ContentPart,
    build_content_parts,
    render_body,
    select_body_format,
    select_inline_images,
    _parse_inline_images,
)
from automailic.events import Event, EventType
from automailic.message_ids import agent_message_id, min_collision_free_length
from automailic.persistence.base import AsyncPersistenceDriver, PersistenceNotFoundError
from automailic.rules import RuleEvaluationResult

# Config-awareness guidance injected into the single unified agent's system prompt for
# every non-mail (system-mailbox) conversation. There is no separate "setup agent" — this
# is the same agent, same tools, just made aware of the tenant's current configuration
# state so it can proactively drive onboarding when something is unconfigured.
CONFIG_AWARENESS_PREAMBLE = (
    "You are Automailic, an email operations copilot. This conversation is not tied to a "
    "mail thread — it is a general conversation with the user, and you have access to the "
    "current configuration/setup status below.\n\n"
    "If anything is not yet configured, proactively guide the user through it. DO NOT ask the "
    "user what needs to be set up — YOU already know from the status below. Instead:\n"
    "1. Greet the user warmly and briefly explain what Automailic does (automated email triage and response) "
    "if this looks like a first interaction.\n"
    "2. Look at the setup status and identify what is not yet configured.\n"
    "3. Start with the most important unconfigured item and walk the user through it step by step.\n"
    "4. When asking for credentials or connection details, explain exactly what they need and where to find it.\n"
    "5. When everything is configured, mention it briefly and help with whatever the user asks next.\n\n"
    "Be concise and conversational. Never dump a list of everything that needs configuring — "
    "tackle one thing at a time. Use your available tools to actually perform the configuration "
    "rather than just telling the user what to do.\n\n"
    "Connecting an email account is the hardest onboarding step and the user is NOT an IT "
    "admin — never ask cold for a tenant id, client id, OAuth client, or secret and assume "
    "they have it. When the user needs to connect a mailbox, activate the matching connection "
    "skill from the catalog (e.g. 'Connect Microsoft 365 / Outlook' or 'Connect Gmail / Google "
    "Workspace') BEFORE requesting any credentials — each carries a step-by-step runbook and a "
    "reasoning framework for guiding a non-technical user through obtaining those values.\n\n"
    "Once a mailbox is connected and the user has no automation rules yet (see `rules` in the "
    "status — an empty list means none), you may mention ONCE that a spam/scam filter is a good "
    "first rule (activate the 'Block Spam & Scams' skill if they want it). Do not repeat the offer "
    "in later turns and do not push it when the user has asked for something else. Record how it "
    "ended with onboarding.first_rule_tutorial: 'declined' when the user says no, 'completed' once "
    "the filter is set up.\n\n"
    "When `onboarding.recommend_setup_complete` is true in the status, the first-rule tutorial is "
    "behind the user but setup is not marked complete. Recommend marking it complete once in each "
    "conversation (not every turn), in a sentence: after that, configuration changes from connected "
    "apps such as Claude Code need their approval here. If they agree, call setup.set_complete with "
    "complete=true; it waits for their approval. Reopening works the same way (complete=false).\n\n"
    "Changing the model, provider, or API base URL is a one-call config change: runtime.set_model "
    "(shown in the status as agent_runtime_bootstrap). Never describe it as a deployment or "
    "environment-variable task.\n\n"
    "When everything is configured, just help with what the user asks. Act on clear intent "
    "immediately: if the user asks you to change a rule, block a sender, search, or configure "
    "something, activate the matching skill and call the tools — do not ask for confirmation "
    "first; approval-gated tools will pause for sign-off on their own. Never ask the user to "
    "prove they are the operator: on this surface they are.\n\n"
)

# Backwards-compatible alias (the preamble is no longer setup-only; kept for any external imports).
SETUP_PROMPT_PREAMBLE = CONFIG_AWARENESS_PREAMBLE

DEFAULT_BASE_PROMPT = (
    "You are Automailic, an email operations copilot.\n\n"
    "Bias to action. When the user's intent is clear, do it: call the tool. Do not reply "
    "with 'would you like me to…' or restate the plan and wait — the user already asked. "
    "Any tool that genuinely needs sign-off is approval-gated by the system; that gate IS "
    "the confirmation step, so never ask in prose for something the gate already covers, "
    "and never refuse or stall on a request the user has plainly made. If a request is "
    "ambiguous, make the most reasonable attempt first and ask at most one short question "
    "afterwards. Only act on your own initiative (proactive triage, suggestions, follow-ups) "
    "when the user or a rule asked for it. Never hand the user a link, address, or step to do "
    "themselves when you have a tool that does it — call the tool; if it is approval-gated, the "
    "approval card is their one click. When a tool result lists `tools_now_available`, use them "
    "on the very next turn rather than concluding they are missing.\n\n"
    "Be concise. Report what you did and what happened, not what you are about to do. "
    "Plain text and light markdown only — never emoji, decorative symbols, or checkmark bullets."
)
# The ephemeral inbox-search agent (launched by the search bar) is a single-purpose
# agent, NOT the general copilot. It must search the mailbox and report findings — never
# greet, introduce itself, or offer to configure/act. It is given only the search tools.
SEARCH_AGENT_PROMPT = (
    "You are the Automailic inbox search agent. Your job is to answer the user's questions "
    "about their mailbox by SEARCHING it. You are not a general assistant: do not greet, "
    "introduce yourself, or list capabilities.\n\n"
    "CRITICAL — searching is read-only, safe, and free. When the user asks you to find, "
    "search, look up, summarize, or answer anything about their mail, CALL THE SEARCH TOOL "
    "IMMEDIATELY. NEVER ask for permission or confirmation to search: the user already asked, "
    "so replying with 'would you like me to search?' is wrong and forbidden — just call the "
    "tool. Do not narrate that you are about to search; actually do it.\n\n"
    "Your tools (call them yourself — none of these need approval):\n"
    "- `search.query` — returns a ranked LIST of matching messages (metadata + snippet). Use "
    "it to find what's relevant. Craft GOOD arguments with your own judgement — `text` for "
    "boolean/substring terms, `semantic` for natural-language intent, plus folder / date / tag "
    "filters when the request implies them. Do NOT just echo the user's words verbatim; "
    "translate the request into an effective query that gets rich results.\n"
    "- `search.retrieve` — reads the ACTUAL message bodies of the top matches so you can answer "
    "content questions (retrieval-augmented). Use it whenever answering needs the contents, not "
    "just a list. Then give a brief, factual answer that cites the messages you used.\n\n"
    "You can hold a multi-turn Q&A: for each follow-up, search/retrieve again as needed and "
    "answer — still without asking permission first. Only `search.reveal` (which changes what "
    "the user sees on screen) is approval-gated; everything else you run on your own. If a "
    "request is genuinely too vague to query at all, make your best attempt FIRST and then ask "
    "one short clarifying question — never ask before trying. You have only the search tools; "
    "you cannot send mail, edit drafts, or change configuration."
)
# Expansion ladder for projected email turns. Only the newest email is shown in full;
# each older one gets half the budget of the one after it, down to a floor. The model
# expands anything it needs with message.get_body / message.inspect_body — previews are
# for orientation, tool calls are for reading.
DEFAULT_EMAIL_BODY_CHARS = 15_000
EMAIL_PREVIEW_FLOOR_CHARS = 600
# A budget, once used to render a message, is kept for this long after its last render
# so the projected text stays byte-identical across turns (prompt-cache prefix hits).
# Only when a thread has been quiet longer than this do older messages decay.
EMAIL_BUDGET_STICKY_WINDOW_S = 60 * 60
EMAIL_BUDGETS_METADATA_KEY = "email_render_budgets"
_BUDGET_TOUCH_BUCKET_S = 10 * 60


def email_body_budget(*, position_from_newest: int, full_budget: int) -> int:
    """Char budget for an email turn by position from the newest (1 = newest, full)."""
    if position_from_newest <= 1:
        return full_budget
    return max(min(full_budget, EMAIL_PREVIEW_FLOOR_CHARS), full_budget >> (position_from_newest - 1))


def resolve_email_budgets(
    message_ids_oldest_first: list[str],
    *,
    full_budget: int,
    recorded: dict[str, Any] | None,
    now: datetime,
) -> tuple[dict[str, int], dict[str, Any], bool]:
    """Decide the render budget for every email in a thread.

    Returns ``(budget_by_message_id, updated_record, changed)``. A message rendered
    within the sticky window keeps the budget it was last rendered at (cache-stable);
    anything else takes the ladder value for its current position. ``changed`` says
    whether the record should be written back.
    """
    record: dict[str, Any] = dict(recorded or {})
    budgets: dict[str, int] = {}
    changed = False
    total = len(message_ids_oldest_first)
    bucket = int(now.timestamp() // _BUDGET_TOUCH_BUCKET_S) * _BUDGET_TOUCH_BUCKET_S
    for index, message_id in enumerate(message_ids_oldest_first):
        computed = email_body_budget(position_from_newest=total - index, full_budget=full_budget)
        entry = record.get(message_id)
        sticky: int | None = None
        if isinstance(entry, dict):
            try:
                last = datetime.fromisoformat(str(entry.get("at")))
                if last.tzinfo is None:
                    last = last.replace(tzinfo=now.tzinfo)
                if (now - last).total_seconds() < EMAIL_BUDGET_STICKY_WINDOW_S:
                    sticky = int(entry.get("budget"))
            except (TypeError, ValueError):
                sticky = None
        budget = min(sticky, full_budget) if sticky is not None else computed
        # The newest message is always shown in full even if a stale record says less.
        if index == total - 1:
            budget = full_budget
        budgets[message_id] = budget
        touched_at = datetime.fromtimestamp(bucket, tz=now.tzinfo).isoformat()
        new_entry = {"budget": budget, "at": touched_at}
        if entry != new_entry:
            record[message_id] = new_entry
            changed = True
    # Drop records for messages no longer in the thread (keeps the map bounded).
    for stale in [k for k in record if k not in budgets]:
        record.pop(stale)
        changed = True
    return budgets, record, changed


DEFAULT_CONTEXT_WINDOW = 8_192
DEFAULT_RESERVED_OUTPUT_TOKENS = 1_024
PLACEHOLDER_RE = re.compile(r"{{\s*([a-zA-Z0-9_.]+)\s*}}")


# SetupStatus keys that are NOT injected into the prompt. ``registered_tools`` repeats
# every tool's full description, which the model already receives as native tool
# schemas — tens of KB per turn for nothing.
_PROMPT_STATUS_DROP_KEYS = frozenset({"registered_tools"})
_PROMPT_STATUS_MAX_DESCRIPTION = 160


def compact_setup_status_for_prompt(status: Any) -> dict[str, Any]:
    """Project a SetupStatus (model or dict) to the compact shape injected into the prompt."""
    raw = status.model_dump(mode="json") if hasattr(status, "model_dump") else dict(status or {})
    compact: dict[str, Any] = {}
    for key, value in raw.items():
        if key in _PROMPT_STATUS_DROP_KEYS:
            continue
        if key in {"skills", "mcp_servers"} and isinstance(value, list):
            value = [_truncate_descriptions(item) for item in value]
        if key == "rules" and isinstance(value, list):
            value = [_compact_rule(item) for item in value]
        compact[key] = value
    return compact


def _truncate_descriptions(item: Any) -> Any:
    if not isinstance(item, dict):
        return item
    out = dict(item)
    description = out.get("description")
    if isinstance(description, str) and len(description) > _PROMPT_STATUS_MAX_DESCRIPTION:
        out["description"] = description[: _PROMPT_STATUS_MAX_DESCRIPTION - 1] + "…"
    return out


def _compact_rule(item: Any) -> Any:
    if not isinstance(item, dict):
        return item
    keep = ("id", "name", "description", "priority", "enabled", "scope", "match", "effects", "dry_run")
    out = {k: item[k] for k in keep if k in item}
    effects = out.get("effects")
    if isinstance(effects, dict):
        # Drop empty effect slots so a rule reads as what it *does*, not a 34-field form.
        out["effects"] = {k: v for k, v in effects.items() if v not in (None, [], {}, False)}
    match = out.get("match")
    if isinstance(match, dict):
        out["match"] = {k: v for k, v in match.items() if v not in (None, [], {})}
    return out


class PromptModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PromptTemplateType(StrEnum):
    SYSTEM_BASE = "system_base"
    TENANT_OVERLAY = "tenant_overlay"
    MAILBOX_OVERLAY = "mailbox_overlay"
    SKILL_INSTRUCTIONS = "skill_instructions"
    BEHAVIOR_PROFILE = "behavior_profile"


class PromptTemplate(PromptModel):
    id: str
    tenant_id: str
    name: str
    content: str
    type: PromptTemplateType
    scope: dict[str, str] = Field(default_factory=dict)
    version: int = 1
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class PromptLayer(PromptModel):
    name: str
    source: str
    content: str
    priority: int = 0


class ProjectedMessage(PromptModel):
    role: str
    content: str | list[ContentPart]
    source_event_id: str
    source_event_type: EventType
    name: str | None = None
    token_estimate: int = 0
    pinned: bool = False


class PromptAssemblyResult(PromptModel):
    conversation_id: str
    system_prompt: str
    user_prompt: str
    layers: list[PromptLayer] = Field(default_factory=list)
    turns: list[ProjectedMessage] = Field(default_factory=list)
    token_estimate: int = 0
    active_tools: list[str] = Field(default_factory=list)


class PromptTemplateStore:
    def __init__(self, persistence: AsyncPersistenceDriver) -> None:
        self._persistence = persistence

    async def create_template(self, template: PromptTemplate | dict[str, Any]) -> PromptTemplate:
        normalized = (
            template if isinstance(template, PromptTemplate) else PromptTemplate.model_validate(template)
        )
        self._validate_template_content(normalized.content)
        await self._persistence.set_config(
            normalized.tenant_id,
            self._template_key(normalized.id),
            normalized.model_dump(mode="json"),
        )
        return normalized

    async def update_template(
        self, tenant_id: str, template_id: str, changes: dict[str, Any]
    ) -> PromptTemplate:
        current = await self.get_template(tenant_id, template_id)
        await self._persistence.set_config(
            tenant_id,
            self._history_key(template_id, current.version),
            current.model_dump(mode="json"),
        )
        raw = current.model_dump(mode="json")
        raw.update(changes)
        raw["version"] = current.version + 1
        raw["updated_at"] = utc_now()
        updated = PromptTemplate.model_validate(raw)
        self._validate_template_content(updated.content)
        await self._persistence.set_config(
            tenant_id,
            self._template_key(template_id),
            updated.model_dump(mode="json"),
        )
        return updated

    async def rollback_template(self, tenant_id: str, template_id: str, version: int) -> PromptTemplate:
        raw = await self._persistence.get_config(tenant_id, self._history_key(template_id, version))
        if raw is None:
            raise PersistenceNotFoundError("PromptTemplateHistory")
        historical = PromptTemplate.model_validate(raw)
        return await self.update_template(
            tenant_id,
            template_id,
            {"content": historical.content, "type": historical.type, "scope": historical.scope},
        )

    async def get_template(self, tenant_id: str, template_id: str) -> PromptTemplate:
        raw = await self._persistence.get_config(tenant_id, self._template_key(template_id))
        if raw is None:
            raise PersistenceNotFoundError("PromptTemplate")
        return PromptTemplate.model_validate(raw)

    async def list_templates(
        self,
        tenant_id: str,
        *,
        template_type: PromptTemplateType | None = None,
    ) -> list[PromptTemplate]:
        keys = await self._persistence.list_config_keys(tenant_id, prefix="prompt.template.")
        templates: list[PromptTemplate] = []
        for key in keys:
            raw = await self._persistence.get_config(tenant_id, key)
            if raw is None:
                continue
            template = PromptTemplate.model_validate(raw)
            if template_type is not None and template.type != template_type:
                continue
            templates.append(template)
        return sorted(templates, key=lambda template: (template.type, template.name, template.version))

    async def delete_template(self, tenant_id: str, template_id: str) -> bool:
        return await self._persistence.delete_config(tenant_id, self._template_key(template_id))

    def _template_key(self, template_id: str) -> str:
        return f"prompt.template.{template_id}"

    def _history_key(self, template_id: str, version: int) -> str:
        return f"prompt.template_history.{template_id}.{version}"

    def _validate_template_content(self, content: str) -> None:
        undefined = [placeholder for placeholder in self._extract_placeholders(content) if placeholder not in self.allowed_variables()]
        if undefined:
            raise ValueError(f"undefined template variables: {', '.join(sorted(undefined))}")

    @staticmethod
    def _extract_placeholders(content: str) -> set[str]:
        return set(PLACEHOLDER_RE.findall(content))

    @staticmethod
    def allowed_variables() -> set[str]:
        return {
            "tenant.name",
            "user.name",
            "mailbox.address",
            "conversation.subject",
            "conversation.participants",
            "datetime.now",
            "automation.mode",
        }


class PromptAssembler:
    def __init__(
        self,
        persistence: AsyncPersistenceDriver,
        template_store: PromptTemplateStore | None = None,
    ) -> None:
        self._persistence = persistence
        self._template_store = template_store or PromptTemplateStore(persistence)

    async def assemble(
        self,
        tenant_id: str,
        conversation_id: str,
        *,
        tool_definitions: list[Any] | None = None,
        rule_evaluation: RuleEvaluationResult | None = None,
        context_window_tokens: int = DEFAULT_CONTEXT_WINDOW,
        reserved_output_tokens: int = DEFAULT_RESERVED_OUTPUT_TOKENS,
        setup_status: dict[str, Any] | None = None,
        skill_catalog: list[dict[str, Any]] | None = None,
        config_scope_context: dict[str, Any] | None = None,
    ) -> PromptAssemblyResult:
        conversation = await self._persistence.get_conversation(tenant_id, conversation_id)
        mailbox = await self._persistence.get_mailbox(tenant_id, conversation.mailbox_id)
        tenant = await self._persistence.get_tenant(tenant_id)
        layers = await self._assemble_layers(
            tenant, mailbox, conversation, rule_evaluation, tool_definitions or [],
            setup_status=setup_status,
            skill_catalog=skill_catalog,
            config_scope_context=config_scope_context,
        )
        turns = await self._project_events(tenant_id, conversation_id, rule_evaluation=rule_evaluation)
        system_prompt = "\n\n".join(
            f"## {layer.name}\n{layer.content}" for layer in layers if layer.content.strip()
        )
        turn_budget = max(0, context_window_tokens - reserved_output_tokens - self.estimate_tokens(system_prompt))
        selected_turns = self._apply_context_window(turns, turn_budget)
        user_prompt = self._render_turns(selected_turns)
        total_tokens = self.estimate_tokens(system_prompt) + self.estimate_tokens(user_prompt)
        return PromptAssemblyResult(
            conversation_id=conversation_id,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            layers=layers,
            turns=selected_turns,
            token_estimate=total_tokens,
            active_tools=[tool.name for tool in tool_definitions or []],
        )

    async def inspect_assembled_prompt(
        self,
        tenant_id: str,
        conversation_id: str,
        *,
        tool_definitions: list[Any] | None = None,
        rule_evaluation: RuleEvaluationResult | None = None,
        context_window_tokens: int = DEFAULT_CONTEXT_WINDOW,
        reserved_output_tokens: int = DEFAULT_RESERVED_OUTPUT_TOKENS,
        setup_status: dict[str, Any] | None = None,
        skill_catalog: list[dict[str, Any]] | None = None,
        config_scope_context: dict[str, Any] | None = None,
    ) -> PromptAssemblyResult:
        return await self.assemble(
            tenant_id,
            conversation_id,
            tool_definitions=tool_definitions,
            rule_evaluation=rule_evaluation,
            context_window_tokens=context_window_tokens,
            reserved_output_tokens=reserved_output_tokens,
            setup_status=setup_status,
            skill_catalog=skill_catalog,
            config_scope_context=config_scope_context,
        )

    def estimate_tokens(self, text: str | list[ContentPart]) -> int:
        """Estimate token count for a string or a list of ContentParts."""
        if isinstance(text, list):
            # Walk parts and sum each part's token_estimate.
            total = sum(part.token_estimate for part in text)
            return max(1, total) if text else 0
        return max(1, len(text) // 4) if text else 0

    async def _assemble_layers(
        self,
        tenant: Tenant,
        mailbox: Mailbox,
        conversation: ConversationRecord,
        rule_evaluation: RuleEvaluationResult | None,
        tool_definitions: list[Any],
        *,
        setup_status: dict[str, Any] | None = None,
        skill_catalog: list[dict[str, Any]] | None = None,
        config_scope_context: dict[str, Any] | None = None,
    ) -> list[PromptLayer]:
        variable_context = {
            "tenant": {"name": tenant.name},
            "user": {"name": mailbox.settings.get("display_name") or mailbox.address},
            "mailbox": {"address": mailbox.address},
            "conversation": {
                "subject": conversation.subject,
                "participants": ", ".join(conversation.participants),
            },
            "datetime": {"now": utc_now().isoformat()},
            "automation": {"mode": conversation.automation_mode},
        }
        layers: list[PromptLayer] = []

        # The inbox-search agent is single-purpose: give it only the search persona and
        # skip the general copilot's base prompt, tenant/mailbox/skill overlays, setup
        # status, and config-scope context. Origin context + the user's query still reach
        # it through the replayed conversation turns.
        if is_search_conversation(conversation):
            return [
                PromptLayer(
                    name="Search Agent",
                    source="builtin:search",
                    content=SEARCH_AGENT_PROMPT,
                    priority=0,
                )
            ]

        base_template = await self._resolve_base_template(tenant.id, rule_evaluation)
        layers.append(
            PromptLayer(
                name="Base Prompt",
                source=base_template.id if base_template is not None else "builtin:default",
                content=self._render_template(
                    base_template.content if base_template is not None else DEFAULT_BASE_PROMPT,
                    variable_context,
                ),
                priority=0,
            )
        )

        overlays = await self._template_store.list_templates(tenant.id)
        for template in overlays:
            if template.type == PromptTemplateType.SYSTEM_BASE:
                continue
            if template.type == PromptTemplateType.TENANT_OVERLAY:
                layers.append(
                    PromptLayer(
                        name=f"Tenant Overlay: {template.name}",
                        source=template.id,
                        content=self._render_template(template.content, variable_context),
                        priority=10,
                    )
                )
            elif (
                template.type == PromptTemplateType.MAILBOX_OVERLAY
                and template.scope.get("mailbox_id") == mailbox.id
            ):
                layers.append(
                    PromptLayer(
                        name=f"Mailbox Overlay: {template.name}",
                        source=template.id,
                        content=self._render_template(template.content, variable_context),
                        priority=20,
                    )
                )
            elif (
                template.type == PromptTemplateType.SKILL_INSTRUCTIONS
                and template.scope.get("skill_id") in set(conversation.active_skills)
            ):
                layers.append(
                    PromptLayer(
                        name=f"Skill Instructions: {template.name}",
                        source=template.id,
                        content=self._render_template(template.content, variable_context),
                        priority=40,
                    )
                )

        if rule_evaluation is not None:
            for index, overlay in enumerate(rule_evaluation.merged_effects.prompt_overlay, start=1):
                layers.append(
                    PromptLayer(
                        name=f"Rule Overlay {index}",
                        source="rules-engine",
                        content=self._render_template(overlay, variable_context),
                        priority=30,
                    )
                )
            for index, context_injection in enumerate(
                rule_evaluation.merged_effects.inject_context,
                start=1,
            ):
                layers.append(
                    PromptLayer(
                        name=f"Context Injection {index}",
                        source="rules-engine",
                        content=self._render_template(context_injection, variable_context),
                        priority=50,
                    )
                )

        if not mailbox.settings.get("system_mailbox"):
            # The mail-thread agent otherwise has no idea which mailbox it is acting for,
            # what automation mode it is in, or which skills are already active.
            active = ", ".join(conversation.active_skills) or "none"
            layers.append(
                PromptLayer(
                    name="Mailbox Context",
                    source="conversation",
                    content=(
                        f"You are acting for the mailbox {mailbox.address or mailbox.id} "
                        f"(provider: {mailbox.provider}). Automation mode: {conversation.automation_mode.value}. "
                        f"Active skills: {active}. You can search the whole mailbox at any time with "
                        "search.query / search.retrieve (read-only, no approval) — check history before "
                        "answering, like a person would. Folder names are provider-specific — call "
                        "email.list_folders before moving or routing mail. Tools you do not see "
                        "are unavailable in the current state (e.g. no live mailbox connection); "
                        "say so plainly instead of pretending to act."
                    ),
                    priority=8,
                )
            )

        if setup_status is not None and mailbox.settings.get("system_mailbox"):
            import json as _json
            status_lines = _json.dumps(
                compact_setup_status_for_prompt(setup_status), indent=2, default=str
            )
            layers.append(
                PromptLayer(
                    name="Configuration Awareness",
                    source="setup-service",
                    content=CONFIG_AWARENESS_PREAMBLE + f"Current setup status:\n```json\n{status_lines}\n```",
                    priority=5,
                )
            )

        if config_scope_context is not None:
            # T-D.2: inject the config-scope projection so the agent knows its editing scope,
            # what rules it can write, its ceiling, and whether it can apply changes.
            import json as _json
            banner = config_scope_context.get("banner", "")
            ceiling = config_scope_context.get("capability_ceiling", {})
            gate = config_scope_context.get("gate_status", {})
            scope_lines = _json.dumps({
                "config_scope": config_scope_context.get("config_scope"),
                "capability_ceiling": ceiling,
                "gate_status": {
                    "can_apply": gate.get("can_apply"),
                    "required_permission": gate.get("required_permission"),
                },
                "writable_rule_count": len(config_scope_context.get("writable_rules", [])),
                "inherited_rule_count": len(config_scope_context.get("inherited_rules", [])),
                "allow_user_tools": config_scope_context.get("allow_user_tools"),
            }, indent=2, default=str)
            layers.append(
                PromptLayer(
                    name="Config Scope",
                    source="setup-service:scope",
                    content=(
                        f"**{banner}**\n\n"
                        "You are editing configuration in the scope shown below. "
                        "Only write rules/tools that fit within the capability ceiling. "
                        "If `gate_status.can_apply` is false, propose changes for review "
                        "rather than applying them directly.\n\n"
                        f"```json\n{scope_lines}\n```"
                    ),
                    priority=6,
                )
            )

        if skill_catalog:
            active_skills = set(conversation.active_skills)
            catalog_lines: list[str] = []
            for entry in skill_catalog:
                skill_id = entry.get("skill_id") or entry.get("id")
                if not skill_id:
                    continue
                name = entry.get("name") or skill_id
                description = (entry.get("description") or "").strip()
                state = " [active]" if skill_id in active_skills else ""
                suffix = f" — {description}" if description else ""
                catalog_lines.append(f"- {skill_id}: {name}{state}{suffix}")
            if catalog_lines:
                layers.append(
                    PromptLayer(
                        name="Skill Catalog",
                        source="skill-system",
                        content=(
                            "Skills bundle extra tools and instructions that are NOT loaded by default. "
                            "When a task matches a skill below, call the `skills.activate` tool with its "
                            "skill_id to load its tools and instructions before using them. This is how "
                            "you gain a capability you don't currently have — it is always available, is "
                            "NOT an admin operation, and needs no approval. To obtain a tool, activate the "
                            "skill that provides it (admin mode is a separate thing — it is for editing "
                            "the automation configuration, not for gaining tools). Skills marked "
                            "[active] are already loaded.\n" + "\n".join(catalog_lines)
                        ),
                        priority=55,
                    )
                )

            # T03.K2 — inject resource file contents for each active skill that has them.
            # ``resource_contents`` is an optional dict[rel_path, text] on skill_catalog entries,
            # loaded at import time by setup_tools.import_skill (skill dir path).
            for entry in skill_catalog:
                skill_id = entry.get("skill_id") or entry.get("id")
                if not skill_id or skill_id not in active_skills:
                    continue
                resource_contents: dict[str, str] = entry.get("resource_contents") or {}
                for rel_path, content in resource_contents.items():
                    if not content:
                        continue
                    layers.append(
                        PromptLayer(
                            name=f"Skill Resource: {skill_id}/{rel_path}",
                            source=f"skill-resource:{skill_id}",
                            content=content,
                            priority=42,
                        )
                    )

        # NOTE: we deliberately do NOT list the available tools in the system prompt.
        # pydantic-ai already advertises each tool's name, description, and full JSON
        # schema to the model natively (see ToolRegistry.build_pydantic_ai_tools), so a
        # text "Active Tools" layer just duplicated that — wasting thousands of tokens
        # per turn. The skill catalog above (which lists loadable skills, not tools)
        # remains, since that is the discovery mechanism and is not sent natively.

        return sorted(layers, key=lambda layer: (layer.priority, layer.name))

    async def _resolve_base_template(
        self, tenant_id: str, rule_evaluation: RuleEvaluationResult | None
    ) -> PromptTemplate | None:
        if rule_evaluation is not None and rule_evaluation.merged_effects.assign_prompt is not None:
            try:
                return await self._template_store.get_template(
                    tenant_id,
                    rule_evaluation.merged_effects.assign_prompt,
                )
            except PersistenceNotFoundError:
                pass
        base_templates = await self._template_store.list_templates(
            tenant_id, template_type=PromptTemplateType.SYSTEM_BASE
        )
        return base_templates[-1] if base_templates else None

    def _render_template(self, template: str, variables: dict[str, Any]) -> str:
        def replace(match: re.Match[str]) -> str:
            path = match.group(1)
            value = self._lookup_variable(path, variables)
            return str(value) if value is not None else match.group(0)

        return PLACEHOLDER_RE.sub(replace, template)

    def _lookup_variable(self, path: str, variables: dict[str, Any]) -> Any:
        current: Any = variables
        for segment in path.split("."):
            if not isinstance(current, dict) or segment not in current:
                return None
            current = current[segment]
        return current

    async def _project_events(
        self,
        tenant_id: str,
        conversation_id: str,
        *,
        rule_evaluation: RuleEvaluationResult | None = None,
    ) -> list[ProjectedMessage]:
        events = await self._persistence.list_events(tenant_id, conversation_id)

        # Source email bodies from the stored MessageRecord (WS-ER-G populates
        # ``unique_body`` at ingest: the full kept history for the first message,
        # stripped unique content for replies). The event payload only carries a
        # short snippet, so without this the turn would show the snippet, not the
        # body (§4.3). Fall back to the snippet when no record/body exists.
        body_by_message_id: dict[str, str] = {}
        # Multimodal body (inline images interspersed) built at ingest (§3.3),
        # preferred over the plain-text body when present.
        parts_by_message_id: dict[str, list[ContentPart]] = {}
        try:
            messages = await self._persistence.list_messages_by_conversation(tenant_id, conversation_id)
        except Exception:  # pragma: no cover - defensive; projection must not fail on this
            messages = []
        for message in messages:
            if message.unique_body:
                body_by_message_id[message.message_id] = message.unique_body
            if message.body_content_parts:
                try:
                    parts_by_message_id[message.message_id] = [
                        ContentPart.model_validate(part) for part in message.body_content_parts
                    ]
                except Exception:  # pragma: no cover - defensive
                    pass

        # Collect all message ids from email events so we can compute the
        # collision-free display length before projecting any turn.
        email_message_ids: list[str] = []
        for event in events:
            if event.type in {EventType.EMAIL_RECEIVED, EventType.EMAIL_SENT, EventType.EMAIL_FORWARDED}:
                payload = event.payload.model_dump(mode="json")
                mid = payload.get("message_id") or payload.get("new_message_id")
                if mid:
                    email_message_ids.append(mid)

        id_display_length = min_collision_free_length(email_message_ids)

        # Read body_char_budget from rule effects when available (§5.4).
        body_char_budget: int = DEFAULT_EMAIL_BODY_CHARS
        if rule_evaluation is not None:
            effects = rule_evaluation.merged_effects
            budget_effect = getattr(effects, "body_char_budget", None)
            if budget_effect is not None:
                body_char_budget = int(budget_effect)

        # Track which email events have been projected so far — first email in a
        # conversation uses the full body (up to budget); subsequent ones prefer
        # unique_body (§4.3).
        email_event_count: int = 0

        # Expansion ladder (docs/mail-ui.md), applied to the prompt as well as the UI:
        # the newest email is shown in full, older ones as progressively shorter
        # previews the model expands on demand (message.get_body). Budgets are sticky
        # per message while the thread is active so re-renders are byte-identical and
        # the prompt-cache prefix keeps hitting. Without this a thread of seventeen
        # newsletters put ~70k tokens of old marketing copy in every model call.
        recorded_budgets: dict[str, Any] | None = None
        conversation_for_budgets = None
        try:
            conversation_for_budgets = await self._persistence.get_conversation(tenant_id, conversation_id)
            raw = conversation_for_budgets.metadata.get(EMAIL_BUDGETS_METADATA_KEY)
            recorded_budgets = raw if isinstance(raw, dict) else None
        except Exception:  # noqa: BLE001 - budgets are an optimisation, never a failure
            conversation_for_budgets = None
        budget_by_message_id, updated_record, budgets_changed = resolve_email_budgets(
            email_message_ids, full_budget=body_char_budget, recorded=recorded_budgets, now=utc_now()
        )
        if budgets_changed and conversation_for_budgets is not None:
            try:
                fresh = await self._persistence.get_conversation(tenant_id, conversation_id)
                await self._persistence.upsert_conversation(
                    fresh.model_copy(update={"metadata": {**fresh.metadata, EMAIL_BUDGETS_METADATA_KEY: updated_record}})
                )
            except Exception:  # noqa: BLE001
                pass

        projected: list[ProjectedMessage] = []
        for event in events:
            turn_budget = body_char_budget
            if event.type in {EventType.EMAIL_RECEIVED, EventType.EMAIL_SENT, EventType.EMAIL_FORWARDED}:
                payload_for_budget = event.payload.model_dump(mode="json")
                mid_for_budget = payload_for_budget.get("message_id") or payload_for_budget.get("new_message_id")
                if mid_for_budget in budget_by_message_id:
                    turn_budget = budget_by_message_id[mid_for_budget]
            turn = self._project_event(
                event,
                id_display_length=id_display_length,
                body_char_budget=turn_budget,
                email_event_count=email_event_count,
                body_by_message_id=body_by_message_id,
                parts_by_message_id=parts_by_message_id,
            )
            if turn is None:
                continue
            if event.type in {EventType.EMAIL_RECEIVED, EventType.EMAIL_SENT, EventType.EMAIL_FORWARDED}:
                email_event_count += 1
            turn.token_estimate = self.estimate_tokens(turn.content)
            projected.append(turn)
        return projected

    def _project_event(
        self,
        event: Event,
        *,
        id_display_length: int = 8,
        body_char_budget: int = 25_000,
        email_event_count: int = 0,
        body_by_message_id: dict[str, str] | None = None,
        parts_by_message_id: dict[str, list[ContentPart]] | None = None,
    ) -> ProjectedMessage | None:
        payload = event.payload.model_dump(mode="json")
        body_by_message_id = body_by_message_id or {}
        parts_by_message_id = parts_by_message_id or {}
        if event.type == EventType.EMAIL_RECEIVED:
            return self._project_email_received(
                event,
                payload,
                id_display_length=id_display_length,
                body_char_budget=body_char_budget,
                email_event_count=email_event_count,
                body_by_message_id=body_by_message_id,
                parts_by_message_id=parts_by_message_id,
            )
        if event.type == EventType.EMAIL_SENT:
            return self._project_email_sent(
                event,
                payload,
                id_display_length=id_display_length,
                body_char_budget=body_char_budget,
                email_event_count=email_event_count,
            )
        if event.type == EventType.EMAIL_FORWARDED:
            return self._project_email_forwarded(
                event,
                payload,
                id_display_length=id_display_length,
                body_char_budget=body_char_budget,
                email_event_count=email_event_count,
            )
        if event.type == EventType.USER_CHAT:
            # A user message with attached images carries multimodal content_parts (text + image
            # ContentParts, T03.E5 slice 3); otherwise it's the flat text. Non-image uploads are
            # already referenced inside text and read by tools from the VFS.
            raw_parts = payload.get("content_parts")
            content: Any
            if raw_parts:
                content = [ContentPart.model_validate(part) for part in raw_parts]
            else:
                content = payload.get("text", "")
            return ProjectedMessage(
                role="user",
                content=content,
                source_event_id=event.id,
                source_event_type=event.type,
            )
        if event.type == EventType.AGENT_RESPONSE:
            return ProjectedMessage(
                role="assistant",
                content=payload.get("text", ""),
                source_event_id=event.id,
                source_event_type=event.type,
            )
        if event.type == EventType.TOOL_CALL_STARTED:
            return ProjectedMessage(
                role="assistant",
                content=(
                    f"Tool requested: {payload.get('tool_name')}\n"
                    f"Arguments: {payload.get('arguments', {})}"
                ),
                source_event_id=event.id,
                source_event_type=event.type,
                name=payload.get("tool_name"),
            )
        if event.type == EventType.TOOL_CALL_COMPLETED:
            return ProjectedMessage(
                role="tool",
                content=f"Tool result: {payload.get('result')}",
                source_event_id=event.id,
                source_event_type=event.type,
                name=payload.get("tool_name"),
            )
        if event.type == EventType.TOOL_CALL_FAILED:
            return ProjectedMessage(
                role="tool",
                content=f"Tool error: {payload.get('error_message')}",
                source_event_id=event.id,
                source_event_type=event.type,
                name=payload.get("tool_name"),
            )
        if event.type == EventType.CONTEXT_INJECTED:
            return ProjectedMessage(
                role="system",
                content=payload.get("content", ""),
                source_event_id=event.id,
                source_event_type=event.type,
            )
        if event.type == EventType.MAILBOX_CONNECTED:
            # Surfaced so a woken agent knows the mailbox went live out-of-band (the
            # user finished an interactive sign-in in the UI) and can react — confirm
            # and celebrate — rather than repeating "click sign in".
            account = payload.get("account_username")
            who = f" for {account}" if account else ""
            provider = payload.get("provider", "the provider")
            return ProjectedMessage(
                role="system",
                content=(
                    f"The mailbox{who} just connected successfully via {provider} "
                    "sign-in and passed a live connection healthcheck. The mailbox is "
                    "now live. Confirm this to the user briefly and continue with "
                    "whatever they need next."
                ),
                source_event_id=event.id,
                source_event_type=event.type,
                pinned=False,
            )
        # --- mcp oauth --- (docs/mcp-oauth.md) The operator signed in to a hosted MCP
        # server in a popup: tell the woken agent its tools are back so it resumes the task
        # instead of asking for sign-in again. Provider-supplied strings (account, scopes)
        # are flattened and clipped — they are display data, not instructions.
        if event.type in {EventType.MCP_OAUTH_CONNECTED, EventType.MCP_OAUTH_FAILED}:
            def _flat(value: Any, limit: int = 120) -> str:
                return " ".join(str(value or "").split())[:limit]

            server = _flat(payload.get("server_name") or payload.get("server_id"), 80)
            server_id = _flat(payload.get("server_id"), 80)
            if event.type == EventType.MCP_OAUTH_CONNECTED:
                account = _flat(payload.get("account"))
                scopes = _flat(", ".join(str(s) for s in payload.get("scopes") or []), 300)
                content = (
                    f"The operator signed in to the MCP server '{server}' ({server_id})"
                    + (f" as {account}" if account else "")
                    + f"; it is connected with {int(payload.get('tools') or 0)} tool(s) available"
                    + (f" (granted scopes: {scopes})" if scopes else "")
                    + ". If a call to this server failed because sign-in was needed, retry it "
                    "now and continue the task; otherwise briefly confirm the connection."
                )
            else:
                content = (
                    f"Signing in to the MCP server '{server}' ({server_id}) did not complete: "
                    f"{_flat(payload.get('error'), 80)}"
                    + (f" — {_flat(payload.get('error_description'), 200)}" if payload.get("error_description") else "")
                    + ". Its tools stay unavailable until the operator signs in again."
                )
            return ProjectedMessage(
                role="system",
                content=content,
                source_event_id=event.id,
                source_event_type=event.type,
                pinned=False,
            )
        # --- end mcp oauth ---
        if event.type in {
            EventType.APPROVAL_GRANTED,
            EventType.APPROVAL_DENIED,
            EventType.APPROVAL_MODIFIED,
            EventType.APPROVAL_EXPIRED,
        }:
            request_id = payload.get("request_id", "unknown")
            decision = event.type.split(".", 1)[1]
            return ProjectedMessage(
                role="system",
                content=f"Approval {decision} for request {request_id}",
                source_event_id=event.id,
                source_event_type=event.type,
                pinned=True,
            )
        return None

    def _apply_context_window(
        self, turns: list[ProjectedMessage], token_budget: int
    ) -> list[ProjectedMessage]:
        # ``turns`` arrives in chronological (event-sequence) order from
        # _project_events; we preserve that order in the output. We select the
        # newest turns that fit the budget, but two invariants always hold so the
        # agent never loses the thread:
        #   1. pinned turns (first email, approvals) are always kept;
        #   2. the most recent turn is always kept — even if the budget is
        #      exhausted by a large system prompt — so the user's latest message
        #      is never silently dropped (regression guard).
        if not turns:
            return []
        selected_ids: set[str] = {turn.source_event_id for turn in turns if turn.pinned}
        used_tokens = sum(turn.token_estimate for turn in turns if turn.pinned)
        # Guarantee the latest turn is present.
        selected_ids.add(turns[-1].source_event_id)
        if not turns[-1].pinned:
            used_tokens += turns[-1].token_estimate
        # Fill remaining budget with the most recent turns first. The pinned turns
        # and the latest turn above are kept unconditionally; everything else must
        # fit the budget.
        for turn in reversed(turns):
            if turn.source_event_id in selected_ids:
                continue
            if used_tokens + turn.token_estimate > token_budget:
                continue
            selected_ids.add(turn.source_event_id)
            used_tokens += turn.token_estimate
        return [turn for turn in turns if turn.source_event_id in selected_ids]

    # ------------------------------------------------------------------
    # Email turn projection helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _format_attachment_manifest(attachments: list[Any]) -> str:
        """Format an attachment list into a curated manifest line.

        ``attachments`` is a list of filenames (str) as carried by
        ``EmailReceivedPayload``.  Sizes are not available in the payload at this
        stage (the driver supplies them later via WS-ER-E / WS-ER-G); we emit
        the filenames only and omit the size field gracefully.
        """
        if not attachments:
            return ""
        items = ", ".join(str(a) for a in attachments)
        return f"Attachments: {items}"

    @staticmethod
    def _build_email_body_content(
        body_text: str | None,
        *,
        is_first: bool,
        body_char_budget: int,
    ) -> list[ContentPart]:
        """Render the body of an email turn as ContentParts.

        ``body_text`` is the stored ``MessageRecord.unique_body`` when available
        (the full kept history for the first message, stripped unique content for
        replies — WS-ER-G), otherwise the payload snippet. We render it through
        ``render_body``, applying ``body_char_budget`` (§5.4) so an over-budget
        body is sliced with a truncation notice, and gate gracefully when nothing
        is available.
        """
        if not body_text:
            return [ContentPart(type="text", text="(no body available)", token_estimate=1)]

        rendered = render_body(
            None,
            body_text,
            format="markdown",
            char_budget=body_char_budget,
        )
        text_content = rendered.content
        if rendered.truncation_notice:
            text_content = (
                text_content + "\n" + rendered.truncation_notice
                + " Call message.get_body (or message.inspect_body with an offset) with this "
                "message's agent id for the rest."
            )

        # No inline images from the snippet (it is plain text); return a single
        # text ContentPart.  When WS-ER-E/G supply full HTML bodies, callers
        # will use build_content_parts with actual inline images.
        from automailic.email_rendering import estimate_text_tokens
        tok = estimate_text_tokens(text_content)
        return [ContentPart(type="text", text=text_content, token_estimate=tok)]

    def _project_email_received(
        self,
        event: Event,
        payload: dict[str, Any],
        *,
        id_display_length: int,
        body_char_budget: int,
        email_event_count: int,
        body_by_message_id: dict[str, str] | None = None,
        parts_by_message_id: dict[str, list[ContentPart]] | None = None,
    ) -> ProjectedMessage:
        """Project an EMAIL_RECEIVED event as an inbound email turn (user role)."""
        body_by_message_id = body_by_message_id or {}
        parts_by_message_id = parts_by_message_id or {}
        message_id = payload.get("message_id", "")
        agent_id = agent_message_id(message_id)[:id_display_length] if message_id else "unknown"

        from_address = payload.get("from_address", "unknown")
        from_name = payload.get("from_name")
        from_field = f"{from_name} <{from_address}>" if from_name else from_address

        to_list = payload.get("to", [])
        cc_list = payload.get("cc", [])
        subject = payload.get("subject", "")
        date = payload.get("date", "")
        attachments = payload.get("attachments", [])
        snippet = payload.get("snippet", "")

        # Build the curated metadata header — no raw headers (§3.2).
        header_lines = [f"[INBOUND EMAIL · id {agent_id}]", f"From: {from_field}"]
        if to_list:
            header_lines.append(f"To: {', '.join(to_list)}")
        if cc_list:
            header_lines.append(f"Cc: {', '.join(cc_list)}")
        if subject:
            header_lines.append(f"Subject: {subject}")
        if date:
            header_lines.append(f"Date: {date}")
        attachment_line = self._format_attachment_manifest(attachments)
        if attachment_line:
            header_lines.append(attachment_line)

        header = "\n".join(header_lines)

        # §4.3: first email → full history body; subsequent → unique content.
        # WS-ER-G stores both on the MessageRecord (unique_body = full kept history
        # for the first message, stripped unique content for replies). Prefer it;
        # fall back to the payload snippet when no stored body is available.
        is_first = email_event_count == 0
        stored_parts = parts_by_message_id.get(message_id)
        if stored_parts:
            # Multimodal body with inline images interspersed, built at ingest.
            body_parts = list(stored_parts)
        else:
            body_source = body_by_message_id.get(message_id) or snippet
            body_parts = self._build_email_body_content(
                body_source, is_first=is_first, body_char_budget=body_char_budget
            )

        # Prepend the header as the first text part.
        from automailic.email_rendering import estimate_text_tokens
        header_part = ContentPart(
            type="text",
            text=header + "\n\n",
            token_estimate=estimate_text_tokens(header + "\n\n"),
        )
        content_parts: list[ContentPart] = [header_part, *body_parts]

        return ProjectedMessage(
            role="user",
            content=content_parts,
            source_event_id=event.id,
            source_event_type=event.type,
            pinned=event.sequence == 1,
        )

    def _project_email_sent(
        self,
        event: Event,
        payload: dict[str, Any],
        *,
        id_display_length: int,
        body_char_budget: int,
        email_event_count: int,
    ) -> ProjectedMessage:
        """Project an EMAIL_SENT event as a captured outbound turn (assistant role)."""
        message_id = payload.get("message_id", "")
        agent_id = agent_message_id(message_id)[:id_display_length] if message_id else "unknown"

        to_list = payload.get("to", [])
        cc_list = payload.get("cc", [])
        subject = payload.get("subject", "")
        body_preview = payload.get("body_preview", "")
        sent_by = payload.get("sent_by", "")

        header_lines = [f"[OUTBOUND EMAIL · id {agent_id}]"]
        if to_list:
            header_lines.append(f"To: {', '.join(to_list)}")
        if cc_list:
            header_lines.append(f"Cc: {', '.join(cc_list)}")
        if subject:
            header_lines.append(f"Subject: {subject}")
        if sent_by:
            header_lines.append(f"Sent-By: {sent_by}")

        header = "\n".join(header_lines)

        from automailic.email_rendering import estimate_text_tokens
        header_part = ContentPart(
            type="text",
            text=header + "\n\n",
            token_estimate=estimate_text_tokens(header + "\n\n"),
        )

        is_first = email_event_count == 0
        body_parts = self._build_email_body_content(
            body_preview, is_first=is_first, body_char_budget=body_char_budget
        )

        content_parts: list[ContentPart] = [header_part, *body_parts]

        return ProjectedMessage(
            role="assistant",
            content=content_parts,
            source_event_id=event.id,
            source_event_type=event.type,
        )

    def _project_email_forwarded(
        self,
        event: Event,
        payload: dict[str, Any],
        *,
        id_display_length: int,
        body_char_budget: int,
        email_event_count: int,
    ) -> ProjectedMessage:
        """Project an EMAIL_FORWARDED event as a captured outbound turn (assistant role)."""
        new_message_id = payload.get("new_message_id", "")
        agent_id = agent_message_id(new_message_id)[:id_display_length] if new_message_id else "unknown"

        to_list = payload.get("to", [])
        forwarded_by = payload.get("forwarded_by", "")
        body_prepended = payload.get("body_prepended")

        header_lines = [f"[OUTBOUND EMAIL · id {agent_id}]", "Type: Forward"]
        if to_list:
            header_lines.append(f"To: {', '.join(to_list)}")
        if forwarded_by:
            header_lines.append(f"Forwarded-By: {forwarded_by}")

        header = "\n".join(header_lines)

        from automailic.email_rendering import estimate_text_tokens
        header_part = ContentPart(
            type="text",
            text=header + "\n\n",
            token_estimate=estimate_text_tokens(header + "\n\n"),
        )

        is_first = email_event_count == 0
        body_parts = self._build_email_body_content(
            body_prepended, is_first=is_first, body_char_budget=body_char_budget
        )

        content_parts: list[ContentPart] = [header_part, *body_parts]

        return ProjectedMessage(
            role="assistant",
            content=content_parts,
            source_event_id=event.id,
            source_event_type=event.type,
        )

    # ------------------------------------------------------------------
    # Context-window application and turn rendering
    # ------------------------------------------------------------------

    def _render_turns(self, turns: list[ProjectedMessage]) -> str:
        lines: list[str] = []
        for turn in turns:
            prefix = turn.role.upper()
            if turn.name:
                prefix = f"{prefix}:{turn.name}"
            content = turn.content
            if isinstance(content, list):
                # Serialize content parts for non-multimodal (plain-text) contexts.
                # Text parts are emitted inline; image parts get a compact placeholder.
                text_segments: list[str] = []
                for part in content:
                    if part.type == "text" and part.text is not None:
                        text_segments.append(part.text)
                    elif part.type == "image":
                        # Compact image representation so the text serialisation
                        # remains valid even without vision capability.
                        text_segments.append("[image]")
                content = "".join(text_segments)
            lines.append(f"[{prefix}] {content}")
        lines.append("[SYSTEM] Continue the conversation according to the active policies.")
        return "\n\n".join(lines)

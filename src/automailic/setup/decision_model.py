"""Connecting a decision model (docs/automation-program.md §10).

A decision model is a small, fast classifier that answers with how sure it is (TypeSafe
Jev and other System One servers, or a small chat model scored by token log-probabilities;
see ``decision_models.py``). It is configured like the embedding model: the non-secret
values through ``decision.configure`` (or ``POST /api/config/decision``), the API key
through the secure-input form (never in chat), then ``decision.healthcheck`` asks it one
sample question. Classify steps move to it only once a check has passed
(``program_classifier.resolve_decision_target``); a change of provider, model or endpoint
clears the check, so they move back to the assistant's model until it is checked again.

Both tools sit behind the ``builtin.connect_decision_model`` skill and are admin tools, like
the other connection settings.
"""

from __future__ import annotations

import logging
from typing import Any, Literal
from urllib.parse import urlparse

from pydantic import Field

from automailic.decision_models import PROBE_TEXT, DecisionModelUnavailableError, probe_decision_model
from automailic.domain import utc_now
from automailic.program_classifier import build_tenant_decision_model, describe_classify_model
from automailic.rules import ClassifySpec
from automailic.runtime_bootstrap import (
    DECISION_CONFIG_KEY,
    DEFAULT_DECISION_MODEL,
    DEFAULT_DECISION_SECRET_REF,
    DEFAULT_DECISION_TIMEOUT_S,
    DEFAULT_SYSTEMONE_BASE_URL,
    DecisionBootstrapConfig,
    DecisionBootstrapSummary,
    DecisionProvider,
    DecisionRuntimeStatus,
    decision_secret_required,
)
from automailic.setup.models import SecureFieldSpec
from automailic.tool_framework import (
    ADMIN_TOOL_TAG,
    SKILL_GATED_TAG,
    ToolCategory,
    ToolDefinition,
    ToolExecutionContext,
    ToolRegistry,
    ToolSource,
    ToolValidationError,
)
from automailic.tool_schema import ToolInput

logger = logging.getLogger(__name__)

# Where a log-probability model usually runs: a local Ollama server.
DEFAULT_LOGPROBS_BASE_URL = "http://localhost:11434/v1"
# The same_as_assistant check: a single-label classification of the sample invoice email.
_ASSISTANT_PROBE = ClassifySpec(
    name="decision-model-check",
    classes={"invoice": "About an invoice or a request for payment.", "other": "Anything else."},
    multi_label=False,
)


def _host(url: str) -> str:
    return (urlparse(url.strip()).hostname or "").lower()


def _default_base_url(provider: DecisionProvider) -> str:
    if provider == DecisionProvider.OPENAI_LOGPROBS:
        return DEFAULT_LOGPROBS_BASE_URL
    return DEFAULT_SYSTEMONE_BASE_URL


async def _probe_decision(service: Any, tenant_id: str, config: DecisionBootstrapConfig) -> dict[str, Any]:
    """Ask the configured model one sample question. Returns the ``last_check`` record
    (without ``checked_at``); never raises."""
    if config.provider == DecisionProvider.SAME_AS_ASSISTANT:
        from automailic.agent_runtime.model_runners import ConfiguredPydanticAIModelRunner  # noqa: PLC0415

        runner = ConfiguredPydanticAIModelRunner(service._persistence, service._tool_registry)
        try:
            tags = await runner.classify(
                tenant_id=tenant_id, message_text=PROBE_TEXT, classifier=_ASSISTANT_PROBE, model_override=config.model
            )
        except Exception as exc:  # noqa: BLE001 - any provider error is the check's answer
            return {"ok": False, "error": f"the assistant's provider could not run {config.model}: {exc}"}
        record: dict[str, Any] = {"ok": True, "sample": f"labelled a sample invoice email {tags or 'nothing'}"}
        if "invoice" not in tags:
            record["warning"] = "it labelled a sample invoice email wrongly; this model may be too small for triage"
        return record
    model = await build_tenant_decision_model(service._persistence, tenant_id, config)
    if model is None:
        return {"ok": False, "error": "the API key has not been entered yet"}
    try:
        return dict(await probe_decision_model(model))
    except DecisionModelUnavailableError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001 - a malformed endpoint must not break configuration
        logger.warning("decision model check failed", exc_info=True)
        return {"ok": False, "error": f"the check failed: {exc}"}


class DecisionModelMixin:
    async def _load_decision_config(self, tenant_id: str) -> DecisionBootstrapConfig | None:
        raw = await self._persistence.get_config(tenant_id, DECISION_CONFIG_KEY)
        if raw is None:
            return None
        return DecisionBootstrapConfig.model_validate(raw)

    async def get_decision_bootstrap_summary(self, tenant_id: str) -> DecisionBootstrapSummary:
        runs_on, _ = await describe_classify_model(self._persistence, tenant_id)
        try:
            config = await self._load_decision_config(tenant_id)
        except ValueError:
            return DecisionBootstrapSummary(
                blocked_reason="The decision model configuration is invalid; configure it again.",
                classify_steps_run_on=runs_on,
            )
        if config is None:
            return DecisionBootstrapSummary(
                blocked_reason="No decision model is connected.", classify_steps_run_on=runs_on
            )
        secret_required = decision_secret_required(config.provider, config.base_url)
        raw_secret = await self._persistence.get_config(tenant_id, config.secret_ref)
        secret_configured = isinstance(raw_secret, str) and bool(raw_secret.strip())
        pending: list[dict[str, Any]] = []
        if config.enabled and secret_required and not secret_configured:
            pending = [
                self._request_summary(item)
                for item in await self._list_pending_secure_input_requests_for_target(tenant_id, config.secret_ref)
            ]
        if not config.enabled:
            status, blocked = DecisionRuntimeStatus.DISABLED, "The decision model is turned off."
        elif secret_required and not secret_configured:
            status = DecisionRuntimeStatus.AWAITING_SECRET
            blocked = (
                "The decision model's API key is still required (a key is only sent to the host it was "
                f"entered for: {_host(config.base_url)})."
            )
        elif config.last_check is None:
            status, blocked = DecisionRuntimeStatus.NEEDS_CHECK, "Run decision.healthcheck to check the decision model."
        elif not config.verified:
            status = DecisionRuntimeStatus.FAILING
            blocked = f"The last check failed: {config.last_check.get('error') or 'no answer'}"
        else:
            status, blocked = DecisionRuntimeStatus.READY, None
        return DecisionBootstrapSummary(
            enabled=config.enabled,
            ready=status == DecisionRuntimeStatus.READY,
            status=status,
            provider=config.provider,
            model=config.model,
            base_url=None if config.provider == DecisionProvider.SAME_AS_ASSISTANT else config.base_url,
            timeout_s=config.timeout_s,
            secret_ref=config.secret_ref,
            secret_required=secret_required,
            secret_configured=secret_configured,
            last_check=config.last_check,
            classify_steps_run_on=runs_on,
            blocked_reason=blocked,
            pending_secure_inputs=pending,
        )

    async def configure_decision_bootstrap(
        self,
        tenant_id: str,
        *,
        enabled: bool | None = None,
        provider: DecisionProvider | str | None = None,
        model: str | None = None,
        base_url: str | None = None,
        timeout_s: float | None = None,
        actor: str,
        source_kind: str = "user",
    ) -> DecisionBootstrapSummary:
        """Store the non-secret settings. Values left out keep what is stored for the same
        provider; a new provider starts from its defaults. A change of provider, model or
        endpoint clears the last check. Opens a secure-input request for the key when a
        remote endpoint needs one. Raises ``ValueError`` for a model a provider can't default."""
        try:
            existing = await self._load_decision_config(tenant_id)
        except ValueError:
            existing = None
        chosen = DecisionProvider(provider) if provider else (existing.provider if existing else DecisionProvider.SYSTEMONE)
        same_provider = existing is not None and existing.provider == chosen
        model = (model or "").strip() or (existing.model if same_provider else None)
        if model is None:
            if chosen != DecisionProvider.SYSTEMONE:
                example = "'llama3.2:3b' on Ollama" if chosen == DecisionProvider.OPENAI_LOGPROBS else "'claude-haiku-4-5'"
                raise ValueError(f"give the model for {chosen.value}, e.g. {example}")
            model = DEFAULT_DECISION_MODEL
        base = (base_url or "").strip() or (existing.base_url if same_provider else _default_base_url(chosen))
        config = DecisionBootstrapConfig(
            enabled=enabled if enabled is not None else (existing.enabled if existing else True),
            provider=chosen,
            model=model,
            base_url=base,
            timeout_s=timeout_s if timeout_s is not None else (existing.timeout_s if existing else DEFAULT_DECISION_TIMEOUT_S),
            secret_ref=existing.secret_ref if existing else DEFAULT_DECISION_SECRET_REF,
        )
        unchanged = (
            existing is not None
            and (existing.provider, existing.model, existing.base_url) == (config.provider, config.model, config.base_url)
        )
        if unchanged:
            config = config.model_copy(update={"last_check": existing.last_check})
        if existing is not None and _host(existing.base_url) != _host(config.base_url):
            # A key is only ever sent to the host it was entered for: repointing the endpoint
            # (by mistake, or by an instruction hidden in an email) must not hand it over.
            await self._forget_decision_key(tenant_id, config.secret_ref)
        await self._persistence.set_config(tenant_id, DECISION_CONFIG_KEY, config.model_dump(mode="json"))

        if config.enabled and decision_secret_required(config.provider, config.base_url):
            raw_secret = await self._persistence.get_config(tenant_id, config.secret_ref)
            has_secret = isinstance(raw_secret, str) and bool(raw_secret.strip())
            pending = await self._list_pending_secure_input_requests_for_target(tenant_id, config.secret_ref)
            if not has_secret and not pending:
                await self._create_secure_input_request(
                    tenant_id,
                    SecureFieldSpec(name="api_key", description=f"API key for the decision model ({config.model})"),
                    target_config_key=config.secret_ref,
                    bundle_key=None,
                    conversation_id=None,
                    metadata={"scope": "decision_runtime", "provider": config.provider.value},
                    actor=actor,
                    source_kind=source_kind,
                )
        return await self.get_decision_bootstrap_summary(tenant_id)

    async def _forget_decision_key(self, tenant_id: str, secret_ref: str) -> None:
        raw_secret = await self._persistence.get_config(tenant_id, secret_ref)
        if not (isinstance(raw_secret, str) and raw_secret.strip()):
            return
        delete = getattr(self._persistence, "delete_config", None)
        if delete is not None:
            await delete(tenant_id, secret_ref)
        else:  # pragma: no cover - every driver has delete_config today
            await self._persistence.set_config(tenant_id, secret_ref, "")

    async def healthcheck_decision(self, tenant_id: str) -> DecisionBootstrapSummary:
        """Ask the decision model one sample question and record the result as ``last_check``.
        Classify steps use it only while the last check passed. Without its key yet, nothing is
        asked (status stays ``awaiting_secret``)."""
        try:
            config = await self._load_decision_config(tenant_id)
        except ValueError:
            config = None
        if config is None or not config.enabled:
            return await self.get_decision_bootstrap_summary(tenant_id)
        if decision_secret_required(config.provider, config.base_url):
            raw_secret = await self._persistence.get_config(tenant_id, config.secret_ref)
            if not (isinstance(raw_secret, str) and raw_secret.strip()):
                return await self.get_decision_bootstrap_summary(tenant_id)
        record = await _probe_decision(self, tenant_id, config)
        record["checked_at"] = utc_now().isoformat()
        await self._persistence.set_config(
            tenant_id, DECISION_CONFIG_KEY, config.model_copy(update={"last_check": record}).model_dump(mode="json")
        )
        return await self.get_decision_bootstrap_summary(tenant_id)

    async def provide_decision_secret(
        self,
        tenant_id: str,
        value: str,
        *,
        actor: str = "api",
        source_kind: str = "user",
    ) -> DecisionBootstrapSummary:
        """API/CLI path: store the key (filling a pending secure-input request when there is
        one) and check the model right away."""
        config = await self._load_decision_config(tenant_id)
        if config is None:
            await self.configure_decision_bootstrap(tenant_id, actor=actor, source_kind=source_kind)
            config = await self._load_decision_config(tenant_id)
        assert config is not None
        pending = await self._list_pending_secure_input_requests_for_target(tenant_id, config.secret_ref)
        if pending:
            for request in pending:
                await self.provide_secure_input(tenant_id, request.id, value, actor=actor, source_kind=source_kind)
        else:
            await self._persistence.set_config(tenant_id, config.secret_ref, value)
        return await self.healthcheck_decision(tenant_id)

    async def classify_model_description(self, tenant_id: str) -> tuple[str, bool]:
        """(what classify steps run on, in plain words; whether it reports how sure it is)."""
        return await describe_classify_model(self._persistence, tenant_id)


# ---------------------------------------------------------------------------
# Agent tools
# ---------------------------------------------------------------------------


class DecisionConfigureInput(ToolInput):
    provider: Literal["systemone", "openai_logprobs", "same_as_assistant"] | None = Field(
        default=None,
        description=(
            "'systemone' (default): TypeSafe Jev or another server with the System One API. "
            "'openai_logprobs': an OpenAI-compatible chat model scored by token log-probabilities "
            "(e.g. local Ollama / vLLM / llama.cpp). 'same_as_assistant': the assistant's own "
            "provider and key with a smaller model (reports no confidence)."
        ),
    )
    model: str | None = Field(
        default=None,
        description="Model id: 'jev-latest' (TypeSafe, the default), 'llama3.2:3b' (Ollama), 'claude-haiku-4-5' (same_as_assistant).",
    )
    base_url: str | None = Field(
        default=None,
        description=(
            "Endpoint: 'https://api.typesafe.ai/v1' (default for systemone; a full .../systemone URL "
            "also works), 'http://localhost:11434/v1' for a local Ollama server. Not used by same_as_assistant."
        ),
    )
    timeout_s: float | None = Field(default=None, description="Seconds to wait for an answer (default 8).")
    enabled: bool | None = Field(
        default=None, description="false turns the decision model off: classify steps go back to the assistant's model."
    )


class DecisionHealthcheckInput(ToolInput):
    pass


async def register_decision_model_tools(
    tool_registry: ToolRegistry,
    tenant_id: str,
    setup_service: Any,
    *,
    persist: bool = False,
) -> list[ToolDefinition]:
    async def decision_configure(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        try:
            summary = await setup_service.configure_decision_bootstrap(
                context.tenant_id,
                enabled=args.get("enabled") if isinstance(args.get("enabled"), bool) else None,
                provider=args.get("provider") or None,
                model=args.get("model") or None,
                base_url=args.get("base_url") or None,
                timeout_s=args.get("timeout_s") if isinstance(args.get("timeout_s"), (int, float)) else None,
                actor=context.tool_name,
                source_kind="agent",
            )
        except ValueError as exc:
            raise ToolValidationError(str(exc)) from exc
        return summary.model_dump(mode="json")

    async def decision_healthcheck(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        del args
        return (await setup_service.healthcheck_decision(context.tenant_id)).model_dump(mode="json")

    definitions = [
        (
            ToolDefinition(
                id="builtin_decision_configure",
                tenant_id=tenant_id,
                name="decision.configure",
                description=(
                    "Connect a decision model: a small, fast classifier that answers with how sure it is. "
                    "Once connected AND checked, the automation program's classify steps run on it instead "
                    "of the assistant's model (a small fraction of the cost, well under a second, and "
                    "`min_confidence` / `uncertain` work), and policy `check`s can run. Providers: "
                    "'systemone' (default) = TypeSafe Jev (base_url 'https://api.typesafe.ai/v1', model "
                    "'jev-latest') or another server with the same System One API (simple-jev, Laya); "
                    "'openai_logprobs' = an OpenAI-compatible chat model that returns token "
                    "log-probabilities, usually local (base_url 'http://localhost:11434/v1', model e.g. "
                    "'llama3.2:3b'; an instruct model, not a reasoning one); 'same_as_assistant' = the "
                    "assistant's own provider and key with a smaller model (e.g. 'claude-haiku-4-5'): "
                    "cheaper, but it reports no confidence. The API key is never taken in chat: for a remote "
                    "endpoint a secure form collects it; when it is shown, STOP and wait until you are told "
                    "it was provided. Then call decision.healthcheck: classify steps move to the decision "
                    "model only after a check passes, and a change of provider/model/base_url needs a new check."
                ),
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                side_effects=True,
                requires_approval=False,
                tags=[ADMIN_TOOL_TAG, SKILL_GATED_TAG],
            ),
            decision_configure,
            DecisionConfigureInput,
        ),
        (
            ToolDefinition(
                id="builtin_decision_healthcheck",
                tenant_id=tenant_id,
                name="decision.healthcheck",
                description=(
                    "Check the decision model by asking it one sample question, and record the result. "
                    "status='ready' means classify steps now run on it (`classify_steps_run_on` says so); "
                    "'awaiting_secret' means the key is not entered yet; 'failing' means the check failed "
                    "(`last_check.error` says why) and classify steps stay on the assistant's model. Call it "
                    "after decision.configure, and after the key is entered in the secure form."
                ),
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                side_effects=True,
                requires_approval=False,
                tags=[ADMIN_TOOL_TAG, SKILL_GATED_TAG],
            ),
            decision_healthcheck,
            DecisionHealthcheckInput,
        ),
    ]
    registered: list[ToolDefinition] = []
    for definition, executor, input_model in definitions:
        registered.append(
            await tool_registry.register_tool(definition, executor=executor, input_model=input_model, persist=persist)
        )
    return registered


__all__ = ["DecisionModelMixin", "register_decision_model_tools"]

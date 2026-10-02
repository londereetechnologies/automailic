"""The classify function automation programs run (``rules.ClassifyFn``).

Each classify step goes to the tenant's decision model when one is connected, enabled
and has passed its check (``decision.healthcheck``): a System One model such as TypeSafe
Jev, or a small chat model scored by token log-probabilities. Otherwise it goes to the
assistant's model, as before, and so does a step that says ``model: assistant``. The
decision model is resolved from current config on every call (like the embedding model),
so connecting one takes effect on the next message with no restart.

A decision model that cannot answer raises ``ClassifierFailedError``: the program records
the failure and adds the step's ``uncertain`` tag. It never falls back to the assistant's
model on its own, because that model reports no confidence and ``min_confidence`` would
silently stop meaning anything. One that keeps failing is skipped for a while
(``DecisionBreaker``): classify runs inline as each email is read, one at a time per
mailbox, so a dead endpoint must not cost a timeout per message.
"""

from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from automailic.classifier import classifier_questions, outcome_from_decision
from automailic.decision_models import (
    ClientFactory,
    DecisionModel,
    DecisionModelConfig,
    DecisionModelUnavailableError,
    Noul,
    build_decision_model,
)
from automailic.rules import ClassifierFailedError, ClassifierUnavailableError, ClassifyOutcome, ClassifySpec
from automailic.runtime_bootstrap import (
    DECISION_CONFIG_KEY,
    DecisionBootstrapConfig,
    DecisionProvider,
    decision_secret_required,
)

logger = logging.getLogger(__name__)

ASSISTANT_MODEL_WORDS = "the assistant's model"
# Failures in a row before a decision model is skipped, and for how long.
BREAKER_FAILURES = 3
BREAKER_COOLDOWN_S = 60.0


class DecisionBreaker:
    """A circuit breaker per decision model. After ``failures`` calls in a row fail, the
    model is skipped for ``cooldown_s``: each skipped call fails at once (a classify step
    marks the message uncertain, a policy check holds the call). Then one call goes
    through: an answer puts the model back in use, another failure skips it again."""

    def __init__(
        self,
        *,
        failures: int = BREAKER_FAILURES,
        cooldown_s: float = BREAKER_COOLDOWN_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._threshold = failures
        self._cooldown_s = cooldown_s
        self._clock = clock
        self._failures: dict[tuple[str, ...], int] = {}
        self._open_until: dict[tuple[str, ...], float] = {}

    def skip_reason(self, key: tuple[str, ...]) -> str | None:
        """Why a call to this model is skipped right now, or None when it may go ahead."""
        until = self._open_until.get(key)
        if until is None:
            return None
        left = until - self._clock()
        if left <= 0:
            del self._open_until[key]  # the cooldown is over: let one call find out
            return None
        return (
            f"it failed {self._failures.get(key, 0)} times in a row, so it is skipped for "
            f"another {math.ceil(left)} s"
        )

    def record(self, key: tuple[str, ...], *, ok: bool) -> None:
        if ok:
            self._failures.pop(key, None)
            self._open_until.pop(key, None)
            return
        count = self._failures.get(key, 0) + 1
        self._failures[key] = count
        if count >= self._threshold:
            if key not in self._open_until:
                logger.warning(
                    "decision model %s failed %d times in a row; skipping it for %.0f s", key[1:], count, self._cooldown_s
                )
            self._open_until[key] = self._clock() + self._cooldown_s

# ``async (tenant_id=..., message_text=..., classifier=..., [model_override=...]) -> tags``:
# a model runner's structured-output ``classify``.
AssistantClassify = Callable[..., Awaitable[list[str]]]


@dataclass(frozen=True)
class DecisionTarget:
    """Where classify steps go for a tenant with a verified decision model."""

    config: DecisionBootstrapConfig
    # A System One or log-probability model; None for SAME_AS_ASSISTANT, whose classify
    # steps run on the assistant's provider with ``config.model``.
    model: DecisionModel | None

    @property
    def reports_confidence(self) -> bool:
        return self.model is not None

    @property
    def label(self) -> str:
        if self.model is None:
            return f"{self.config.model} (the assistant's provider)"
        return f"{self.config.model} ({self.config.provider.value})"

    def breaker_key(self, tenant_id: str) -> tuple[str, ...]:
        return (tenant_id, self.config.provider.value, self.config.base_url, self.config.model)


async def _load_config(persistence: Any, tenant_id: str) -> DecisionBootstrapConfig | None:
    raw = await persistence.get_config(tenant_id, DECISION_CONFIG_KEY)
    if raw is None:
        return None
    try:
        return DecisionBootstrapConfig.model_validate(raw)
    except ValueError:
        return None


async def build_tenant_decision_model(
    persistence: Any,
    tenant_id: str,
    config: DecisionBootstrapConfig | None = None,
    *,
    client_factory: ClientFactory | None = None,
) -> DecisionModel | None:
    """The decision model for ``tenant_id`` as configured (checked or not), or None when
    none is configured, it runs on the assistant's provider, or its key is missing."""
    config = config or await _load_config(persistence, tenant_id)
    if config is None or not config.enabled or config.provider == DecisionProvider.SAME_AS_ASSISTANT:
        return None
    raw_secret = await persistence.get_config(tenant_id, config.secret_ref)
    api_key = raw_secret.strip() if isinstance(raw_secret, str) and raw_secret.strip() else None
    if api_key is None and decision_secret_required(config.provider, config.base_url):
        return None
    return build_decision_model(
        DecisionModelConfig(
            provider=config.provider.value,
            base_url=config.base_url,
            model=config.model,
            api_key=api_key,
            timeout_s=config.timeout_s,
        ),
        client_factory=client_factory,
    )


async def resolve_decision_target(
    persistence: Any, tenant_id: str, *, client_factory: ClientFactory | None = None
) -> DecisionTarget | None:
    """The tenant's decision model when classify steps should use it: configured, enabled
    and verified by a passing check. None means they run on the assistant's model."""
    config = await _load_config(persistence, tenant_id)
    if config is None or not config.enabled or not config.verified:
        return None
    if config.provider == DecisionProvider.SAME_AS_ASSISTANT:
        return DecisionTarget(config=config, model=None)
    model = await build_tenant_decision_model(persistence, tenant_id, config, client_factory=client_factory)
    return DecisionTarget(config=config, model=model) if model is not None else None


async def describe_classify_model(persistence: Any, tenant_id: str) -> tuple[str, bool]:
    """(what classify steps run on, in plain words; whether that model reports how sure
    it is — so ``min_confidence`` and ``uncertain`` mean something)."""
    target = await resolve_decision_target(persistence, tenant_id)
    if target is not None:
        if target.reports_confidence:
            return f"the decision model {target.label}, which reports how sure it is", True
        return f"{target.label}, which does not report how sure it is", False
    config = await _load_config(persistence, tenant_id)
    if config is not None and config.enabled:
        return (
            f"{ASSISTANT_MODEL_WORDS}, until the decision model {config.model} passes its check "
            "(decision.healthcheck)",
            False,
        )
    why = "the decision model is turned off" if config is not None else "no decision model is connected"
    return f"{ASSISTANT_MODEL_WORDS} ({why}), which does not report how sure it is", False


class ProgramClassifier:
    """``ClassifyFn`` for automation programs. ``assistant_classify`` is the assistant's
    model runner ``classify`` (None when no assistant model is configured: then only a
    decision model can run classify steps)."""

    def __init__(
        self,
        persistence: Any,
        assistant_classify: AssistantClassify | None = None,
        *,
        client_factory: ClientFactory | None = None,
        breaker: DecisionBreaker | None = None,
    ) -> None:
        self._persistence = persistence
        self._assistant_classify = assistant_classify
        self._client_factory = client_factory
        self.breaker = breaker or DecisionBreaker()

    async def __call__(
        self, spec: ClassifySpec, message_text: str, *, tenant_id: str | None = None
    ) -> ClassifyOutcome:
        tenant = tenant_id or ""
        model_override: str | None = None
        if spec.model != "assistant":
            target = await resolve_decision_target(self._persistence, tenant, client_factory=self._client_factory)
            if target is not None and target.model is not None:
                return await self._decide(spec, message_text, target, tenant)
            if target is not None:
                model_override = target.config.model
        if self._assistant_classify is None:
            raise ClassifierUnavailableError("no model can run classify steps")
        kwargs: dict[str, Any] = {"model_override": model_override} if model_override else {}
        tags = await self._assistant_classify(
            tenant_id=tenant, message_text=message_text, classifier=spec, **kwargs
        )
        return ClassifyOutcome(tags=list(tags or []), model=model_override or ASSISTANT_MODEL_WORDS)

    async def _decide(
        self, spec: ClassifySpec, message_text: str, target: DecisionTarget, tenant_id: str
    ) -> ClassifyOutcome:
        assert target.model is not None
        key = target.breaker_key(tenant_id)
        skipped = self.breaker.skip_reason(key)
        if skipped is not None:
            raise ClassifierFailedError(f"decision model {target.label} is not answering: {skipped}")
        try:
            asked = classifier_questions(spec)
            decision = await target.model.decide(message_text, asked.questions)
        except DecisionModelUnavailableError as exc:
            self.breaker.record(key, ok=False)
            raise ClassifierFailedError(f"decision model {target.label}: {exc}") from exc
        except ValueError as exc:  # a question this model cannot ask (e.g. too many classes)
            raise ClassifierFailedError(f"decision model {target.label}: {exc}") from exc
        self.breaker.record(key, ok=True)
        return outcome_from_decision(spec, asked, decision)


def policy_check_runner(
    persistence: Any,
    *,
    client_factory: ClientFactory | None = None,
    breaker: DecisionBreaker | None = None,
) -> Callable[[str, str, str], Awaitable[float | None]]:
    """The approval gate's ``PolicyCheckRunner``: P(the check's statement is true of the action),
    asked of the tenant's checked decision model; None when no decision model that reports
    confidence can answer (the call then waits for a person). Shares the classifier's breaker."""
    breaker = breaker or DecisionBreaker()

    async def run(tenant_id: str, statement: str, action_text: str) -> float | None:
        target = await resolve_decision_target(persistence, tenant_id, client_factory=client_factory)
        if target is None or target.model is None:
            return None
        key = target.breaker_key(tenant_id)
        if breaker.skip_reason(key) is not None:
            return None
        try:
            decision = await target.model.decide(action_text, {"check": Noul(statement)})
        except DecisionModelUnavailableError:
            breaker.record(key, ok=False)
            return None
        except ValueError:
            return None
        breaker.record(key, ok=True)
        return decision.answers["check"].noul

    return run


__all__ = [
    "ASSISTANT_MODEL_WORDS",
    "BREAKER_COOLDOWN_S",
    "BREAKER_FAILURES",
    "DecisionBreaker",
    "DecisionTarget",
    "ProgramClassifier",
    "build_tenant_decision_model",
    "describe_classify_model",
    "policy_check_runner",
    "resolve_decision_target",
]

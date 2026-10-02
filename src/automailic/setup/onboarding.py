"""OnboardingMixin for SetupService: the first-rule tutorial and the "setup complete" switch.

Owner decision (2026-09-26, docs/claude-admin-console.md §7):
- Initial setup ends only when a person marks it complete inside automailic, through the
  Automation tab or by asking the assistant, whose request is approval-gated. It can be reopened
  the same way. Connected apps such as Claude Code can never flip it: they only see it and pass
  on the recommendation.
- Once the first-rule tutorial (the "Block Spam & Scams" offer) has been completed or declined,
  automailic recommends marking setup complete consistently until it is marked: in each of the
  assistant's config conversations, in the Automation tab, and in the Claude Code console's status.
- After setup is complete, configuration changes from connected apps need approval inside
  automailic (phase 2).

The state lives under ``automation.onboarding``, so it travels with the program backup.
"""

from __future__ import annotations

import logging
from datetime import datetime
from enum import StrEnum
from typing import Any

from automailic.domain import utc_now
from automailic.persistence.base import PersistenceNotFoundError
from automailic.setup.models import SetupModel

logger = logging.getLogger(__name__)

ONBOARDING_CONFIG_KEY = "automation.onboarding"
#: The skill behind the first-rule tutorial; writing a program step while it is active completes it.
FIRST_RULE_SKILL_ID = "builtin.block_spam_scams"

SETUP_COMPLETE_RECOMMENDATION = (
    "Setup looks finished. Mark it complete in automailic (the Automation tab, or ask its assistant). "
    "After that, configuration changes from connected apps such as Claude Code need your approval there."
)


class TutorialStatus(StrEnum):
    PENDING = "pending"
    COMPLETED = "completed"
    DECLINED = "declined"


class OnboardingState(SetupModel):
    first_rule_tutorial: TutorialStatus = TutorialStatus.PENDING
    first_rule_tutorial_at: datetime | None = None
    setup_complete: bool = False
    setup_completed_at: datetime | None = None
    setup_completed_by: str | None = None
    setup_reopened_at: datetime | None = None
    setup_reopened_by: str | None = None

    @property
    def recommend_setup_complete(self) -> bool:
        """Recommend the switch once the tutorial is behind the user, until setup is marked complete."""
        return self.first_rule_tutorial != TutorialStatus.PENDING and not self.setup_complete

    def summary(self) -> dict[str, Any]:
        return {
            "setup_complete": self.setup_complete,
            "setup_completed_at": self.setup_completed_at.isoformat() if self.setup_completed_at else None,
            "setup_completed_by": self.setup_completed_by,
            "setup_reopened_at": self.setup_reopened_at.isoformat() if self.setup_reopened_at else None,
            "first_rule_tutorial": self.first_rule_tutorial.value,
            "recommend_setup_complete": self.recommend_setup_complete,
            "recommendation": SETUP_COMPLETE_RECOMMENDATION if self.recommend_setup_complete else None,
        }


class OnboardingMixin:
    async def get_onboarding(self, tenant_id: str) -> OnboardingState:
        try:
            raw = await self._persistence.get_config(tenant_id, ONBOARDING_CONFIG_KEY)
        except PersistenceNotFoundError:
            raw = None
        if not isinstance(raw, dict):
            return OnboardingState()
        try:
            return OnboardingState.model_validate(raw)
        except ValueError:
            logger.warning("onboarding: unreadable state for %s; starting over", tenant_id)
            return OnboardingState()

    async def _save_onboarding(self, tenant_id: str, state: OnboardingState) -> OnboardingState:
        await self._persistence.set_config(tenant_id, ONBOARDING_CONFIG_KEY, state.model_dump(mode="json"))
        return state

    async def record_first_rule_tutorial(self, tenant_id: str, outcome: str | TutorialStatus) -> OnboardingState:
        """Record that the user completed or declined the first-rule tutorial. A completed
        tutorial stays completed; declining later does not undo it."""
        try:
            status = TutorialStatus(str(outcome))
        except ValueError as exc:
            raise ValueError("outcome must be 'completed' or 'declined'") from exc
        if status == TutorialStatus.PENDING:
            raise ValueError("outcome must be 'completed' or 'declined'")
        state = await self.get_onboarding(tenant_id)
        if state.first_rule_tutorial == TutorialStatus.COMPLETED or state.first_rule_tutorial == status:
            return state
        return await self._save_onboarding(
            tenant_id, state.model_copy(update={"first_rule_tutorial": status, "first_rule_tutorial_at": utc_now()})
        )

    async def set_setup_complete(self, tenant_id: str, complete: bool, *, actor_user_id: str | None) -> OnboardingState:
        """Flip the switch. Callers check that a person with authority asked for it: the HTTP
        route needs a workspace manager, and the assistant's tool is approval-gated."""
        state = await self.get_onboarding(tenant_id)
        if state.setup_complete == complete:
            return state
        now = utc_now()
        if complete:
            update = {"setup_complete": True, "setup_completed_at": now, "setup_completed_by": actor_user_id}
        else:
            update = {"setup_complete": False, "setup_reopened_at": now, "setup_reopened_by": actor_user_id}
        return await self._save_onboarding(tenant_id, state.model_copy(update=update))

    async def _note_program_write(self, tenant_id: str, conversation_id: str | None) -> None:
        """A program write made while the first-rule tutorial's skill is active completes it."""
        if conversation_id is None:
            return
        try:
            conversation = await self._persistence.get_conversation(tenant_id, conversation_id)
        except PersistenceNotFoundError:
            return
        if FIRST_RULE_SKILL_ID not in (conversation.active_skills or []):
            return
        if (await self.get_onboarding(tenant_id)).first_rule_tutorial == TutorialStatus.PENDING:
            await self.record_first_rule_tutorial(tenant_id, TutorialStatus.COMPLETED)

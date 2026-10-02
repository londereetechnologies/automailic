from __future__ import annotations

import pytest

from automailic.domain import (
    MessageClass,
    OrchestrationMode,
    resolve_orchestration_mode,
)


def resolve(current, message_class, *, org_enabled):
    return resolve_orchestration_mode(current, message_class, org_orchestration_enabled=org_enabled)


def test_org_orchestration_off_by_default_inbound_stays_inbox_only() -> None:
    assert resolve(OrchestrationMode.NONE, MessageClass.INBOUND, org_enabled=False) == (
        OrchestrationMode.INBOX_ONLY
    )


def test_inbound_promotes_to_org_shared_when_enabled() -> None:
    assert resolve(OrchestrationMode.NONE, MessageClass.INBOUND, org_enabled=True) == (
        OrchestrationMode.ORG_SHARED
    )


def test_internal_standalone_is_inbox_only() -> None:
    assert resolve(OrchestrationMode.NONE, MessageClass.INTERNAL, org_enabled=True) == (
        OrchestrationMode.INBOX_ONLY
    )


@pytest.mark.parametrize(
    "message_class",
    [MessageClass.INTERNAL, MessageClass.INBOUND, MessageClass.OUTBOUND, MessageClass.SYSTEM],
)
def test_org_shared_is_sticky(message_class) -> None:
    # Once org-shared, a later message of any class rides along — never demoted.
    assert resolve(OrchestrationMode.ORG_SHARED, message_class, org_enabled=True) == (
        OrchestrationMode.ORG_SHARED
    )
    assert resolve(OrchestrationMode.ORG_SHARED, message_class, org_enabled=False) == (
        OrchestrationMode.ORG_SHARED
    )


@pytest.mark.parametrize(
    "message_class",
    [MessageClass.SYSTEM, MessageClass.SYSTEM_INBOUND, MessageClass.SYSTEM_OUTBOUND],
)
def test_system_classes_never_promote_to_org_shared(message_class) -> None:
    # Reverberation guard: a service-account / auto-reply message must not start an org run.
    assert resolve(OrchestrationMode.NONE, message_class, org_enabled=True) == (
        OrchestrationMode.INBOX_ONLY
    )
    assert resolve(OrchestrationMode.INBOX_ONLY, message_class, org_enabled=True) == (
        OrchestrationMode.INBOX_ONLY
    )


def test_personal_mode_is_preserved() -> None:
    assert resolve(OrchestrationMode.PERSONAL, MessageClass.INTERNAL, org_enabled=False) == (
        OrchestrationMode.PERSONAL
    )
    # ...but an org-eligible inbound still wins (the org owes the single external response).
    assert resolve(OrchestrationMode.PERSONAL, MessageClass.INBOUND, org_enabled=True) == (
        OrchestrationMode.ORG_SHARED
    )

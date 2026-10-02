"""SetupService: the composed config/setup service.

The implementation is split across concern mixins (see the sibling modules) to keep
each unit readable; this module assembles them into the single public ``SetupService``
class whose behaviour and API are unchanged.
"""

from __future__ import annotations

from automailic.setup.admin_scope import AdminScopeMixin
from automailic.setup.base import SetupServiceBase
from automailic.setup.bootstrap import BrandingBootstrapMixin
from automailic.setup.changesets import ChangeSetMixin
from automailic.setup.decision_model import DecisionModelMixin
from automailic.setup.mailboxes import MailboxSetupMixin
from automailic.setup.onboarding import OnboardingMixin
from automailic.setup.programs import ProgramsMixin
from automailic.setup.rules import RulesMixin
from automailic.setup.skills import SkillsMixin
from automailic.setup.tooling import ToolingMixin
from automailic.setup.workflows import WorkflowsMixin  # workflow bundles


class SetupService(
    BrandingBootstrapMixin,
    MailboxSetupMixin,
    SkillsMixin,
    AdminScopeMixin,
    ChangeSetMixin,
    WorkflowsMixin,  # workflow bundles (program-native change-sets)
    RulesMixin,
    ProgramsMixin,
    ToolingMixin,
    OnboardingMixin,  # the first-rule tutorial and the "setup complete" switch
    DecisionModelMixin,  # decision models: classify steps + policy checks (setup/decision_model.py)
    SetupServiceBase,
):
    """Secure setup and registration of drivers, skills, classifiers, rules and tools."""

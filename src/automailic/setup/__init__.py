"""Setup/config tooling package (split out of the former setup_tools module).

Public surface is preserved: import ``SetupService``, the config models, and
``register_builtin_setup_tools`` from here (or from the back-compat
``automailic.setup_tools`` shim).
"""

from __future__ import annotations

from automailic.setup.models import (
    ApprovalDefaultDraft,
    AutomationChangeSet,
    ChangeSetStatus,
    ExampleCorpus,
    IngestedDocument,
    MailboxConfigurationRequest,
    ManagedToolManifest,
    McpEnvVarSpec,
    McpServerManifest,
    McpTransport,
    PromptOverlayDraft,
    RequirementsArtifact,
    SecureFieldSpec,
    SecureInputRequestRecord,
    SecureInputStatus,
    SecureSecretBundleDraft,
    SetupModel,
    SetupStatus,
    SkillDefinition,
    SkillDraft,
    ToolBindingDraft,
    ToolRegistrationManifest,
    CLASSIFIER_SPEC_PREFIX,
    MAIL_THREAD_CONFIG_TOOLS,
    PRIMARY_MAILBOX_ID,
    SENSITIVE_FIELD_RE,
    SYSTEM_MAILBOX_ID,
)
from automailic.setup.service import SetupService
from automailic.setup.tool_registration import register_builtin_setup_tools

__all__ = [
    "SetupService",
    "register_builtin_setup_tools",
    "ApprovalDefaultDraft",
    "AutomationChangeSet",
    "ChangeSetStatus",
    "ExampleCorpus",
    "IngestedDocument",
    "MailboxConfigurationRequest",
    "ManagedToolManifest",
    "McpEnvVarSpec",
    "McpServerManifest",
    "McpTransport",
    "PromptOverlayDraft",
    "RequirementsArtifact",
    "SecureFieldSpec",
    "SecureInputRequestRecord",
    "SecureInputStatus",
    "SecureSecretBundleDraft",
    "SetupModel",
    "SetupStatus",
    "SkillDefinition",
    "SkillDraft",
    "ToolBindingDraft",
    "ToolRegistrationManifest",
    "CLASSIFIER_SPEC_PREFIX",
    "MAIL_THREAD_CONFIG_TOOLS",
    "PRIMARY_MAILBOX_ID",
    "SENSITIVE_FIELD_RE",
    "SYSTEM_MAILBOX_ID",
]

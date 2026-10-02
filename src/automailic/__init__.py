"""Automailic: self-hosted AI agent for email and chat, with human approval built in."""

from automailic._legacy import alias_legacy_env

__all__ = ["__version__"]

__version__ = "0.1.0"

# Pre-rename installs set AUTOCOMMS_* variables; honour them as AUTOMAILIC_* everywhere.
alias_legacy_env()

"""Built-in email driver implementations."""

from automailic.drivers.imap_smtp import (
    ImapEndpoint,
    ImapSmtpDriver,
    ImapSmtpDriverConfig,
    SmtpEndpoint,
)
from automailic.drivers.gmail import GmailApiDriver, GmailApiDriverConfig
from automailic.drivers.graph import MicrosoftGraphDriver, MicrosoftGraphDriverConfig
from automailic.drivers.local import (
    LocalMailDriver,
    LocalMailDriverConfig,
    LocalMailStore,
    compose_local_message,
    deliver_local_message,
)
from automailic.drivers.manager import (
    MailboxConnectionConfig,
    PersistedMailboxCredentialProvider,
    PersistedMailboxDriverManager,
)

__all__ = [
    "GmailApiDriver",
    "GmailApiDriverConfig",
    "ImapEndpoint",
    "ImapSmtpDriver",
    "ImapSmtpDriverConfig",
    "LocalMailDriver",
    "LocalMailDriverConfig",
    "LocalMailStore",
    "MailboxConnectionConfig",
    "MicrosoftGraphDriver",
    "MicrosoftGraphDriverConfig",
    "PersistedMailboxCredentialProvider",
    "PersistedMailboxDriverManager",
    "SmtpEndpoint",
    "compose_local_message",
    "deliver_local_message",
]
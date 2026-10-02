"""EmailToolService: the composed email tool service (split into concern mixins)."""

from __future__ import annotations

from automailic.email_tools.approval import ApprovalPreviewMixin
from automailic.email_tools.base import EmailToolServiceBase
from automailic.email_tools.compose import ComposeMixin
from automailic.email_tools.contacts_calendar import ContactsCalendarMixin
from automailic.email_tools.drafts import DraftsMixin
from automailic.email_tools.organize import OrganizeMixin
from automailic.email_tools.read import MessageReadMixin


class EmailToolService(
    MessageReadMixin,
    ComposeMixin,
    OrganizeMixin,
    ContactsCalendarMixin,
    DraftsMixin,
    ApprovalPreviewMixin,
    EmailToolServiceBase,
):
    """Built-in email tools (read, compose, organize, drafts, approval previews)."""

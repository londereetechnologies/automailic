"""Conversation manager package (split out of the former conversation_manager module)."""

from __future__ import annotations

from automailic.conversation_manager.models import AttachmentFetcher, ConversationFilters, ConversationIngestionResult, DEFAULT_REMOTE_IMAGE_MAX_BYTES, HTML_TAG_RE, InactivityPolicy, MailSummaryFields, ManagerModel, USER_INITIATED_WAKE_TRIGGERS, WakeTrigger
from automailic.conversation_manager.service import ConversationManager

__all__ = [
    "AttachmentFetcher",
    "ConversationFilters",
    "ConversationIngestionResult",
    "ConversationManager",
    "DEFAULT_REMOTE_IMAGE_MAX_BYTES",
    "HTML_TAG_RE",
    "InactivityPolicy",
    "MailSummaryFields",
    "ManagerModel",
    "USER_INITIATED_WAKE_TRIGGERS",
    "WakeTrigger",
]

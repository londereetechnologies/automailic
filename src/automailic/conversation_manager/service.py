"""ConversationManager: the composed manager (split into concern mixins)."""

from __future__ import annotations

from automailic.conversation_manager.base import ConversationManagerBase
from automailic.conversation_manager.crud import CrudMixin
from automailic.conversation_manager.ingestion import IngestionMixin
from automailic.conversation_manager.lifecycle import LifecycleMixin
from automailic.conversation_manager.events import EventsMixin
from automailic.conversation_manager.wake import WakeMixin
from automailic.conversation_manager.inbox_threading import InboxThreadingMixin
from automailic.conversation_manager.representation import RepresentationMixin
from automailic.conversation_manager.orchestration import OrchestrationMixin


class ConversationManager(
    CrudMixin,
    IngestionMixin,
    LifecycleMixin,
    EventsMixin,
    WakeMixin,
    InboxThreadingMixin,
    RepresentationMixin,
    OrchestrationMixin,
    ConversationManagerBase,
):
    """Owns conversation lifecycle, ingestion, wake dispatch, and orchestration."""

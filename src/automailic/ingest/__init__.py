"""Mail-watch ingestion subsystem (WS-MW).

Component 1 (this package's stable contract) defines how the MailWatchSupervisor
turns provider change-feeds into ``ConversationManager.ingest_message`` calls:

- ``WatchState`` / ``WatchStateStore`` — durable, per-mailbox resume cursor and
  push-subscription handle, persisted via the config table so a restarted
  process resumes exactly where it left off.
- ``poll_for_changes`` — the driver-agnostic poll shim the supervisor calls;
  prefers a driver's cursor-explicit ``poll_changes`` and falls back to the
  legacy ``poll`` for drivers that haven't implemented it yet.
"""

from automailic.ingest.contract import (
    WatchState,
    WatchStateStore,
    poll_for_changes,
    watch_mode_for,
)
from automailic.ingest.supervisor import MailWatchSupervisor

__all__ = [
    "MailWatchSupervisor",
    "WatchState",
    "WatchStateStore",
    "poll_for_changes",
    "watch_mode_for",
]

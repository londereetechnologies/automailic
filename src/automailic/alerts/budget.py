"""The attention budget (Domain 13, T13.6).

Two layers keep the alert stream meaningful at hundreds of tasks/minute:

1. **Dedup** (in ``AlertStore``): re-firing the same ``dedup_key`` folds into one alert with a
   count ("12×"). That handles a flood aimed at the *same* target.
2. **Token bucket** (here): a flood of *distinct* alerts from one misfiring rule — same rule,
   many conversations, so many different dedup keys — is capped per sliding window. The overflow
   is **summarized, not dropped**: once a key is over budget, further alerts collapse into a
   single "rule X throttled — N suppressed" summary (see ``AlertStore``).

The principle from the design: a misfiring rule must never be able to train the operator to
ignore the channel (US-BUDGET-03).
"""

from __future__ import annotations

from collections import deque
from datetime import datetime, timedelta
from typing import Callable

from automailic.events import utc_now


class AttentionBudget:
    def __init__(
        self,
        *,
        limit: int = 30,
        window_seconds: int = 60,
        now: Callable[[], datetime] = utc_now,
    ) -> None:
        self._limit = limit
        self._window = timedelta(seconds=window_seconds)
        self._events: dict[str, deque[datetime]] = {}
        self._suppressed: dict[str, int] = {}
        self._now = now

    def _prune(self, key: str, moment: datetime) -> deque[datetime]:
        dq = self._events.setdefault(key, deque())
        cutoff = moment - self._window
        while dq and dq[0] < cutoff:
            dq.popleft()
        return dq

    def check(self, key: str) -> bool:
        """Record an occurrence for *key* and return whether it is within budget. The first
        ``limit`` occurrences in a window return True (allowed); subsequent ones return False
        (over budget → the caller should summarize rather than raise)."""
        moment = self._now()
        dq = self._prune(key, moment)
        dq.append(moment)
        if len(dq) <= self._limit:
            return True
        self._suppressed[key] = self._suppressed.get(key, 0) + 1
        return False

    def suppressed(self, key: str) -> int:
        """How many occurrences for *key* have been suppressed (over budget) so far."""
        return self._suppressed.get(key, 0)

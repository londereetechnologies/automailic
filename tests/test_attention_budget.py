from __future__ import annotations

from datetime import datetime, timedelta, timezone

from automailic.alerts import AttentionBudget


def test_budget_allows_up_to_limit_then_throttles() -> None:
    b = AttentionBudget(limit=3, window_seconds=60)
    assert [b.check("k") for _ in range(5)] == [True, True, True, False, False]
    assert b.suppressed("k") == 2
    # Distinct keys have independent budgets.
    assert b.check("other") is True
    assert b.suppressed("other") == 0


def test_budget_window_prunes_old_events() -> None:
    clock = [datetime(2026, 1, 1, tzinfo=timezone.utc)]
    b = AttentionBudget(limit=2, window_seconds=60, now=lambda: clock[0])
    assert b.check("k") is True
    assert b.check("k") is True
    assert b.check("k") is False  # 3rd within the window is over budget
    clock[0] = clock[0] + timedelta(seconds=61)  # the window rolls past the old events
    assert b.check("k") is True  # budget is free again

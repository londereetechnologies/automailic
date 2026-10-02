from __future__ import annotations

import asyncio

from automailic.alert_tools import raise_alert
from automailic.alerts import AlertSeverity, reset_alert_store
from automailic.persistence import SQLitePersistenceDriver, ensure_async_persistence
from automailic.tool_framework import ToolExecutionContext


def _ctx(tmp_path, conversation_id="c1"):
    ap = ensure_async_persistence(SQLitePersistenceDriver(tmp_path / "a.db"))
    return ToolExecutionContext(
        conversation_id=conversation_id,
        run_id="r1",
        tenant_id="t",
        tool_name="raise_alert",
        persistence=ap,
    )


def test_raise_alert_escalates_conversation(tmp_path) -> None:
    store = reset_alert_store()
    ctx = _ctx(tmp_path)
    res = asyncio.run(
        raise_alert({"severity": "critical", "reason": "angry VIP threatening to churn"}, ctx)
    )
    assert res["raised"] is True
    alerts = store.list("t")
    assert len(alerts) == 1
    alert = alerts[0]
    assert alert.category == "agent"
    assert alert.severity is AlertSeverity.CRITICAL
    assert alert.source.conversation_id == "c1"
    assert "angry VIP" in alert.reason


def test_raise_alert_defaults_to_warning_and_titles_from_reason(tmp_path) -> None:
    store = reset_alert_store()
    asyncio.run(raise_alert({"reason": "please take a look"}, _ctx(tmp_path)))
    alert = store.list("t")[0]
    assert alert.severity is AlertSeverity.WARNING
    assert alert.title == "please take a look"


def test_raise_alert_dedups_per_conversation(tmp_path) -> None:
    store = reset_alert_store()
    ctx = _ctx(tmp_path)
    asyncio.run(raise_alert({"reason": "first"}, ctx))
    asyncio.run(raise_alert({"severity": "critical", "reason": "now urgent"}, ctx))
    alerts = store.list("t")
    assert len(alerts) == 1  # one escalation per conversation
    assert alerts[0].count == 2
    assert alerts[0].severity is AlertSeverity.CRITICAL  # re-raise lifts to the max

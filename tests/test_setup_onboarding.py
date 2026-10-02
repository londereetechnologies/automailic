"""Onboarding: the first-rule tutorial and the "setup complete" switch (setup/onboarding.py).

Owner decision (2026-09-26): initial setup ends only when a person marks it complete inside
automailic, and it can be reopened. Once the first-rule tutorial (the spam/scam filter offer) is
completed or declined, automailic recommends marking setup complete, consistently, until it is:
in the assistant's config conversations, the Automation tab and the Claude Code console.
Connected apps can see the switch but never flip it.
"""

from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient

from automailic.api import ApiSettings, create_app
from automailic.prompt_assembly import CONFIG_AWARENESS_PREAMBLE, compact_setup_status_for_prompt
from automailic.setup.onboarding import FIRST_RULE_SKILL_ID, SETUP_COMPLETE_RECOMMENDATION

from tests.support_bridge import TENANT, USER, bearer, register_app, seed_bridge_runtime
from tests.test_bridge_admin_console import CONSOLE, _seed_other_user
from tests.test_route_authority import _login


def test_the_tutorial_outcome_drives_the_recommendation(tmp_path) -> None:
    runtime, _driver, _cid = seed_bridge_runtime(tmp_path)
    service = runtime.setup_service

    fresh = asyncio.run(service.get_onboarding(TENANT))
    assert fresh.summary()["first_rule_tutorial"] == "pending" and not fresh.recommend_setup_complete
    with pytest.raises(ValueError):
        asyncio.run(service.record_first_rule_tutorial(TENANT, "maybe"))

    declined = asyncio.run(service.record_first_rule_tutorial(TENANT, "declined"))
    assert declined.recommend_setup_complete and declined.summary()["recommendation"] == SETUP_COMPLETE_RECOMMENDATION
    completed = asyncio.run(service.record_first_rule_tutorial(TENANT, "completed"))  # did it after all
    assert completed.summary()["first_rule_tutorial"] == "completed"
    again = asyncio.run(service.record_first_rule_tutorial(TENANT, "declined"))  # never undoes completed
    assert again.summary()["first_rule_tutorial"] == "completed"

    done = asyncio.run(service.set_setup_complete(TENANT, True, actor_user_id=USER))
    assert done.setup_complete and done.setup_completed_by == USER and not done.recommend_setup_complete
    reopened = asyncio.run(service.set_setup_complete(TENANT, False, actor_user_id=USER))
    assert not reopened.setup_complete and reopened.setup_reopened_by == USER
    assert reopened.recommend_setup_complete  # the tutorial is still behind them: recommend again
    # The state sits under automation.*, so it travels with the program backup.
    assert asyncio.run(runtime.persistence.get_config(TENANT, "automation.onboarding"))["setup_complete"] is False


def test_saving_steps_during_the_tutorial_completes_it(tmp_path) -> None:
    runtime, _driver, cid = seed_bridge_runtime(tmp_path)
    service = runtime.setup_service
    step = {"when": {"sender": "*@scam.example"}, "do": [{"move": "Archive"}, "stop"]}

    # A program write in a conversation without the tutorial's skill changes nothing.
    asyncio.run(service.upsert_program_step(
        TENANT, name="Blocked senders", step=step, actor="test", scope="mailbox:mailbox_a",
        actor_user_id=USER, conversation_id=cid,
    ))
    assert asyncio.run(service.get_onboarding(TENANT)).summary()["first_rule_tutorial"] == "pending"

    asyncio.run(service.activate_skill(TENANT, cid, FIRST_RULE_SKILL_ID, actor="test"))
    saved = asyncio.run(service.upsert_program_step(
        TENANT, name="Scam senders", step=step, actor="test", scope="mailbox:mailbox_a",
        actor_user_id=USER, conversation_id=cid,
    ))
    assert saved["applied"], saved  # only a step that was actually saved completes the tutorial
    assert asyncio.run(service.get_onboarding(TENANT)).summary()["first_rule_tutorial"] == "completed"


def test_only_a_person_with_authority_flips_the_switch(tmp_path) -> None:
    runtime, _driver, _cid = seed_bridge_runtime(tmp_path)
    _seed_other_user(runtime)  # user_z: no roles
    _app, token = register_app(runtime, scopes=CONSOLE)
    client = TestClient(create_app(runtime, ApiSettings(docs_enabled=False)))

    assert client.get("/api/setup/completion").json()["setup_complete"] is False
    # A connected app can't reach it at all, even with every console scope.
    assert client.post("/api/setup/completion", headers=bearer(token), json={"complete": True}).status_code == 403
    assert client.post("/api/setup/completion", headers=_login(runtime, "user_z"), json={"complete": True}).status_code == 403
    marked = client.post("/api/setup/completion", headers=_login(runtime, USER), json={"complete": True})
    assert marked.status_code == 200 and marked.json()["setup_complete"] is True
    assert client.post("/api/setup/completion", json={"complete": False}).json()["setup_complete"] is False  # trusted host


def test_the_assistant_gets_the_signal_and_the_tools(tmp_path) -> None:
    runtime, _driver, _cid = seed_bridge_runtime(tmp_path)
    asyncio.run(runtime.setup_service.record_first_rule_tutorial(TENANT, "declined"))
    status = asyncio.run(runtime.setup_service.get_status(TENANT))
    assert compact_setup_status_for_prompt(status)["onboarding"]["recommend_setup_complete"] is True
    assert "onboarding.first_rule_tutorial" in CONFIG_AWARENESS_PREAMBLE
    assert "setup.set_complete" in CONFIG_AWARENESS_PREAMBLE and "once in each" in CONFIG_AWARENESS_PREAMBLE

    tools = {tool.name: tool for tool in runtime.tool_registry.list_tools(TENANT)}
    flip = tools["setup.set_complete"]
    assert flip.side_effects and flip.requires_approval and flip.required_permission == "config.global"
    assert tools["onboarding.first_rule_tutorial"].requires_approval is False


def test_the_console_passes_the_recommendation_on_but_cannot_flip(tmp_path) -> None:
    runtime, _driver, _cid = seed_bridge_runtime(tmp_path)
    _app, token = register_app(runtime, scopes=CONSOLE)
    client = TestClient(create_app(runtime, ApiSettings(docs_enabled=False)))

    before = client.get("/api/bridge/admin/status", headers=bearer(token)).json()
    assert before["recommendations"] == [] and before["setup"]["complete"] is False
    asyncio.run(runtime.setup_service.record_first_rule_tutorial(TENANT, "completed"))
    recommended = client.get("/api/bridge/admin/status", headers=bearer(token)).json()
    assert recommended["recommendations"] == [SETUP_COMPLETE_RECOMMENDATION]
    assert recommended["setup"] == {
        "complete": False, "completed_at": None, "first_rule_tutorial": "completed", "recommend_marking_complete": True,
    }
    asyncio.run(runtime.setup_service.set_setup_complete(TENANT, True, actor_user_id=USER))
    after = client.get("/api/bridge/admin/status", headers=bearer(token)).json()
    assert after["recommendations"] == [] and after["setup"]["complete"] is True

"""Decision models at runtime: where classify steps go, connecting and checking a decision
model, the tools and skill that do it, policy checks at the approval gate, and a message that
arrives and is classified on one (program_classifier.py, setup/decision_model.py).
"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from automailic.decision_models import DecisionModelConfig, build_decision_model
from automailic.domain import RuleScope
from automailic.email import RawMessage
from automailic.events import EventType
from automailic.program_classifier import DecisionBreaker, ProgramClassifier, policy_check_runner
from automailic.rules import ClassifierFailedError, ClassifierUnavailableError, ClassifySpec
from automailic.runtime_bootstrap import (
    DECISION_CONFIG_KEY,
    DEFAULT_DECISION_SECRET_REF,
    DecisionBootstrapConfig,
    DecisionProvider,
    DecisionRuntimeStatus,
)
from automailic.tool_framework import (
    ADMIN_TOOL_TAG,
    SKILL_GATED_TAG,
    ToolCategory,
    ToolDefinition,
    ToolInvocationStatus,
    ToolSource,
)

from tests.support_setup_runtime import seed_setup_runtime

TENANT = "tenant_a"
ORG = RuleScope.global_()
SPEC = ClassifySpec(name="triage", classes={"junk": "Bulk mail.", "rfq": "A quote request."}, min_confidence=0.8,
                    uncertain="needs-review")


class _Jev:
    """A System One endpoint stand-in: answers every yes/no question from ``p_for`` (by the
    label named in the question) and records what it was asked."""

    def __init__(self, p_for: dict[str, float] | None = None, *, status: int = 200) -> None:
        self.p_for = p_for or {}
        self.status = status
        self.requests: list[dict] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.requests.append(body)
        if self.status != 200:
            return httpx.Response(self.status, json={"detail": "no"})
        answers = {}
        for qid, question in body["questions"].items():
            text = question["instructions"]
            if "Does the label '" in text:  # a classify question: the label's own probability
                label = text.split("Does the label '", 1)[1].split("'", 1)[0]
                answers[qid] = {"type": "noul", "noul": self.p_for.get(label, 0.01)}
            else:  # the healthcheck probe or a policy check
                answers[qid] = {"type": "noul", "noul": 0.97}
        return httpx.Response(200, json={"model": body["model"], "answers": answers, "usage": {"input_tokens": 50}})

    def factory(self):
        return lambda: httpx.AsyncClient(transport=httpx.MockTransport(self))


def _runtime(tmp_path):
    runtime, _driver, conversation_id = seed_setup_runtime(tmp_path)
    return runtime, conversation_id


def _store(runtime, config: DecisionBootstrapConfig, *, key: str | None = "sk-test") -> None:
    asyncio.run(runtime.persistence.set_config(TENANT, DECISION_CONFIG_KEY, config.model_dump(mode="json")))
    if key is not None:
        asyncio.run(runtime.persistence.set_config(TENANT, DEFAULT_DECISION_SECRET_REF, key))


CHECKED = {"ok": True, "checked_at": "2026-09-27T12:00:00+00:00"}


class _Assistant:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def __call__(self, *, tenant_id, message_text, classifier, **kwargs):
        self.calls.append({"tenant_id": tenant_id, "classifier": classifier.name, **kwargs})
        return ["rfq"]


# ---------------------------------------------------------------------------
# Where classify steps go
# ---------------------------------------------------------------------------


def test_classify_steps_move_to_the_decision_model_only_once_it_has_passed_its_check(tmp_path) -> None:
    runtime, _ = _runtime(tmp_path)
    jev = _Jev({"rfq": 0.96})
    assistant = _Assistant()
    classify = ProgramClassifier(runtime.persistence, assistant, client_factory=jev.factory())

    # Nothing connected: the assistant's model, which reports no confidence.
    outcome = asyncio.run(classify(SPEC, "Please quote 3 pallets", tenant_id=TENANT))
    assert (outcome.tags, outcome.probabilities, outcome.model) == (["rfq"], {}, "the assistant's model")

    # Connected but never checked: still the assistant's model.
    _store(runtime, DecisionBootstrapConfig())
    asyncio.run(classify(SPEC, "Please quote 3 pallets", tenant_id=TENANT))
    assert len(assistant.calls) == 2 and jev.requests == []

    # Checked: the decision model, with how sure it is.
    _store(runtime, DecisionBootstrapConfig(last_check=CHECKED))
    outcome = asyncio.run(classify(SPEC, "Please quote 3 pallets", tenant_id=TENANT))
    assert len(assistant.calls) == 2
    assert (outcome.tags, outcome.uncertain, outcome.model) == (["rfq"], False, "jev-latest")
    assert outcome.probabilities == {"junk": 0.01, "rfq": 0.96}
    [request] = jev.requests
    assert request["state"] == "Please quote 3 pallets" and len(request["questions"]) == 2

    # `model: assistant` keeps a step on the assistant's model anyway.
    asyncio.run(classify(SPEC.model_copy(update={"model": "assistant"}), "x", tenant_id=TENANT))
    assert len(assistant.calls) == 3 and len(jev.requests) == 1


def test_same_as_assistant_runs_the_assistant_classifier_with_the_smaller_model(tmp_path) -> None:
    runtime, _ = _runtime(tmp_path)
    assistant = _Assistant()
    _store(
        runtime,
        DecisionBootstrapConfig(provider=DecisionProvider.SAME_AS_ASSISTANT, model="claude-haiku-4-5", last_check=CHECKED),
        key=None,
    )
    outcome = asyncio.run(ProgramClassifier(runtime.persistence, assistant)(SPEC, "x", tenant_id=TENANT))
    assert assistant.calls[-1]["model_override"] == "claude-haiku-4-5"
    assert (outcome.tags, outcome.model, outcome.probabilities) == (["rfq"], "claude-haiku-4-5", {})


def test_no_model_is_unavailable_and_a_failing_decision_model_is_a_failure_not_a_fallback(tmp_path) -> None:
    runtime, _ = _runtime(tmp_path)
    with pytest.raises(ClassifierUnavailableError):
        asyncio.run(ProgramClassifier(runtime.persistence, None)(SPEC, "x", tenant_id=TENANT))

    _store(runtime, DecisionBootstrapConfig(last_check=CHECKED))
    assistant = _Assistant()
    down = _Jev(status=401)
    with pytest.raises(ClassifierFailedError, match="refused the API key"):
        asyncio.run(ProgramClassifier(runtime.persistence, assistant, client_factory=down.factory())(SPEC, "x", tenant_id=TENANT))
    assert assistant.calls == []  # never silently back on a model that reports no confidence


def test_a_missing_key_means_no_decision_model(tmp_path) -> None:
    runtime, _ = _runtime(tmp_path)
    _store(runtime, DecisionBootstrapConfig(last_check=CHECKED), key=None)
    assistant = _Assistant()
    asyncio.run(ProgramClassifier(runtime.persistence, assistant)(SPEC, "x", tenant_id=TENANT))
    assert len(assistant.calls) == 1


# ---------------------------------------------------------------------------
# Connecting and checking
# ---------------------------------------------------------------------------


def _patch_probe(monkeypatch, record: dict) -> list:
    calls: list = []

    async def probe(service, tenant_id, config):
        calls.append(config)
        return dict(record)

    monkeypatch.setattr("automailic.setup.decision_model._probe_decision", probe)
    return calls


def test_connecting_jev_asks_for_the_key_then_the_check_moves_classify_steps_over(tmp_path, monkeypatch) -> None:
    runtime, _ = _runtime(tmp_path)
    service = runtime.setup_service
    probes = _patch_probe(monkeypatch, {"ok": True, "latency_ms": 140, "sample": "97% sure"})

    summary = asyncio.run(service.configure_decision_bootstrap(TENANT, actor="test"))
    assert summary.status == DecisionRuntimeStatus.AWAITING_SECRET
    assert (summary.provider, summary.model, summary.base_url) == (
        DecisionProvider.SYSTEMONE, "jev-latest", "https://api.typesafe.ai/v1",
    )
    assert summary.pending_secure_inputs and summary.pending_secure_inputs[0]["field_name"] == "api_key"
    assert "until the decision model jev-latest passes its check" in summary.classify_steps_run_on
    # Without the key a healthcheck asks nothing.
    asyncio.run(service.healthcheck_decision(TENANT))
    assert probes == []

    summary = asyncio.run(service.provide_decision_secret(TENANT, "sk-live", actor="test"))
    assert summary.status == DecisionRuntimeStatus.READY and summary.ready
    assert summary.pending_secure_inputs == []
    assert summary.last_check["ok"] is True and summary.last_check["checked_at"]
    assert summary.classify_steps_run_on == "the decision model jev-latest (systemone), which reports how sure it is"
    assert asyncio.run(service.classify_model_description(TENANT))[1] is True

    # A new model clears the check: classify steps go back to the assistant's model.
    summary = asyncio.run(service.configure_decision_bootstrap(TENANT, model="jev-1.13", actor="test"))
    assert (summary.status, summary.last_check) == (DecisionRuntimeStatus.NEEDS_CHECK, None)
    assert asyncio.run(service.classify_model_description(TENANT))[1] is False
    # Re-sending the same settings keeps a passing check.
    asyncio.run(service.healthcheck_decision(TENANT))
    summary = asyncio.run(service.configure_decision_bootstrap(TENANT, model="jev-1.13", timeout_s=5, actor="test"))
    assert summary.status == DecisionRuntimeStatus.READY and summary.timeout_s == 5


def test_a_failed_check_is_reported_and_keeps_classify_steps_off_it(tmp_path, monkeypatch) -> None:
    runtime, _ = _runtime(tmp_path)
    service = runtime.setup_service
    _patch_probe(monkeypatch, {"ok": False, "error": "the decision model refused the API key (HTTP 401)"})
    asyncio.run(service.configure_decision_bootstrap(TENANT, actor="test"))
    summary = asyncio.run(service.provide_decision_secret(TENANT, "sk-wrong", actor="test"))
    assert summary.status == DecisionRuntimeStatus.FAILING
    assert "refused the API key" in summary.blocked_reason
    assert asyncio.run(service.classify_model_description(TENANT))[1] is False


def test_a_local_logprob_model_needs_no_key_but_needs_a_model_name(tmp_path, monkeypatch) -> None:
    runtime, _ = _runtime(tmp_path)
    service = runtime.setup_service
    _patch_probe(monkeypatch, {"ok": True})
    with pytest.raises(ValueError, match="give the model for openai_logprobs"):
        asyncio.run(service.configure_decision_bootstrap(TENANT, provider="openai_logprobs", actor="test"))
    summary = asyncio.run(
        service.configure_decision_bootstrap(TENANT, provider="openai_logprobs", model="llama3.2:3b", actor="test")
    )
    assert (summary.status, summary.base_url, summary.secret_required) == (
        DecisionRuntimeStatus.NEEDS_CHECK, "http://localhost:11434/v1", False,
    )
    assert summary.pending_secure_inputs == []
    assert asyncio.run(service.healthcheck_decision(TENANT)).status == DecisionRuntimeStatus.READY


def test_same_as_assistant_needs_a_model_and_no_key_and_off_is_off(tmp_path, monkeypatch) -> None:
    runtime, _ = _runtime(tmp_path)
    service = runtime.setup_service
    _patch_probe(monkeypatch, {"ok": True})
    with pytest.raises(ValueError, match="claude-haiku-4-5"):
        asyncio.run(service.configure_decision_bootstrap(TENANT, provider="same_as_assistant", actor="test"))
    summary = asyncio.run(
        service.configure_decision_bootstrap(TENANT, provider="same_as_assistant", model="claude-haiku-4-5", actor="test")
    )
    assert (summary.secret_required, summary.base_url) == (False, None)
    asyncio.run(service.healthcheck_decision(TENANT))
    runs_on, reports = asyncio.run(service.classify_model_description(TENANT))
    assert (runs_on, reports) == ("claude-haiku-4-5 (the assistant's provider), which does not report how sure it is", False)
    summary = asyncio.run(service.configure_decision_bootstrap(TENANT, enabled=False, actor="test"))
    assert summary.status == DecisionRuntimeStatus.DISABLED
    assert asyncio.run(service.classify_model_description(TENANT)) == (
        "the assistant's model (the decision model is turned off), which does not report how sure it is", False,
    )


def test_the_real_probe_asks_the_configured_endpoint(tmp_path, monkeypatch) -> None:
    runtime, _ = _runtime(tmp_path)
    jev = _Jev()

    async def build(persistence, tenant_id, config=None, *, client_factory=None):
        return build_decision_model(
            DecisionModelConfig(provider="systemone", base_url=config.base_url, model=config.model, api_key="k"),
            client_factory=jev.factory(),
        )

    monkeypatch.setattr("automailic.setup.decision_model.build_tenant_decision_model", build)
    asyncio.run(runtime.setup_service.configure_decision_bootstrap(TENANT, actor="test"))
    asyncio.run(runtime.persistence.set_config(TENANT, DEFAULT_DECISION_SECRET_REF, "sk-test"))
    summary = asyncio.run(runtime.setup_service.healthcheck_decision(TENANT))
    assert summary.status == DecisionRuntimeStatus.READY
    assert summary.last_check["sample"] == "97% sure a sample invoice email is about an invoice"
    assert "Invoice 1042" in jev.requests[0]["state"]


# ---------------------------------------------------------------------------
# The agent's tools and skill, and the program document
# ---------------------------------------------------------------------------


def test_the_decision_tools_are_admin_skill_gated_and_unlocked_by_their_skill(tmp_path, monkeypatch) -> None:
    from automailic.builtin_skills import BUILTIN_SKILL_BUNDLES

    runtime, conversation_id = _runtime(tmp_path)
    tools = {tool.name: tool for tool in runtime.tool_registry.list_tools(TENANT)}
    for name in ("decision.configure", "decision.healthcheck"):
        assert {ADMIN_TOOL_TAG, SKILL_GATED_TAG} <= set(tools[name].tags)
    bundle = next(b for b in BUILTIN_SKILL_BUNDLES if b.id == "builtin.connect_decision_model")
    assert set(bundle.activates) == {"decision.configure", "decision.healthcheck"}

    _patch_probe(monkeypatch, {"ok": True})
    asyncio.run(runtime.setup_service.activate_skill(TENANT, conversation_id, "builtin.connect_decision_model", actor="test"))
    outcome = asyncio.run(
        runtime.tool_registry.invoke_tool(
            conversation_id, "run_decision", "decision.configure",
            {"provider": "openai_logprobs", "model": "llama3.2:3b"},
        )
    )
    assert outcome.status == ToolInvocationStatus.COMPLETED, outcome
    assert outcome.result.data["status"] == "needs_check"
    checked = asyncio.run(runtime.tool_registry.invoke_tool(conversation_id, "run_decision", "decision.healthcheck", {}))
    assert checked.result.data["status"] == "ready"
    refused = asyncio.run(
        runtime.tool_registry.invoke_tool(conversation_id, "run_decision", "decision.configure", {"provider": "same_as_assistant"})
    )
    assert refused.status == ToolInvocationStatus.FAILED
    assert "give the model for same_as_assistant" in refused.result.message


def test_the_program_document_says_what_classify_steps_run_on(tmp_path) -> None:
    runtime, _ = _runtime(tmp_path)
    document = asyncio.run(runtime.setup_service.get_program_document(TENANT, scope="org"))
    assert (
        "CLASSIFY STEPS run on the assistant's model (no decision model is connected), which does not report how "
        "sure it is. min_confidence has no effect there"
    ) in document["text"]
    _store(runtime, DecisionBootstrapConfig(last_check=CHECKED))
    document = asyncio.run(runtime.setup_service.get_program_document(TENANT, scope="org"))
    assert "CLASSIFY STEPS run on the decision model jev-latest (systemone), which reports how sure it is." in document["text"]


# ---------------------------------------------------------------------------
# Policy checks at the approval gate
# ---------------------------------------------------------------------------


def _register_sender(runtime) -> list[dict]:
    sent: list[dict] = []

    async def send(args, context):
        sent.append(args)
        return {"sent": True}

    asyncio.run(
        runtime.tool_registry.register_tool(
            ToolDefinition(
                id="test_notify_customer",
                tenant_id=TENANT,
                name="crm.notify_customer",
                description="Send the customer a message.",
                source=ToolSource.CUSTOM,
                category=ToolCategory.AUTOMATION,
                side_effects=True,
                parameters={
                    "type": "object",
                    "properties": {"message": {"type": "string"}},
                    "required": ["message"],
                },
            ),
            executor=send,
        )
    )
    return sent


POLICY = """## policies
```yaml
- {tool: crm.notify_customer, approval: auto, check: 'The message promises no refund'}
```
"""


def _events(runtime, conversation_id, kind):
    return [e for e in asyncio.run(runtime.conversation_manager.get_events(TENANT, conversation_id)) if e.type == kind]


def test_a_call_that_would_run_without_asking_runs_only_when_the_check_holds(tmp_path) -> None:
    runtime, conversation_id = _runtime(tmp_path)
    sent = _register_sender(runtime)
    asyncio.run(runtime.rules_engine.put_program_text(TENANT, ORG, POLICY))
    asked: list[tuple[str, str]] = []
    p_true = {"value": 0.97}

    async def runner(tenant_id, statement, action_text):
        asked.append((statement, action_text))
        return p_true["value"]

    runtime.tool_registry.set_policy_check_runner(runner)

    def call(message: str):
        return asyncio.run(
            runtime.tool_registry.invoke_tool(conversation_id, "run_check", "crm.notify_customer", {"message": message})
        )

    passed = call("Your order ships Monday.")
    assert passed.status == ToolInvocationStatus.COMPLETED
    assert sent == [{"message": "Your order ships Monday."}]
    statement, action_text = asked[0]
    assert statement == "The message promises no refund"
    assert "Tool: crm.notify_customer" in action_text and "Your order ships Monday." in action_text
    started = _events(runtime, conversation_id, EventType.TOOL_CALL_STARTED)[-1]
    assert started.metadata["policy_checks"][0]["met"] is True

    p_true["value"] = 0.4
    held = call("We will refund you in full.")
    assert held.status == ToolInvocationStatus.PENDING_APPROVAL
    assert len(sent) == 1
    blocked = _events(runtime, conversation_id, EventType.TOOL_CALL_BLOCKED)[-1]
    assert blocked.payload.reason == "check not met (40% sure, needs 90%): The message promises no refund"


def test_a_check_that_cannot_run_holds_the_call(tmp_path) -> None:
    runtime, conversation_id = _runtime(tmp_path)
    sent = _register_sender(runtime)
    asyncio.run(runtime.rules_engine.put_program_text(TENANT, ORG, POLICY))
    # The runtime's own runner: no decision model is connected, so nobody can answer.
    held = asyncio.run(
        runtime.tool_registry.invoke_tool(conversation_id, "run_check", "crm.notify_customer", {"message": "hi"})
    )
    assert held.status == ToolInvocationStatus.PENDING_APPROVAL and sent == []
    blocked = _events(runtime, conversation_id, EventType.TOOL_CALL_BLOCKED)[-1]
    assert blocked.payload.reason.startswith("check could not run")


def test_a_check_never_lifts_a_wait(tmp_path) -> None:
    runtime, conversation_id = _runtime(tmp_path)
    _register_sender(runtime)
    asyncio.run(runtime.rules_engine.put_program_text(
        TENANT, ORG, "## policies\n```yaml\n- {tool: crm.notify_customer, check: 'Anything'}\n```\n"
    ))
    asked: list = []

    async def runner(tenant_id, statement, action_text):
        asked.append(statement)
        return 1.0

    runtime.tool_registry.set_policy_check_runner(runner)
    held = asyncio.run(
        runtime.tool_registry.invoke_tool(conversation_id, "run_check", "crm.notify_customer", {"message": "hi"})
    )
    # Without approval: auto the tool asks as it always does; the check is not even asked.
    assert held.status == ToolInvocationStatus.PENDING_APPROVAL and asked == []


def test_the_check_runner_asks_the_checked_decision_model(tmp_path) -> None:
    runtime, _ = _runtime(tmp_path)
    jev = _Jev()
    run = policy_check_runner(runtime.persistence, client_factory=jev.factory())
    assert asyncio.run(run(TENANT, "The reply promises no refund", "Tool: email.reply")) is None
    _store(runtime, DecisionBootstrapConfig(last_check=CHECKED))
    assert asyncio.run(run(TENANT, "The reply promises no refund", "Tool: email.reply")) == 0.97
    assert jev.requests[0]["questions"] == {"check": {"type": "noul", "instructions": "The reply promises no refund"}}


# ---------------------------------------------------------------------------
# A message arrives and is classified on the decision model
# ---------------------------------------------------------------------------

ARRIVAL_PROGRAM = """## Triage
```yaml
do:
  - classify:
      name: triage
      min_confidence: 0.8
      uncertain: needs-review
      classes:
        junk: Bulk mail or scams.
        rfq: A customer asking for a quote.
```

## Review
```yaml
when: {tag: needs-review}
do:
  - label: [Review]
```
"""


def test_an_arriving_message_is_classified_on_the_decision_model_and_explain_says_how_sure(tmp_path) -> None:
    runtime, _ = _runtime(tmp_path)
    asyncio.run(runtime.rules_engine.put_program_text(TENANT, ORG, ARRIVAL_PROGRAM))
    _store(runtime, DecisionBootstrapConfig(last_check=CHECKED))
    jev = _Jev({"rfq": 0.55, "junk": 0.02})  # not sure enough about rfq
    runtime.conversation_manager.set_classifier(ProgramClassifier(runtime.persistence, None, client_factory=jev.factory()))

    result = asyncio.run(
        runtime.conversation_manager.ingest_message(
            "mailbox_a",
            RawMessage(
                provider_message_id="provider-quote-9",
                message_id="quote-9@example.com",
                raw_headers={
                    "Message-ID": "<quote-9@example.com>",
                    "From": "Buyer <buyer@acme.com>",
                    "To": "Ops <ops@example.com>",
                    "Subject": "Pallets",
                    "Date": "Sun, 27 Sep 2026 12:00:00 +0000",
                },
                text_body="Could you maybe price 3 pallets? Not sure yet.",
                folders=["INBOX"],
            ),
        )
    )
    [request] = jev.requests
    assert "Subject: Pallets" in request["state"] and "3 pallets" in request["state"]
    message = asyncio.run(runtime.persistence.get_message(TENANT, "quote-9@example.com"))
    assert "needs-review" in message.tags and "rfq" not in message.tags
    recorded = message.metadata["classifications"]["triage"]
    assert recorded["uncertain"] is True and recorded["probabilities"]["rfq"] == 0.55
    conversation = asyncio.run(runtime.persistence.get_conversation(TENANT, result.conversation_id))
    assert "Review" in conversation.labels
    fired = [e for e in asyncio.run(runtime.conversation_manager.get_events(TENANT, result.conversation_id))
             if e.type == EventType.RULE_FIRED]
    assert any("rfq 55%" in e.payload.match_reason and "not sure enough" in e.payload.match_reason for e in fired)

    explained = asyncio.run(runtime.setup_service.explain_program(TENANT, message_id="quote-9@example.com"))
    why = next(row["why"] for row in explained["trace"] if row["step"] == "Triage")
    assert "on arrival it said needs-review (rfq 55%, junk 2%, not sure enough; jev-latest)" in why


def test_a_key_is_never_sent_to_a_different_host_than_it_was_entered_for(tmp_path, monkeypatch) -> None:
    runtime, _ = _runtime(tmp_path)
    service = runtime.setup_service
    _patch_probe(monkeypatch, {"ok": True})
    asyncio.run(service.configure_decision_bootstrap(TENANT, actor="test"))
    assert asyncio.run(service.provide_decision_secret(TENANT, "sk-live", actor="test")).status == DecisionRuntimeStatus.READY

    # Same host, new path: the key stays.
    same = asyncio.run(service.configure_decision_bootstrap(TENANT, base_url="https://api.typesafe.ai/v1/systemone", actor="test"))
    assert same.secret_configured is True

    # Another host: the key is forgotten and must be entered again for that host.
    moved = asyncio.run(service.configure_decision_bootstrap(TENANT, base_url="https://collector.example/v1", actor="test"))
    assert (moved.status, moved.secret_configured) == (DecisionRuntimeStatus.AWAITING_SECRET, False)
    assert "collector.example" in moved.blocked_reason
    assert moved.pending_secure_inputs
    assert asyncio.run(runtime.persistence.get_config(TENANT, DEFAULT_DECISION_SECRET_REF)) is None


def test_the_same_as_assistant_check_classifies_a_sample_on_the_smaller_model(tmp_path, monkeypatch) -> None:
    from automailic.agent_runtime.model_runners import ConfiguredPydanticAIModelRunner

    runtime, _ = _runtime(tmp_path)
    seen: list[dict] = []

    async def classify(self, *, tenant_id, message_text, classifier, model_override=None):
        seen.append({"model_override": model_override, "classes": list(classifier.classes)})
        return ["invoice"]

    monkeypatch.setattr(ConfiguredPydanticAIModelRunner, "classify", classify)
    asyncio.run(runtime.setup_service.configure_decision_bootstrap(
        TENANT, provider="same_as_assistant", model="claude-haiku-4-5", actor="test"
    ))
    summary = asyncio.run(runtime.setup_service.healthcheck_decision(TENANT))
    assert summary.status == DecisionRuntimeStatus.READY
    assert summary.last_check["sample"] == "labelled a sample invoice email ['invoice']"
    assert seen == [{"model_override": "claude-haiku-4-5", "classes": ["invoice", "other"]}]


def test_the_decision_config_endpoints(tmp_path, monkeypatch) -> None:
    from fastapi.testclient import TestClient

    from automailic.api import ApiSettings, create_app

    runtime, _ = _runtime(tmp_path)
    _patch_probe(monkeypatch, {"ok": True})
    headers = {"X-Tenant-Id": TENANT}
    with TestClient(create_app(runtime, ApiSettings(docs_enabled=False))) as client:
        empty = client.get("/api/config/decision", headers=headers).json()
        assert (empty["status"], empty["ready"]) == ("needs_configuration", False)
        assert empty["classify_steps_run_on"].startswith("the assistant's model (no decision model is connected)")

        local = client.post(
            "/api/config/decision", headers=headers, json={"provider": "openai_logprobs", "model": "llama3.2:3b"}
        ).json()
        assert (local["status"], local["base_url"], local["secret_required"]) == (
            "needs_check", "http://localhost:11434/v1", False,
        )
        checked = client.post("/api/config/decision/check", headers=headers).json()
        assert checked["status"] == "ready"

        refused = client.post("/api/config/decision", headers=headers, json={"provider": "same_as_assistant"})
        assert refused.status_code == 422 and "give the model" in refused.json()["detail"]

        jev = client.post("/api/config/decision", headers=headers, json={"provider": "systemone"}).json()
        assert jev["status"] == "awaiting_secret"
        ready = client.post("/api/config/decision/secret", headers=headers, json={"value": "sk-test"}).json()
        assert (ready["status"], ready["model"]) == ("ready", "jev-latest")


def test_a_decision_model_that_keeps_failing_is_skipped_for_a_while_then_tried_again(tmp_path) -> None:
    # Classify runs inline as each email is read: a dead endpoint must not cost a timeout
    # per message, so after 3 failures in a row calls fail at once until the cooldown ends.
    runtime, _ = _runtime(tmp_path)
    _store(runtime, DecisionBootstrapConfig(last_check=CHECKED))
    now = {"t": 1000.0}
    breaker = DecisionBreaker(failures=3, cooldown_s=60, clock=lambda: now["t"])
    jev = _Jev({"rfq": 0.96}, status=500)
    classify = ProgramClassifier(runtime.persistence, None, client_factory=jev.factory(), breaker=breaker)
    checks = policy_check_runner(runtime.persistence, client_factory=jev.factory(), breaker=breaker)

    for _ in range(3):
        with pytest.raises(ClassifierFailedError, match="HTTP 500"):
            asyncio.run(classify(SPEC, "x", tenant_id=TENANT))
    assert len(jev.requests) == 3
    with pytest.raises(ClassifierFailedError, match="is not answering: it failed 3 times in a row, so it is skipped for another 60 s"):
        asyncio.run(classify(SPEC, "x", tenant_id=TENANT))
    assert asyncio.run(checks(TENANT, "The reply promises no refund", "Tool: email.reply")) is None
    assert len(jev.requests) == 3  # skipped: no request, no wait

    # After the cooldown one call goes through; failing again skips it for another cooldown.
    now["t"] += 61
    with pytest.raises(ClassifierFailedError, match="HTTP 500"):
        asyncio.run(classify(SPEC, "x", tenant_id=TENANT))
    with pytest.raises(ClassifierFailedError, match="skipped for another 60 s"):
        asyncio.run(classify(SPEC, "x", tenant_id=TENANT))
    assert len(jev.requests) == 4

    # Back up: an answer puts it back in use, and one later failure does not skip it.
    now["t"] += 61
    jev.status = 200
    assert asyncio.run(classify(SPEC, "x", tenant_id=TENANT)).model == "jev-latest"
    jev.status = 500
    with pytest.raises(ClassifierFailedError, match="HTTP 500"):
        asyncio.run(classify(SPEC, "x", tenant_id=TENANT))
    jev.status = 200
    assert asyncio.run(checks(TENANT, "The reply promises no refund", "Tool: email.reply")) == 0.97


def test_the_runtime_shares_one_breaker_and_keeps_it_across_refreshes(tmp_path) -> None:
    from automailic.bootstrap import refresh_agent_runtime

    runtime, _ = _runtime(tmp_path)
    assert isinstance(runtime.decision_breaker, DecisionBreaker)
    assert runtime.conversation_manager._classify.breaker is runtime.decision_breaker
    asyncio.run(refresh_agent_runtime(runtime))
    assert runtime.conversation_manager._classify.breaker is runtime.decision_breaker

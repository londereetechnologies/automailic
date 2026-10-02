"""Decision model adapters: the System One API and token log-probabilities (decision_models.py).

No live endpoint: every request goes through an httpx MockTransport that records it.
"""

from __future__ import annotations

import asyncio
import json
import math

import httpx
import pytest

from automailic.decision_models import (
    LOGPROB_MAX_STATE_CHARS,
    OPENAI_LOGPROBS,
    SYSTEMONE,
    Choice,
    DecisionModelConfig,
    DecisionModelUnavailableError,
    Noul,
    Score,
    build_decision_model,
    probe_decision_model,
    systemone_endpoint,
)


class _Recorder:
    """An httpx transport that answers from a list of (status, body) and records requests."""

    def __init__(self, *responses: tuple[int, object]) -> None:
        self.responses = list(responses)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        status, body = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if isinstance(body, Exception):
            raise body
        return httpx.Response(status, json=body)

    @property
    def bodies(self) -> list[dict]:
        return [json.loads(request.content) for request in self.requests]

    def factory(self):
        return lambda: httpx.AsyncClient(transport=httpx.MockTransport(self))


def _model(recorder: _Recorder, *, provider: str = SYSTEMONE, base_url: str = "https://api.typesafe.ai/v1",
           model: str = "jev-latest", api_key: str | None = "sk-test", sleeps: list[float] | None = None):
    async def sleep(seconds: float) -> None:
        if sleeps is not None:
            sleeps.append(seconds)

    return build_decision_model(
        DecisionModelConfig(provider=provider, base_url=base_url, model=model, api_key=api_key),
        client_factory=recorder.factory(),
        sleep=sleep,
    )


# ---------------------------------------------------------------------------
# System One
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("base_url", "endpoint"),
    [
        ("https://api.typesafe.ai/v1", "https://api.typesafe.ai/v1/systemone"),
        ("https://api.typesafe.ai/v1/", "https://api.typesafe.ai/v1/systemone"),
        ("https://api.typesafe.ai/v1/systemone", "https://api.typesafe.ai/v1/systemone"),
        ("http://127.0.0.1:8000/v1/classifier", "http://127.0.0.1:8000/v1/classifier"),
        (
            "https://api.cloudflare.com/client/v4/accounts/abc/ai/run/typesafe/jev",
            "https://api.cloudflare.com/client/v4/accounts/abc/ai/run/typesafe/jev",
        ),
    ],
)
def test_systemone_endpoint_takes_a_base_or_a_full_url(base_url: str, endpoint: str) -> None:
    assert systemone_endpoint(base_url) == endpoint


def test_systemone_asks_every_question_in_one_request_with_the_documented_shape() -> None:
    recorder = _Recorder(
        (
            200,
            {
                "model": "jev-1.13",
                "answers": {
                    "route": {"type": "choice", "choice": "billing", "confidence": 0.91,
                              "probabilities": {"billing": 0.91, "technical": 0.06, "sales": 0.03}},
                    "urgent": {"type": "noul", "noul": 0.82},
                    "severity": {"type": "score", "score": 1.4, "legend": {"0": "low", "1": "mid", "2": "high"},
                                 "probabilities": {"0": 0.1, "1": 0.4, "2": 0.5}, "confidence": 0.5},
                },
                "usage": {"input_tokens": 612, "output_tokens": 0},
            },
        )
    )
    decision = asyncio.run(
        _model(recorder).decide(
            "Customer emailed twice about a failed refund.",
            {
                "route": Choice("Which team?", {"billing": "Money", "technical": "", "sales": "Buying"}),
                "urgent": Noul("Will we lose money today?", true="Yes, today", false=None),
                "severity": Score("How severe?", ["low", "mid", "high"]),
            },
        )
    )

    [request] = recorder.requests
    assert str(request.url) == "https://api.typesafe.ai/v1/systemone"
    assert request.headers["Authorization"] == "Bearer sk-test"
    body = recorder.bodies[0]
    assert body["model"] == "jev-latest"
    assert body["state"] == "Customer emailed twice about a failed refund."
    assert body["questions"]["route"] == {
        "type": "choice",
        "instructions": "Which team?",
        # An option without a meaning is described by its own name.
        "criteria": {"billing": "Money", "technical": "technical", "sales": "Buying"},
    }
    assert body["questions"]["urgent"] == {
        "type": "noul", "instructions": "Will we lose money today?", "criteria": {"true": "Yes, today"},
    }
    assert body["questions"]["severity"] == {
        "type": "score", "instructions": "How severe?", "criteria": ["low", "mid", "high"],
    }

    assert decision.model == "jev-1.13"
    assert decision.input_tokens == 612
    route = decision.answers["route"]
    assert (route.choice, route.confidence, route.probabilities["technical"]) == ("billing", 0.91, 0.06)
    assert decision.answers["urgent"].noul == 0.82
    severity = decision.answers["severity"]
    assert (severity.score, severity.choice) == (1.4, "2")


def test_a_cloudflare_envelope_is_unwrapped_and_no_key_sends_no_header() -> None:
    recorder = _Recorder((200, {"success": True, "result": {"answers": {"q": {"type": "noul", "noul": 0.3}}}}))
    decision = asyncio.run(_model(recorder, api_key=None).decide("text", {"q": Noul("Is it spam?")}))
    assert decision.answers["q"].noul == 0.3
    assert "Authorization" not in recorder.requests[0].headers


def test_a_choice_answer_without_a_valid_choice_falls_back_to_the_most_likely_option() -> None:
    recorder = _Recorder((200, {"answers": {"q": {"choice": "nonsense", "probabilities": {"a": 0.2, "b": 0.8}}}}))
    decision = asyncio.run(_model(recorder).decide("text", {"q": Choice("Pick", {"a": "", "b": ""})}))
    assert decision.answers["q"].choice == "b"


def test_rate_limits_are_retried_with_backoff_then_succeed() -> None:
    sleeps: list[float] = []
    recorder = _Recorder(
        (429, {"error": "slow down"}),
        (529, {"error": "overloaded"}),
        (200, {"answers": {"q": {"noul": 0.9}}}),
    )
    decision = asyncio.run(_model(recorder, sleeps=sleeps).decide("text", {"q": Noul("?")}))
    assert decision.answers["q"].noul == 0.9
    assert len(recorder.requests) == 3
    assert sleeps == [0.5, 1.5]


def test_a_rate_limit_that_does_not_clear_says_busy() -> None:
    recorder = _Recorder((429, {"error": "slow down"}))
    with pytest.raises(DecisionModelUnavailableError, match=r"busy \(HTTP 429\)"):
        asyncio.run(_model(recorder, sleeps=[]).decide("text", {"q": Noul("?")}))


@pytest.mark.parametrize(
    ("status", "body", "message"),
    [
        (401, {"detail": "bad key"}, "refused the API key"),
        (422, {"detail": "questions.q.criteria: too many options"}, "HTTP 422: questions.q.criteria: too many options"),
        (200, {"answers": {}}, "did not answer question 'q'"),
        (200, {"nothing": True}, "no answers"),
        (200, {"answers": {"q": {"type": "noul"}}}, "had no probability"),
    ],
)
def test_failures_raise_a_readable_unavailable_error(status: int, body: object, message: str) -> None:
    recorder = _Recorder((status, body))
    with pytest.raises(DecisionModelUnavailableError, match=message):
        asyncio.run(_model(recorder).decide("text", {"q": Noul("?")}))


def test_an_unreachable_endpoint_is_unavailable_not_a_crash() -> None:
    recorder = _Recorder((200, httpx.ConnectError("connection refused")))
    with pytest.raises(DecisionModelUnavailableError, match="could not reach"):
        asyncio.run(_model(recorder).decide("text", {"q": Noul("?")}))


def test_a_choice_needs_two_to_255_options() -> None:
    recorder = _Recorder((200, {}))
    with pytest.raises(ValueError, match="2 to 255 options"):
        asyncio.run(_model(recorder).decide("text", {"q": Choice("Pick", {"only": ""})}))
    assert recorder.requests == []


# ---------------------------------------------------------------------------
# Token log-probabilities
# ---------------------------------------------------------------------------


def _chat(top: list[tuple[str, float]], *, usage: dict | None = None) -> dict:
    return {
        "choices": [
            {
                "message": {"role": "assistant", "content": top[0][0]},
                "logprobs": {
                    "content": [
                        {
                            "token": top[0][0],
                            "logprob": top[0][1],
                            "top_logprobs": [{"token": token, "logprob": logprob} for token, logprob in top],
                        }
                    ]
                },
            }
        ],
        "usage": usage or {"prompt_tokens": 90, "completion_tokens": 1},
    }


def _logprob_model(recorder: _Recorder):
    return _model(recorder, provider=OPENAI_LOGPROBS, base_url="http://localhost:11434/v1", model="llama3.2:3b",
                  api_key=None)


def test_a_choice_is_one_lettered_token_scored_from_top_logprobs() -> None:
    recorder = _Recorder(
        (200, _chat([("A", math.log(0.6)), (" b", math.log(0.2)), ("The", math.log(0.15)), ("a.", math.log(0.05))]))
    )
    decision = asyncio.run(
        _logprob_model(recorder).decide("Please quote 3 pallets", {"q": Choice("What is it?", {"rfq": "A quote request", "junk": ""})})
    )
    [body] = recorder.bodies
    assert str(recorder.requests[0].url) == "http://localhost:11434/v1/chat/completions"
    assert (body["max_tokens"], body["temperature"], body["logprobs"], body["top_logprobs"]) == (1, 0, True, 20)
    prompt = body["messages"][1]["content"]
    assert "<text>\nPlease quote 3 pallets\n</text>" in prompt
    assert "A) rfq: A quote request" in prompt and "B) junk" in prompt
    answer = decision.answers["q"]
    # " b" and "a." count for their letters; "The" is not a label and is ignored.
    assert answer.choice == "rfq"
    assert answer.probabilities["rfq"] == pytest.approx(0.65 / 0.85)
    assert answer.probabilities["junk"] == pytest.approx(0.2 / 0.85)
    assert decision.input_tokens == 90


def test_a_yes_no_question_normalizes_yes_against_no() -> None:
    recorder = _Recorder((200, _chat([("Yes", math.log(0.7)), ("No", math.log(0.1)), ("yes", math.log(0.1))])))
    decision = asyncio.run(_logprob_model(recorder).decide("text", {"q": Noul("Is it spam?")}))
    assert decision.answers["q"].noul == pytest.approx(0.8 / 0.9)
    assert "Answer yes or no." in recorder.bodies[0]["messages"][1]["content"]


def test_a_score_is_a_digit_and_its_expected_level() -> None:
    recorder = _Recorder((200, _chat([("2", math.log(0.5)), ("1", math.log(0.5))])))
    decision = asyncio.run(_logprob_model(recorder).decide("text", {"q": Score("How urgent?", ["low", "mid", "high"])}))
    assert decision.answers["q"].score == pytest.approx(1.5)


def test_every_question_is_its_own_request_and_long_text_is_cut_for_small_contexts() -> None:
    recorder = _Recorder((200, _chat([("yes", -0.1), ("no", -2.3)])))
    long_text = "x" * (LOGPROB_MAX_STATE_CHARS + 500)
    decision = asyncio.run(_logprob_model(recorder).decide(long_text, {"a": Noul("A?"), "b": Noul("B?")}))
    assert set(decision.answers) == {"a", "b"}
    assert len(recorder.requests) == 2
    assert all(("x" * (LOGPROB_MAX_STATE_CHARS + 1)) not in body["messages"][1]["content"] for body in recorder.bodies)


@pytest.mark.parametrize(
    ("reply", "message"),
    [
        ({"choices": [{"message": {"content": "yes"}, "logprobs": None}]}, "no token probabilities"),
        (_chat([("<think>", -0.01), ("Hmm", -5.0)]), "did not answer with one of the labels"),
    ],
)
def test_a_server_or_model_that_cannot_be_scored_is_unavailable(reply: dict, message: str) -> None:
    recorder = _Recorder((200, reply))
    with pytest.raises(DecisionModelUnavailableError, match=message):
        asyncio.run(_logprob_model(recorder).decide("text", {"q": Noul("?")}))


def test_too_many_options_for_top_logprobs_is_refused_before_calling() -> None:
    recorder = _Recorder((200, {}))
    options = {f"class{i}": "" for i in range(21)}
    with pytest.raises(ValueError, match="2 to 20 options"):
        asyncio.run(_logprob_model(recorder).decide("text", {"q": Choice("Pick", options)}))
    assert recorder.requests == []


# ---------------------------------------------------------------------------
# The healthcheck probe
# ---------------------------------------------------------------------------


def test_the_probe_reports_how_sure_the_model_is_about_a_sample_invoice() -> None:
    recorder = _Recorder((200, {"answers": {"invoice": {"noul": 0.97}}}))
    result = asyncio.run(probe_decision_model(_model(recorder)))
    assert result["ok"] is True
    assert result["sample"] == "97% sure a sample invoice email is about an invoice"
    assert "warning" not in result
    assert "Invoice 1042" in recorder.bodies[0]["state"]


def test_the_probe_warns_when_the_answer_makes_no_sense() -> None:
    recorder = _Recorder((200, {"answers": {"invoice": {"noul": 0.2}}}))
    result = asyncio.run(probe_decision_model(_model(recorder)))
    assert result["ok"] is True
    assert "wrongly" in str(result["warning"])


def test_an_unknown_provider_is_refused() -> None:
    with pytest.raises(DecisionModelUnavailableError, match="unsupported"):
        build_decision_model(DecisionModelConfig(provider="nope", base_url="x", model="y"))

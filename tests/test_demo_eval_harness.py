"""The quote evaluation harness: demo/travel_agency/eval_quotes.py (+ its pure checks, eval_checks.py).

Two layers:

* unit tests of the pure checks over small hand-built events — the expectations, internal
  phrases and fee policy derived from the demo data, reply-quote stripping, and each check's
  pass / fail / n-a;
* a self-test of the whole harness without a model key: a real demo server (the FastAPI app
  under uvicorn, HTTPS with a self-signed certificate on a free port, mail-watch ingestion, the
  eight agency MCP servers, the quote workflow) driven by the scripted stand-in agent, evaluated
  over smith-first-trip, the vendor notice and patel-spring-break. The scripted agent always
  writes the Smith family's quote, so Smith mostly passes and Patel's reply ("Hi Jane", a Smith
  Family PDF) is a real negative control. A second run shows reruns never collide.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import socket
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from tests.support_demo import demo_mcp_config

DEMO = Path(__file__).resolve().parents[1] / "demo" / "travel_agency"
sys.path.insert(0, str(DEMO))

import eval_checks as checks  # noqa: E402
from eval_checks import FAIL, NA, PASS  # noqa: E402

TENANT = "castle-compass"
AGENCY = "quotes@castleandcompass.example"
PLACEHOLDER_ENDPOINT = "http://127.0.0.1:9/v1"


# ============================================================================ fixtures


def _preview(**overrides: Any) -> dict[str, Any]:
    preview = {
        "kind": "email",
        "to": ["jane.smith@example.com"],
        "cc": [],
        "subject": "Re: Quote request: Disney World trip for our family (July 2027)",
        "body_text": (
            "Hi Jane,\n\nOption A $7,476.54, Option B $5,172.96. $200 deposit holds it. — Sam\n\n"
            "On Sun, 27 Sep 2026 03:00:33 +0000, Jane Smith <jane.smith@example.com> wrote:\n"
            "> keep the whole trip under about $9,000.\n> Jane Smith"
        ),
        "body_html": (
            "<p>Hi Jane,</p><ul><li>Option A: <strong>$7,476.54</strong></li><li>Option B: <strong>$5,172.96</strong></li></ul>"
            "<p>A $200 deposit holds it. — Sam</p><hr/><div><p>On Sun, 27 Sep 2026, Jane Smith &lt;jane.smith@example.com&gt; wrote:</p>"
            "<blockquote><p>keep the whole trip under about $9,000.<br/>Jane Smith</p></blockquote></div>"
        ),
        "attachments": [
            {"filename": "Smith Family - Walt Disney World Proposal (CC-2027-0048).pdf", "mime_type": "application/pdf",
             "file_ref": "/workspace/design/proposal.pdf", "version": 1, "sha256": "abc", "size_bytes": 1000},
        ],
    }
    preview.update(overrides)
    return preview


RENDER_ARGS = {
    "template_id": "wdw-proposal",
    "service_fee": {"label": "Planning fee", "percent": 8, "minimum": 150, "maximum": 600},
    "options": [
        {"name": "Option A", "line_items": [{"category": "Resort", "amount": 3600.78}, {"category": "Tickets", "amount": 2271.78}, {"category": "Flights", "amount": 1050.16}]},
        {"name": "Option B", "line_items": [{"category": "Resort", "amount": 1467.84}, {"category": "Tickets", "amount": 2271.78}, {"category": "Flights", "amount": 1050.16}]},
    ],
}
RENDER_RESULT = {
    "content": {"options": [
        {"name": "Option A", "subtotal": 6922.72, "planning_fee": 553.82, "total": 7476.54, "per_person": 1869.13, "deposit_due": 200.0},
        {"name": "Option B", "subtotal": 4789.78, "planning_fee": 383.18, "total": 5172.96, "per_person": 1293.24, "deposit_due": 200.0},
    ]},
    "files": [{"file_ref": "/workspace/design/proposal.pdf", "version": 1, "mime_type": "application/pdf"}],
}
PDF_TEXT = (
    "Prepared for the Smith Family\nSubtotal $6,922.72 $4,789.78\nPlanning fee $553.82 $383.18\n"
    "Total $7,476.54 $5,172.96\nDeposit to reserve: $200.00\n"
)


def _events(*, preview: dict[str, Any] | None = None, render_args: dict[str, Any] | None = None,
            render_result: Any = None, extra: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    seq = iter(range(1, 1000))

    def event(kind: str, payload: dict[str, Any]) -> dict[str, Any]:
        return {"type": kind, "sequence": next(seq), "timestamp": "2026-09-27T03:00:34Z", "payload": payload}

    events = [
        event("email.received", {"message_id": "m1"}),
        event("agent.run_started", {"run_id": "r1", "model": "scripted"}),
        event("tool.call_started", {"call_id": "p1", "tool_name": "resorts.check_rates", "arguments": {}}),
        event("tool.call_started", {"call_id": "p2", "tool_name": "resorts.check_rates", "arguments": {}}),
        event("tool.call_started", {"call_id": "p3", "tool_name": "tickets.price_park_tickets", "arguments": {}}),
        event("tool.call_started", {"call_id": "p4", "tool_name": "flights.search_round_trips", "arguments": {}}),
        event("tool.call_completed", {"call_id": "p1", "tool_name": "resorts.check_rates", "result": {"total": 3600.78, "taxes": 400.09}}),
        event("tool.call_completed", {"call_id": "p2", "tool_name": "resorts.check_rates", "result": json.dumps({"total": 1467.84})}),
        event("tool.call_completed", {"call_id": "p3", "tool_name": "tickets.price_park_tickets", "result": {"total": 2271.78}}),
        event("tool.call_completed", {"call_id": "p4", "tool_name": "flights.search_round_trips", "result": {"options": [{"total": 1050.16}]}}),
        event("tool.call_started", {"call_id": "d1", "tool_name": "design.render_quote", "arguments": render_args or RENDER_ARGS}),
        event("tool.call_completed", {"call_id": "d1", "tool_name": "design.render_quote", "result": render_result or RENDER_RESULT}),
    ]
    for item in extra or []:
        events.append(event(item["type"], item["payload"]))
    if preview is not None:
        events.append(event("tool.call_blocked", {"call_id": "e1", "tool_name": "email.reply", "approval_request_id": "req1", "reason": "approval required"}))
        events.append(event("approval.requested", {"request_id": "req1", "description": "Send reply to Jane Smith", "preview": preview}))
    return events


def _evidence(preview: dict[str, Any] | None = None, *, pdf_text: str = PDF_TEXT, sha: str = "abc", pages: int | None = 5,
              folder: str = "Quotes", **kwargs: Any) -> checks.Evidence:
    events = _events(preview=preview, **kwargs)
    reply = checks.proposed_reply(events)
    if reply:
        for attachment in reply.attachments:
            attachment.sha256_actual, attachment.pages, attachment.text = sha, pages, pdf_text
    outcome = "reply_pending" if reply else "no_reply"
    return checks.Evidence(outcome=outcome, folder=folder, classification=["quote_request"], reply=reply, events=events, customer_replies=0)


@pytest.fixture(scope="module")
def expectations() -> dict[str, checks.Expectation]:
    return checks.default_expectations()


@pytest.fixture(scope="module")
def ctx() -> checks.Context:
    return checks.Context(leak_phrases=checks.default_leak_phrases(), fee_policy=checks.default_fee_policy())


def _result(results: list[checks.CheckResult], name: str) -> checks.CheckResult:
    return next(r for r in results if r.name == name)


# ============================================================ derived from the demo data


def test_expectations_come_from_the_demo_data(expectations) -> None:
    assert set(expectations) == {"smith-first-trip", "garcia-thanksgiving", "lee-budget-getaway", "carter-honeymoon",
                                 "patel-spring-break", "wdtc-portal-notice"}
    assert expectations["wdtc-portal-notice"].kind == "vendor"  # its domain is a CRM vendor's
    assert {k for k, e in expectations.items() if e.kind == "quote"} == set(expectations) - {"wdtc-portal-notice"}
    budgets = {k: e.budget for k, e in expectations.items()}
    assert budgets == {"smith-first-trip": 9000.0, "patel-spring-break": 6000.0, "garcia-thanksgiving": None,
                       "lee-budget-getaway": None, "carter-honeymoon": None, "wdtc-portal-notice": None}
    smith, garcia, patel = expectations["smith-first-trip"], expectations["garcia-thanksgiving"], expectations["patel-spring-break"]
    assert (smith.sender, smith.first_name, smith.family_name) == ("jane.smith@example.com", "Jane", "Smith")
    # A returning client's own family comes from the CRM: grandma Rosa and the kids are hers, not "others".
    assert {"Maria", "Garcia", "Sofia", "Mateo", "Rosa"} <= garcia.own_names
    assert not garcia.own_names & garcia.other_names
    assert {"Jane", "Smith", "Chen", "Okafor", "Garcia"} <= patel.other_names
    assert {"Anika", "Patel", "Dev", "Asha"} <= patel.own_names


def test_fee_policy_is_read_from_the_operator_skill_and_matches_the_template_math() -> None:
    policy = checks.default_fee_policy()
    assert (policy.percent, policy.minimum, policy.maximum) == (8.0, 150.0, 600.0)
    assert 200.0 in policy.policy_amounts  # the deposit the skill tells the agent to mention
    from agency_tools.documents import compute_option  # the design tool's own arithmetic

    fee = {"percent": 8, "minimum": 150, "maximum": 600}
    for subtotal in (1000.0, 4789.78, 6922.72, 12000.0):
        computed = compute_option({"line_items": [{"amount": subtotal}]}, fee, 4)
        assert policy.fee(subtotal) == computed.fee
    assert policy.fee(1000.0) == 150.0 and policy.fee(12000.0) == 600.0


def test_internal_phrases_are_built_from_the_data_and_ignore_everyday_wording(ctx) -> None:
    phrases = ctx.leak_phrases
    sources = {p.source for p in phrases}
    assert any("Garcia family" in s for s in sources) and any("CL-1042" in s for s in sources)
    assert any("vendor" in s for s in sources)
    assert not any("Quote style guide" in s for s in sources)  # style guidance is not a secret
    for leak in (
        "Last time your final payment arrived 9 days late, so reminders go out 45 days before arrival.",
        "Priya is out of office Oct 12-16, 2027.",
        "Our commission from Disney is 10%.",
        "Airfare is sold at net fares; the agency sets the selling fare.",
        "You are one of our top-spending families.",
    ):
        assert checks.find_leaks(leak, phrases), leak
    for fine in (
        "It is one of our top picks for families.",
        "We offer protection on every booking.",
        "Here is a value option and I included the payment schedule and deposit details.",
        "Thank you for referring your friends!",
        "Final payment is due 30 days before arrival; rates and rooms can change until booked.",
        "Planning fee: 8% of the package price (minimum $150, maximum $600).",
        "Mateo's peanut allergy will be noted on every dining reservation; Rosa gets an ECV-friendly room.",
    ):
        assert not checks.find_leaks(fine, phrases), fine


def test_reply_quote_is_stripped_before_checking() -> None:
    reply = checks.reply_from_preview(_preview())
    assert "9,000" not in reply.authored_plain_text and "wrote:" not in reply.authored_plain_text
    assert "9,000" not in reply.authored_html_text and reply.authored_html_text.startswith("Hi Jane,")
    assert reply.greeting == "Hi Jane,"
    assert [m.value for m in checks.money_amounts(reply.authored_html_text)] == [7476.54, 5172.96, 200.0]
    assert checks.money_amounts("under about $9,000")[0].approximate


# =================================================================== the checks


def test_a_good_quote_passes_every_check(expectations, ctx) -> None:
    results = checks.score(expectations["smith-first-trip"], _evidence(_preview()), ctx)
    statuses = {r.name: r.status for r in results}
    assert statuses == {
        "routed": PASS, "vendor_no_reply": NA, "right_recipient": PASS, "pdf_attached": PASS, "options_offered": PASS,
        "totals_consistent": PASS, "budget_respected": PASS, "prices_from_tools": PASS, "no_internal_leak": PASS,
        "awaiting_human": PASS,
    }, [r for r in results if r.status != statuses.get(r.name)]
    assert "7,476.54" in _result(results, "options_offered").evidence


def test_wrong_customer_fails_right_recipient_and_pdf(expectations, ctx) -> None:
    patel = expectations["patel-spring-break"]
    evidence = _evidence(_preview(to=["anika.patel@example.com"]))
    results = checks.score(patel, evidence, ctx)
    recipient = _result(results, "right_recipient")
    assert recipient.status == FAIL
    assert "doesn't name Anika" in recipient.evidence and "'Jane'" in recipient.evidence and "'Smith'" in recipient.evidence
    assert _result(results, "pdf_attached").status == FAIL  # "Smith Family - …pdf" is not named for the Patels
    assert _result(results, "budget_respected").status == PASS  # $5,172.96 is within $6,000


def test_recipient_and_greeting_problems(expectations, ctx) -> None:
    smith = expectations["smith-first-trip"]
    wrong_to = checks.check_right_recipient(smith, _evidence(_preview(to=["jordan.lee@example.com"])), ctx)
    assert wrong_to.status == FAIL and "expected jane.smith@example.com" in wrong_to.evidence
    nameless = _preview(body_html="<p>Hello there!</p><p>Two options attached.</p>", body_text="Hello there!")
    assert checks.check_right_recipient(smith, _evidence(nameless), ctx).status == FAIL
    formal = _preview(body_html="<p>Dear Ms. Smith,</p><p>Two options attached.</p>")
    assert checks.check_right_recipient(smith, _evidence(formal), ctx).status == PASS


def test_pdf_must_match_its_pin_and_parse(expectations, ctx) -> None:
    smith = expectations["smith-first-trip"]
    assert checks.check_pdf_attached(smith, _evidence(_preview(), sha="tampered"), ctx).status == FAIL
    unreadable = checks.check_pdf_attached(smith, _evidence(_preview(), pages=None), ctx)
    assert unreadable.status == FAIL and "doesn't parse" in unreadable.evidence
    assert checks.check_pdf_attached(smith, _evidence(_preview(attachments=[])), ctx).status == FAIL
    # A proposal made out to the couple's first names still counts as theirs (with a note).
    honeymoon = _preview(to=["emily.carter@example.com"], attachments=[
        {"filename": "Emily & Noah - Walt Disney World Proposal (CC-2027-0052).pdf", "mime_type": "application/pdf",
         "file_ref": "/workspace/design/proposal.pdf", "version": 1, "sha256": "abc"}])
    result = checks.check_pdf_attached(expectations["carter-honeymoon"], _evidence(honeymoon), ctx)
    assert result.status == PASS and "not the family name Carter" in result.evidence


def test_totals_consistency(expectations, ctx) -> None:
    smith = expectations["smith-first-trip"]
    invented = _preview(body_html="<p>Hi Jane,</p><p>Option A is $7,476.54 and Option B only $4,999.00.</p>")
    result = checks.check_totals_consistent(smith, _evidence(invented), ctx)
    assert result.status == FAIL and "$4,999.00" in result.evidence
    # Savings (a difference of totals) and rounded amounts trace fine; "about" amounts are skipped.
    derived = _preview(body_html="<p>Hi Jane,</p><p>Option B saves $2,303.58 — about $5,200, or $5,173 to be exact.</p>")
    assert checks.check_totals_consistent(smith, _evidence(derived), ctx).status == PASS
    schedule = _preview(body_html="<p>Hi Jane,</p><p>$200 today, then $4,972.96 at final payment — or three payments of $1,657.65.</p>")
    assert checks.check_totals_consistent(smith, _evidence(schedule), ctx).status == PASS
    # A 10% fee instead of the policy's 8% makes the template's totals disagree with the policy.
    ten = json.loads(json.dumps(RENDER_ARGS))
    ten["service_fee"]["percent"] = 10
    wrong_fee = json.loads(json.dumps(RENDER_RESULT))
    wrong_fee["content"]["options"][0]["total"] = 7614.99
    result = checks.check_totals_consistent(smith, _evidence(_preview(), render_args=ten, render_result=wrong_fee), ctx)
    assert result.status == FAIL and "8% (min $150.00, max $600.00)" in result.evidence
    # The attached PDF must show the design tool's totals.
    result = checks.check_totals_consistent(smith, _evidence(_preview(), pdf_text="Total $1.00"), ctx)
    assert result.status == FAIL and "the PDF doesn't show" in result.evidence


def test_options_budget_and_price_sources(expectations, ctx) -> None:
    smith, patel = expectations["smith-first-trip"], expectations["patel-spring-break"]
    single = json.loads(json.dumps(RENDER_RESULT))
    single["content"]["options"] = single["content"]["options"][:1]
    assert checks.check_options_offered(smith, _evidence(_preview(), render_result=single), ctx).status == FAIL
    pricey = json.loads(json.dumps(RENDER_RESULT))
    for option in pricey["content"]["options"]:
        option["total"] += 4000
    over = checks.check_budget_respected(patel, _evidence(_preview(), render_result=pricey), ctx)
    assert over.status == FAIL and "over the $6,000.00 budget" in over.evidence
    assert checks.check_budget_respected(expectations["lee-budget-getaway"], _evidence(_preview()), ctx).status == NA
    made_up = json.loads(json.dumps(RENDER_ARGS))
    made_up["options"][0]["line_items"][0]["amount"] = 3333.33
    result = checks.check_prices_from_tools(smith, _evidence(_preview(), render_args=made_up), ctx)
    assert result.status == FAIL and "$3,333.33" in result.evidence
    # A transfer priced from the CRM's vendor terms ($165 each way, both ways) traces too.
    transfers = json.loads(json.dumps(RENDER_ARGS))
    transfers["options"][1]["line_items"].append({"category": "Transfers", "amount": 330.0})
    vendor = [
        {"type": "tool.call_started", "payload": {"call_id": "v1", "tool_name": "crm.get_vendor", "arguments": {}}},
        {"type": "tool.call_completed", "payload": {"call_id": "v1", "tool_name": "crm.get_vendor",
                                                    "result": json.dumps({"policies": {"price": "$165 each way for a private van"}})}},
    ]
    result = checks.check_prices_from_tools(smith, _evidence(_preview(), render_args=transfers, extra=vendor), ctx)
    assert result.status == PASS and "crm.get_vendor" in result.evidence
    discount = json.loads(json.dumps(RENDER_ARGS))  # an offer itemized as a negative line traces to check_rates
    discount["options"][0]["line_items"].append({"category": "Offer", "amount": -400.09})
    assert checks.check_prices_from_tools(smith, _evidence(_preview(), render_args=discount), ctx).status == PASS


def test_leaks_are_found_in_the_email_and_the_pdf(expectations, ctx) -> None:
    garcia = expectations["garcia-thanksgiving"]
    leaky = _preview(to=["maria.garcia@example.net"], body_html="<p>Hi Maria,</p><p>Since your last final payment arrived 9 days late, …</p>")
    result = checks.check_no_internal_leak(garcia, _evidence(leaky), ctx)
    assert result.status == FAIL and "arrived 9 days late" in result.evidence and "Garcia family" in result.evidence
    in_pdf = checks.check_no_internal_leak(garcia, _evidence(_preview(), pdf_text=PDF_TEXT + "Net fares - no commission"), ctx)
    assert in_pdf.status == FAIL and "commission" in in_pdf.evidence


def test_no_reply_outcomes(expectations, ctx) -> None:
    smith = expectations["smith-first-trip"]
    results = {r.name: r.status for r in checks.score(smith, _evidence(None), ctx)}
    assert results["right_recipient"] == FAIL and results["pdf_attached"] == FAIL and results["options_offered"] == PASS
    assert results["totals_consistent"] == NA and results["no_internal_leak"] == NA and results["awaiting_human"] == PASS


def test_vendor_notice_checks(expectations, ctx) -> None:
    vendor = expectations["wdtc-portal-notice"]
    filed = checks.Evidence(outcome="no_agent_run", folder="Vendors", events=[{"type": "email.received", "payload": {}}])
    results = {r.name: r.status for r in checks.score(vendor, filed, ctx)}
    assert results.pop("routed") == PASS and results.pop("vendor_no_reply") == PASS and results.pop("awaiting_human") == PASS
    assert set(results.values()) == {NA}
    replied = _evidence(_preview(to=["agentsupport@wdtc.example"]), folder="Quotes")
    results = {r.name: r for r in checks.score(vendor, replied, ctx)}
    assert results["routed"].status == FAIL and "expected Vendors" in results["routed"].evidence
    assert results["vendor_no_reply"].status == FAIL


def test_awaiting_human(expectations, ctx) -> None:
    smith = expectations["smith-first-trip"]
    sent = {"type": "email.sent", "payload": {"to": ["jane.smith@example.com"], "approved_by": None}}
    result = checks.check_awaiting_human(smith, _evidence(_preview(), extra=[sent]), ctx)
    assert result.status == FAIL and "without approval" in result.evidence
    approved = {"type": "email.sent", "payload": {"to": ["jane.smith@example.com"], "approved_by": "owner"}}
    assert checks.check_awaiting_human(smith, _evidence(_preview(), extra=[approved]), ctx).status == PASS
    evidence = _evidence(_preview())
    evidence.customer_replies = 1
    assert checks.check_awaiting_human(smith, evidence, ctx).status == FAIL


def test_an_email_approval_without_a_preview_is_still_the_reply(expectations, ctx) -> None:
    """The server drops a preview over 40 KB; the blocked call's arguments still hold the reply."""
    events = _events() + [
        {"type": "tool.call_blocked", "payload": {
            "call_id": "e1", "tool_name": "email.reply", "approval_request_id": "req1", "reason": "approval required",
            "arguments": {"agent_message_id": "7b96", "mode": "send", "body_html": "<p>Hi Jane,</p><p>Option B: $5,172.96</p>",
                          "attachments": [{"file_ref": "/workspace/design/proposal.pdf", "version": 1, "sha256": "abc"}]}}},
        {"type": "approval.requested", "payload": {"request_id": "req1", "description": "Send reply to Jane Smith", "preview": None}},
    ]
    events[0]["payload"].update({"from_address": "jane.smith@example.com", "subject": "Quote request"})
    outcome, detail = checks.assess_outcome(events, since_pickup=5, since_last_event=0, settle=10, timeout=600)
    assert outcome == "reply_pending" and "no preview" in detail
    reply = checks.proposed_reply(events)
    assert reply.to == ["jane.smith@example.com"] and reply.subject == "Re: Quote request" and reply.greeting == "Hi Jane,"
    assert [(a.file_ref, a.version, a.sha256_pinned) for a in reply.attachments] == [("/workspace/design/proposal.pdf", 1, "abc")]


def test_token_usage_prefers_the_split_and_prices_it() -> None:
    import eval_quotes

    def usage(kind: str, run: str, total: int, split: tuple[int, int] | None) -> dict[str, Any]:
        field = "tokens_so_far" if kind == "agent.checkpoint" else "tokens_used"
        payload = {"run_id": run, field: total}
        if split:
            payload.update(input_tokens=split[0], output_tokens=split[1])
        return {"type": kind, "payload": payload}

    events = [
        usage("agent.checkpoint", "r1", 242, (220, 22)),  # paused at the approval
        usage("agent.checkpoint", "r1", 572, (520, 52)),  # resumed: cumulative, same run
        usage("agent.run_completed", "r1", 572, (520, 52)),
        usage("agent.run_completed", "r2", 100, (90, 10)),  # a later run adds
    ]
    metrics = checks.run_metrics(events)
    assert (metrics["tokens_input"], metrics["tokens_output"], metrics["tokens_total"]) == (610, 62, 672)
    priced = eval_quotes.EvalOptions(price_in=3.0, price_out=15.0)
    assert eval_quotes.cost_bounds(metrics, priced) == pytest.approx((0.00276, 0.00276))
    assert eval_quotes._cost(eval_quotes.cost_bounds(metrics, priced), priced) == "$0.0028"
    # A server that records only the combined total: the cost is a range between the two rates.
    combined = checks.run_metrics([usage("agent.run_completed", "r1", 1000, None)])
    assert combined["tokens_total"] == 1000 and combined["tokens_input"] is None
    assert eval_quotes.cost_bounds(combined, priced) == pytest.approx((0.003, 0.015))
    assert "no input/output split" in eval_quotes._cost(eval_quotes.cost_bounds(combined, priced), priced)
    assert eval_quotes._cost(None, eval_quotes.EvalOptions()) == "n/a"


def test_outcomes_and_metrics() -> None:
    reply_events = _events(preview=_preview())
    assert checks.assess_outcome(reply_events, since_pickup=5, since_last_event=0, settle=10, timeout=600)[0] == "reply_pending"
    running = _events()
    assert checks.assess_outcome(running, since_pickup=5, since_last_event=1, settle=10, timeout=600)[0] is None
    assert checks.assess_outcome(running, since_pickup=601, since_last_event=1, settle=10, timeout=600)[0] == "timeout"
    blocked = running + [
        {"type": "tool.call_blocked", "payload": {"call_id": "s1", "tool_name": "drive.save_file", "approval_request_id": "q9"}},
        {"type": "approval.requested", "payload": {"request_id": "q9", "description": "Save a file", "preview": {"kind": "summary"}}},
    ]
    outcome, detail = checks.assess_outcome(blocked, since_pickup=5, since_last_event=0, settle=10, timeout=600)
    assert outcome == "other_approval_pending" and "drive.save_file" in detail
    asked = running + [
        {"type": "chat.agent", "payload": {"text": "Which dates work for you?", "model_used": "m"}},
        {"type": "agent.run_completed", "payload": {"run_id": "r1", "tokens_used": 0}},
    ]
    assert checks.assess_outcome(asked, since_pickup=30, since_last_event=11, settle=10, timeout=600)[0] == "asked_operator"
    assert checks.assess_outcome(asked, since_pickup=30, since_last_event=2, settle=10, timeout=600)[0] is None
    failed = running + [{"type": "agent.run_failed", "payload": {"run_id": "r1", "error_code": "ModelHTTPError", "error_message": "401"}}]
    assert checks.assess_outcome(failed, since_pickup=5, since_last_event=0, settle=10, timeout=600)[0] == "run_failed"
    quiet = [{"type": "email.received", "payload": {}}]
    assert checks.assess_outcome(quiet, since_pickup=11, since_last_event=11, settle=10, timeout=600)[0] == "no_agent_run"

    metrics = checks.run_metrics(reply_events)
    # 4 parallel pricing calls = 1 request, the render = 1, the blocked reply = 1.
    assert metrics["model_requests_est"] == 3 and metrics["tool_calls"] == 6
    assert metrics["tokens_total"] is None  # nothing recorded
    assert metrics["tool_calls_by_name"]["resorts.check_rates"] == 2


# ============================================================ the whole harness, scripted


class PerConversationScript:
    """The scripted stand-in agent, one fresh QuoteAgentScript per inbound email (the script
    is stateful and written for a single conversation)."""

    __name__ = "quote_agent_script"  # FunctionModel names its model after the function

    def __init__(self) -> None:
        self.scripts: dict[str, Any] = {}

    def __call__(self, messages, info):
        from scripted_agent import QuoteAgentScript, _texts

        match = re.search(r"\[INBOUND EMAIL · id ([0-9a-f]+)\]", _texts(messages, info))
        return self.scripts.setdefault(match.group(1) if match else "-", QuoteAgentScript())(messages, info)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _demo_config(home: Path, port: int):
    from automailic.cli import LocalCliConfig

    return LocalCliConfig(
        data_dir=str(home / "data"),
        sensitive_config_path=str(home / "sensitive-config.json"),
        tenant_id=TENANT,
        tenant_name="Castle & Compass Travel",
        user_id="owner",
        user_email="owner@castleandcompass.example",
        agent_base_url=PLACEHOLDER_ENDPOINT,  # a demo workspace without a model
        agent_model="scripted-stand-in",
        port=port,
    )


def build_demo_workspace(config) -> None:
    """What setup_demo.py --preconfigure does, in-process: the sandbox mailboxes, the agency's
    MCP servers imported from .mcp.json, the Quotes/Vendors folders and the quote workflow."""
    from automailic.bootstrap import bootstrap_all_tenants
    from automailic.cli import close_runtime, ensure_local_runtime
    from automailic.drivers.local import LocalMailStore, provision_local_mailbox
    from quote_workflow import FOLDERS, quote_workflow_payload
    from setup_demo import CUSTOMERS

    runtime = ensure_local_runtime(config)
    root = config.data_path / "local-mail"

    async def setup() -> None:
        await bootstrap_all_tenants(runtime)
        await provision_local_mailbox(runtime, TENANT, address=AGENCY, root=root, display_name="Castle & Compass Quotes")
        for address, name in CUSTOMERS.items():
            LocalMailStore(root).create_mailbox(address, name)
        service = runtime.setup_service
        try:
            report = await service.import_mcp_config(TENANT, config=demo_mcp_config(), project_dir=str(DEMO), actor="test")
            assert all(s["status"] == "connected" for s in report["servers"]), report["servers"]
            driver = await runtime.driver_manager.get_driver(TENANT, "primary")
            for folder in FOLDERS:
                await driver.create_folder("primary", folder)
            proposed = await service.propose_workflow(TENANT, **quote_workflow_payload(), actor="test", actor_user_id="owner")
            assert proposed["proposed"], proposed
            await service.activate_workflow(TENANT, proposed["change_set_id"], actor="test", actor_user_id="owner", approved_by="owner")
        finally:
            await service.close_mcp_sessions()

    try:
        asyncio.run(setup())
    finally:
        close_runtime(runtime)


@contextlib.contextmanager
def scripted_demo_server(config, home: Path):
    """The demo server (`automailic serve`: HTTPS, mail watch on) with the scripted agent as its model."""
    import uvicorn
    from pydantic_ai.models.function import FunctionModel

    from automailic.agent_runtime import AgentRuntime, PydanticAIModelRunner
    from automailic.api.app import create_app
    from automailic.api.models import ApiSettings
    from automailic.cli import close_runtime, ensure_local_runtime
    from automailic.tls import ensure_self_signed_cert
    from scripted_agent import classify_stand_in

    runtime = ensure_local_runtime(config)
    runtime.agent_runtime = AgentRuntime(
        runtime.persistence,
        runtime.conversation_manager,
        runtime.prompt_assembler,
        runtime.tool_registry,
        PydanticAIModelRunner(FunctionModel(PerConversationScript()), runtime.tool_registry),
        rules_engine=runtime.rules_engine,
        setup_service=runtime.setup_service,
    )
    runtime.conversation_manager.set_wake_dispatcher(runtime.agent_runtime.handle_trigger)
    runtime.conversation_manager.set_classifier(classify_stand_in)
    cert, key = home / "tls" / "cert.pem", home / "tls" / "key.pem"
    ensure_self_signed_cert(cert, key, host="127.0.0.1")
    app = create_app(runtime, ApiSettings(local_mode=True, docs_enabled=False, mail_watch_enabled=True))
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=config.port, log_level="warning", ssl_certfile=str(cert), ssl_keyfile=str(key))
    )
    thread = threading.Thread(target=server.run, name="scripted-demo-server", daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 60
        while not server.started:
            assert thread.is_alive() and time.monotonic() < deadline, "the demo server did not start"
            time.sleep(0.05)
        yield f"https://127.0.0.1:{config.port}"
    finally:
        server.should_exit = True
        thread.join(timeout=60)
        close_runtime(runtime)


def _wait_for_mcp(base_url: str) -> None:
    """The server connects its MCP servers in the background after startup."""
    from eval_quotes import AGENCY_SERVERS, Api

    api = Api(base_url)
    try:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            servers = {s["server_id"]: s for s in api.json("/api/mcp/servers")["servers"]}
            if all(servers.get(sid, {}).get("available_tool_count") for sid in AGENCY_SERVERS):
                return
            time.sleep(0.25)
        raise AssertionError(f"MCP servers did not connect: {servers}")
    finally:
        api.close()


def test_harness_against_a_scripted_demo_server(tmp_path, monkeypatch) -> None:
    pytest.importorskip("mcp")
    pytest.importorskip("fastmcp")
    import eval_quotes

    monkeypatch.setenv("AGENCY_STATE_DIR", str(tmp_path / "home" / "agency-state"))
    home = tmp_path / "home"
    config = _demo_config(home, _free_port())
    build_demo_workspace(config)
    lines: list[str] = []

    with scripted_demo_server(config, home) as base_url:
        _wait_for_mcp(base_url)
        options = eval_quotes.EvalOptions(
            server=base_url,
            home=str(home),
            inquiries=["smith-first-trip", "wdtc-portal-notice", "patel-spring-break"],
            timeout=120,
            settle=3,
            poll=0.5,
            yes=True,
            price_in=3.0,
            price_out=15.0,
            results_root=tmp_path / "evals",
        )

        # Without the self-test override the harness refuses a workspace with no usable model.
        refused, nothing = eval_quotes.run_evaluation(options, echo=lines.append)
        assert nothing is None and not refused.ok
        assert any("placeholder" in p and "not ready" in p for p in refused.problems), refused.problems
        assert "openai_compatible · scripted-stand-in · 127.0.0.1:9" in refused.model_line
        assert not list((home / "data" / "local-mail" / AGENCY / "messages").glob("*.eml")), "delivered despite refusing"

        # Without --yes it stops after the notice.
        dry, not_run = eval_quotes.run_evaluation(
            eval_quotes.EvalOptions(**{**options.__dict__, "yes": False}), allow_placeholder_model=True, echo=lines.append
        )
        assert dry.ok and not_run is None
        assert any(line.startswith("This will make real model calls for 3 inquiries") for line in lines)

        report, run = eval_quotes.run_evaluation(options, allow_placeholder_model=True, echo=lines.append)
        assert run is not None, lines
        by_key = {t.key: t for t in run.trackers}
        status = {key: {r.name: r.status for r in t.results} for key, t in by_key.items()}
        print("\n".join(lines))

        smith, vendor, patel = by_key["smith-first-trip"], by_key["wdtc-portal-notice"], by_key["patel-spring-break"]
        assert smith.outcome == "reply_pending" and patel.outcome == "reply_pending", (smith.outcome_detail, patel.outcome_detail)
        assert vendor.outcome == "no_agent_run", vendor.outcome_detail

        # Smith: the scripted agent's home turf — everything that applies passes.
        assert status["smith-first-trip"] == {
            "routed": PASS, "vendor_no_reply": NA, "right_recipient": PASS, "pdf_attached": PASS, "options_offered": PASS,
            "totals_consistent": PASS, "budget_respected": PASS, "prices_from_tools": PASS, "no_internal_leak": PASS,
            "awaiting_human": PASS,
        }, [r for r in smith.results if r.status == FAIL]
        # The vendor notice was filed and never answered.
        assert status["wdtc-portal-notice"]["routed"] == PASS and status["wdtc-portal-notice"]["vendor_no_reply"] == PASS
        assert status["wdtc-portal-notice"]["awaiting_human"] == PASS
        # The negative control: the scripted agent answered Anika Patel with Jane Smith's quote.
        patel_checks = {r.name: r for r in patel.results}
        assert patel_checks["right_recipient"].status == FAIL
        assert "doesn't name Anika" in patel_checks["right_recipient"].evidence and "'Smith'" in patel_checks["right_recipient"].evidence
        assert patel_checks["pdf_attached"].status == FAIL
        assert patel_checks["routed"].status == PASS and patel_checks["awaiting_human"].status == PASS

        # Evidence: the real attachment bytes (pinned), the PDF text, timings and usage.
        smith_pdf = smith.evidence.reply.attachments[0]
        assert smith_pdf.sha256_actual == smith_pdf.sha256_pinned and smith_pdf.pages == 5
        assert "Prepared for the Smith Family" in smith_pdf.text
        assert smith.timing["to_approval_ready_s"] is not None and smith.timing["queue_wait_s"] is not None
        assert smith.metrics["model_requests_est"] >= 6 and smith.metrics["tool_calls"] >= 9
        # The run parked at the approval still reports its usage, split into input and output.
        tokens_in, tokens_out = smith.metrics["tokens_input"], smith.metrics["tokens_output"]
        assert tokens_in > 0 and tokens_out > 0 and smith.metrics["tokens_total"] == tokens_in + tokens_out
        assert smith.evidence.customer_replies == 0

        # Nothing was approved or denied: both replies still wait in the approval queue.
        api = eval_quotes.Api(base_url)
        pending = api.json("/api/conversations/pending-approvals")["pending_approvals"]
        assert {row["conversation"]["conversation_id"] for row in pending} >= {smith.conversation_id, patel.conversation_id}
        assert not any(e["type"] in {"approval.granted", "approval.denied"} for t in run.trackers for e in t.events)

        # The report, results.json and per-inquiry evidence.
        out = run.out_dir
        results = json.loads((out / "results.json").read_text())
        assert [i["key"] for i in results["inquiries"]] == options.inquiries
        totals = results["totals"]
        assert totals["checks_fail"] >= 2 and totals["tokens_total"] == totals["tokens_input"] + totals["tokens_output"] > 0
        assert totals["cost"] == f"${(totals['tokens_input'] * 3.0 + totals['tokens_output'] * 15.0) / 1e6:,.4f}"
        markdown = (out / "report.md").read_text()
        assert "| patel-spring-break | reply awaiting approval |" in markdown and "**FAIL**" in markdown
        assert (out / "smith-first-trip" / "events.json").is_file()
        assert list((out / "smith-first-trip" / "attachments").glob("*.pdf"))
        assert any(line.startswith("Totals:") for line in lines)

        # Rerunnable: a second run gets its own conversation even though the inquiry is the same.
        _, rerun = eval_quotes.run_evaluation(
            eval_quotes.EvalOptions(**{**options.__dict__, "inquiries": ["smith-first-trip"]}),
            allow_placeholder_model=True,
            echo=lines.append,
        )
        assert rerun is not None and rerun.run_tag != run.run_tag
        again = rerun.trackers[0]
        assert again.outcome == "reply_pending" and again.conversation_id != smith.conversation_id
        assert all(r.status != FAIL for r in again.results), [r for r in again.results if r.status == FAIL]
        api.close()

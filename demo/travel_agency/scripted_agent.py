"""A scripted stand-in for the quoting agent — the demo's no-API-key rehearsal mode.

It makes the same tool calls ``operator/quote-workflow.skill.md`` asks for, reading the
real tool results (prices, the quote number, the rendered PDF's file_ref) to build each
next call. Used by ``rehearse.py`` (see the whole flow in the UI without a model key) and
by ``tests/test_demo_quote_workflow_e2e.py``. It proves the plumbing, not the judgement:
a real model decides the plan, the options and the wording.
"""

from __future__ import annotations

import json
import re
from typing import Any

from pydantic_ai.messages import (
    ModelMessage,
    ModelResponse,
    SystemPromptPart,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo

CUSTOMER = "jane.smith@example.com"
PARTY = {"adults": 2, "child_ages": [6, 9]}
ARRIVE, DEPART = "2027-07-08", "2027-07-13"


def _parsed(content: Any) -> Any:
    if isinstance(content, str):
        try:
            return json.loads(content)
        except ValueError:
            return content
    return content


def _find(node: Any, key: str) -> Any:
    if isinstance(node, dict):
        if key in node:
            return node[key]
        for value in node.values():
            found = _find(value, key)
            if found is not None:
                return found
    elif isinstance(node, list):
        for value in node:
            found = _find(value, key)
            if found is not None:
                return found
    return None


def _files(node: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if isinstance(node, dict):
        if isinstance(node.get("file_ref"), str):
            out.append(node)
        for value in node.values():
            out.extend(_files(value))
    elif isinstance(node, list):
        for value in node:
            out.extend(_files(value))
    return out


def _texts(messages: list[ModelMessage], info: AgentInfo) -> str:
    chunks = [info.instructions or ""]
    for message in messages:
        for part in getattr(message, "parts", []):
            if isinstance(part, (UserPromptPart, SystemPromptPart)):
                content = part.content
                chunks.extend([content] if isinstance(content, str) else [c for c in content if isinstance(c, str)])
    return "\n".join(chunks)


class QuoteAgentScript:
    """A deterministic stand-in for the quoting agent (see the module docstring)."""

    __name__ = "quote_agent_script"  # FunctionModel names its model after the function

    def __init__(self) -> None:
        self.results: dict[str, list[Any]] = {}
        self._seen: set[str] = set()
        self.called: list[str] = []
        self.agent_message_id: str | None = None
        self.tool_names: set[str] = set()

    def _harvest(self, messages: list[ModelMessage]) -> None:
        for message in messages:
            for part in getattr(message, "parts", []):
                if isinstance(part, ToolReturnPart) and part.tool_call_id not in self._seen:
                    self._seen.add(part.tool_call_id)
                    self.results.setdefault(part.tool_name, []).append(_parsed(part.content))

    def _call(self, tool: str, **args: Any) -> ToolCallPart:
        alias = tool.replace(".", "_")
        assert alias in self.tool_names, f"{tool} is not available to the agent ({sorted(self.tool_names)})"
        self.called.append(tool)
        return ToolCallPart(tool_name=alias, args=args)

    def _rate(self, resort_id: str) -> dict[str, Any]:
        return next(r for r in self.results["resorts_check_rates"] if isinstance(r, dict) and r.get("resort_id") == resort_id)

    def __call__(self, messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        self.tool_names = {tool.name for tool in info.function_tools}
        self._harvest(messages)
        if self.agent_message_id is None:
            match = re.search(r"\[INBOUND EMAIL · id ([0-9a-f]+)\]", _texts(messages, info))
            assert match, "the inbound email banner is missing from the prompt"
            self.agent_message_id = match.group(1)
        r = self.results

        if "email.reply" in self.called:  # resumed after the owner's decision on the reply
            if "crm.log_activity" not in self.called:
                quote = r["design_render_quote"][-1]
                return ModelResponse(parts=[self._call(
                    "crm.log_activity",
                    client_id=self.client_id,
                    kind="quote_sent",
                    summary="Proposal with 2 options sent (Polynesian / Caribbean Beach).",
                    quote_ref=_find(quote, "quote_ref"),
                    amount=_find(quote, "options")[0]["total"],
                )])
            return ModelResponse(parts=[TextPart("Sent the proposal to Jane Smith and logged it in the CRM.")])

        if "crm_find_client" not in r:
            return ModelResponse(parts=[self._call("crm.find_client", query=CUSTOMER)])
        if "crm_create_lead" not in r:
            return ModelResponse(parts=[self._call(
                "crm.create_lead",
                name="Jane Smith",
                email=CUSTOMER,
                summary="First Walt Disney World trip, July 8-13 2027, 2 adults + 2 kids (6, 9), from BOS, wants the monorail, ~$9k.",
            )])
        if "resorts_check_rates" not in r:  # one turn, four tools in parallel
            stay = {"check_in": ARRIVE, "nights": 5, **PARTY}
            return ModelResponse(parts=[
                self._call("resorts.check_rates", resort_id="polynesian", room_code="standard", **stay),
                self._call("resorts.check_rates", resort_id="caribbean-beach", room_code="standard", **stay),
                self._call("tickets.price_park_tickets", start_date="2027-07-09", days=4, **PARTY),
                self._call("flights.search_round_trips", origin="BOS", depart_date=ARRIVE, return_date=DEPART, **PARTY),
            ])
        if "crm_allocate_quote_ref" not in r:
            return ModelResponse(parts=[self._call("crm.allocate_quote_ref", client_id=self.client_id)])
        if "design_render_quote" not in r:
            tickets = r["tickets_price_park_tickets"][-1]["total"]
            flight = r["flights_search_round_trips"][-1]["options"][0]
            poly, cbr = self._rate("polynesian"), self._rate("caribbean-beach")

            def option(name: str, rate: dict[str, Any]) -> dict[str, Any]:
                return {
                    "name": name,
                    "resort_id": rate["resort_id"],
                    "resort": rate["resort"],
                    "room": rate["room"],
                    "tickets": "4-day base tickets",
                    "flights": f"{flight['carrier']} round trip BOS–MCO",
                    "line_items": [
                        {"category": "Resort", "description": f"{rate['resort']}, {rate['room']}, 5 nights (incl. tax)", "amount": rate["total"]},
                        {"category": "Tickets", "description": "4-day base tickets, 2 adults + 2 children", "amount": tickets},
                        {"category": "Flights", "description": f"{flight['carrier']} BOS–MCO round trip, 4 travelers", "amount": flight["total"]},
                    ],
                    "deposit_due": 200,
                }

            return ModelResponse(parts=[self._call(
                "design.render_quote",
                template_id="wdw-proposal",
                client_name="the Smith Family",
                trip={"title": "Your Walt Disney World Vacation", "start_date": ARRIVE, "end_date": DEPART,
                      "party": "2 adults + 2 children (ages 6, 9)", "party_size": 4},
                options=[option("Option A — Monorail Magic", poly), option("Option B — Skyliner Sweet Spot", cbr)],
                service_fee={"label": "Planning fee", "percent": 8, "minimum": 150, "maximum": 600},
                quote_ref=_find(r["crm_allocate_quote_ref"][-1], "quote_ref"),
                intro="Thank you for thinking of us for the kids' first Walt Disney World trip!",
                advisor={"name": "Sam Okoro", "email": "sam@castleandcompass.example", "phone": "(407) 555-0142"},
                save_to_drive_folder="Clients/Smith Family",
            )])
        if "drive_get_file" not in r:
            return ModelResponse(parts=[self._call("drive.get_file", file_id="lib-spotlight-polynesian")])

        proposal = next(f for f in _files(r["design_render_quote"][-1]) if f["mime_type"] == "application/pdf")
        spotlight = next(f for f in _files(r["drive_get_file"][-1]) if f["mime_type"] == "application/pdf")
        totals = [o["total"] for o in _find(r["design_render_quote"][-1], "options")]
        return ModelResponse(parts=[self._call(
            "email.reply",
            agent_message_id=self.agent_message_id,
            mode="send",
            body=f"Hi Jane, attached are two options: Option A ${totals[0]:,.2f}, Option B ${totals[1]:,.2f}. — Sam",
            body_html=(
                "<p>Hi Jane,</p><p>Here are two ways to do the kids' first trip:</p>"
                f"<ul><li>Option A — Monorail Magic: <strong>${totals[0]:,.2f}</strong></li>"
                f"<li>Option B — Skyliner Sweet Spot: <strong>${totals[1]:,.2f}</strong></li></ul>"
                "<p>Reply with the one you love and we'll hold it. — Sam</p>"
            ),
            attachments=[{"file_ref": proposal["file_ref"]}, {"file_ref": spotlight["file_ref"]}],
        )])

    @property
    def client_id(self) -> str:
        return _find(self.results["crm_create_lead"][-1], "client_id")


async def classify_stand_in(spec: Any, text: str, *, tenant_id: str | None = None) -> list[str]:
    """Stand-in for the classifier model: the program still decides what the tags do."""
    lowered = text.lower()
    if "travel professional" in lowered:
        return ["vendor_notice"]
    if any(word in lowered for word in ("quote", "vacation", "trip")):
        return ["quote_request"]
    return ["other"]

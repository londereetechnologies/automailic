"""The quote workflow as a ``workflow.propose`` payload.

This is what a good setup conversation produces from ``operator/teach-quote-workflow.md``:
the skill (``operator/quote-workflow.skill.md``) plus three mailbox-program steps. It is
used by ``setup_demo.py --preconfigure`` and the end-to-end test, which both install it
through the same propose → approve → activate path the setup assistant uses.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

DEMO = Path(__file__).resolve().parent
SKILL_ID = "wdw-quotes"
FOLDERS = ("Quotes", "Vendors")

# Internal writes the procedure needs on every run; they only touch the agency's own
# systems, so the owner allowed them without asking. Email sends are NOT in this list.
AUTO_APPROVED = [
    "design.render_quote",
    "crm.create_lead",
    "crm.allocate_quote_ref",
    "crm.log_activity",
    "memory.remember",
    "memory.relate",
]


def quote_workflow_payload() -> dict[str, Any]:
    from automailic.skill_import import parse_skill_md

    parsed = parse_skill_md((DEMO / "operator" / "quote-workflow.skill.md").read_text(encoding="utf-8"))
    return {
        "name": "Walt Disney World quotes",
        "summary": [
            "Starts by itself when a customer emails asking us to plan or price a vacation.",
            "Looks the family up in the client system and agency memory (internal notes stay internal).",
            "Prices resort, park tickets, dining and flights with our tools, and tries at least one money-saving alternative.",
            "Builds 2–3 options with our planning fee (8%, minimum $150, maximum $600), renders the proposal with our "
            "Walt Disney World template, and files a copy in the client's Drive folder.",
            "Attaches the resort spotlights and any offer flyer, and writes a short reply from the client's advisor.",
            "Every reply waits for your approval; documents, CRM notes and memories are saved without asking.",
        ],
        "skill": {
            "id": SKILL_ID,
            "name": parsed.name,
            "description": parsed.description,
            "instructions": parsed.instructions,
            "activates": list(parsed.activates),
        },
        "steps": [
            {
                "name": "Classify inbound",
                "step": {
                    "description": "Sort what arrives so each kind of mail gets the right handling.",
                    "when": {"folder": "Inbox"},
                    "do": [
                        {
                            "classify": {
                                "name": "inbound-triage",
                                "multi_label": False,
                                "classes": {
                                    "quote_request": (
                                        "A customer (new or returning) asking us to plan or price a NEW vacation: "
                                        "dates or a date window, who is travelling, where they want to go."
                                    ),
                                    "booking_question": (
                                        "A client asking about, changing or adding to a trip that is already booked."
                                    ),
                                    "vendor_notice": (
                                        "Mail from a supplier or partner (Disney, airlines, insurers, transfer "
                                        "companies) about systems, policies or agent promotions."
                                    ),
                                    "other": "Anything else.",
                                },
                            }
                        }
                    ],
                },
            },
            {
                "name": "Vendor notices",
                "step": {
                    "description": "Supplier mail is filed for the team to read; no reply needed.",
                    "when": {"tag": "vendor_notice"},
                    "do": [{"move": "Vendors"}, {"set": {"assistant": "off"}}, "stop"],
                },
            },
            {
                "name": "Quote requests",
                "step": {
                    "description": "Price the trip, build the proposal PDF, attach brochures, and send the reply for approval.",
                    "when": {"tag": "quote_request"},
                    "do": [
                        {"move": "Quotes"},
                        {"set": {"skills": [SKILL_ID], "auto_approve_tools": list(AUTO_APPROVED)}},
                    ],
                },
            },
        ],
        "reply_mode": "approve_each",
    }

"""Inbound emails for the Castle & Compass demo.

Each inquiry exercises a different part of the quoting workflow:

* ``smith-first-trip``     new family, budget + "monorail" preference → 2–3 options, offers, flights
* ``garcia-thanksgiving``  returning client → CRM history + segmented memory (internal notes must not leak),
                           6 travelers → two rooms, Park Hopper, no flights
* ``lee-budget-getaway``   "cheapest possible" → date-flex optimisation (offers, value season, cheap flight days)
* ``carter-honeymoon``     splurge → Deluxe resorts, dining plan, Summer Savings offer
* ``patel-spring-break``   lost lead returning with a hard budget → value-first options
* ``wdtc-portal-notice``   vendor notice — NOT a quote request (the workflow must not fire)
"""

from __future__ import annotations

from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import format_datetime, make_msgid

AGENCY_ADDRESS = "quotes@castleandcompass.example"

INQUIRIES: dict[str, dict[str, str]] = {
    "smith-first-trip": {
        "from": "Jane Smith <jane.smith@example.com>",
        "subject": "Quote request: Disney World trip for our family (July 2027)",
        "body": (
            "Hi there,\n\n"
            "My husband and I are planning our kids' first trip to Walt Disney World next summer and a "
            "friend recommended you. We're hoping to go around July 8-13, 2027 (5 nights), flying from "
            "Boston. The kids will be 6 and 9.\n\n"
            "We'd love to stay somewhere with easy access to Magic Kingdom - the monorail sounds amazing - "
            "but we're trying to keep the whole trip (flights included) under about $9,000. We'd like 4 "
            "days in the parks. Not sure about the dining plan - is it worth it for us?\n\n"
            "Could you put together a quote with a couple of options?\n\n"
            "Thanks so much!\n"
            "Jane Smith\n"
            "(617) 555-0123\n"
        ),
    },
    "garcia-thanksgiving": {
        "from": "Maria Garcia <maria.garcia@example.net>",
        "subject": "Back for more magic - Thanksgiving 2027?",
        "body": (
            "Hi Priya!\n\n"
            "We still talk about our Coronado Springs trip from 2025 - the kids haven't stopped asking when "
            "we're going back. We're thinking Thanksgiving week this year, arriving Saturday November 20, "
            "2027 for 5 nights. This time my parents want to come too, so it's the four of us plus Grandma "
            "Rosa and Grandpa Carlos.\n\n"
            "We'll drive down from Atlanta again, so no flights. Could we do park hoppers this time? Sofia "
            "really wants to do EPCOT dinners. We'd love a quote when you have a chance - and if there's a "
            "way to spread out the payments, that would really help.\n\n"
            "Thanks!\n"
            "Maria\n"
        ),
    },
    "lee-budget-getaway": {
        "from": "Jordan Lee <jordan.lee@example.com>",
        "subject": "Cheapest 3-night Disney trip in late August?",
        "body": (
            "Hey,\n\n"
            "My partner and I want to do a quick Disney World trip - 3 nights sometime in the last two weeks "
            "of August 2027. We're flying out of Chicago (O'Hare) and we're flexible on exact dates. Two "
            "adults, no kids. We only need 2 days in the parks and we don't need anything fancy. No dining "
            "plan please.\n\n"
            "What's the cheapest you can do?\n\n"
            "- Jordan\n"
        ),
    },
    "carter-honeymoon": {
        "from": "Emily Carter <emily.carter@example.com>",
        "subject": "Disney honeymoon - September 2027",
        "body": (
            "Hello!\n\n"
            "My fiance Noah and I are getting married on September 18, 2027 and we'd love to spend our "
            "honeymoon at Walt Disney World - 6 nights starting September 20, flying from Seattle. We're "
            "happy to splurge on the resort (something romantic - maybe the Grand Floridian or the "
            "Polynesian?) and we'd like the dining plan so we can enjoy some nice dinners. Four park days "
            "with park hoppers, please.\n\n"
            "Could you send us a proposal?\n\n"
            "Emily & Noah\n"
        ),
    },
    "patel-spring-break": {
        "from": "Anika Patel <anika.patel@example.com>",
        "subject": "Trying again - spring break 2027",
        "body": (
            "Hi,\n\n"
            "You sent us a quote last year but we didn't end up going. We'd like to try again for spring "
            "break: March 20-25, 2027, the four of us (kids are 8 and 12), flying from Philadelphia. We "
            "really need to keep it under $6,000 total this time, so the less fancy the better - we just "
            "want the kids to have a great time in the parks.\n\n"
            "Thank you,\n"
            "Anika Patel\n"
        ),
    },
    "wdtc-portal-notice": {
        "from": "Walt Disney Travel Company Agent Support <agentsupport@wdtc.example>",
        "subject": "Scheduled maintenance: agent booking portal, October 3",
        "body": (
            "Dear Travel Professional,\n\n"
            "The travel agent booking portal will be unavailable on Saturday, October 3 from 1:00 to 5:00 "
            "AM ET for scheduled maintenance. Existing reservations are not affected. Please plan any "
            "time-sensitive bookings accordingly.\n\n"
            "Thank you for your partnership,\n"
            "Agent Support\n"
        ),
    },
}


def build_message(key: str, *, to: str = AGENCY_ADDRESS, when: datetime | None = None) -> EmailMessage:
    """Build the RFC 822 message for one inquiry."""
    spec = INQUIRIES[key]
    message = EmailMessage()
    message["From"] = spec["from"]
    message["To"] = to
    message["Subject"] = spec["subject"]
    message["Date"] = format_datetime(when or datetime.now(timezone.utc))
    domain = spec["from"].rsplit("@", 1)[-1].rstrip(">")
    message["Message-ID"] = make_msgid(idstring=key, domain=domain)
    message.set_content(spec["body"])
    return message

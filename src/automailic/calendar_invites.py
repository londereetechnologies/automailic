"""Calendar invite (ICS) parsing + agentic scheduling primitives (T05.B2).

We are a mail *client*, not a calendar server: this module integrates the
provider's calendar (Microsoft Graph) for free/busy and invite RSVP, and parses
inbound ``text/calendar`` parts into structured invite data the agent can reason
about. It deliberately does NOT store or reimplement a calendar — the user
already has one, and the agentic tools drive it.
"""

from __future__ import annotations

from datetime import date, datetime, timezone

from pydantic import BaseModel, ConfigDict


class InviteParty(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: str | None = None
    name: str | None = None


class CalendarInvite(BaseModel):
    model_config = ConfigDict(extra="forbid")

    uid: str | None = None
    summary: str | None = None
    location: str | None = None
    status: str | None = None
    method: str | None = None  # REQUEST / CANCEL / REPLY (VCALENDAR METHOD)
    organizer: InviteParty | None = None
    attendees: list[InviteParty] = []
    starts_at: datetime | None = None
    ends_at: datetime | None = None


def _unfold(text: str) -> list[str]:
    """RFC 5545 line unfolding: lines starting with space/tab continue the prior."""
    lines: list[str] = []
    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if raw[:1] in (" ", "\t") and lines:
            lines[-1] += raw[1:]
        else:
            lines.append(raw)
    return lines


def _split_property(line: str) -> tuple[str, dict[str, str], str] | None:
    """Parse ``NAME;PARAM=VAL:VALUE`` → (name, params, value)."""
    if ":" not in line:
        return None
    head, value = line.split(":", 1)
    parts = head.split(";")
    name = parts[0].upper()
    params: dict[str, str] = {}
    for param in parts[1:]:
        if "=" in param:
            key, val = param.split("=", 1)
            params[key.upper()] = val
    return name, params, value


def _parse_dt(value: str) -> datetime | None:
    value = value.strip()
    try:
        if value.endswith("Z"):
            return datetime.strptime(value, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        if "T" in value:
            return datetime.strptime(value, "%Y%m%dT%H%M%S")
        parsed_date = datetime.strptime(value, "%Y%m%d")
        return parsed_date
    except ValueError:
        return None


def _party(params: dict[str, str], value: str) -> InviteParty:
    email = value.strip()
    if email.lower().startswith("mailto:"):
        email = email[len("mailto:"):]
    return InviteParty(email=email or None, name=params.get("CN"))


def parse_ics(text: str) -> CalendarInvite | None:
    """Parse the first VEVENT in an ICS document into a ``CalendarInvite``.

    Returns ``None`` when *text* has no VEVENT.
    """
    if "BEGIN:VEVENT" not in (text or ""):
        return None
    invite = CalendarInvite()
    attendees: list[InviteParty] = []
    in_event = False
    for line in _unfold(text):
        parsed = _split_property(line)
        if parsed is None:
            continue
        name, params, value = parsed
        if name == "METHOD":
            invite.method = value.strip().upper()
        if name == "BEGIN" and value.strip().upper() == "VEVENT":
            in_event = True
            continue
        if name == "END" and value.strip().upper() == "VEVENT":
            break
        if not in_event:
            continue
        if name == "UID":
            invite.uid = value.strip()
        elif name == "SUMMARY":
            invite.summary = value.strip()
        elif name == "LOCATION":
            invite.location = value.strip()
        elif name == "STATUS":
            invite.status = value.strip().upper()
        elif name == "DTSTART":
            invite.starts_at = _parse_dt(value)
        elif name == "DTEND":
            invite.ends_at = _parse_dt(value)
        elif name == "ORGANIZER":
            invite.organizer = _party(params, value)
        elif name == "ATTENDEE":
            attendees.append(_party(params, value))
    invite.attendees = attendees
    return invite

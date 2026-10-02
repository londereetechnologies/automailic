from __future__ import annotations

from datetime import datetime, timezone

from automailic.calendar_invites import parse_ics

SAMPLE_ICS = """BEGIN:VCALENDAR
METHOD:REQUEST
BEGIN:VEVENT
UID:evt-123@example.com
SUMMARY:Project sync
LOCATION:Room 4B
STATUS:CONFIRMED
DTSTART:20260615T090000Z
DTEND:20260615T100000Z
ORGANIZER;CN=Alice Organizer:mailto:alice@example.com
ATTENDEE;CN=Bob Attendee:mailto:bob@example.com
ATTENDEE:mailto:carol@example.com
END:VEVENT
END:VCALENDAR
"""


def test_parse_ics_extracts_structured_invite() -> None:
    invite = parse_ics(SAMPLE_ICS)
    assert invite is not None
    assert invite.uid == "evt-123@example.com"
    assert invite.summary == "Project sync"
    assert invite.location == "Room 4B"
    assert invite.status == "CONFIRMED"
    assert invite.method == "REQUEST"
    assert invite.starts_at == datetime(2026, 6, 15, 9, 0, tzinfo=timezone.utc)
    assert invite.ends_at == datetime(2026, 6, 15, 10, 0, tzinfo=timezone.utc)
    assert invite.organizer is not None
    assert invite.organizer.email == "alice@example.com"
    assert invite.organizer.name == "Alice Organizer"
    assert [a.email for a in invite.attendees] == ["bob@example.com", "carol@example.com"]
    assert invite.attendees[0].name == "Bob Attendee"


def test_parse_ics_handles_folded_lines() -> None:
    folded = (
        "BEGIN:VEVENT\r\n"
        "SUMMARY:A very long summary that the producer\r\n"
        "  wrapped across two lines\r\n"
        "END:VEVENT\r\n"
    )
    invite = parse_ics(folded)
    assert invite is not None
    assert invite.summary == "A very long summary that the producer wrapped across two lines"


def test_parse_ics_returns_none_without_vevent() -> None:
    assert parse_ics("BEGIN:VCALENDAR\nEND:VCALENDAR") is None
    assert parse_ics("") is None

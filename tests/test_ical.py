import logging
from datetime import UTC, date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from sorbonne_mcp import ical

FIXTURES = Path(__file__).parent / "fixtures" / "school"
PARIS = ZoneInfo("Europe/Paris")


def _parse(name: str) -> list[ical.IcsEvent]:
    return ical.parse_ics((FIXTURES / name).read_bytes(), PARIS)


def _wrap(*vevents: str) -> bytes:
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//test//EN", *vevents, "END:VCALENDAR"]
    return ("\r\n".join(lines) + "\r\n").encode()


def test_moodle_export_parsed() -> None:
    first, second = _parse("moodle.ics")
    assert first.uid == "1234@moodle.example"
    assert first.key == "1234@moodle.example"
    assert first.recurrence_id is None
    assert first.summary == "Homework 3 is due"
    assert first.categories == ("MATHS101",)
    assert first.start == datetime(2026, 12, 3, 22, 59, tzinfo=UTC)
    assert first.end == datetime(2026, 12, 3, 22, 59, tzinfo=UTC)
    assert first.recurring is False
    assert first.cancelled is False
    assert first.description == "Submit the third problem set."
    assert second.categories == ("PHYS201",)
    assert second.description == "Online quiz, 30 minutes."


def test_series_master_and_override_keys() -> None:
    master, override = _parse("zimbra_series.ics")
    assert master.key == "class-1@mail.example"
    assert master.recurring is True
    assert master.recurrence_id is None
    assert override.recurrence_id is not None
    assert override.key == f"class-1@mail.example#{override.recurrence_id}"
    assert override.recurring is False
    assert master.location == "Room B12"
    # The override moves the 14 December class from 09:00 to 10:00 Paris time.
    assert override.recurrence_id == "2026-12-14T08:00:00+00:00"
    assert override.start == datetime(2026, 12, 14, 9, 0, tzinfo=UTC)


def test_tzid_converted_to_utc() -> None:
    master = _parse("zimbra_series.ics")[0]
    assert master.start == datetime(2026, 12, 7, 8, 0, tzinfo=UTC)
    assert master.end == datetime(2026, 12, 7, 9, 30, tzinfo=UTC)
    assert master.start.utcoffset() == UTC.utcoffset(None)


def test_cancelled_flag() -> None:
    timed, cancelled = _parse("zimbra_oneoff.ics")
    assert timed.cancelled is False
    assert timed.start == datetime(2026, 12, 15, 13, 0, tzinfo=UTC)
    assert cancelled.cancelled is True
    assert cancelled.summary == "Seminar (cancelled)"


def test_all_day_is_date() -> None:
    body = _wrap(
        "BEGIN:VEVENT",
        "UID:holiday-1@mail.example",
        "SUMMARY:Winter break",
        "DTSTART;VALUE=DATE:20261219",
        "DTEND;VALUE=DATE:20261220",
        "END:VEVENT",
    )
    (event,) = ical.parse_ics(body, PARIS)
    assert event.start == date(2026, 12, 19)
    assert not isinstance(event.start, datetime)
    assert event.end == date(2026, 12, 20)


def test_floating_time_read_in_default_zone() -> None:
    body = _wrap(
        "BEGIN:VEVENT",
        "UID:float-1@mail.example",
        "SUMMARY:Tutorial",
        "DTSTART:20261207T090000",
        "END:VEVENT",
    )
    (event,) = ical.parse_ics(body, PARIS)
    assert event.start == datetime(2026, 12, 7, 8, 0, tzinfo=UTC)
    assert event.end is None


def test_duration_gives_end() -> None:
    body = _wrap(
        "BEGIN:VEVENT",
        "UID:dur-1@mail.example",
        "SUMMARY:Lab",
        "DTSTART:20261207T090000Z",
        "DURATION:PT2H",
        "END:VEVENT",
    )
    (event,) = ical.parse_ics(body, PARIS)
    assert event.end == datetime(2026, 12, 7, 11, 0, tzinfo=UTC)


def test_rdate_counts_as_recurring() -> None:
    body = _wrap(
        "BEGIN:VEVENT",
        "UID:rdate-1@mail.example",
        "SUMMARY:Lab",
        "DTSTART:20261207T090000Z",
        "RDATE:20261214T090000Z",
        "END:VEVENT",
    )
    assert ical.parse_ics(body, PARIS)[0].recurring is True


def test_events_without_uid_or_dtstart_are_skipped() -> None:
    body = _wrap(
        "BEGIN:VEVENT",
        "SUMMARY:No uid",
        "DTSTART:20261207T090000Z",
        "END:VEVENT",
        "BEGIN:VEVENT",
        "UID:nostart-1@mail.example",
        "SUMMARY:No start",
        "END:VEVENT",
        "BEGIN:VEVENT",
        "UID:ok-1@mail.example",
        "SUMMARY:Fine",
        "DTSTART:20261207T090000Z",
        "END:VEVENT",
    )
    assert [e.uid for e in ical.parse_ics(body, PARIS)] == ["ok-1@mail.example"]


def test_unreadable_dates_do_not_sink_the_feed() -> None:
    body = _wrap(
        "BEGIN:VEVENT",
        "UID:bad-start-1@mail.example",
        "DTSTART:garbage",
        "END:VEVENT",
        "BEGIN:VEVENT",
        "UID:bad-end-1@mail.example",
        "DTSTART:20261207T090000Z",
        "DTEND:garbage",
        "END:VEVENT",
        "BEGIN:VEVENT",
        "UID:bad-rid-1@mail.example",
        "RECURRENCE-ID:garbage",
        "DTSTART:20261207T090000Z",
        "END:VEVENT",
    )
    events = ical.parse_ics(body, PARIS)
    assert [(e.uid, e.end) for e in events] == [("bad-end-1@mail.example", None)]


def _event_lines(uid: str, *extra: str) -> list[str]:
    return ["BEGIN:VEVENT", f"UID:{uid}", *extra, "END:VEVENT"]


@pytest.mark.parametrize(
    "repeated",
    [
        ["DTSTART:20261208T090000Z"],
        ["DTEND:20261207T100000Z", "DTEND:20261207T110000Z"],
        ["SUMMARY:SECRET-TEXT", "SUMMARY:SECRET-TEXT-2"],
        ["UID:dup-uid@mail.example"],
        ["RECURRENCE-ID:20261207T090000Z", "RECURRENCE-ID:20261208T090000Z"],
    ],
)
def test_repeated_property_skips_only_that_event(
    repeated: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    body = _wrap(
        *_event_lines("bad-1@mail.example", "DTSTART:20261207T090000Z", *repeated),
        *_event_lines("ok-1@mail.example", "DTSTART:20261207T090000Z"),
    )
    with caplog.at_level(logging.WARNING, logger="sorbonne_mcp.ical"):
        events = ical.parse_ics(body, PARIS)
    assert [e.uid for e in events] == ["ok-1@mail.example"]
    (record,) = caplog.records
    assert "skipped 1 malformed calendar events" in record.getMessage()
    assert "SECRET-TEXT" not in record.getMessage()
    assert "mail.example" not in record.getMessage()


@pytest.mark.parametrize(
    "overflowing",
    [
        ["DTSTART:99991231T230000Z", "DURATION:P2D"],
        ["DTSTART:20261207T090000Z", "DTEND;TZID=America/New_York:99991231T230000"],
        ["DTSTART;TZID=America/New_York:99991231T230000"],
    ],
)
def test_date_overflow_skips_only_that_event(
    overflowing: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    body = _wrap(
        *_event_lines("far-1@mail.example", *overflowing),
        *_event_lines("ok-1@mail.example", "DTSTART:20261207T090000Z"),
    )
    with caplog.at_level(logging.WARNING, logger="sorbonne_mcp.ical"):
        events = ical.parse_ics(body, PARIS)
    assert [e.uid for e in events] == ["ok-1@mail.example"]
    (record,) = caplog.records
    assert "OverflowError=1" in record.getMessage()


def test_no_warning_when_nothing_is_skipped(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="sorbonne_mcp.ical"):
        _parse("zimbra_series.ics")
    assert caplog.records == []


def test_malformed_vtimezone_raises_fixed_text() -> None:
    body = _wrap(
        "BEGIN:VTIMEZONE",
        "TZID:Broken/Zone",
        "BEGIN:STANDARD",
        "DTSTART:19701025T030000",
        "RRULE:BYMONTH=10",
        "TZOFFSETFROM:+0200",
        "TZOFFSETTO:+0100",
        "END:STANDARD",
        "END:VTIMEZONE",
        *_event_lines("tz-1@mail.example", "DTSTART;TZID=Broken/Zone:20261207T090000"),
    )
    with pytest.raises(ValueError) as excinfo:
        ical.parse_ics(body, PARIS)
    assert str(excinfo.value) == "not an iCalendar document"
    assert excinfo.value.__cause__ is None


def test_tzid_naming_a_directory_raises_fixed_text() -> None:
    body = _wrap(*_event_lines("dir-1@mail.example", "DTSTART;TZID=Europe:20261207T090000"))
    with pytest.raises(ValueError) as excinfo:
        ical.parse_ics(body, PARIS)
    assert str(excinfo.value) == "not an iCalendar document"


def test_unknown_tzid_is_read_in_default_zone() -> None:
    body = _wrap(*_event_lines("tz-2@mail.example", "DTSTART;TZID=Nowhere/Land:20261207T090000"))
    (event,) = ical.parse_ics(body, PARIS)
    assert event.start == datetime(2026, 12, 7, 8, 0, tzinfo=UTC)


def test_description_cut_at_4000() -> None:
    body = _wrap(
        "BEGIN:VEVENT",
        "UID:long-1@mail.example",
        "SUMMARY:Long",
        "DTSTART:20261207T090000Z",
        "DESCRIPTION:" + "x" * 5000,
        "END:VEVENT",
    )
    assert len(ical.parse_ics(body, PARIS)[0].description) == 4000


def test_recurrence_never_expanded() -> None:
    assert len(_parse("zimbra_series.ics")) == 2


@pytest.mark.parametrize(
    "body",
    [
        b"<html><body>Please sign in SECRET-TEXT</body></html>",
        b"",
        b"\xff\xfe\x00garbage",
        b"BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nSECRET-TEXT",
        b"BEGIN:VEVENT\r\nUID:x\r\nEND:VEVENT\r\n",
    ],
)
def test_not_ical_raises_fixed_text(body: bytes) -> None:
    with pytest.raises(ValueError) as excinfo:
        ical.parse_ics(body, PARIS)
    assert str(excinfo.value) == "not an iCalendar document"
    assert "SECRET-TEXT" not in repr(excinfo.value)
    assert excinfo.value.__cause__ is None
    assert excinfo.value.__context__ is None or excinfo.value.__suppress_context__

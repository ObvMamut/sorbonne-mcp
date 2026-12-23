"""ICS parsing for the Moodle calendar export and the Zimbra CalDAV calendar.

Recurring series are never expanded: a master and each of its overrides come back as separate
events, and the consumer keys them with `IcsEvent.key`. EXDATE and RANGE=THISANDFUTURE are not
interpreted, so consumers see the master and its overrides only.
"""

from __future__ import annotations

import logging
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import icalendar

log = logging.getLogger(__name__)

_DESCRIPTION_LIMIT = 4000
_NOT_ICAL = "not an iCalendar document"
# What icalendar, dateutil and the tz lookup raise on malformed input. icalendar's own error
# classes are ValueErrors, a TZID naming a directory raises IsADirectoryError (an OSError) and a
# date at the end of year 9999 plus a duration or a zone offset raises OverflowError.
_MALFORMED = (ValueError, TypeError, AttributeError, KeyError, OSError, OverflowError)


@dataclass(frozen=True)
class IcsEvent:
    """Timed values are aware UTC; an all-day `start` or `end` is a plain date."""

    uid: str
    recurrence_id: str | None
    summary: str
    start: datetime | date
    end: datetime | date | None
    recurring: bool
    cancelled: bool
    categories: tuple[str, ...]
    location: str
    description: str

    @property
    def key(self) -> str:
        if self.recurrence_id is None:
            return self.uid
        return f"{self.uid}#{self.recurrence_id}"


def parse_ics(body: bytes, default_tz: ZoneInfo) -> list[IcsEvent]:
    """Parse the VEVENTs of one calendar. Floating times are read in `default_tz`.

    A time with a TZID that is neither defined in the document nor a known zone is read in
    `default_tz` as well. A document that cannot be parsed as a whole raises
    `ValueError("not an iCalendar document")`. A malformed VEVENT is skipped and counted in one
    warning (exception class names only), and the other events are returned.
    """
    try:
        calendar = icalendar.Calendar.from_ical(body)
    except _MALFORMED:
        # The parser's messages quote the body, so none of it is carried along.
        raise ValueError(_NOT_ICAL) from None
    if not isinstance(calendar, icalendar.Calendar):
        raise ValueError(_NOT_ICAL)
    events: list[IcsEvent] = []
    skipped: Counter[str] = Counter()
    for component in calendar.walk("VEVENT"):
        try:
            event = _event(component, default_tz)
        except _MALFORMED as exc:
            skipped[type(exc).__name__] += 1
            continue
        if event is not None:
            events.append(event)
    if skipped:
        log.warning(
            "skipped %d malformed calendar events (%s)",
            sum(skipped.values()),
            ", ".join(f"{name}={count}" for name, count in sorted(skipped.items())),
        )
    return events


def _event(component: Any, default_tz: ZoneInfo) -> IcsEvent | None:
    uid = str(_single(component, "UID") or "").strip()
    start = _value(component, "DTSTART", default_tz)
    if not uid or start is None:
        return None
    recurrence_id = None
    if "RECURRENCE-ID" in component:
        moved_from = _value(component, "RECURRENCE-ID", default_tz)
        if moved_from is None:
            # An override whose id is unreadable would be keyed like its master.
            return None
        recurrence_id = moved_from.isoformat()
    return IcsEvent(
        uid=uid,
        recurrence_id=recurrence_id,
        summary=str(_single(component, "SUMMARY") or ""),
        start=start,
        end=_end(component, start, default_tz),
        recurring="RRULE" in component or "RDATE" in component,
        cancelled=str(_single(component, "STATUS") or "").upper() == "CANCELLED",
        categories=tuple(str(category) for category in component.categories),
        location=str(_single(component, "LOCATION") or ""),
        description=str(_single(component, "DESCRIPTION") or "")[:_DESCRIPTION_LIMIT],
    )


def _single(component: Any, name: str) -> Any:
    """The property, or None when absent. A repeated property makes the event malformed."""
    prop = component.get(name)
    if isinstance(prop, list):
        raise ValueError("repeated property")
    return prop


def _end(component: Any, start: datetime | date, default_tz: ZoneInfo) -> datetime | date | None:
    end = _value(component, "DTEND", default_tz)
    if end is not None:
        return end
    try:
        raw = _single(component, "DURATION")
        duration = raw.dt if raw is not None else None
    except icalendar.error.BrokenCalendarProperty:
        return None
    return start + duration if isinstance(duration, timedelta) else None


def _value(component: Any, name: str, default_tz: ZoneInfo) -> datetime | date | None:
    """A date or time property, or None when it is absent or unreadable."""
    prop = _single(component, name)
    if prop is None:
        return None
    try:
        return _normalize(prop.dt, default_tz)
    except icalendar.error.BrokenCalendarProperty:
        return None


def _normalize(value: datetime | date, default_tz: ZoneInfo) -> datetime | date:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=default_tz)
        return value.astimezone(UTC)
    return value

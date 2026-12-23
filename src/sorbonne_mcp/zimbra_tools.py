"""The Zimbra tools. Each method is one tool; its docstring is what the model reads.

Arguments are checked before the client is opened, so a bad one never costs a login.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import date, datetime, time, timedelta

from mcp.server.fastmcp.exceptions import ToolError

from sorbonne_mcp._text import one_line, wrap_untrusted
from sorbonne_mcp.ical import IcsEvent, parse_ics
from sorbonne_mcp.server import App, check_range, parse_day
from sorbonne_mcp.zimbra import MailHeader, search_query_ok

_MAIL = "Zimbra mail"
_CALENDAR = "Zimbra calendar"


def _sender(header: MailHeader) -> str:
    """The display name with the address, so a spoofed name is visible."""
    name, addr = one_line(header.sender), one_line(header.sender_addr)
    return f"{name} <{addr}>" if addr and addr != name.lower() else name


class ZimbraTools:
    def __init__(self, app: App) -> None:
        self._app = app

    def read_tools(self) -> list[Callable[..., Awaitable[str]]]:
        return [
            self.zimbra_folders,
            self.zimbra_search,
            self.zimbra_get,
            self.zimbra_download_attachment,
            self.zimbra_calendar,
        ]

    async def zimbra_folders(self) -> str:
        """List the mail folders."""
        async with self._app.zimbra() as zimbra:
            folders = await zimbra.folders()
        return wrap_untrusted(_MAIL, "\n".join(one_line(name) for name in folders))

    async def zimbra_search(
        self,
        query: str = "",
        folder: str = "INBOX",
        since: str | None = None,
        unread_only: bool = False,
        max_results: int = 20,
    ) -> str:
        """List mail in one folder, newest first (1 to 50). `query` is text to find anywhere in
        the message, up to 100 characters; empty lists everything. `since` is YYYY-MM-DD. A uid
        only means something together with its folder. Reading never marks mail as read."""
        if query and not search_query_ok(query):
            raise ToolError("query must be at most 100 characters, on one line")
        day = parse_day(since, "since") if since else None
        check_range(max_results, "max_results", 1, 50)
        async with self._app.zimbra() as zimbra:
            headers = await zimbra.search(
                query, max_results, folder=folder, since=day, unread=unread_only
            )
        if not headers:
            return "No mail found."
        return wrap_untrusted(
            _MAIL,
            "\n".join(
                f"uid={h.uid} | {self._app.when(h.received)} | {'read' if h.seen else 'unread'}"
                f" | From: {_sender(h)} | Subject: {one_line(h.subject)}"
                for h in headers
            ),
        )

    async def zimbra_get(self, uid: int, folder: str = "INBOX") -> str:
        """Read one message, by the uid and folder zimbra_search gave."""
        async with self._app.zimbra() as zimbra:
            mail = await zimbra.message(uid, folder)
        lines = [
            f"From: {_sender(mail.header)}",
            f"To: {one_line(mail.to)}",
            *([f"Cc: {one_line(mail.cc)}"] if mail.cc else []),
            *([f"Reply-To: {one_line(mail.reply_to)}"] if mail.reply_to else []),
            f"Date: {self._app.when(mail.header.received)}",
            f"Subject: {one_line(mail.header.subject)}",
            "",
            mail.text or "(no text)",
        ]
        if mail.truncated_chars:
            lines.append(f"[{mail.truncated_chars} more characters not shown]")
        if mail.attachments:
            lines += ["", "Attachments:"]
            lines += [f"{n}. {one_line(name)}" for n, name in enumerate(mail.attachments, start=1)]
        return wrap_untrusted(_MAIL, "\n".join(lines))

    async def zimbra_download_attachment(
        self, uid: int, position: int, folder: str = "INBOX"
    ) -> str:
        """Download one attachment of a message, by its number in zimbra_get's list."""
        async with self._app.zimbra() as zimbra:
            name, content = await zimbra.attachment(uid, position, folder)
        return self._app.files.deliver(name, content)

    async def zimbra_calendar(self, start: str | None = None, days: int = 14) -> str:
        """List calendar entries over `days` days (1 to 366) from `start` (YYYY-MM-DD, default
        today). A repeating entry is listed once, with the date its series began, not once per
        occurrence."""
        check_range(days, "days", 1, 366)
        tz = self._app.tz
        first = parse_day(start, "start") if start else self._app.clock().astimezone(tz).date()
        begin = datetime.combine(first, time(), tz)
        end = begin + timedelta(days=days)
        async with self._app.zimbra() as zimbra:
            objects = await zimbra.calendar_objects(begin, end)
        events: list[IcsEvent] = []
        unreadable = 0
        for body in objects:
            try:
                events += parse_ics(body, tz)
            except ValueError:
                unreadable += 1
        shown = [e for e in events if e.recurring or self._overlaps(e, begin, end)]
        lines = [self._event_line(e) for e in sorted(shown, key=lambda e: self._moment(e.start))]
        if unreadable:
            lines.append(f"({unreadable} entries could not be read)")
        if not lines:
            return "No calendar entries in that period."
        return wrap_untrusted(_CALENDAR, "\n".join(lines))

    def _moment(self, value: datetime | date) -> datetime:
        if isinstance(value, datetime):
            return value
        return datetime.combine(value, time(), self._app.tz)

    def _overlaps(self, event: IcsEvent, begin: datetime, end: datetime) -> bool:
        start = self._moment(event.start)
        return start < end and (start >= begin or self._moment(event.end or event.start) > begin)

    def _event_line(self, event: IcsEvent) -> str:
        until = f" to {self._app.when(event.end)}" if event.end else ""
        parts = [f"{self._app.when(event.start)}{until}", one_line(event.summary) or "(no title)"]
        if event.location:
            parts.append(f"at {one_line(event.location)}")
        if event.recurring:
            parts.append("repeats; the date is the first of the series")
        if event.recurrence_id:
            parts.append("one changed occurrence of a series")
        if event.cancelled:
            parts.append("CANCELLED")
        parts.append(f"event_uid={one_line(event.uid)}")
        return " | ".join(parts)

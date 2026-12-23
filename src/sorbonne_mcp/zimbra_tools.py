"""The Zimbra tools. Each method is one tool; its docstring is what the model reads."""

from __future__ import annotations

from datetime import datetime, time, timedelta
from typing import Literal

from mcp.server.fastmcp.exceptions import ToolError

from sorbonne_mcp._text import one_line, wrap_untrusted
from sorbonne_mcp.server import App, Tool, check_range, parse_day, parse_moment
from sorbonne_mcp.zimbra import Address, Draft, Event, Mail

_MAIL = "Zimbra mail"
_CALENDAR = "Zimbra calendar"
_ANSWER_LABELS = {"NE": "not answered", "DE": "declined", "TE": "tentative"}


def _people(addresses: tuple[Address, ...]) -> str:
    """Names with their addresses, so that a spoofed name is visible."""
    return ", ".join(one_line(str(address)) for address in addresses)


class ZimbraTools:
    def __init__(self, app: App) -> None:
        self._app = app
        self._zimbra = app.zimbra

    def reading(self) -> list[Tool]:
        return [
            self.zimbra_folders,
            self.zimbra_search,
            self.zimbra_get,
            self.zimbra_download_attachment,
            self.zimbra_calendar,
        ]

    def adding(self) -> list[Tool]:
        return [
            self.zimbra_send,
            self.zimbra_reply,
            self.zimbra_forward,
            self.zimbra_save_draft,
            self.zimbra_send_draft,
            self.zimbra_organize,
            self.zimbra_create_event,
            self.zimbra_answer_invitation,
        ]

    def destroying(self) -> list[Tool]:
        return [self.zimbra_delete, self.zimbra_edit_event, self.zimbra_cancel_event]

    # --- mail ------------------------------------------------------------------------------

    async def zimbra_folders(self) -> str:
        """List the mail folders, with their unread counts."""
        folders = [f for f in await self._zimbra.folders() if f.kind == "message"]
        return wrap_untrusted(
            _MAIL, "\n".join(f"{one_line(f.path)} ({f.unread} unread)" for f in folders)
        )

    def _mail_line(self, mail: Mail) -> str:
        marks = ("unread" if mail.unread else "read") + (", flagged" if mail.flagged else "")
        return (
            f"message_id={mail.id} | {self._app.when(mail.date)} | {marks}"
            f" | From: {_people(mail.sender)} | To: {_people(mail.to[:3])}"
            f" | Subject: {one_line(mail.subject)}"
        )

    async def zimbra_search(
        self, query: str = "in:inbox", max_results: int = 20, offset: int = 0
    ) -> str:
        """List mail matching a Zimbra query, newest first (1 to 100 at a time; `offset` skips
        that many). Terms combine with spaces (and), "or" and "-" (not): words to find anywhere,
        in:inbox, in:sent, in:"Folder/Sub", from:name, to:name, subject:word, is:unread,
        is:flagged, has:attachment, after:12/31/2026, before:12/31/2026 (month first). Trash and
        junk are only searched with in:trash and in:junk. Reading never marks mail as read."""
        check_range(max_results, "max_results", 1, 100)
        check_range(offset, "offset", 0, 100_000)
        found, more = await self._zimbra.search(query, max_results, offset)
        if not found:
            return "No mail found."
        text = wrap_untrusted(_MAIL, "\n".join(self._mail_line(mail) for mail in found))
        return f"{text}\nThere is more: use offset={offset + len(found)}." if more else text

    async def zimbra_get(self, message_id: str) -> str:
        """Read one message, by its message_id."""
        mail = await self._zimbra.message(message_id)
        lines = [
            f"From: {_people(mail.sender)}",
            f"To: {_people(mail.to)}",
            *([f"Cc: {_people(mail.cc)}"] if mail.cc else []),
            *([f"Reply-To: {_people(mail.reply_to)}"] if mail.reply_to else []),
            f"Date: {self._app.when(mail.date)}",
            f"Subject: {one_line(mail.subject)}",
            "",
            mail.text or "(no text)",
        ]
        if mail.attachments:
            lines += ["", "Attachments:"]
            lines += [
                f"part={a.part} {one_line(a.name)} ({a.size} bytes)" for a in mail.attachments
            ]
        text = wrap_untrusted(_MAIL, "\n".join(lines))
        if mail.is_invitation:
            text += "\nThis is a calendar invitation; zimbra_answer_invitation answers it."
        return text

    async def zimbra_download_attachment(self, message_id: str, part: str) -> str:
        """Download one attachment of a message (up to 50 MB), by the part zimbra_get shows."""
        name, content = await self._zimbra.attachment(message_id, part)
        return self._app.files.deliver(name, content)

    def _draft(
        self,
        to: list[str],
        subject: str,
        body: str,
        cc: list[str] | None,
        bcc: list[str] | None,
        attachments: list[str] | None,
    ) -> Draft:
        files = self._app.read_files(attachments or [])
        return Draft(to=to, subject=subject, body=body, cc=cc or [], bcc=bcc or [], files=files)

    async def zimbra_send(
        self,
        to: list[str],
        subject: str,
        body: str,
        cc: list[str] | None = None,
        bcc: list[str] | None = None,
        attachments: list[str] | None = None,
    ) -> str:
        """Send an e-mail from the user's university address, at once. The body is plain text;
        an address is `name@host` or `Name <name@host>`."""
        await self._zimbra.send(self._draft(to, subject, body, cc, bcc, attachments))
        return f"Sent to {', '.join([*to, *(cc or []), *(bcc or [])])}."

    async def zimbra_reply(
        self,
        message_id: str,
        body: str,
        reply_all: bool = False,
        attachments: list[str] | None = None,
    ) -> str:
        """Reply to a message in its thread, at once. The original is quoted below the body.
        reply_all also answers everybody it was sent to."""
        files = self._app.read_files(attachments or [])
        reached = await self._zimbra.reply(message_id, body, everyone=reply_all, files=files)
        return f"Reply sent to {one_line(', '.join(reached))}."

    async def zimbra_forward(self, message_id: str, to: list[str], body: str = "") -> str:
        """Forward a message with its attachments, at once."""
        await self._zimbra.forward(message_id, to, body)
        return f"Forwarded to {', '.join(to)}."

    async def zimbra_save_draft(
        self,
        subject: str,
        body: str,
        to: list[str] | None = None,
        cc: list[str] | None = None,
        bcc: list[str] | None = None,
        attachments: list[str] | None = None,
        draft_id: str | None = None,
    ) -> str:
        """Save an e-mail as a draft without sending it. With draft_id, replace that draft."""
        draft = self._draft(to or [], subject, body, cc, bcc, attachments)
        return f"Draft saved: draft_id={await self._zimbra.save_draft(draft, draft_id)}"

    async def zimbra_send_draft(self, draft_id: str) -> str:
        """Send a saved draft as it is."""
        await self._zimbra.send_draft(draft_id)
        return "The draft was sent."

    async def zimbra_organize(
        self,
        message_ids: list[str],
        action: Literal["read", "unread", "flag", "unflag", "trash", "move"],
        folder: str | None = None,
    ) -> str:
        """Mark, flag, trash or move messages. `folder` is the path to move to. Mail in the trash
        can still be moved back."""
        if action == "move" and not folder:
            raise ToolError("move needs a folder; zimbra_folders lists them")
        await self._zimbra.act(message_ids, action, folder)
        return f"Done: {action} on {len(message_ids)} message(s)."

    async def zimbra_delete(self, message_ids: list[str]) -> str:
        """Delete messages PERMANENTLY, without going through the trash. Prefer zimbra_organize
        with action "trash" unless the user asked for this."""
        await self._zimbra.act(message_ids, "delete")
        return f"Deleted {len(message_ids)} message(s) permanently."

    # --- calendar --------------------------------------------------------------------------

    def _event_line(self, event: Event) -> str:
        parts = [
            f"event_id={event.id}",
            f"{self._app.when(event.start)} to {self._app.when(event.end)}",
            one_line(event.title) or "(no title)",
            *([f"at {one_line(event.location)}"] if event.location else []),
            *(["repeats"] if event.recurring else []),
            *(["CANCELLED"] if event.cancelled else []),
            *([_ANSWER_LABELS[event.my_answer]] if event.my_answer in _ANSWER_LABELS else []),
        ]
        return " | ".join(parts)

    async def zimbra_calendar(self, start: str | None = None, days: int = 14) -> str:
        """List every calendar entry, each occurrence of a repeating one included, over `days`
        days (1 to 366) from `start` (YYYY-MM-DD, default today)."""
        check_range(days, "days", 1, 366)
        tz = self._app.tz
        first = parse_day(start, "start") if start else self._app.clock().astimezone(tz).date()
        begin = datetime.combine(first, time(), tz)
        events = await self._zimbra.events(begin, begin + timedelta(days=days))
        if not events:
            return "No calendar entries in that period."
        return wrap_untrusted(_CALENDAR, "\n".join(self._event_line(e) for e in events))

    async def zimbra_create_event(
        self,
        title: str,
        start: str,
        end: str,
        location: str = "",
        description: str = "",
        attendees: list[str] | None = None,
        repeat: Literal["daily", "weekly", "monthly", "yearly"] | None = None,
        repeat_until: str | None = None,
    ) -> str:
        """Create a calendar event. Times look like 2026-12-31T14:00, in local time; two plain
        dates make an all-day event, the last day included. Attendees get an invitation e-mail at
        once. repeat_until is YYYY-MM-DD."""
        if repeat_until and not repeat:
            raise ToolError("repeat_until needs repeat")
        created = await self._zimbra.create_event(
            title=title,
            start=parse_moment(start, "start", self._app.tz),
            end=parse_moment(end, "end", self._app.tz),
            location=location,
            description=description,
            attendees=attendees or [],
            repeat=repeat,
            until=parse_day(repeat_until, "repeat_until") if repeat_until else None,
        )
        invited = f" and invited {', '.join(attendees)}" if attendees else ""
        return f"Created: event_id={created}{invited}"

    async def zimbra_edit_event(
        self,
        event_id: str,
        title: str | None = None,
        start: str | None = None,
        end: str | None = None,
        location: str | None = None,
        description: str | None = None,
    ) -> str:
        """Change an event; what is not given stays. A new start alone moves it without changing
        its length. On a repeating event this changes the WHOLE series. Attendees are told."""
        tz = self._app.tz
        changed = await self._zimbra.edit_event(
            event_id,
            title=title,
            start=parse_moment(start, "start", tz) if start else None,
            end=parse_moment(end, "end", tz) if end else None,
            location=location,
            description=description,
        )
        return f"Changed. The event is now event_id={changed}"

    async def zimbra_cancel_event(self, event_id: str, occurrence: str | None = None) -> str:
        """Cancel and remove an event, and tell its attendees. For a repeating event, give the
        start of one occurrence (2026-12-31T14:00) to cancel only that one; without it the WHOLE
        series goes."""
        only = parse_moment(occurrence, "occurrence", self._app.tz) if occurrence else None
        await self._zimbra.cancel_event(event_id, only)
        return "That occurrence was cancelled." if only else "The event was cancelled."

    async def zimbra_answer_invitation(
        self, message_id: str, answer: Literal["accept", "decline", "tentative"]
    ) -> str:
        """Answer a calendar invitation received by e-mail; the organizer is told."""
        await self._zimbra.answer_invitation(message_id, answer)
        return f"Answered: {answer}."

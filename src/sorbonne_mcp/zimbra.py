"""Mail and calendar of one Zimbra account, over SOAP.

Reading never marks anything as read. Every id and address is checked before the first request,
so a bad argument changes nothing.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from email.utils import parseaddr
from typing import Any
from zoneinfo import ZoneInfo

from sorbonne_mcp._text import html_to_text
from sorbonne_mcp.soap import SoapClient, ZimbraError, dig

MAX_BODY_CHARS = 200_000
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9:-]{0,79}", re.ASCII)
_ACTIONS = {
    "read": "read",
    "unread": "!read",
    "flag": "flag",
    "unflag": "!flag",
    "trash": "trash",
    "delete": "delete",
    "move": "move",
}
_ANSWERS = {"accept": "ACCEPT", "decline": "DECLINE", "tentative": "TENTATIVE"}
_FREQUENCIES = {"daily": "DAI", "weekly": "WEE", "monthly": "MON", "yearly": "YEA"}
# What an edit sends back unchanged. The rest of a stored event is derived by the server.
_KEPT_EVENT_FIELDS = ("name", "loc", "fb", "transp", "class", "status", "priority", "recur")
_KEPT_ATTENDEE_FIELDS = ("a", "d", "role", "ptst", "rsvp", "cutype")
_DAY = timedelta(days=1)

type Moment = datetime | date


@dataclass(frozen=True)
class Folder:
    id: str
    path: str
    kind: str
    unread: int


@dataclass(frozen=True)
class Address:
    email: str
    name: str = ""

    def __str__(self) -> str:
        return f"{self.name} <{self.email}>" if self.name else self.email


@dataclass(frozen=True)
class Attachment:
    part: str
    name: str
    size: int


@dataclass(frozen=True)
class Mail:
    """`text` and `attachments` are only filled by `Zimbra.message`."""

    id: str
    subject: str
    date: datetime
    unread: bool
    flagged: bool
    sender: tuple[Address, ...]
    to: tuple[Address, ...]
    cc: tuple[Address, ...]
    reply_to: tuple[Address, ...]
    message_id: str
    is_invitation: bool
    text: str
    attachments: tuple[Attachment, ...]


@dataclass
class Draft:
    to: Sequence[str | Address]
    subject: str
    body: str
    cc: Sequence[str | Address] = ()
    bcc: Sequence[str | Address] = ()
    files: Sequence[tuple[str, bytes]] = ()


@dataclass(frozen=True)
class Event:
    """One occurrence. `start` and `end` are plain dates (both included) for an all-day one."""

    id: str
    title: str
    start: Moment
    end: Moment
    location: str
    recurring: bool
    cancelled: bool
    organizer: bool
    my_answer: str = field(default="")


def _check_id(value: str) -> str:
    if not _ID.fullmatch(value):
        raise ZimbraError("zimbra: bad id")
    return value


def _address(kind: str, given: str | Address) -> dict[str, str]:
    if isinstance(given, Address):  # from a message Zimbra already parsed
        return {"t": kind, "a": given.email, **({"p": given.name} if given.name else {})}
    text = given
    name, email = parseaddr(text)
    local, at, domain = email.rpartition("@")
    odd = any(unicodedata.category(ch)[0] == "C" for ch in text)
    # parseaddr reads only the first of several addresses; a leftover comma gives it away.
    several = "," in text.replace(f'"{name}"', "") and "," not in name
    if odd or several or not local or not at or not domain or " " in email:
        raise ZimbraError("zimbra: bad address")
    return {"t": kind, "a": email, **({"p": name} if name else {})}


def _addresses(raw: dict[str, Any], kind: str) -> tuple[Address, ...]:
    found = [e for e in raw.get("e") or [] if isinstance(e, dict) and e.get("t") == kind]
    return tuple(Address(str(e.get("a", "")), str(e.get("p", ""))) for e in found if e.get("a"))


def _parts(raw: dict[str, Any]) -> Iterator[dict[str, Any]]:
    for part in raw.get("mp") or []:
        if isinstance(part, dict):
            yield part
            yield from _parts(part)


def _moment(milliseconds: object) -> datetime:
    if not isinstance(milliseconds, int):
        return datetime.fromtimestamp(0, UTC)
    return datetime.fromtimestamp(milliseconds / 1000, UTC)


def _mail(raw: dict[str, Any]) -> Mail:
    plain: list[str] = []
    html: list[str] = []
    attachments: list[Attachment] = []
    for part in _parts(raw):
        content, kind = part.get("content"), part.get("ct")
        if part.get("body") and isinstance(content, str):
            if kind == "text/html":
                html.append(html_to_text(content))
            else:
                plain.append(content.replace("\r\n", "\n"))
        elif part.get("filename") or part.get("cd") == "attachment":
            attachments.append(
                Attachment(
                    part=str(part.get("part", "")),
                    name=str(part.get("filename") or f"({kind})"),
                    size=int(part.get("s") or 0),
                )
            )
    flags = str(raw.get("f", ""))
    return Mail(
        id=str(raw.get("id", "")),
        subject=str(raw.get("su", "")),
        date=_moment(raw.get("d")),
        unread="u" in flags,
        flagged="f" in flags,
        sender=_addresses(raw, "f"),
        to=_addresses(raw, "t"),
        cc=_addresses(raw, "c"),
        reply_to=_addresses(raw, "r"),
        message_id=str(raw.get("mid", "")),
        is_invitation=bool(raw.get("inv")),
        text="\n\n".join(t.strip() for t in plain or html if t.strip()),
        attachments=tuple(attachments),
    )


def _text_part(text: str) -> list[dict[str, Any]]:
    return [{"ct": "text/plain", "content": {"_content": text}}]


def _prefixed(prefix: str, subject: str) -> str:
    has = subject.lower().startswith((f"{prefix.lower()}:", "fw:" if prefix == "Fwd" else "re:"))
    return subject if has else f"{prefix}: {subject}"


class Zimbra:
    def __init__(self, soap: SoapClient, user: str, tz: ZoneInfo) -> None:
        self._soap = soap
        self._user = user
        self._tz = tz
        self._own: frozenset[str] = frozenset()

    # --- mail: reading ---------------------------------------------------------------------

    async def folders(self) -> list[Folder]:
        found: list[Folder] = []

        def walk(raw: dict[str, Any]) -> None:
            path = str(raw.get("absFolderPath", ""))
            if path and path != "/":
                kind = str(raw.get("view") or "message")
                found.append(Folder(str(raw.get("id")), path, kind, int(raw.get("u") or 0)))
            for child in [*(raw.get("folder") or []), *(raw.get("link") or [])]:
                walk(child)

        for root in (await self._soap.call("GetFolder", {})).get("folder") or []:
            walk(root)
        return found

    async def search(self, query: str, limit: int, offset: int = 0) -> tuple[list[Mail], bool]:
        """Messages matching a Zimbra query, newest first, and whether there are more."""
        answer = await self._soap.call(
            "Search",
            {
                "types": "message",
                "query": {"_content": query},
                "sortBy": "dateDesc",
                "limit": limit,
                "offset": offset,
                "recip": "2",  # both the sender and the recipients
            },
        )
        return [_mail(raw) for raw in answer.get("m") or []], bool(answer.get("more"))

    async def message(self, message_id: str) -> Mail:
        body = {"m": {"id": _check_id(message_id), "html": 0, "max": MAX_BODY_CHARS}}
        raw = dig(await self._soap.call("GetMsg", body), "m", 0)
        if not isinstance(raw, dict):
            raise ZimbraError("zimbra: bad response")
        return _mail(raw)

    async def attachment(self, message_id: str, part: str) -> tuple[str, bytes]:
        mail = await self.message(message_id)
        found = next((a for a in mail.attachments if a.part == part), None)
        if found is None:
            raise ZimbraError("zimbra: no such attachment")
        return found.name, await self._soap.download(message_id, part)

    # --- mail: writing ---------------------------------------------------------------------

    async def _compose(self, draft: Draft, **extra: Any) -> dict[str, Any]:
        """The `m` element. Addresses are checked before the attachments are uploaded."""
        people = [
            _address(kind, text)
            for kind, texts in (("t", draft.to), ("c", draft.cc), ("b", draft.bcc))
            for text in texts
        ]
        m: dict[str, Any] = {
            "e": people,
            "su": {"_content": draft.subject},
            "mp": _text_part(draft.body),
            **extra,
        }
        ids = [await self._soap.upload(name, content) for name, content in draft.files]
        if ids:
            m["attach"] = {**m.get("attach", {}), "aid": ",".join(ids)}
        return m

    async def send(self, draft: Draft, **extra: Any) -> None:
        if not [*draft.to, *draft.cc, *draft.bcc]:
            raise ZimbraError("zimbra: no recipient")
        await self._soap.call("SendMsg", {"m": await self._compose(draft, **extra)})

    async def save_draft(self, draft: Draft, draft_id: str | None = None) -> str:
        """Save a new draft, or replace `draft_id`; its id."""
        extra = {"id": _check_id(draft_id)} if draft_id is not None else {}
        answer = await self._soap.call("SaveDraft", {"m": await self._compose(draft, **extra)})
        return str(dig(answer, "m", 0, "id") or "")

    async def send_draft(self, draft_id: str) -> None:
        """Send a stored draft as it is; Zimbra then removes it from the drafts."""
        await self._soap.call("SendMsg", {"m": {"did": _check_id(draft_id), "sfd": 1}})

    def _quoted(self, mail: Mail) -> str:
        sender = ", ".join(map(str, mail.sender))
        when = mail.date.astimezone(self._tz).strftime("%Y-%m-%d %H:%M")
        lines = "\n".join(f"> {line}".rstrip() for line in mail.text.splitlines())
        return f"On {when}, {sender} wrote:\n{lines}"

    async def _own_addresses(self) -> frozenset[str]:
        """The account's address and its aliases, in lower case; asked for once."""
        if not self._own:
            info = await self._soap.call("GetInfo", {"sections": "attrs"}, "urn:zimbraAccount")
            aliases = dig(info, "attrs", "_attrs", "zimbraMailAlias") or []
            names = [aliases] if isinstance(aliases, str) else aliases
            self._own = frozenset(str(name).lower() for name in [self._user, *names])
        return self._own

    async def reply(
        self,
        message_id: str,
        body: str,
        *,
        everyone: bool,
        files: Sequence[tuple[str, bytes]],
    ) -> list[str]:
        """Answer a message in its thread; the addresses it went to."""
        mail = await self.message(message_id)
        own = await self._own_addresses()
        mine = any(a.email.lower() in own for a in mail.sender)
        to = list(mail.to if mine else mail.reply_to or mail.sender)
        cc: list[Address] = []
        if everyone:
            to += [] if mine else mail.to
            cc += mail.cc
        seen = set(own)
        chosen: list[list[Address]] = []
        for group in (to, cc):
            kept = []
            for address in group:
                if address.email.lower() not in seen:
                    seen.add(address.email.lower())
                    kept.append(address)
            chosen.append(kept)
        if not chosen[0] and not chosen[1]:  # a note to oneself
            chosen[0] = list(mail.sender)
        extra: dict[str, Any] = {"origid": mail.id, "rt": "r"}
        if mail.message_id:
            extra["irt"] = {"_content": mail.message_id}
        draft = Draft(
            to=chosen[0],
            cc=chosen[1],
            subject=_prefixed("Re", mail.subject),
            body=f"{body}\n\n{self._quoted(mail)}",
            files=files,
        )
        await self.send(draft, **extra)
        return [address.email for address in chosen[0] + chosen[1]]

    async def forward(self, message_id: str, to: Sequence[str], body: str) -> None:
        mail = await self.message(message_id)
        extra: dict[str, Any] = {"origid": mail.id, "rt": "w"}
        if mail.attachments:
            extra["attach"] = {"mp": [{"mid": mail.id, "part": a.part} for a in mail.attachments]}
        text = f"{body}\n\n{self._quoted(mail)}"
        await self.send(Draft(to=to, subject=_prefixed("Fwd", mail.subject), body=text), **extra)

    async def act(self, ids: Sequence[str], action: str, folder: str | None = None) -> None:
        """Mark, move or delete messages. `delete` is permanent; `trash` is not."""
        if action not in _ACTIONS:
            raise ZimbraError("zimbra: unknown action")
        if not ids:
            raise ZimbraError("zimbra: bad id")
        request = {"id": ",".join(_check_id(i) for i in ids), "op": _ACTIONS[action]}
        if action == "move":
            wanted = "/" + (folder or "").strip().strip("/").lower()
            for known in await self.folders():
                if known.path.lower() == wanted:
                    request["l"] = known.id
                    break
            else:
                raise ZimbraError("zimbra: no such folder")
        await self._soap.call("MsgAction", {"action": request})

    # --- calendar --------------------------------------------------------------------------

    async def events(self, begin: datetime, end: datetime) -> list[Event]:
        """Every occurrence in [begin, end), in every calendar, by start."""
        calendars = [f.id for f in await self.folders() if f.kind == "appointment"]
        if not calendars:
            return []
        answer = await self._soap.call(
            "Search",
            {
                "types": "appointment",
                "query": {"_content": " or ".join(f'inid:"{c}"' for c in calendars)},
                "calExpandInstStart": int(begin.timestamp() * 1000),
                "calExpandInstEnd": int(end.timestamp() * 1000),
                "limit": 1000,
            },
        )
        found = [
            self._occurrence({**appt, **inst})
            for appt in answer.get("appt") or []
            for inst in appt.get("inst") or []
        ]
        return sorted(found, key=lambda e: self._as_time(e.start))

    def _as_time(self, value: Moment) -> datetime:
        if isinstance(value, datetime):
            return value
        return datetime(value.year, value.month, value.day, tzinfo=self._tz)

    def _occurrence(self, raw: dict[str, Any]) -> Event:
        """One instance; what it does not say itself comes from its series."""
        start: Moment = _moment(raw.get("s"))
        length = timedelta(milliseconds=int(raw.get("dur") or 0))
        end: Moment
        if raw.get("allDay"):
            start = (_moment(raw.get("s")) + timedelta(milliseconds=raw.get("tzo") or 0)).date()
            end = start + max(length - _DAY, timedelta(0))
        else:
            end = _moment(raw.get("s")) + length
        return Event(
            id=str(raw.get("invId", "")),
            title=str(raw.get("name", "")),
            start=start,
            end=end,
            location=str(raw.get("loc", "")),
            recurring=bool(raw.get("recur")),
            cancelled=raw.get("status") == "CANC",
            organizer=bool(raw.get("isOrg")),
            my_answer=str(raw.get("ptst", "")),
        )

    def _stamp(self, value: Moment) -> dict[str, str]:
        if isinstance(value, datetime):
            local = value.astimezone(self._tz)
            return {"d": local.strftime("%Y%m%dT%H%M%S"), "tz": self._tz.key}
        return {"d": value.strftime("%Y%m%d")}

    def _times(self, start: Moment, end: Moment) -> dict[str, Any]:
        all_day = not isinstance(start, datetime)
        if all_day != (not isinstance(end, datetime)) or end < start:
            raise ZimbraError("zimbra: the end must come after the start")
        return {
            "allDay": "1" if all_day else "0",
            "s": [self._stamp(start)],
            "e": [self._stamp(end)],
        }

    def _event_message(self, comp: dict[str, Any], description: str) -> dict[str, Any]:
        m: dict[str, Any] = {
            "su": {"_content": comp.get("name", "")},
            "inv": {"comp": [comp]},
            "mp": _text_part(description),
        }
        if comp.get("at"):
            m["e"] = [{"t": "t", "a": at["a"]} for at in comp["at"]]
        return m

    async def create_event(
        self,
        *,
        title: str,
        start: Moment,
        end: Moment,
        location: str = "",
        description: str = "",
        attendees: Sequence[str] = (),
        repeat: str | None = None,
        until: date | None = None,
    ) -> str:
        """Create an event and invite its attendees; its id."""
        comp: dict[str, Any] = {
            "name": title,
            "loc": location,
            "fb": "B",
            "transp": "O",
            "class": "PUB",
            "status": "CONF",
            "or": {"a": self._user},
            **self._times(start, end),
        }
        if attendees:
            people = [_address("t", text) for text in attendees]
            comp["at"] = [
                {"a": p["a"], "role": "REQ", "ptst": "NE", "rsvp": "1"}
                | ({"d": p["p"]} if "p" in p else {})
                for p in people
            ]
        if repeat is not None:
            if repeat not in _FREQUENCIES:
                raise ZimbraError("zimbra: unknown repetition")
            rule: dict[str, Any] = {"freq": _FREQUENCIES[repeat], "interval": [{"ival": 1}]}
            if until is not None:
                rule["until"] = [self._stamp(until)]
            comp["recur"] = [{"add": [{"rule": [rule]}]}]
        answer = await self._soap.call(
            "CreateAppointment", {"m": self._event_message(comp, description)}
        )
        return str(answer.get("invId", ""))

    async def _stored_event(self, event_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
        """The appointment and the event data of `event_id` (`<appointment>-<invitation>`)."""
        appointment, _, invitation = _check_id(event_id).rpartition("-")
        if not appointment:
            raise ZimbraError("zimbra: bad id")
        answer = await self._soap.call("GetAppointment", {"id": appointment})
        appt = dig(answer, "appt", 0)
        for inv in dig(appt, "inv") or []:
            comp = dig(inv, "comp", 0)
            if str(inv.get("id")) == invitation and isinstance(comp, dict):
                return appt, comp
        raise ZimbraError("zimbra: no such event")

    def _read_stamp(self, comp: dict[str, Any], key: str) -> Moment | None:
        raw = dig(comp, key, 0)
        text = str(dig(raw, "d") or "")
        try:
            if "T" not in text:
                return datetime.strptime(text, "%Y%m%d").date()
            if text.endswith("Z"):
                return datetime.strptime(text, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
            zone = ZoneInfo(str(dig(raw, "tz") or self._tz.key))
            return datetime.strptime(text, "%Y%m%dT%H%M%S").replace(tzinfo=zone)
        except (ValueError, KeyError, OSError):
            return None

    async def edit_event(
        self,
        event_id: str,
        *,
        title: str | None = None,
        start: Moment | None = None,
        end: Moment | None = None,
        location: str | None = None,
        description: str | None = None,
    ) -> str:
        """Change what is given and keep the rest; the event's new id. A new start alone moves
        the event without changing its length."""
        appt, old = await self._stored_event(event_id)
        comp = {key: old[key] for key in _KEPT_EVENT_FIELDS if key in old}
        organizer = dig(old, "or", "a")
        comp["or"] = {"a": organizer if isinstance(organizer, str) else self._user}
        if old.get("at"):
            comp["at"] = [
                {key: at[key] for key in _KEPT_ATTENDEE_FIELDS if key in at} for at in old["at"]
            ]
        if title is not None:
            comp["name"] = title
        if location is not None:
            comp["loc"] = location
        if start is None and end is None:
            comp["allDay"] = "1" if old.get("allDay") else "0"
            for key in ("s", "e", "dur"):
                if key in old:
                    comp[key] = [{k: v for k, v in time.items() if k != "u"} for time in old[key]]
        else:
            old_start, old_end = self._read_stamp(old, "s"), self._read_stamp(old, "e")
            new_start = start if start is not None else old_start
            if end is None and new_start is not None and old_start is not None:
                same_kind = isinstance(new_start, datetime) == isinstance(old_start, datetime)
                if same_kind and old_end is not None:
                    end = new_start + (old_end - old_start)
            if new_start is None or end is None:
                raise ZimbraError("zimbra: give both the start and the end")
            comp |= self._times(new_start, end)
        if description is None:
            description = str(dig(old, "desc", 0, "_content") or "")
        request: dict[str, Any] = {
            "id": event_id,
            "comp": 0,
            "m": self._event_message(comp, description),
            **{key: appt[key] for key in ("ms", "rev") if key in appt},
        }
        answer = await self._soap.call("ModifyAppointment", request)
        return str(answer.get("invId") or event_id)

    async def cancel_event(self, event_id: str, occurrence: Moment | None = None) -> None:
        """Cancel an event, or one occurrence of a series, and tell its attendees."""
        _, comp = await self._stored_event(event_id)
        request: dict[str, Any] = {"id": event_id, "comp": 0}
        if occurrence is not None:
            request["inst"] = self._stamp(occurrence)
        if comp.get("isOrg") and comp.get("at"):
            title = str(comp.get("name", ""))
            request["m"] = {
                "e": [{"t": "t", "a": at["a"]} for at in comp["at"]],
                "su": {"_content": f"Cancelled: {title}"},
                "mp": _text_part(f"This event was cancelled: {title}"),
            }
        await self._soap.call("CancelAppointment", request)

    async def answer_invitation(self, message_id: str, answer: str) -> None:
        if answer not in _ANSWERS:
            raise ZimbraError("zimbra: unknown answer")
        await self._soap.call(
            "SendInviteReply",
            {
                "id": _check_id(message_id),
                "compNum": 0,
                "verb": _ANSWERS[answer],
                "updateOrganizer": "1",
            },
        )

"""Read-only Zimbra client: IMAP for mail, CalDAV for the calendar.

The mailbox is only ever EXAMINEd and read with `BODY.PEEK`, so nothing is marked seen, changed
or deleted. `ReadOnlyImap` wraps the `imaplib` connection in a private attribute and exposes
only the read operations, so a write command is not reachable from the rest of the code.

An error's text is fixed (`zimbra: <reason>`). It never carries the password, a server message
or a response body, and the underlying exception is never chained.
"""

from __future__ import annotations

import asyncio
import base64
import email
import email.errors
import email.message
import email.policy
import email.utils
import imaplib
import logging
import re
import ssl
import unicodedata
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, timezone
from itertools import groupby
from typing import Any, TypeVar
from urllib.parse import quote
from xml.etree import ElementTree as ET

import httpx

from sorbonne_mcp._text import html_to_text
from sorbonne_mcp._xml import parse_xml
from sorbonne_mcp.config import ZimbraSettings

log = logging.getLogger(__name__)

IMAP_PORT = 993
IMAP_TIMEOUT_S = 20
CALDAV_TIMEOUT_S = 30.0
MAX_HEADERS = 50
MAX_TEXT_CHARS = 40_000
MAX_MESSAGE_BYTES = 2_000_000
PARTIAL_TEXT_BYTES = 200_000
MAX_SEARCH_CHARS = 100
MAX_FOLDER_CHARS = 255
MAX_ATTACHMENT_BYTES = 50_000_000
_MAX_ATTACHMENT_NAME = 120
_HEADER_SPEC = "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)] RFC822.SIZE INTERNALDATE FLAGS)"
_CALDAV_NS = "urn:ietf:params:xml:ns:caldav"
# IMAP dates are English whatever the locale, so the month names are a fixed table.
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_MONTH_NUMBER = {name: i for i, name in enumerate(_MONTHS, start=1)}

_LIST_LINE = re.compile(rb'\(([^)]*)\) (?:"(?:[^"\\]|\\.)*"|NIL) (.*)', re.DOTALL)
_UTF7_RUN = re.compile(r"&([A-Za-z0-9+,]*)-")
_UID = re.compile(rb"\bUID (\d+)")
_FLAGS = re.compile(rb"\bFLAGS \(([^)]*)\)")
_SIZE = re.compile(rb"\bRFC822\.SIZE (\d+)")
_INTERNALDATE = re.compile(
    rb'\bINTERNALDATE "\s*(\d{1,2})-([A-Za-z]{3})-(\d{4}) '
    rb'(\d{2}):(\d{2}):(\d{2}) ([+-])(\d{2})(\d{2})"'
)
# A FETCH spec is only ever PEEK body items plus size, date and uid: nothing that sets \Seen.
# FLAGS only reads them.
_FETCH_ITEM = (
    r"BODY\.PEEK\[(?:|TEXT|HEADER\.FIELDS \([A-Z ]+\))\](?:<\d+\.\d+>)?"
    r"|RFC822\.SIZE|INTERNALDATE|FLAGS|UID"
)
_FETCH_SPEC = re.compile(rf"\((?:{_FETCH_ITEM})(?: (?:{_FETCH_ITEM}))*\)")
# What decoding one MIME part or header can raise on a malformed or oddly-encoded message.
_MIME_ERRORS = (email.errors.MessageError, UnicodeError, LookupError, ValueError)

_T = TypeVar("_T")

# Replaced by the tests with a fake. Called with `ssl_context=` and `timeout=` keywords.
_imap_factory: Callable[..., Any] = imaplib.IMAP4_SSL


class ZimbraError(Exception):
    """A Zimbra call failed. The text is `zimbra: <reason>` with a fixed reason."""


class ZimbraAuthError(ZimbraError):
    """The server rejected the credentials (IMAP LOGIN failure or HTTP 401)."""

    def __init__(self) -> None:
        super().__init__("zimbra: login rejected")


@dataclass(frozen=True)
class MailHeader:
    uid: int
    sender: str
    sender_addr: str
    subject: str
    received: datetime
    size: int
    seen: bool = False


@dataclass(frozen=True)
class MailMessage:
    header: MailHeader
    to: str
    text: str
    truncated_chars: int
    attachments: tuple[str, ...]
    cc: str = ""
    reply_to: str = ""
    message_id: str = ""


def _flat(text: str) -> str:
    return " ".join(text.split())


def search_query_ok(query: str) -> bool:
    """True for a text search the mailbox may be sent: 1 to 100 characters, none of them in a
    Unicode category C* (controls, line breaks, format and other invisible characters)."""
    return 0 < len(query) <= MAX_SEARCH_CHARS and not any(
        unicodedata.category(ch)[0] == "C" for ch in query
    )


def _encode_folder(name: str) -> str:
    """A folder name as a quoted IMAP string in modified UTF-7 (RFC 3501, 5.1.3)."""
    visible = all(unicodedata.category(ch)[0] != "C" for ch in name)
    if not (0 < len(name) <= MAX_FOLDER_CHARS and visible):
        raise ZimbraError("zimbra: bad folder name")
    out: list[str] = []
    for plain, text in groupby(name, key=lambda c: " " <= c <= "~"):
        run = "".join(text)
        if plain:
            out.append(run.replace("&", "&-"))
        else:
            packed = base64.b64encode(run.encode("utf-16-be")).decode().rstrip("=")
            out.append(f"&{packed.replace('/', ',')}-")
    escaped = "".join(out).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _decode_folder(raw: bytes) -> str:
    def run(match: re.Match[str]) -> str:
        packed = match.group(1).replace(",", "/")
        if not packed:
            return "&"
        return base64.b64decode(packed + "=" * (-len(packed) % 4)).decode("utf-16-be")

    text = raw.decode("ascii", errors="replace")
    try:
        return _UTF7_RUN.sub(run, text)
    except ValueError:  # not modified UTF-7 after all
        return text


def _folder_line(item: object) -> str | None:
    """The name in one LIST line; None for a container that holds no mail, or an empty line."""
    literal = item[1] if isinstance(item, tuple) and len(item) == 2 else None
    line = item[0] if isinstance(item, tuple) and item else item
    match = _LIST_LINE.match(line) if isinstance(line, bytes) else None
    if match is None or rb"\noselect" in match.group(1).lower():
        return None
    if literal is not None:
        return _decode_folder(bytes(literal))
    name = match.group(2).strip()
    if name.startswith(b'"') and name.endswith(b'"') and len(name) > 1:
        name = re.sub(rb"\\(.)", rb"\1", name[1:-1])
    return _decode_folder(name)


def _imap_date(day: date) -> str:
    return f"{day.day:02d}-{_MONTHS[day.month - 1]}-{day.year}"


@contextmanager
def _imap_step(step: str) -> Iterator[None]:
    """Turn any imaplib or socket failure of one IMAP step into a fixed-text ZimbraError."""
    try:
        yield
    except imaplib.IMAP4.error:
        raise ZimbraError(f"zimbra: imap {step}") from None
    except OSError:  # socket.timeout and ssl.SSLError are OSErrors
        raise ZimbraError("zimbra: network") from None


class ReadOnlyImap:
    """The read-only slice of IMAP this server uses: EXAMINE, UID SEARCH, UID FETCH PEEK."""

    __slots__ = ("_conn",)

    def __init__(self, host: str) -> None:
        with _imap_step("connect"):
            # Python 3.12's IMAP4_SSL defaults to an unverified context: verify the certificate
            # and the host name, since the password travels at LOGIN.
            self._conn = _imap_factory(
                host,
                IMAP_PORT,
                ssl_context=ssl.create_default_context(),
                timeout=IMAP_TIMEOUT_S,
            )

    def login(self, user: str, password: str) -> None:
        try:
            self._conn.login(user, password)
        except imaplib.IMAP4.abort:
            raise ZimbraError("zimbra: imap login") from None
        except imaplib.IMAP4.error:
            raise ZimbraAuthError() from None
        except UnicodeError:
            # The encoding error quotes the offending text, which may be the password.
            raise ZimbraError("zimbra: imap login") from None
        except OSError:
            raise ZimbraError("zimbra: network") from None

    def examine(self, folder: str) -> None:
        """Open a folder read-only (EXAMINE)."""
        name = _encode_folder(folder)
        with _imap_step("examine"):
            status, _ = self._conn.select(name, readonly=True)
        if status != "OK":
            raise ZimbraError("zimbra: no such folder")

    def folders(self) -> list[str]:
        with _imap_step("list"):
            status, data = self._conn.list()
        if status != "OK":
            raise ZimbraError("zimbra: imap list")
        return [name for name in map(_folder_line, data) if name is not None]

    def _search(self, *criteria: str) -> list[int]:
        with _imap_step("search"):
            status, data = self._conn.uid("SEARCH", *criteria)
        if status != "OK":
            raise ZimbraError("zimbra: imap search")
        raw = data[0] if data and isinstance(data[0], bytes) else b""
        try:
            return sorted(int(token) for token in raw.split())
        except ValueError:
            raise ZimbraError("zimbra: imap search") from None

    def search_all(self, *criteria: str) -> list[int]:
        return self._search(*(criteria or ("ALL",)))

    def search_text(self, query: str, *criteria: str) -> list[int]:
        """UIDs of the messages whose headers or body contain `query`, ascending.

        The query is never part of the command line: imaplib sends it as a UTF-8 literal after
        `UID SEARCH CHARSET UTF-8 <criteria> TEXT {n}`. A query `search_query_ok` refuses is
        rejected before any command.
        """
        if not search_query_ok(query):
            raise ValueError("imap search query rejected")
        self._conn.literal = query.encode("utf-8")
        try:
            return self._search("CHARSET", "UTF-8", *(criteria or ("ALL",)), "TEXT")
        finally:
            # imaplib clears it once sent; a failure before that must not leave it for the
            # next command (the LOGOUT in `finally`).
            self._conn.literal = None

    def _fetch(self, message_set: str, spec: str) -> list[Any]:
        if "BODY.PEEK[" not in spec or _FETCH_SPEC.fullmatch(spec) is None:
            raise ValueError("imap fetch must peek")
        with _imap_step("fetch"):
            status, data = self._conn.uid("FETCH", message_set, spec)
        if status != "OK" or not isinstance(data, list):
            raise ZimbraError("zimbra: imap fetch")
        return data

    def fetch_headers(self, uids: Sequence[int]) -> list[MailHeader]:
        headers: list[MailHeader] = []
        for start in range(0, len(uids), MAX_HEADERS):
            chunk = ",".join(str(u) for u in uids[start : start + MAX_HEADERS])
            headers.extend(_parse_header_records(self._fetch(chunk, _HEADER_SPEC)))
        return sorted(headers, key=lambda h: h.uid)

    def fetch_message(
        self, uid: int, max_bytes: int = MAX_MESSAGE_BYTES, size: int | None = None
    ) -> bytes:
        """The whole message, or only its first 200000 bytes (headers first, so the MIME
        boundary and the encodings are known) when it is larger than `max_bytes`. `size` skips
        the size lookup when the caller already has it."""
        if size is None:
            found = self.fetch_headers([uid])
            if not found:
                raise ZimbraError("zimbra: imap fetch")
            size = found[0].size
        if size > max_bytes:
            spec = f"(BODY.PEEK[]<0.{PARTIAL_TEXT_BYTES}>)"
        else:
            spec = "(BODY.PEEK[])"
        for item in self._fetch(str(uid), spec):
            if isinstance(item, tuple) and len(item) == 2 and isinstance(item[1], bytes):
                return item[1]
        raise ZimbraError("zimbra: imap fetch")

    def logout(self) -> None:
        """Close the connection. Never raises: it runs in `finally` blocks."""
        try:
            self._conn.logout()
        except (imaplib.IMAP4.error, OSError) as exc:
            log.debug("zimbra: imap logout failed (%s)", type(exc).__name__)


def _parse_internaldate(meta: bytes) -> datetime | None:
    found = _INTERNALDATE.search(meta)
    if found is None:
        return None
    day, month, year, hour, minute, second, sign, off_h, off_m = found.groups()
    number = _MONTH_NUMBER.get(month.decode().capitalize())
    if number is None:
        return None
    offset = timedelta(hours=int(off_h), minutes=int(off_m))
    try:
        local = datetime(
            int(year),
            number,
            int(day),
            int(hour),
            int(minute),
            int(second),
            tzinfo=timezone(-offset if sign == b"-" else offset),
        )
    except ValueError:
        return None
    return local.astimezone(UTC)


def _header_text(msg: email.message.Message, name: str) -> str:
    try:
        return _flat(str(msg.get(name) or ""))
    except _MIME_ERRORS:
        return ""


def _parse_header_records(data: list[Any]) -> list[MailHeader]:
    """One header per fetched message. A response is a literal `(meta, payload)` tuple plus
    trailing bytes that may still carry items (`)` or ` UID 5)`), all read as meta."""
    records: list[tuple[bytes, bytes]] = []
    for item in data:
        if isinstance(item, tuple) and len(item) == 2:
            records.append((bytes(item[0]), bytes(item[1])))
        elif isinstance(item, bytes) and records:
            meta, payload = records[-1]
            records[-1] = (meta + b" " + item, payload)
    headers: list[MailHeader] = []
    for meta, payload in records:
        uid = _UID.search(meta)
        if uid is None:
            continue
        size = _SIZE.search(meta)
        flags = _FLAGS.search(meta)
        msg = email.message_from_bytes(payload, policy=email.policy.default)
        sender_name, sender_addr = email.utils.parseaddr(_header_text(msg, "From"))
        received = _parse_internaldate(meta) or _date_header(msg)
        headers.append(
            MailHeader(
                uid=int(uid.group(1)),
                sender=_flat(sender_name) or _flat(sender_addr),
                sender_addr=sender_addr.strip().lower(),
                subject=_header_text(msg, "Subject"),
                received=received,
                size=int(size.group(1)) if size else 0,
                seen=flags is not None and rb"\seen" in flags.group(1).lower(),
            )
        )
    return headers


def _date_header(msg: email.message.Message) -> datetime:
    """The Date header, for a server that sent no INTERNALDATE. Epoch when unusable."""
    try:
        parsed = email.utils.parsedate_to_datetime(str(msg.get("Date") or ""))
    except (TypeError, ValueError, IndexError):
        return datetime.fromtimestamp(0, UTC)
    return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _part_text(part: email.message.EmailMessage) -> str | None:
    """The decoded text of a text part, or None when it cannot be decoded."""
    try:
        content = part.get_content()
    except LookupError:
        # An unknown charset name: the bytes are usually still readable text.
        payload = part.get_payload(decode=True)
        return payload.decode("utf-8", errors="replace") if isinstance(payload, bytes) else None
    return content if isinstance(content, str) else None


def _attachment_name(part: email.message.EmailMessage) -> str | None:
    """The name to show for a part that is an attachment; None for a part that is not."""
    filename = part.get_filename()
    if part.get_content_disposition() != "attachment" and not filename:
        return None
    return (_flat(filename or "") or f"({part.get_content_type()})")[:_MAX_ATTACHMENT_NAME]


def _attachment(raw: bytes, position: int) -> tuple[str, bytes]:
    """The name and content of the attachment `_extract` lists at `position` (from 1)."""
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    seen = 0
    try:
        for part in msg.walk():
            if part.is_multipart():
                continue
            try:
                name = _attachment_name(part)
            except _MIME_ERRORS:
                continue
            if name is None:
                continue
            seen += 1
            if seen == position:
                payload = part.get_payload(decode=True)
                return name, payload if isinstance(payload, bytes) else b""
    except _MIME_ERRORS:
        pass
    raise ZimbraError("zimbra: no such attachment")


def _extract(msg: email.message.EmailMessage) -> tuple[str, tuple[str, ...]]:
    plain: list[str] = []
    html: list[str] = []
    attachments: list[str] = []
    try:
        parts = [p for p in msg.walk() if not p.is_multipart()]
    except _MIME_ERRORS:
        parts = []
    for part in parts:
        try:
            ctype = part.get_content_type()
            label = _attachment_name(part)
            if label is not None:
                attachments.append(label)
            elif ctype == "text/plain":
                if (text := _part_text(part)) is not None:
                    plain.append(text)
            elif ctype == "text/html":
                if (text := _part_text(part)) is not None:
                    html.append(html_to_text(text))
        except _MIME_ERRORS:
            continue
    chosen = "\n\n".join(t.strip() for t in plain if t.strip())
    if not chosen:
        chosen = "\n\n".join(t.strip() for t in html if t.strip())
    return chosen, tuple(attachments)


def _build_message(header: MailHeader, raw: bytes) -> MailMessage:
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    text, attachments = _extract(msg)
    return MailMessage(
        header=header,
        to=_header_text(msg, "To"),
        text=text[:MAX_TEXT_CHARS],
        truncated_chars=max(0, len(text) - MAX_TEXT_CHARS),
        attachments=attachments,
        cc=_header_text(msg, "Cc"),
        reply_to=_header_text(msg, "Reply-To"),
        message_id=_header_text(msg, "Message-ID"),
    )


class ZimbraClient:
    def __init__(self, settings: ZimbraSettings, password: str, http: httpx.AsyncClient) -> None:
        self._settings = settings
        self._password = password
        self._http = http

    def _session(self, work: Callable[[ReadOnlyImap], _T], folder: str | None) -> _T:
        """Open, use and close one IMAP connection, with `folder` open unless it is None."""
        imap = ReadOnlyImap(self._settings.host)
        try:
            imap.login(self._settings.user, self._password)
            if folder is not None:
                imap.examine(folder)
            return work(imap)
        finally:
            imap.logout()

    async def folders(self) -> list[str]:
        return await asyncio.to_thread(self._session, ReadOnlyImap.folders, None)

    async def search(
        self,
        query: str,
        max_results: int,
        *,
        folder: str = "INBOX",
        since: date | None = None,
        unread: bool = False,
    ) -> list[MailHeader]:
        """The newest `max_results` (1 to 50) headers in a folder, newest first. An empty `query`
        matches every message."""
        count = max(1, min(MAX_HEADERS, max_results))
        criteria = ["UNSEEN"] if unread else []
        if since is not None:
            criteria += ["SINCE", _imap_date(since)]

        def work(imap: ReadOnlyImap) -> list[MailHeader]:
            found = imap.search_text(query, *criteria) if query else imap.search_all(*criteria)
            return imap.fetch_headers(found[-count:])[::-1]

        return await asyncio.to_thread(self._session, work, folder)

    async def message(self, uid: int, folder: str = "INBOX") -> MailMessage:
        def work(imap: ReadOnlyImap) -> MailMessage:
            found = imap.fetch_headers([uid])
            if not found:
                raise ZimbraError("zimbra: imap fetch")
            header = found[0]
            raw = imap.fetch_message(uid, size=header.size)
            return _build_message(header, raw)

        return await asyncio.to_thread(self._session, work, folder)

    async def attachment(self, uid: int, position: int, folder: str = "INBOX") -> tuple[str, bytes]:
        """The name and content of one attachment, counted from 1 in the order of `attachments`."""

        def work(imap: ReadOnlyImap) -> bytes:
            found = imap.fetch_headers([uid])
            if not found:
                raise ZimbraError("zimbra: imap fetch")
            size = found[0].size
            if size > MAX_ATTACHMENT_BYTES:
                raise ZimbraError("zimbra: message too large")
            return imap.fetch_message(uid, max_bytes=MAX_ATTACHMENT_BYTES, size=size)

        return _attachment(await asyncio.to_thread(self._session, work, folder), position)

    async def calendar_objects(self, start: datetime, end: datetime) -> list[bytes]:
        """The iCalendar text of every calendar object overlapping [start, end), as UTF-8."""
        user = self._settings.user
        url = f"https://{self._settings.host}/dav/{quote(user, safe='@')}/Calendar"
        try:
            response = await self._http.request(
                "REPORT",
                url,
                content=_calendar_query(start, end),
                headers={"Depth": "1", "Content-Type": "application/xml; charset=utf-8"},
                auth=httpx.BasicAuth(user, self._password),
                timeout=CALDAV_TIMEOUT_S,
            )
        except httpx.HTTPError:
            raise ZimbraError("zimbra: network") from None
        if response.status_code == 401:
            raise ZimbraAuthError()
        if response.status_code != 207:
            raise ZimbraError(f"zimbra: http {response.status_code}")
        try:
            root = parse_xml(response.content)
        except (ET.ParseError, ValueError):
            raise ZimbraError("zimbra: bad response") from None
        return [
            element.text.encode("utf-8")
            for element in root.iter(f"{{{_CALDAV_NS}}}calendar-data")
            if element.text and element.text.strip()
        ]


def _calendar_query(start: datetime, end: datetime) -> bytes:
    def stamp(moment: datetime) -> str:
        aware = moment if moment.tzinfo else moment.replace(tzinfo=UTC)
        return aware.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")

    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        f'<c:calendar-query xmlns:d="DAV:" xmlns:c="{_CALDAV_NS}">'
        "<d:prop><c:calendar-data/></d:prop>"
        '<c:filter><c:comp-filter name="VCALENDAR"><c:comp-filter name="VEVENT">'
        f'<c:time-range start="{stamp(start)}" end="{stamp(end)}"/>'
        "</c:comp-filter></c:comp-filter></c:filter>"
        "</c:calendar-query>"
    ).encode()

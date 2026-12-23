from __future__ import annotations

import imaplib
import re
import ssl
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import httpx
import pytest

from sorbonne_mcp import zimbra
from sorbonne_mcp.config import ZimbraSettings
from sorbonne_mcp.zimbra import (
    ReadOnlyImap,
    ZimbraAuthError,
    ZimbraClient,
    ZimbraError,
)

FIXTURES = Path(__file__).parent / "fixtures" / "school"
HOST = "mail.school.example"
USER = "student@etu.school.example"
PASSWORD = "pw-SECRET-1"
SETTINGS = ZimbraSettings(host=HOST, user=USER)
ALLOWED_COMMANDS = {"login", "list", "select", "uid search", "uid fetch", "logout"}


def _eml(name: str) -> bytes:
    return (FIXTURES / f"mail_{name}.eml").read_bytes()


class FakeImap:
    """Stands in for imaplib.IMAP4_SSL: serves a dict of uid -> raw message and records commands."""

    def __init__(
        self,
        mails: dict[int, bytes],
        *,
        seen: frozenset[int] = frozenset(),
        folders: tuple[object, ...] = (),
        sizes: dict[int, int] | None = None,
        internal: str = "01-Dec-2026 10:00:00 +0100",
    ) -> None:
        self.mails = mails
        self.seen = seen
        self.folders = folders
        self.selected: list[str] = []
        self.sizes = sizes or {}
        self.internal = internal
        self.commands: list[str] = []
        self.select_readonly: list[object] = []
        self.fetch_specs: list[str] = []
        self.search_args: list[tuple[str, ...]] = []
        # imaplib's literal: sent after the next command's arguments, then cleared.
        self.literal: bytes | None = None
        self.search_literals: list[bytes] = []
        self.login_error: Exception | None = None
        self.search_error: Exception | None = None
        self.fetch_error: Exception | None = None
        self.logout_error: Exception | None = None
        self.opened: list[tuple[str, int, float]] = []
        self.contexts: list[ssl.SSLContext] = []

    def factory(
        self, host: str, port: int, *, ssl_context: ssl.SSLContext, timeout: float
    ) -> FakeImap:
        self.opened.append((host, port, timeout))
        self.contexts.append(ssl_context)
        return self

    def login(self, user: str, password: str) -> tuple[str, list[bytes]]:
        self.commands.append("login")
        if self.login_error is not None:
            raise self.login_error
        return "OK", [b"logged in"]

    def select(self, mailbox: str = "INBOX", readonly: bool = False) -> tuple[str, list[bytes]]:
        self.commands.append("select")
        self.select_readonly.append(readonly)
        self.selected.append(mailbox)
        assert readonly is True
        return "OK", [str(len(self.mails)).encode()]

    def list(self) -> tuple[str, list[Any]]:
        self.commands.append("list")
        return "OK", [*self.folders]

    def logout(self) -> tuple[str, list[bytes]]:
        self.commands.append("logout")
        assert self.literal is None  # a literal never rides on another command
        if self.logout_error is not None:
            raise self.logout_error
        return "BYE", [b"bye"]

    def uid(self, command: str, *args: str) -> tuple[str, list[Any]]:
        self.commands.append(f"uid {command.lower()}")
        if command == "SEARCH":
            return self._search(args)
        assert command == "FETCH"
        assert self.literal is None  # a literal never rides on another command
        return self._fetch(*args)

    def _search(self, args: tuple[str, ...]) -> tuple[str, list[Any]]:
        if self.search_error is not None:
            raise self.search_error
        self.search_args.append(args)
        result = sorted(self.mails)
        words = list(args)
        if words[0] == "CHARSET":
            assert words[1] == "UTF-8" and words[-1] == "TEXT" and self.literal is not None
            needle, self.literal = self.literal, None  # sent with this command, then cleared
            self.search_literals.append(needle)
            result = [u for u in result if needle in self.mails[u]]
        if "UNSEEN" in words:
            result = [u for u in result if u not in self.seen]
        assert self.literal is None
        return "OK", [" ".join(str(u) for u in result).encode()]

    def _fetch(self, message_set: str, spec: str) -> tuple[str, list[Any]]:
        if self.fetch_error is not None:
            raise self.fetch_error
        assert "PEEK" in spec
        self.fetch_specs.append(spec)
        data: list[Any] = []
        for uid in (int(u) for u in message_set.split(",")):
            raw = self.mails.get(uid)
            if raw is None:
                continue
            head, _, body = raw.partition(b"\n\n")
            if spec.startswith("(BODY.PEEK[HEADER.FIELDS"):
                size = self.sizes.get(uid, len(raw))
                fields = b"\r\n".join(
                    line
                    for line in head.split(b"\n")
                    if line.split(b":")[0].lower() in (b"from", b"subject", b"date")
                    or line.startswith((b" ", b"\t"))
                )
                payload = fields + b"\r\n\r\n"
                flags = "\\Seen" if uid in self.seen else ""
                meta = (
                    f"{uid} (UID {uid} RFC822.SIZE {size} "
                    f'INTERNALDATE "{self.internal}" FLAGS ({flags}) '
                    f"BODY[HEADER.FIELDS (FROM SUBJECT DATE)] {{{len(payload)}}}"
                ).encode()
                data.append((meta, payload))
                data.append(b")")
            elif spec == "(BODY.PEEK[])":
                data.append((f"{uid} (UID {uid} BODY[] {{{len(raw)}}}".encode(), raw))
                data.append(b")")
            else:
                assert spec == "(BODY.PEEK[]<0.200000>)", spec
                first = raw[:200_000]  # the start of the whole message, headers included
                data.append((f"{uid} (UID {uid} BODY[]<0> {{{len(first)}}}".encode(), first))
                data.append(b")")
        return "OK", data


@pytest.fixture
def make_client(monkeypatch: pytest.MonkeyPatch) -> Callable[..., tuple[ZimbraClient, FakeImap]]:
    def make(mails: dict[int, bytes] | None = None, **kw: Any) -> tuple[ZimbraClient, FakeImap]:
        fake = FakeImap(mails if mails is not None else {1: _eml("plain")}, **kw)
        monkeypatch.setattr(zimbra, "_imap_factory", fake.factory)
        http = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(500)))
        return ZimbraClient(SETTINGS, PASSWORD, http), fake

    return make


# --- read-only proof ---------------------------------------------------------------------------


def test_write_commands_unreachable() -> None:
    for name in ("store", "append", "expunge", "copy", "move", "uid_store", "uid", "select"):
        assert not hasattr(ReadOnlyImap, name), name
    assert not hasattr(ReadOnlyImap, "__getattr__")


async def test_message_uses_only_read_commands(make_client: Any) -> None:
    client, fake = make_client({1: _eml("plain")})
    await client.message(1)
    assert set(fake.commands) <= ALLOWED_COMMANDS
    assert fake.commands[0] == "login"
    assert fake.commands[-1] == "logout"
    assert fake.fetch_specs
    assert all("PEEK" in spec for spec in fake.fetch_specs)
    assert fake.opened == [(HOST, 993, 20)]


async def test_connection_verifies_the_server_certificate(make_client: Any) -> None:
    client, fake = make_client()
    await client.search("", 1)
    (context,) = fake.contexts
    assert context.check_hostname is True
    assert context.verify_mode == ssl.CERT_REQUIRED


@pytest.mark.parametrize(
    "spec",
    [
        "(BODY[])",
        "(RFC822)",
        "(RFC822.SIZE)",
        "(FLAGS)",
        "(BODY.PEEK[]) (BODY[])",
        "BODY.PEEK[]",
        "(BODY.PEEK[] BODY[TEXT])",
    ],
)
def test_non_peek_fetch_is_refused_before_any_command(
    monkeypatch: pytest.MonkeyPatch, spec: str
) -> None:
    fake = FakeImap({1: _eml("plain")})
    monkeypatch.setattr(zimbra, "_imap_factory", fake.factory)
    imap = ReadOnlyImap(HOST)
    with pytest.raises(ValueError, match="imap fetch must peek"):
        imap._fetch("1", spec)
    assert fake.commands == []


async def test_examine_is_readonly(make_client: Any) -> None:
    client, fake = make_client()
    await client.search("", 1)
    assert fake.select_readonly == [True]


# --- errors ------------------------------------------------------------------------------------


async def test_login_failure_is_auth_error_without_password(make_client: Any) -> None:
    client, fake = make_client()
    fake.login_error = imaplib.IMAP4.error(f"[AUTHENTICATIONFAILED] bad {PASSWORD}")
    with pytest.raises(ZimbraAuthError) as info:
        await client.search("", 1)
    assert str(info.value) == "zimbra: login rejected"
    assert PASSWORD not in repr(info.value)
    assert info.value.__cause__ is None and info.value.__suppress_context__
    assert fake.commands[-1] == "logout"


async def test_login_with_unencodable_password_does_not_leak_it(make_client: Any) -> None:
    client, fake = make_client()
    fake.login_error = UnicodeEncodeError("ascii", PASSWORD, 0, 1, "ordinal not in range")
    with pytest.raises(ZimbraError) as info:
        await client.search("", 1)
    assert str(info.value) == "zimbra: imap login"
    assert PASSWORD not in repr(info.value)
    assert info.value.__cause__ is None and info.value.__suppress_context__


@pytest.mark.parametrize("attr", ["search_error", "fetch_error"])
async def test_other_imap_errors_have_fixed_text(make_client: Any, attr: str) -> None:
    client, fake = make_client()
    setattr(fake, attr, imaplib.IMAP4.error(f"server text {PASSWORD}"))
    with pytest.raises(ZimbraError) as info:
        await client.search("", 5)
    assert str(info.value) in {"zimbra: imap search", "zimbra: imap fetch"}
    assert PASSWORD not in repr(info.value) and "server text" not in str(info.value)
    assert info.value.__cause__ is None and info.value.__suppress_context__
    assert fake.commands[-1] == "logout"


@pytest.mark.parametrize(
    "exc", [OSError("boom"), TimeoutError("slow"), ssl.SSLError("tls " + PASSWORD)]
)
async def test_network_errors_are_fixed_text(make_client: Any, exc: Exception) -> None:
    client, fake = make_client()
    fake.search_error = exc
    with pytest.raises(ZimbraError) as info:
        await client.search("", 5)
    assert str(info.value) == "zimbra: network"
    assert PASSWORD not in repr(info.value)
    assert info.value.__cause__ is None and info.value.__suppress_context__
    assert not isinstance(info.value, ZimbraAuthError)


async def test_connect_failure_is_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(host: str, port: int, *, ssl_context: ssl.SSLContext, timeout: float) -> Any:
        raise ConnectionRefusedError("no")

    monkeypatch.setattr(zimbra, "_imap_factory", refuse)
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(500)))
    client = ZimbraClient(SETTINGS, PASSWORD, http)
    with pytest.raises(ZimbraError, match=r"^zimbra: network$"):
        await client.search("", 1)


async def test_logout_failure_neither_raises_nor_masks(make_client: Any) -> None:
    client, fake = make_client()
    fake.logout_error = imaplib.IMAP4.abort("socket error")
    assert [h.uid for h in await client.search("", 1)] == [1]
    fake.search_error = imaplib.IMAP4.error("x")
    fake.logout_error = OSError("gone")
    with pytest.raises(ZimbraError, match=r"^zimbra: imap search$"):
        await client.search("", 1)


# --- headers -----------------------------------------------------------------------------------


def _numbered(n: int) -> dict[int, bytes]:
    return {u: _eml("plain") for u in range(1, n + 1)}


@pytest.mark.parametrize(("asked", "expected"), [(3, 3), (0, 1), (-4, 1), (500, 50)])
async def test_recent_is_newest_first_and_clamped(
    make_client: Any, asked: int, expected: int
) -> None:
    client, _ = make_client(_numbered(80))
    headers = await client.search("", asked)
    assert [h.uid for h in headers] == list(range(80, 80 - expected, -1))


async def test_recent_on_empty_mailbox(make_client: Any) -> None:
    client, _ = make_client({})
    assert await client.search("", 5) == []


async def test_header_fields(make_client: Any) -> None:
    client, _ = make_client({1: _eml("plain"), 2: _eml("alternative")})
    first, second = (await client.search("", 50))[::-1]
    assert first.uid == 1
    assert first.sender == "Prof Exemple"
    assert first.sender_addr == "prof@school.example"
    assert first.subject == "Café room change"
    assert first.size == len(_eml("plain"))
    assert first.received == datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
    assert first.received.utcoffset() == timedelta(0)
    assert second.sender == "prof@school.example"
    assert second.subject == "Both parts"


async def test_internaldate_with_offset_is_converted_to_utc(make_client: Any) -> None:
    client, _ = make_client({1: _eml("plain")}, internal=" 1-Dec-2026 23:30:00 -0500")
    (header,) = (await client.search("", 50))[::-1]
    assert header.received == datetime(2026, 12, 2, 4, 30, tzinfo=UTC)
    assert header.received.utcoffset() == timedelta(0)


def test_header_subject_with_control_characters_is_one_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw = b"From: A <a@school.example>\nSubject: line one\n\tline two\nDate: x\n\nbody\n"
    fake = FakeImap({1: raw})
    monkeypatch.setattr(zimbra, "_imap_factory", fake.factory)
    imap = ReadOnlyImap(HOST)
    imap.login(USER, PASSWORD)
    imap.examine("INBOX")
    (header,) = imap.fetch_headers([1])
    assert header.subject == "line one line two"
    assert "\n" not in header.subject
    assert header.received == datetime(2026, 12, 1, 9, 0, tzinfo=UTC)


# --- search ------------------------------------------------------------------------------------


def _mail(subject: str, body: str) -> bytes:
    return (
        f"From: Prof Exemple <prof@school.example>\nSubject: {subject}\n"
        f"Date: Tue, 01 Dec 2026 10:00:00 +0100\nContent-Type: text/plain; charset=utf-8\n\n"
        f"{body}\n"
    ).encode()


async def test_search_sends_the_query_as_a_literal(make_client: Any) -> None:
    client, fake = make_client(
        {1: _mail("Agenda", "La réunion est lundi."), 2: _mail("Other", "Rien de neuf.")}
    )
    headers = await client.search("réunion", 10)
    assert [h.uid for h in headers] == [1]
    assert headers[0].subject == "Agenda"
    # The query is never part of the command line: only the literal carries it.
    assert fake.search_args == [("CHARSET", "UTF-8", "ALL", "TEXT")]
    assert fake.search_literals == ["réunion".encode()]
    assert fake.literal is None
    assert set(fake.commands) <= ALLOWED_COMMANDS
    assert fake.commands[0] == "login" and fake.commands[-1] == "logout"
    assert fake.select_readonly == [True]
    assert fake.fetch_specs and all("PEEK" in spec for spec in fake.fetch_specs)


@pytest.mark.parametrize(
    ("asked", "expected"),
    [(3, [30, 28, 26]), (0, [30]), (-2, [30]), (500, list(range(30, 0, -2)))],
)
async def test_search_newest_first_capped(
    make_client: Any, asked: int, expected: list[int]
) -> None:
    mails = {u: _mail(f"Mail {u}", "oral" if u % 2 == 0 else "written") for u in range(1, 31)}
    client, _ = make_client(mails)
    assert [h.uid for h in await client.search("oral", asked)] == expected


async def test_search_without_a_match_fetches_nothing(make_client: Any) -> None:
    client, fake = make_client({1: _mail("Agenda", "Nothing here.")})
    assert await client.search("absent", 10) == []
    assert fake.fetch_specs == []
    assert fake.commands[-1] == "logout"


@pytest.mark.parametrize(
    "query", ["exam\r\nA1 LOGOUT", "", "a" * 101, "exam\x00", "tab\there", "hidden\u202e"]
)
def test_search_text_refuses_crlf_before_any_command(
    monkeypatch: pytest.MonkeyPatch, query: str
) -> None:
    fake = FakeImap({1: _eml("plain")})
    monkeypatch.setattr(zimbra, "_imap_factory", fake.factory)
    imap = ReadOnlyImap(HOST)
    with pytest.raises(ValueError, match=r"^imap search query rejected$"):
        imap.search_text(query)
    assert fake.commands == [] and fake.literal is None


def test_search_text_takes_up_to_100_characters(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeImap({1: _mail("Long", "é" * 100)})
    monkeypatch.setattr(zimbra, "_imap_factory", fake.factory)
    imap = ReadOnlyImap(HOST)
    imap.login(USER, PASSWORD)
    imap.examine("INBOX")
    assert imap.search_text("é" * 100) == [1]
    assert fake.search_literals == [("é" * 100).encode()]
    imap.logout()


def test_search_text_clears_the_literal_when_the_search_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeImap({1: _eml("plain")})
    monkeypatch.setattr(zimbra, "_imap_factory", fake.factory)
    imap = ReadOnlyImap(HOST)
    fake.search_error = imaplib.IMAP4.error("bad state")  # raised before imaplib sends anything
    with pytest.raises(ZimbraError, match=r"^zimbra: imap search$"):
        imap.search_text("exam")
    assert fake.literal is None  # it cannot ride on the LOGOUT that follows
    imap.logout()


# --- messages ----------------------------------------------------------------------------------


async def test_message_prefers_plain_then_html(make_client: Any) -> None:
    client, _ = make_client({1: _eml("alternative"), 2: _eml("html_only")})
    both = await client.message(1)
    assert both.text == "Plain version wins."
    assert both.header.uid == 1 and both.header.subject == "Both parts"
    assert both.to == "student@etu.school.example"
    html = await client.message(2)
    assert html.text == "First line\nSecond line"
    assert "color" not in html.text


async def test_message_caps_text_and_lists_attachments(make_client: Any) -> None:
    long_body = "word " * 10_000
    raw = (
        b"From: prof@school.example\nSubject: Long\nDate: Tue, 01 Dec 2026 10:00:00 +0000\n"
        b"MIME-Version: 1.0\nContent-Type: text/plain; charset=utf-8\n\n" + long_body.encode()
    )
    client, _ = make_client({1: raw, 2: _eml("attachment")})
    capped = await client.message(1)
    assert len(capped.text) == zimbra.MAX_TEXT_CHARS
    assert capped.truncated_chars == len(long_body.strip()) - zimbra.MAX_TEXT_CHARS
    assert capped.attachments == ()
    att = await client.message(2)
    assert att.text == "See the attached notes."
    assert att.truncated_chars == 0
    assert att.attachments == ("notes.pdf", "extra.txt")


async def test_broken_mime_and_unknown_charset_do_not_raise(make_client: Any) -> None:
    client, _ = make_client({1: _eml("unknown_charset"), 2: _eml("truncated")})
    odd = await client.message(1)
    assert odd.header.subject == "Odd charset"
    assert "Readable anyway." in odd.text
    cut = await client.message(2)
    assert cut.header.subject == "Cut short"
    assert cut.text.startswith("First part survives.")


async def test_undecodable_part_is_skipped(make_client: Any) -> None:
    raw = (
        b"From: p@school.example\nSubject: Mixed\nDate: Tue, 01 Dec 2026 10:00:00 +0000\n"
        b"MIME-Version: 1.0\nContent-Type: multipart/mixed; boundary=b\n\n"
        b"--b\nContent-Type: text/plain; charset=utf-8\nContent-Transfer-Encoding: base64\n\n"
        b"!!!not base64!!!\n--b\nContent-Type: text/plain; charset=utf-8\n\ngood part\n--b--\n"
    )
    client, _ = make_client({1: raw})
    message = await client.message(1)
    assert "good part" in message.text


async def test_huge_message_fetches_partial_text(make_client: Any) -> None:
    client, fake = make_client({1: _eml("plain")}, sizes={1: 3_000_000})
    message = await client.message(1)
    assert fake.fetch_specs[-1] == "(BODY.PEEK[]<0.200000>)"
    assert "(BODY.PEEK[])" not in fake.fetch_specs
    assert message.text == "Hello,\n\nThe review moves to room B12."
    assert message.header.size == 3_000_000
    assert message.to == USER  # the headers are part of the fetch


async def test_huge_multipart_mail_decodes_from_its_first_bytes(make_client: Any) -> None:
    """A teacher's mail with a big PDF: the text part is base64 and the boundary is in the
    headers, so the partial fetch must start at the headers."""
    msg = EmailMessage()
    msg["From"] = "prof@school.example"
    msg["To"] = USER
    msg["Subject"] = "DM 4"
    msg["Date"] = "Tue, 01 Dec 2026 10:00:00 +0100"
    text = "Bonjour,\nLe DM 4 est \u00e0 rendre pour vendredi 11 d\u00e9cembre.\nCordialement"
    msg.set_content(text, cte="base64")
    msg.add_attachment(
        b"%PDF" + b"\0" * 3_000_000, maintype="application", subtype="pdf", filename="dm4.pdf"
    )
    raw = msg.as_bytes()
    assert len(raw) > 2_000_000
    client, fake = make_client({1: raw})
    message = await client.message(1)
    assert fake.fetch_specs[-1] == "(BODY.PEEK[]<0.200000>)"
    assert message.text == text
    assert message.attachments == ("dm4.pdf",)
    assert message.to == USER
    assert message.truncated_chars == 0


async def test_missing_message_is_an_imap_fetch_error(make_client: Any) -> None:
    client, fake = make_client({1: _eml("plain")})
    with pytest.raises(ZimbraError, match=r"^zimbra: imap fetch$"):
        await client.message(99)
    assert fake.commands[-1] == "logout"


# --- CalDAV ------------------------------------------------------------------------------------


def _caldav_client(handler: Callable[[httpx.Request], httpx.Response]) -> ZimbraClient:
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return ZimbraClient(SETTINGS, PASSWORD, http)


START = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
END = datetime(2026, 12, 31, 12, 30, 5, tzinfo=timezone(timedelta(hours=1)))


async def test_caldav_report_returns_calendar_data() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(207, content=(FIXTURES / "caldav_report.xml").read_bytes())

    objects = await _caldav_client(handler).calendar_objects(START, END)
    assert len(objects) == 2
    assert b"SUMMARY:Exam review session" in objects[0]
    assert "SUMMARY:Café seminar".encode() in objects[1]
    (request,) = seen
    assert request.method == "REPORT"
    assert request.headers["Depth"] == "1"
    assert str(request.url) == f"https://{HOST}/dav/student@etu.school.example/Calendar"
    assert PASSWORD not in str(request.url)
    assert request.headers["Authorization"].startswith("Basic ")
    body = request.content.decode()
    assert "calendar-query" in body
    assert 'start="20261201T000000Z"' in body
    assert 'end="20261231T113005Z"' in body
    assert request.extensions["timeout"]["read"] == 30


async def test_caldav_401_is_auth_error() -> None:
    client = _caldav_client(lambda r: httpx.Response(401, text=PASSWORD))
    with pytest.raises(ZimbraAuthError) as info:
        await client.calendar_objects(START, END)
    assert str(info.value) == "zimbra: login rejected"


async def test_caldav_other_status() -> None:
    client = _caldav_client(lambda r: httpx.Response(503, text="down"))
    with pytest.raises(ZimbraError, match=r"^zimbra: http 503$") as info:
        await client.calendar_objects(START, END)
    assert not isinstance(info.value, ZimbraAuthError)


@pytest.mark.parametrize(
    "body",
    [
        b"<not xml",
        b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY e "boom">]><x>&e;</x>',
        b"",
    ],
)
async def test_caldav_unparseable_207_is_bad_response(body: bytes) -> None:
    client = _caldav_client(lambda r: httpx.Response(207, content=body))
    with pytest.raises(ZimbraError, match=r"^zimbra: bad response$"):
        await client.calendar_objects(START, END)


async def test_caldav_network_error_is_fixed_text() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"cannot reach {request.url} {PASSWORD}")

    with pytest.raises(ZimbraError) as info:
        await _caldav_client(handler).calendar_objects(START, END)
    assert str(info.value) == "zimbra: network"
    assert info.value.__cause__ is None and info.value.__suppress_context__


async def test_caldav_empty_multistatus_is_empty_list() -> None:
    body = b'<?xml version="1.0"?><D:multistatus xmlns:D="DAV:"/>'
    client = _caldav_client(lambda r: httpx.Response(207, content=body))
    assert await client.calendar_objects(START, END) == []


def test_error_texts_are_fixed() -> None:
    assert str(ZimbraAuthError()) == "zimbra: login rejected"
    assert re.fullmatch(r"zimbra: [a-z0-9 ]+", str(ZimbraError("zimbra: network")))


# --- folders, filters and attachments ----------------------------------------------------------


async def test_folders_are_decoded_and_containers_are_left_out(make_client: Any) -> None:
    client, _ = make_client(
        folders=(
            b'(\\HasNoChildren) "/" "INBOX"',
            b'(\\HasNoChildren) "/" "Envoy&AOk-s"',
            b'(\\Noselect) "/" "Shared"',
            b'(\\HasNoChildren) "/" "R&-D"',
            (b'(\\HasNoChildren) "/" {5}', b'a "b"'),
            b"",
        )
    )
    assert await client.folders() == ["INBOX", "Envoyés", "R&D", 'a "b"']


async def test_a_folder_name_is_encoded_and_quoted(make_client: Any) -> None:
    client, fake = make_client()
    await client.search("", 1, folder='Envoyés "x" R&D')
    assert fake.selected == ['"Envoy&AOk-s \\"x\\" R&-D"']
    assert fake.select_readonly == [True]


@pytest.mark.parametrize("folder", ["", "a\r\nb", "x" * 300])
async def test_a_bad_folder_name_sends_nothing(make_client: Any, folder: str) -> None:
    client, fake = make_client()
    with pytest.raises(ZimbraError, match="folder"):
        await client.search("", 1, folder=folder)
    assert fake.selected == []


async def test_filters_go_before_the_text(make_client: Any) -> None:
    client, fake = make_client({1: _mail("a", "oral"), 2: _mail("b", "oral")}, seen=frozenset({1}))
    found = await client.search("oral", 10, since=date(2026, 3, 7), unread=True)
    assert [(h.uid, h.seen) for h in found] == [(2, False)]
    assert fake.search_args == [("CHARSET", "UTF-8", "UNSEEN", "SINCE", "07-Mar-2026", "TEXT")]
    assert [(h.uid, h.seen) for h in await client.search("", 10)] == [(2, False), (1, True)]
    assert fake.search_args[-1] == ("ALL",)


async def test_message_carries_the_fields_a_reply_needs(make_client: Any) -> None:
    raw = (
        b"From: a@school.example\nTo: b@school.example\nCc: c@school.example\n"
        b"Reply-To: list@school.example\nMessage-ID: <m1@school.example>\nSubject: s\n\nhi\n"
    )
    client, _ = make_client({1: raw})
    message = await client.message(1)
    assert message.cc == "c@school.example"
    assert message.reply_to == "list@school.example"
    assert message.message_id == "<m1@school.example>"


async def test_attachment_bytes_by_position(make_client: Any) -> None:
    client, _ = make_client({1: _eml("attachment")})
    assert (await client.message(1)).attachments == ("notes.pdf", "extra.txt")
    assert await client.attachment(1, 1) == ("notes.pdf", b"%PDF-1.4\n")
    name, data = await client.attachment(1, 2)
    assert name == "extra.txt" and b"attached text" in data
    with pytest.raises(ZimbraError, match="attachment"):
        await client.attachment(1, 3)


async def test_attachment_of_a_mail_over_the_partial_limit_is_whole(make_client: Any) -> None:
    client, fake = make_client({1: _eml("attachment")}, sizes={1: 3_000_000})
    assert await client.attachment(1, 1) == ("notes.pdf", b"%PDF-1.4\n")
    assert "(BODY.PEEK[])" in fake.fetch_specs

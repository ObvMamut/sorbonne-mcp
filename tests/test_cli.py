from __future__ import annotations

import imaplib
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from sorbonne_mcp import zimbra
from sorbonne_mcp.auth import LoginGuard
from sorbonne_mcp.cli import WANTED_WRITES, main, probe, setup
from sorbonne_mcp.config import (
    MOODLE_TOKEN,
    PASSWORD,
    Config,
    ConfigError,
    MoodleSettings,
    Paths,
    ZimbraSettings,
    load_config,
    read_secret,
    write_secret,
)
from sorbonne_mcp.server import App, LocalFiles
from sorbonne_mcp.sso import SsoError, SsoRejected
from tests.test_zimbra import FakeImap, _eml

TOKEN = "a" * 32
ANSWERS = ["https://moodle.example.org/", "12345678", "mail.example.org", "me@school.example"]


class Terminal:
    def __init__(self, *answers: str, password: str = "pw-SECRET") -> None:
        self.answers = list(answers)
        self.password = password
        self.shown: list[str] = []

    def ask(self, prompt: str) -> str:
        self.shown.append(prompt)
        return self.answers.pop(0)

    def ask_password(self, prompt: str) -> str:
        self.shown.append(prompt)
        return self.password

    def say(self, text: str) -> None:
        self.shown.append(text)


class Login:
    def __init__(self, answer: str | Exception = TOKEN) -> None:
        self.answer = answer
        self.calls: list[tuple[str, str, str]] = []

    async def __call__(self, url: str, login: str, password: str) -> str:
        self.calls.append((url, login, password))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


@pytest.fixture
def imap(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeImap]:
    fake = FakeImap({1: _eml("plain")}, folders=(b'() "/" "INBOX"',))
    monkeypatch.setattr(zimbra, "_imap_factory", fake.factory)
    yield fake


async def test_setup_stores_what_works(paths: Paths, imap: FakeImap) -> None:
    terminal, login = Terminal(*ANSWERS), Login()
    assert await setup(paths, terminal, login=login) == 0
    assert login.calls == [("https://moodle.example.org", "12345678", "pw-SECRET")]
    assert load_config(paths).zimbra.user == "me@school.example"
    assert read_secret(paths, PASSWORD) == "pw-SECRET"
    assert read_secret(paths, MOODLE_TOKEN) == TOKEN
    assert not any("pw-SECRET" in line or TOKEN in line for line in terminal.shown)


async def test_setup_offers_the_current_answers(paths: Paths, imap: FakeImap) -> None:
    await setup(paths, Terminal(*ANSWERS), login=Login())
    login = Login()
    assert await setup(paths, Terminal("", "", "", ""), login=login) == 0
    assert login.calls[0][:2] == ("https://moodle.example.org", "12345678")


@pytest.mark.parametrize("error", [SsoRejected(), SsoError("sso: network")])
async def test_a_password_that_did_not_work_is_not_stored(
    paths: Paths, imap: FakeImap, error: Exception
) -> None:
    assert await setup(paths, Terminal(*ANSWERS), login=Login(error)) == 1
    with pytest.raises(ConfigError):
        read_secret(paths, PASSWORD)
    assert imap.commands == []  # one failed login is enough


async def test_a_bad_address_never_sees_the_password(paths: Paths) -> None:
    login = Login()
    terminal = Terminal("http://moodle.example.org", *ANSWERS[1:])
    assert await setup(paths, terminal, login=login) == 1
    assert login.calls == []


async def test_a_refused_mailbox_is_reported(paths: Paths, imap: FakeImap) -> None:
    imap.login_error = imaplib.IMAP4.error("no")
    terminal = Terminal(*ANSWERS)
    assert await setup(paths, terminal, login=Login()) == 1
    assert "e-mail" in terminal.shown[-1]
    # Tried once; the next attempt is the user running setup again.
    assert imap.commands.count("login") == 1


def test_setup_needs_a_terminal(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("SORBONNE_MCP_DIR", str(tmp_path / "c"))
    monkeypatch.setattr("sys.stdin", open(os_devnull()))
    assert main(["setup"]) == 1
    assert not (tmp_path / "c").exists()


def os_devnull() -> str:
    import os

    return os.devnull


def test_serving_before_setup_says_what_to_do(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("SORBONNE_MCP_DIR", str(tmp_path / "c"))
    assert main([]) == 1
    out = capsys.readouterr()
    assert out.out == "" and "sorbonne-mcp setup" in out.err


async def test_probe_reports_what_is_missing_without_personal_data(
    paths: Paths, tmp_path: Path, imap: FakeImap
) -> None:
    write_secret(paths, PASSWORD, "pw-SECRET")
    write_secret(paths, MOODLE_TOKEN, TOKEN)
    granted = [{"name": name} for name in WANTED_WRITES if name != "mod_forum_delete_post"]
    soap = [
        {"Body": {"AuthResponse": {"authToken": [{"_content": "tok-1"}]}}},
        {"Body": {"GetFolderResponse": {"folder": [{"id": "1", "name": "Private name"}]}}},
    ]

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.host == "moodle.example.org":
            site = {"userid": 42, "fullname": "Sam Example", "functions": granted}
            return httpx.Response(200, json={**site, "uploadfiles": 1})
        return httpx.Response(200, json=soap.pop(0))

    app = App(
        Config(
            MoodleSettings("https://moodle.example.org", "1"),
            ZimbraSettings("mail.example.org", "me@school.example"),
        ),
        paths,
        httpx.AsyncClient(transport=httpx.MockTransport(answer)),
        LocalFiles(tmp_path),
        clock=lambda: datetime(2026, 12, 23, tzinfo=UTC),
    )
    lines = await probe(app)
    text = "\n".join(lines)
    assert "MISSING mod_forum_delete_post" in text and text.count("MISSING") == 1
    assert "OK Moodle file upload" in text
    assert "OK Zimbra SOAP" in text and "OK Zimbra IMAP" in text
    for private in ("Sam", "Private name", "me@school.example", "pw-SECRET", TOKEN, "tok-1"):
        assert private not in text


async def test_probe_stops_at_a_rejected_password(
    paths: Paths, tmp_path: Path, imap: FakeImap
) -> None:
    write_secret(paths, PASSWORD, "pw-SECRET")
    write_secret(paths, MOODLE_TOKEN, TOKEN)
    imap.login_error = imaplib.IMAP4.error("no")
    calls: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        return httpx.Response(200, json={"userid": 1, "functions": []})

    config = Config(
        MoodleSettings("https://moodle.example.org", "1"),
        ZimbraSettings("mail.example.org", "me@school.example"),
    )
    http = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    lines = await probe(App(config, paths, http, LocalFiles(tmp_path)))
    assert any(line.startswith("FAIL Zimbra IMAP") for line in lines)
    assert "mail.example.org" not in calls
    with pytest.raises(Exception, match="setup"):
        async with LoginGuard(paths).password():
            pass

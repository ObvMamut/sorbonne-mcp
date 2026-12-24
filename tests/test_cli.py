from __future__ import annotations

import io
import os
from pathlib import Path

import httpx
import pytest

from sorbonne_mcp import cli
from sorbonne_mcp.cli import WANTED, main, probe, setup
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
from sorbonne_mcp.files import LocalFiles
from sorbonne_mcp.server import App
from sorbonne_mcp.sso import SsoError, SsoRejected
from tests.zcs import HOST, USER, Zcs, fault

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
def zcs(monkeypatch: pytest.MonkeyPatch) -> Zcs:
    """The mail server every client the command line makes will talk to."""
    server = Zcs()
    real = httpx.AsyncClient
    monkeypatch.setattr(
        cli.httpx, "AsyncClient", lambda: real(transport=httpx.MockTransport(server))
    )
    return server


async def test_setup_stores_what_works(paths: Paths, zcs: Zcs) -> None:
    terminal, login = Terminal(*ANSWERS), Login()
    assert await setup(paths, terminal, login=login) == 0
    assert login.calls == [("https://moodle.example.org", "12345678", "pw-SECRET")]
    assert load_config(paths).zimbra.user == "me@school.example"
    assert read_secret(paths, PASSWORD) == "pw-SECRET"
    assert read_secret(paths, MOODLE_TOKEN) == TOKEN
    assert not any("pw-SECRET" in line or TOKEN in line for line in terminal.shown)


async def test_setup_offers_the_current_answers(paths: Paths, zcs: Zcs) -> None:
    await setup(paths, Terminal(*ANSWERS), login=Login())
    login = Login()
    assert await setup(paths, Terminal("", "", "", ""), login=login) == 0
    assert login.calls[0][:2] == ("https://moodle.example.org", "12345678")


@pytest.mark.parametrize("error", [SsoRejected(), SsoError("sso: network")])
async def test_a_password_that_did_not_work_is_not_stored(
    paths: Paths, zcs: Zcs, error: Exception
) -> None:
    assert await setup(paths, Terminal(*ANSWERS), login=Login(error)) == 1
    with pytest.raises(ConfigError):
        read_secret(paths, PASSWORD)
    assert zcs.logins == 0  # one failed login is enough


async def test_a_bad_address_never_sees_the_password(paths: Paths) -> None:
    login = Login()
    terminal = Terminal("http://moodle.example.org", *ANSWERS[1:])
    assert await setup(paths, terminal, login=login) == 1
    assert login.calls == []


async def test_a_refused_mailbox_is_reported(paths: Paths, zcs: Zcs) -> None:
    zcs.answers["Auth"] = fault("account.AUTH_FAILED")
    terminal = Terminal(*ANSWERS)
    assert await setup(paths, terminal, login=Login()) == 1
    assert "e-mail" in terminal.shown[-1]
    # Tried once; the next attempt is the user running setup again.
    assert zcs.logins == 1


def test_setup_needs_a_terminal(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("SORBONNE_MCP_DIR", str(tmp_path / "c"))
    monkeypatch.setattr("sys.stdin", open(os.devnull))
    assert main(["setup"]) == 1
    assert not (tmp_path / "c").exists()


def test_setup_without_a_terminal_takes_flags_and_the_password_from_stdin(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    zcs: Zcs,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("SORBONNE_MCP_DIR", str(tmp_path / "c"))
    monkeypatch.setattr("sys.stdin", io.StringIO("pw-SECRET\n"))
    login = Login()
    monkeypatch.setattr(cli, "renew_token", login)
    flags = ["--moodle-url", ANSWERS[0], "--login", ANSWERS[1]]
    flags += ["--zimbra-host", ANSWERS[2], "--zimbra-user", ANSWERS[3], "--password-stdin"]
    assert main(["setup", *flags]) == 0
    assert login.calls == [("https://moodle.example.org", "12345678", "pw-SECRET")]
    assert read_secret(Paths(tmp_path / "c"), PASSWORD) == "pw-SECRET"
    out = capsys.readouterr()
    assert "pw-SECRET" not in out.out + out.err


def test_setup_from_stdin_needs_every_address(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("SORBONNE_MCP_DIR", str(tmp_path / "c"))
    monkeypatch.setattr("sys.stdin", io.StringIO("pw-SECRET\n"))
    login = Login()
    monkeypatch.setattr(cli, "renew_token", login)
    assert main(["setup", "--moodle-url", ANSWERS[0], "--password-stdin"]) == 1
    assert login.calls == []


def test_serving_before_setup_says_what_to_do(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("SORBONNE_MCP_DIR", str(tmp_path / "c"))
    assert main([]) == 1
    out = capsys.readouterr()
    assert out.out == "" and "sorbonne-mcp setup" in out.err


def _app(paths: Paths, tmp_path: Path, site: dict[str, object], zcs: Zcs) -> App:
    write_secret(paths, PASSWORD, "pw-SECRET")
    write_secret(paths, MOODLE_TOKEN, TOKEN)

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.host == "moodle.example.org":
            return httpx.Response(200, json=site)
        return zcs(request)

    config = Config(MoodleSettings("https://moodle.example.org", "1"), ZimbraSettings(HOST, USER))
    http = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    return App(config, paths, http, LocalFiles(tmp_path, private=paths.root))


async def test_probe_reports_what_is_missing_without_personal_data(
    paths: Paths, tmp_path: Path
) -> None:
    granted = [{"name": name} for name in WANTED if name != "mod_forum_delete_post"]
    site = {"userid": 42, "fullname": "Sam Example", "functions": granted, "uploadfiles": 1}
    text = "\n".join(await probe(_app(paths, tmp_path, site, Zcs())))
    assert "MISSING mod_forum_delete_post" in text and text.count("MISSING") == 1
    assert "OK Moodle file upload" in text and "OK Zimbra" in text
    for private in ("Sam", "Cours", USER, "pw-SECRET", TOKEN, "tok-1"):
        assert private not in text


async def test_probe_reports_a_rejected_password(paths: Paths, tmp_path: Path) -> None:
    zcs = Zcs(Auth=fault("account.AUTH_FAILED"))
    lines = await probe(_app(paths, tmp_path, {"userid": 1, "functions": []}, zcs))
    assert "FAIL Zimbra: zimbra: login rejected" in lines and zcs.logins == 1


def test_each_kind_of_server_has_its_own_token(
    paths: Paths, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("SORBONNE_MCP_DIR", str(paths.root))
    printed = []
    for argv in (["token"], ["token", "--read-only"], ["token"]):
        assert main(argv) == 0
        printed.append(capsys.readouterr().out.strip())
    assert printed[0] == printed[2] != printed[1] and len(printed[1]) >= 40


def test_read_only_is_for_http(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        main(["serve", "--read-only"])
    assert "--http" in capsys.readouterr().err

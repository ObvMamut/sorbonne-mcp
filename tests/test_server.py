from __future__ import annotations

import json
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.fastmcp.exceptions import ToolError

from sorbonne_mcp import zimbra
from sorbonne_mcp.config import (
    MOODLE_TOKEN,
    PASSWORD,
    Config,
    MoodleSettings,
    Paths,
    ZimbraSettings,
    save_config,
    write_secret,
)
from sorbonne_mcp.server import App, LocalFiles, build_server
from tests.test_zimbra import FakeImap, _eml, _mail

FIXTURES = Path(__file__).parent / "fixtures" / "school"
BASE = "https://moodle.example.org"
NOW = datetime(2026, 11, 29, 9, 0, tzinfo=UTC)
TOKEN = "a" * 32
Call = Callable[..., object]


def _fixture(name: str) -> object:
    return json.loads((FIXTURES / f"moodle_{name}.json").read_text(encoding="utf-8"))


ANSWERS = {
    "core_webservice_get_site_info": _fixture("site_info"),
    "core_enrol_get_users_courses": _fixture("courses"),
    "core_course_get_contents": _fixture("contents"),
    "mod_assign_get_assignments": _fixture("assignments"),
    "mod_assign_get_submission_status": _fixture("submission_status_submitted"),
    "mod_quiz_get_quizzes_by_courses": _fixture("quizzes"),
    "mod_quiz_get_user_attempts": _fixture("quiz_attempts_open"),
    "mod_forum_get_forums_by_courses": _fixture("forums"),
    "mod_forum_get_forum_discussions": _fixture("discussions"),
    "mod_forum_get_discussion_posts": _fixture("posts"),
    "gradereport_user_get_grade_items": _fixture("grade_items"),
}


class School:
    """Moodle and CalDAV behind one transport, and the fake mailbox."""

    def __init__(self, paths: Paths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.answers = dict(ANSWERS)
        self.calendar: httpx.Response = httpx.Response(500)
        self.moodle_calls: list[dict[str, list[str]]] = []
        self.imap = FakeImap({1: _mail("Agenda", "La réunion est lundi."), 2: _eml("attachment")})
        monkeypatch.setattr(zimbra, "_imap_factory", self.imap.factory)
        write_secret(paths, PASSWORD, "pw-SECRET")
        write_secret(paths, MOODLE_TOKEN, TOKEN)
        config = Config(
            MoodleSettings(BASE, "12345678"),
            ZimbraSettings("mail.example.org", "me@school.example"),
        )
        http = httpx.AsyncClient(transport=httpx.MockTransport(self._answer))
        self.app = App(config, paths, http, LocalFiles(tmp_path / "dl"), clock=lambda: NOW)
        self.server = build_server(self.app)

    def _answer(self, request: httpx.Request) -> httpx.Response:
        if request.method == "REPORT":
            return self.calendar
        if "pluginfile.php" in request.url.path:
            return httpx.Response(200, content=b"%PDF")
        form = parse_qs(request.content.decode())
        self.moodle_calls.append(form)
        return httpx.Response(200, json=self.answers[form["wsfunction"][0]])

    async def __call__(self, tool: str, **arguments: object) -> str:
        content, _ = await self.server.call_tool(tool, arguments)  # type: ignore[misc]
        (block,) = content
        return str(block.text)


@pytest.fixture
def school(paths: Paths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> School:
    return School(paths, tmp_path, monkeypatch)


async def test_every_tool_is_marked_read_only_and_described(school: School) -> None:
    tools = await school.server.list_tools()
    assert {t.name.partition("_")[0] for t in tools} == {"moodle", "zimbra"}
    assert len(tools) == 16
    for tool in tools:
        assert tool.annotations is not None and tool.annotations.readOnlyHint is True, tool.name
        assert tool.description


async def test_courses_are_fenced_as_untrusted(school: School) -> None:
    text = await school("moodle_courses")
    assert text.startswith("<<<UNTRUSTED DATA from Moodle") and text.endswith("DATA>>>")
    assert "id=3" in text and "MATHS101" in text


async def test_course_lists_activities_and_files(school: School) -> None:
    text = await school("moodle_course", course_id=3)
    assert "Week 1" in text and "Lecture notes" in text and "notes-week1.pdf" in text


async def test_deadlines_in_the_window_with_their_state(school: School) -> None:
    due = datetime.fromtimestamp(1796000000, UTC)
    assert (due - NOW).days < 14
    text = await school("moodle_deadlines", days=14)
    assert "Problem set 4" in text and "submitted" in text and "assignment_id=11" in text
    assert "Reading log" not in text  # no due date
    assert "Problem set 4" not in await school("moodle_deadlines", days=0)


async def test_assignment_shows_the_subject_and_the_submission(school: School) -> None:
    text = await school("moodle_assignment", assignment_id=11)
    assert "Solve exercises" in text and "Status: submitted" in text
    with pytest.raises(ToolError, match="no assignment"):
        await school("moodle_assignment", assignment_id=999)


async def test_grades_forums_and_posts(school: School) -> None:
    assert "/" in await school("moodle_grades", course_id=3)
    assert "forum_id=" in await school("moodle_forums")
    assert "discussion_id=" in await school("moodle_discussions", forum_id=1)
    assert "post_id=" in await school("moodle_discussion", discussion_id=1)


async def test_the_user_id_is_asked_once(school: School) -> None:
    await school("moodle_courses")
    await school("moodle_courses")
    names = [call["wsfunction"][0] for call in school.moodle_calls]
    assert names.count("core_webservice_get_site_info") == 1


async def test_download_says_where_the_file_is(school: School, tmp_path: Path) -> None:
    text = await school("moodle_download", url=f"{BASE}/webservice/pluginfile.php/1/a/n.pdf")
    assert str(tmp_path / "dl" / "n.pdf") in text


async def test_mail_search_get_and_attachment(school: School, tmp_path: Path) -> None:
    text = await school("zimbra_search", query="réunion", since="2026-11-01")
    assert "uid=1" in text and "Agenda" in text and "unread" in text
    assert school.imap.search_args[-1][2:4] == ("SINCE", "01-Nov-2026")
    text = await school("zimbra_get", uid=2)
    assert "See the attached notes." in text and "1. notes.pdf" in text
    text = await school("zimbra_download_attachment", uid=2, position=1)
    assert str(tmp_path / "dl" / "notes.pdf") in text


async def test_calendar(school: School) -> None:
    ics = (FIXTURES / "zimbra_oneoff.ics").read_text(encoding="utf-8")
    school.calendar = httpx.Response(
        207,
        text='<d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'
        f"<c:calendar-data><![CDATA[{ics}]]></c:calendar-data></d:multistatus>",
    )
    text = await school("zimbra_calendar", start="2026-12-01", days=31)
    assert "oneoff-1@mail.example" in text


@pytest.mark.parametrize(
    ("tool", "arguments", "message"),
    [
        ("zimbra_search", {"since": "yesterday"}, "YYYY-MM-DD"),
        ("zimbra_search", {"query": "a\r\nb"}, "query"),
        ("zimbra_calendar", {"start": "31/12/2026"}, "YYYY-MM-DD"),
        ("zimbra_calendar", {"days": 1000}, "days"),
        ("moodle_deadlines", {"days": -1}, "days"),
        ("moodle_download", {"url": "https://evil.example/x"}, "not_a_moodle_file"),
    ],
)
async def test_bad_arguments_are_explained(
    school: School, tool: str, arguments: dict[str, object], message: str
) -> None:
    with pytest.raises(ToolError, match=message):
        await school(tool, **arguments)
    assert "login" not in school.imap.commands


async def test_a_rejected_password_stops_the_next_login(school: School) -> None:
    import imaplib

    school.imap.login_error = imaplib.IMAP4.error("no")
    with pytest.raises(ToolError, match="login rejected"):
        await school("zimbra_folders")
    with pytest.raises(ToolError, match="sorbonne-mcp setup"):
        await school("zimbra_folders")
    assert school.imap.commands.count("login") == 1


async def test_a_foreign_error_shows_only_its_class(
    school: School, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def boom(*_: object, **__: object) -> None:
        raise KeyError("pw-SECRET")

    monkeypatch.setattr(zimbra.ZimbraClient, "search", boom)
    with pytest.raises(ToolError) as info:
        await school("zimbra_search")
    assert "KeyError" in str(info.value) and "pw-SECRET" not in str(info.value)
    assert info.value.__cause__ is None or "pw-SECRET" not in repr(info.value.__cause__)


async def test_network_failures_name_the_service(school: School) -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("x", request=request)

    school.app.http._transport = httpx.MockTransport(down)
    with pytest.raises(ToolError, match="could not be reached"):
        await school("moodle_courses")


async def test_the_real_program_speaks_mcp_over_stdio(paths: Paths) -> None:
    save_config(
        paths,
        Config(MoodleSettings(BASE, "1"), ZimbraSettings("mail.example.org", "me@x.example")),
    )
    command = StdioServerParameters(
        command=sys.executable,
        args=["-m", "sorbonne_mcp"],
        env={"SORBONNE_MCP_DIR": str(paths.root)},
    )
    async with stdio_client(command) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        assert len((await session.list_tools()).tools) == 16

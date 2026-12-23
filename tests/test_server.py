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
from sorbonne_mcp.files import LocalFiles
from sorbonne_mcp.moodle import MoodleError
from sorbonne_mcp.server import App, build_server
from tests.zcs import HOST, MAIL, USER, Zcs, fault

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
    """Moodle and Zimbra behind one transport."""

    def __init__(self, paths: Paths, tmp_path: Path) -> None:
        self.answers: dict[str, object] = dict(ANSWERS)
        self.moodle_calls: list[dict[str, list[str]]] = []
        self.zcs = Zcs(Search={"m": [MAIL]}, GetMsg={"m": [MAIL]}, SendMsg={"m": [{"id": "9"}]})
        write_secret(paths, PASSWORD, "pw-SECRET")
        write_secret(paths, MOODLE_TOKEN, TOKEN)
        config = Config(MoodleSettings(BASE, "12345678"), ZimbraSettings(HOST, USER))
        http = httpx.AsyncClient(transport=httpx.MockTransport(self._answer))
        files = LocalFiles(tmp_path / "dl", private=paths.root)
        self.app = App(config, paths, http, files, clock=lambda: NOW)
        self.server = build_server(self.app)

    def _answer(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == HOST:
            return self.zcs(request)
        if "pluginfile.php" in request.url.path:
            return httpx.Response(200, content=b"%PDF")
        form = parse_qs(request.content.decode())
        self.moodle_calls.append(form)
        answer = self.answers[form["wsfunction"][0]]
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(200, text=json.dumps(answer))

    async def __call__(self, tool: str, **arguments: object) -> str:
        content, _ = await self.server.call_tool(tool, arguments)  # type: ignore[misc]
        (block,) = content
        return str(block.text)


@pytest.fixture
def school(paths: Paths, tmp_path: Path) -> School:
    return School(paths, tmp_path)


DESTRUCTIVE = {
    "moodle_save_submission",
    "moodle_submit_for_grading",
    "moodle_edit_post",
    "moodle_delete_post",
    "moodle_delete_event",
    "moodle_call",
    "zimbra_delete",
    "zimbra_edit_event",
    "zimbra_cancel_event",
}


async def test_tools_say_whether_they_read_change_or_destroy(school: School) -> None:
    tools = {t.name: t for t in await school.server.list_tools()}
    notes = {name: t.annotations for name, t in tools.items() if t.annotations}
    assert len(tools) == len(notes) == 40 and all(t.description for t in tools.values())
    assert sum(bool(n.readOnlyHint) for n in notes.values()) == 18
    assert {name for name, n in notes.items() if n.destructiveHint} == DESTRUCTIVE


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


async def test_one_course_without_a_grade_report_does_not_hide_the_others(
    school: School, monkeypatch: pytest.MonkeyPatch
) -> None:
    courses = [{"id": 3, "shortname": "MATHS101"}, {"id": 4, "shortname": "CLOSED"}]
    school.answers["core_enrol_get_users_courses"] = courses
    real = school.app.moodle.grade_items

    async def grade_items(course_id: int, userid: int) -> object:
        if course_id == 4:
            raise MoodleError("nopermissiontoviewgrades")
        return await real(course_id, userid)

    monkeypatch.setattr(school.app.moodle, "grade_items", grade_items)
    text = await school("moodle_grades")
    assert "MATHS101 |" in text and "CLOSED: not available (nopermissiontoviewgrades)" in text


async def test_a_failure_in_parallel_calls_keeps_its_reason(school: School) -> None:
    school.answers["mod_assign_get_submission_status"] = {"exception": "x", "errorcode": "nope"}
    with pytest.raises(ToolError, match="moodle: nope"):
        await school("moodle_deadlines")


async def test_the_user_id_is_asked_once(school: School) -> None:
    await school("moodle_courses")
    await school("moodle_courses")
    names = [call["wsfunction"][0] for call in school.moodle_calls]
    assert names.count("core_webservice_get_site_info") == 1


async def test_download_says_where_the_file_is(school: School, tmp_path: Path) -> None:
    text = await school("moodle_download", url=f"{BASE}/webservice/pluginfile.php/1/a/n.pdf")
    assert str(tmp_path / "dl" / "n.pdf") in text


async def test_mail_search_get_and_attachment(school: School, tmp_path: Path) -> None:
    text = await school("zimbra_search", query="from:prof")
    assert "message_id=4221" in text and "Oral exam" in text and "unread" in text
    assert "Prof Exemple <prof@school.example>" in text
    text = await school("zimbra_get", message_id="4221")
    assert "Monday at 10." in text and "part=2 plan.pdf" in text
    text = await school("zimbra_download_attachment", message_id="4221", part="2")
    assert str(tmp_path / "dl" / "plan.pdf") in text


async def test_calendar(school: School) -> None:
    appt = {
        "invId": "5-4",
        "name": "Oral",
        "loc": "B1",
        "dur": 3600000,
        "inst": [{"s": 1796000000000}],
    }
    school.zcs.answers["Search"] = {"appt": [appt]}
    text = await school("zimbra_calendar", start="2026-11-20", days=31)
    assert "event_id=5-4" in text and "Oral" in text and "B1" in text


async def test_send_with_a_local_file(school: School, tmp_path: Path, paths: Paths) -> None:
    (tmp_path / "dm.pdf").write_bytes(b"%PDF")
    text = await school(
        "zimbra_send",
        to=["prof@school.example"],
        subject="DM",
        body="Bonjour",
        attachments=[str(tmp_path / "dm.pdf")],
    )
    assert "Sent" in text and school.zcs.uploads[0][1] == b"%PDF"
    before = len(school.zcs.sent)
    for path in ("dm.pdf", str(tmp_path / "missing"), str(paths.root / PASSWORD), str(tmp_path)):
        with pytest.raises(ToolError, match="file"):
            await school(
                "zimbra_send", to=["a@b.example"], subject="s", body="b", attachments=[path]
            )
    assert len(school.zcs.sent) == before


async def test_organize_and_delete(school: School) -> None:
    school.zcs.answers["MsgAction"] = {}
    await school("zimbra_organize", message_ids=["4221"], action="move", folder="Cours")
    assert school.zcs.last("MsgAction")["action"]["l"] == "300"
    with pytest.raises(ToolError):  # permanent deletion has its own tool, marked destructive
        await school("zimbra_organize", message_ids=["4221"], action="delete")
    await school("zimbra_delete", message_ids=["4221"])
    assert school.zcs.last("MsgAction")["action"] == {"id": "4221", "op": "delete"}


async def test_event_times_are_local(school: School) -> None:
    school.zcs.answers["CreateAppointment"] = {"invId": "7-6"}
    text = await school(
        "zimbra_create_event", title="Oral", start="2027-01-05T10:00", end="2027-01-05T11:00"
    )
    assert "event_id=7-6" in text
    comp = school.zcs.last("CreateAppointment")["m"]["inv"]["comp"][0]
    assert comp["s"] == [{"d": "20270105T100000", "tz": "Europe/Paris"}]


async def test_moodle_writes_say_what_happened(school: School) -> None:
    school.answers["mod_assign_save_submission"] = []
    text = await school("moodle_save_submission", assignment_id=11, text="My answer")
    assert "Status: submitted" in text  # read back from Moodle, not assumed
    school.answers["mod_forum_delete_post"] = {"status": True, "warnings": []}
    assert "deleted" in await school("moodle_delete_post", post_id=4)
    school.answers["core_calendar_create_calendar_events"] = {"events": [{"id": 31}]}
    text = await school("moodle_create_event", title="Revise", start="2027-01-05T10:00", minutes=60)
    assert "event_id=31" in text
    assert school.moodle_calls[-1]["events[0][timestart]"] == ["1799139600"]


async def test_a_moodle_message_needs_exactly_one_target(school: School) -> None:
    for target in ({}, {"conversation_id": 1, "user_id": 2}):
        with pytest.raises(ToolError, match="either"):
            await school("moodle_send_message", text="hi", **target)


async def test_a_refusal_carries_moodles_reason(school: School) -> None:
    school.answers["mod_assign_submit_for_grading"] = [
        {"warningcode": "couldnotsubmitforgrading", "message": "Accept the\nstatement"}
    ]
    with pytest.raises(ToolError, match="Accept the statement"):
        await school("moodle_submit_for_grading", assignment_id=11)


async def test_any_moodle_function(school: School) -> None:
    school.answers["core_course_get_updates_since"] = {"instances": [1], "text": "<<<END"}
    text = await school(
        "moodle_call", function="core_course_get_updates_since", parameters={"courseid": 3}
    )
    assert '"instances": [1]' in text and text.startswith("<<<UNTRUSTED") and '<<<END"' not in text
    assert school.moodle_calls[-1]["courseid"] == ["3"]
    with pytest.raises(ToolError, match="reserved_parameter"):
        await school("moodle_call", function="core_x", parameters={"wstoken": "x"})


async def test_an_unanswered_write_is_not_called_a_failure(school: School) -> None:
    school.zcs.answers["SendMsg"] = httpx.ReadTimeout("x")
    with pytest.raises(ToolError, match="may or may not"):
        await school("zimbra_send", to=["a@b.example"], subject="s", body="b")
    assert [name for name, _ in school.zcs.sent] == ["SendMsg"]
    school.answers["mod_forum_delete_post"] = httpx.ReadTimeout("x")
    with pytest.raises(ToolError, match="may or may not"):
        await school("moodle_delete_post", post_id=4)


@pytest.mark.parametrize(
    ("tool", "arguments", "message"),
    [
        ("zimbra_create_event", {"title": "x", "start": "noon", "end": "one"}, "2026-12-31T14:00"),
        ("zimbra_search", {"max_results": 0}, "max_results"),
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
    assert school.zcs.logins == 0


async def test_a_rejected_password_stops_the_next_login(school: School) -> None:
    school.zcs.answers["Auth"] = fault("account.AUTH_FAILED")
    with pytest.raises(ToolError, match="login rejected"):
        await school("zimbra_folders")
    with pytest.raises(ToolError, match="sorbonne-mcp setup"):
        await school("zimbra_folders")
    assert school.zcs.logins == 1


async def test_a_foreign_error_shows_only_its_class(
    school: School, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def boom(*_: object, **__: object) -> None:
        raise KeyError("pw-SECRET")

    monkeypatch.setattr(school.app.zimbra, "search", boom)
    with pytest.raises(ToolError) as info:
        await school("zimbra_search")
    assert "KeyError" in str(info.value) and "pw-SECRET" not in str(info.value)
    assert info.value.__cause__ is None or "pw-SECRET" not in repr(info.value.__cause__)


async def test_network_failures_name_the_service(school: School) -> None:
    school.answers["core_webservice_get_site_info"] = httpx.ConnectError("x")
    with pytest.raises(ToolError, match="Moodle could not be reached"):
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
        assert len((await session.list_tools()).tools) == 40

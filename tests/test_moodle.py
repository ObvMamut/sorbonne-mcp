from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest

from sorbonne_mcp.moodle import (
    ALLOWED_FUNCTIONS,
    Assignment,
    Course,
    Discussion,
    File,
    Forum,
    GradeItem,
    MoodleAuthError,
    MoodleClient,
    MoodleError,
    Post,
    Quiz,
    assign_url,
    discussion_url,
    quiz_url,
)

FIXTURES = Path(__file__).parent / "fixtures" / "school"
BASE = "https://moodle.example.org"
TOKEN = "tok-abcdef0123456789"


def _fixture(name: str) -> object:
    return json.loads((FIXTURES / f"moodle_{name}.json").read_text(encoding="utf-8"))


class Server:
    """A MockTransport that records form bodies and answers per wsfunction."""

    def __init__(self, answers: dict[str, object] | None = None) -> None:
        self.answers = answers or {}
        self.requests: list[httpx.Request] = []
        self.forms: list[dict[str, list[str]]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        form = parse_qs(request.content.decode())
        self.forms.append(form)
        answer = self.answers[form["wsfunction"][0]]
        if isinstance(answer, httpx.Response):
            return answer
        return httpx.Response(200, json=answer)


def _client(
    answers: dict[str, object] | None = None,
) -> tuple[MoodleClient, Server, httpx.AsyncClient]:
    server = Server(answers)
    http = httpx.AsyncClient(transport=httpx.MockTransport(server.handler))
    return MoodleClient(http, BASE, TOKEN), server, http


async def test_disallowed_function_never_sends() -> None:
    client, server, http = _client()
    async with http:
        with pytest.raises(ValueError, match="moodle function not allowed"):
            await client.call("core_user_update_users")
    assert server.requests == []


def test_allowlist_is_read_only() -> None:
    assert all("_get_" in fn for fn in ALLOWED_FUNCTIONS)


async def test_call_posts_token_in_the_body_never_the_url() -> None:
    client, server, http = _client({"core_webservice_get_site_info": _fixture("site_info")})
    async with http:
        await client.call("core_webservice_get_site_info")
    request = server.requests[0]
    assert request.method == "POST"
    assert str(request.url) == f"{BASE}/webservice/rest/server.php"
    assert TOKEN not in str(request.url)
    assert server.forms[0]["wstoken"] == [TOKEN]
    assert server.forms[0]["wsfunction"] == ["core_webservice_get_site_info"]
    assert server.forms[0]["moodlewsrestformat"] == ["json"]


async def test_list_params_encoded() -> None:
    client, server, http = _client({"mod_assign_get_assignments": _fixture("assignments")})
    async with http:
        await client.call("mod_assign_get_assignments", courseids=[3, 5])
    form = server.forms[0]
    assert form["courseids[0]"] == ["3"]
    assert form["courseids[1]"] == ["5"]
    assert "courseids" not in form


@pytest.mark.parametrize("code", ["invalidtoken", "invalidtimedtoken"])
async def test_invalid_and_timed_token_are_auth_errors(code: str) -> None:
    body = {"exception": "moodle_exception", "errorcode": code, "message": "Invalid token"}
    client, _, http = _client({"core_webservice_get_site_info": body})
    async with http:
        with pytest.raises(MoodleAuthError) as info:
            await client.site_info()
    assert str(info.value) == f"moodle: {code}"
    assert isinstance(info.value, MoodleError)


async def test_other_exception_is_plain_error_without_message() -> None:
    body = {
        "exception": "dml_missing_record_exception",
        "errorcode": "invalidrecord",
        "message": "secret detail about the site",
    }
    client, _, http = _client({"core_webservice_get_site_info": body})
    async with http:
        with pytest.raises(MoodleError) as info:
            await client.site_info()
    assert not isinstance(info.value, MoodleAuthError)
    assert str(info.value) == "moodle: invalidrecord"
    assert "secret" not in repr(info.value)


async def test_unprintable_errorcode_is_not_echoed() -> None:
    body = {"exception": "x", "errorcode": "bad code\nsecret " + TOKEN, "message": "m"}
    client, _, http = _client({"core_webservice_get_site_info": body})
    async with http:
        with pytest.raises(MoodleError) as info:
            await client.site_info()
    assert str(info.value) == "moodle: unknown"


async def test_site_info_returns_userid() -> None:
    client, _, http = _client({"core_webservice_get_site_info": _fixture("site_info")})
    async with http:
        assert await client.site_info() == 42


async def test_courses_parsed() -> None:
    client, server, http = _client({"core_enrol_get_users_courses": _fixture("courses")})
    async with http:
        courses = await client.courses(42)
    assert courses == [
        Course(3, "MATHS101", "Mathematics 101"),
        Course(5, "PHYS201", "Physics 201"),
    ]
    assert server.forms[0]["userid"] == ["42"]


async def test_course_fullname_optional() -> None:
    body = [
        {"id": 3, "shortname": "MATHS101"},
        {"id": 5, "shortname": "PHYS201", "fullname": None},
    ]
    client, _, http = _client({"core_enrol_get_users_courses": body})
    async with http:
        assert await client.courses(42) == [Course(3, "MATHS101", ""), Course(5, "PHYS201", "")]
    bad = [{"id": 3, "shortname": "MATHS101", "fullname": 101}]
    client, _, http = _client({"core_enrol_get_users_courses": bad})
    async with http:
        with pytest.raises(MoodleError, match="^moodle: bad_shape$"):
            await client.courses(42)


async def test_grade_items_parsed_skipping_totals() -> None:
    client, server, http = _client({"gradereport_user_get_grade_items": _fixture("grade_items")})
    async with http:
        items = await client.grade_items(3, 42)
    assert server.forms[0]["courseid"] == ["3"]
    assert server.forms[0]["userid"] == ["42"]
    graded_at = datetime(2026, 11, 30, 10, tzinfo=UTC)
    assert items == [
        GradeItem(101, "Homework 1", "15.00", "20", "75.00 %", graded_at, 15.0, 20.0),
        GradeItem(102, "Quiz 1", "", "10", "", None, None, 10.0),
        GradeItem(105, "Bonus", "", "", "", None, None, None),
    ]


async def test_grade_items_empty_usergrades() -> None:
    body = {"usergrades": [], "warnings": []}
    client, _, http = _client({"gradereport_user_get_grade_items": body})
    async with http:
        assert await client.grade_items(5, 42) == []


# The shape of an HTML grade display seen on a real Moodle: a link around the text or an icon.
_LINK = '<a href="https://moodle.example.org/grade/report/user/index.php?id=3" title="t">{}</a>'


def _grade_body(**fields: object) -> dict[str, object]:
    item: dict[str, object] = {"id": 7, "itemtype": "mod", **fields}
    return {"usergrades": [{"courseid": 3, "gradeitems": [item]}], "warnings": []}


@pytest.mark.parametrize(
    ("fields", "grade", "grade_max", "percent"),
    [
        # Moodle's own text wins, stripped.
        ({"graderaw": 8, "gradeformatted": " B+ ", "grademax": 10}, "B+", "10", ""),
        # Absent, empty or "-" text falls back to the raw value, cut to two decimals.
        ({"graderaw": 16.5, "grademax": 20.0}, "16.5", "20", ""),
        ({"graderaw": 12.346, "gradeformatted": "", "grademax": 12.25}, "12.35", "12.25", ""),
        ({"graderaw": 0, "gradeformatted": "-", "percentageformatted": "-"}, "0", "", ""),
        ({"graderaw": 9.0, "percentageformatted": " 90.00 % "}, "9", "", "90.00 %"),
        # Decimal commas are Moodle's display, kept as shown; a null maximum is unknown.
        ({"graderaw": 9.99, "gradeformatted": "9,99", "grademax": None}, "9,99", "", ""),
        ({"graderaw": 4, "percentageformatted": "999,99 %", "grademax": 10}, "4", "10", "999,99 %"),
        # Moodle can put HTML in the display: its text is kept, on one line.
        ({"graderaw": 9.99, "gradeformatted": _LINK.format("9,99")}, "9,99", "", ""),
        ({"graderaw": 7, "gradeformatted": "<b>7,00</b>\n<br>/ 10"}, "7,00 / 10", "", ""),
        ({"graderaw": 7, "percentageformatted": "<span>70,00&nbsp;%</span>"}, "7", "", "70,00 %"),
        # An icon-only link has no text: the raw value is shown instead.
        (
            {"graderaw": 9.99, "gradeformatted": _LINK.format('<i class="icon"></i>')},
            "9.99",
            "",
            "",
        ),
        ({"graderaw": 5, "gradeformatted": _LINK.format("-")}, "5", "", ""),
        # Invisible characters (zero-width space, direction marks) are no text either.
        ({"graderaw": 15, "gradeformatted": _LINK.format("&#8203;")}, "15", "", ""),
        (
            {"graderaw": 0, "gradeformatted": "&lrm;-&lrm;", "percentageformatted": "&lrm;-&lrm;"},
            "0",
            "",
            "",
        ),
        ({"graderaw": 15, "gradeformatted": "\u200e15,00\u200f"}, "15,00", "", ""),
        # Not graded: no grade and no percentage, whatever the text says.
        ({"graderaw": None, "gradeformatted": "Sent", "percentageformatted": "0 %"}, "", "", ""),
        ({"graderaw": None, "gradeformatted": _LINK.format("9,99")}, "", "", ""),
        ({"graderaw": None, "gradeformatted": "&lrm;-&lrm;"}, "", "", ""),
        # A hidden grade is not a grade.
        ({"graderaw": 15.0, "gradeformatted": "15.00", "gradeishidden": True}, "", "", ""),
    ],
)
async def test_grade_values(
    fields: dict[str, object], grade: str, grade_max: str, percent: str
) -> None:
    client, _, http = _client({"gradereport_user_get_grade_items": _grade_body(**fields)})
    async with http:
        (item,) = await client.grade_items(3, 42)
    assert (item.name, item.grade, item.max, item.percent, item.graded_at) == (
        "",
        grade,
        grade_max,
        percent,
        None,
    )


async def test_grade_display_text_is_cut() -> None:
    body = _grade_body(graderaw=1, gradeformatted="x" * 100, percentageformatted="y" * 100)
    client, _, http = _client({"gradereport_user_get_grade_items": body})
    async with http:
        (item,) = await client.grade_items(3, 42)
    assert item.grade == "x" * 39 + "…"
    assert item.percent == "y" * 39 + "…"


@pytest.mark.parametrize(
    ("fields", "raw_grade", "raw_max"),
    [
        ({"graderaw": 15.0, "gradeformatted": "15,00", "grademax": 20}, 15.0, 20),
        ({"graderaw": 4, "grademax": None}, 4, None),
        ({"grademax": 10}, None, 10),  # not graded: no raw grade
        ({"graderaw": 8.5, "gradeishidden": True, "grademax": 10}, None, 10),
    ],
)
async def test_grade_items_carry_the_raw_numbers(
    fields: dict[str, object], raw_grade: float | None, raw_max: float | None
) -> None:
    client, _, http = _client({"gradereport_user_get_grade_items": _grade_body(**fields)})
    async with http:
        (item,) = await client.grade_items(3, 42)
    assert (item.raw_grade, item.raw_max) == (raw_grade, raw_max)


@pytest.mark.parametrize(
    "body",
    [
        _grade_body(graderaw="15"),
        _grade_body(graderaw=True),
        _grade_body(gradeformatted=15),
        _grade_body(grademax="20"),
        _grade_body(percentageformatted=75),
        _grade_body(gradedategraded="2026-11-30"),
        _grade_body(gradeishidden="no"),
        _grade_body(itemname=["Homework 1"]),
        {"usergrades": [{"gradeitems": [{"id": "7", "itemtype": "mod"}]}]},
        {"usergrades": [{"gradeitems": [{"id": 7}]}]},
        {"usergrades": [{"gradeitems": {}}]},
        {"usergrades": {}},
        {"warnings": []},
    ],
)
async def test_grade_items_bad_shape(body: object) -> None:
    client, _, http = _client({"gradereport_user_get_grade_items": body})
    async with http:
        with pytest.raises(MoodleError) as info:
            await client.grade_items(3, 42)
    assert str(info.value) == "moodle: bad_shape"


async def test_assignments_parsed_and_zero_due_is_none() -> None:
    client, _, http = _client({"mod_assign_get_assignments": _fixture("assignments")})
    async with http:
        found = await client.assignments([3])
    assert found == [
        Assignment(
            id=11,
            cmid=101,
            course_id=3,
            name="Problem set 4",
            due=datetime.fromtimestamp(1796000000, UTC),
            intro="Solve exercises 1–5.\nHand in a PDF.",
        ),
        Assignment(id=12, cmid=102, course_id=3, name="Reading log", due=None, intro=""),
    ]
    assert found[0].due is not None and found[0].due.tzinfo is UTC


async def test_submitted_true_and_false() -> None:
    answers: dict[str, object] = {}
    for name, expected in [("submitted", True), ("new", False), ("none", False)]:
        answers["mod_assign_get_submission_status"] = _fixture(f"submission_status_{name}")
        client, server, http = _client(answers)
        async with http:
            assert await client.submitted(11) is expected
        assert server.forms[0]["assignid"] == ["11"]


async def test_quizzes_parsed() -> None:
    client, _, http = _client({"mod_quiz_get_quizzes_by_courses": _fixture("quizzes")})
    async with http:
        found = await client.quizzes([3, 5])
    assert found == [
        Quiz(21, 201, 3, "Chapter 2 quiz", datetime.fromtimestamp(1796100000, UTC)),
        Quiz(22, 202, 5, "Open practice quiz", None),
    ]


async def test_quiz_finished() -> None:
    client, server, http = _client(
        {"mod_quiz_get_user_attempts": _fixture("quiz_attempts_finished")}
    )
    async with http:
        assert await client.quiz_finished(21) is True
    assert server.forms[0]["quizid"] == ["21"]
    client, _, http = _client({"mod_quiz_get_user_attempts": _fixture("quiz_attempts_open")})
    async with http:
        assert await client.quiz_finished(22) is False
    client, _, http = _client({"mod_quiz_get_user_attempts": {"attempts": [], "warnings": []}})
    async with http:
        assert await client.quiz_finished(22) is False


async def test_forums_parsed() -> None:
    client, _, http = _client({"mod_forum_get_forums_by_courses": _fixture("forums")})
    async with http:
        found = await client.forums([3])
    assert found == [Forum(31, 3, "Announcements"), Forum(32, 3, "Questions")]


async def test_discussions_and_posts_html_to_text() -> None:
    client, server, http = _client(
        {
            "mod_forum_get_forum_discussions": _fixture("discussions"),
            "mod_forum_get_discussion_posts": _fixture("posts"),
        }
    )
    async with http:
        discussions = await client.discussions(31)
        posts = await client.posts(41)
    # The id is the discussion id (field `discussion`), not the first post's id.
    assert discussions == [
        Discussion(41, "Exam date moved", datetime.fromtimestamp(1795800000, UTC)),
        Discussion(40, "Welcome", datetime.fromtimestamp(1795000000, UTC)),
    ]
    assert server.forms[0]["forumid"] == ["31"]
    assert server.forms[0]["page"] == ["0"]
    assert server.forms[0]["perpage"] == ["20"]
    assert "sortorder" not in server.forms[0]
    assert server.forms[1]["discussionid"] == ["41"]
    assert posts == [
        Post(
            501,
            "Alex Teacher",
            "Exam date moved",
            "The exam is now on Friday.\nBring a calculator.",
            datetime.fromtimestamp(1795700000, UTC),
        ),
        Post(
            503,
            "Sam Example",
            "Re: Exam date moved",
            "Thanks!",
            datetime.fromtimestamp(1795800000, UTC),
        ),
    ]


async def test_contents_sections_and_file_names() -> None:
    client, server, http = _client({"core_course_get_contents": _fixture("contents")})
    async with http:
        sections = await client.contents(3)
    assert server.forms[0]["courseid"] == ["3"]
    general, week = sections
    assert (general.id, general.name, general.files) == (601, "General", ())
    assert week.summary == "Intro to limits."
    assert week.files == ("notes-week1.pdf", "sheet-a.pdf", "sheet-b.pdf")
    assert [(m.id, m.kind, m.name) for m in week.modules] == [
        (311, "resource", "Lecture notes"),
        (312, "folder", "Worksheets"),
    ]
    assert week.modules[0].files == (File("notes-week1.pdf", "", 120000),)


@pytest.mark.parametrize(
    "body",
    [
        [],  # a list where a dict is expected
        {"userid": "42"},  # wrong type
        {"nope": 1},  # missing key
        {"userid": True},  # bool is not an id
    ],
)
async def test_bad_shape(body: object) -> None:
    client, _, http = _client({"core_webservice_get_site_info": body})
    async with http:
        with pytest.raises(MoodleError) as info:
            await client.site_info()
    assert str(info.value) == "moodle: bad_shape"


@pytest.mark.parametrize(
    ("fn", "body", "call"),
    [
        ("core_enrol_get_users_courses", {"courses": []}, lambda c: c.courses(1)),
        ("core_enrol_get_users_courses", [{"id": 1}], lambda c: c.courses(1)),
        ("mod_assign_get_assignments", {"courses": [[]]}, lambda c: c.assignments([1])),
        (
            "mod_assign_get_assignments",
            {
                "courses": [
                    {"id": 1, "assignments": [{"id": 1, "cmid": 2, "name": "n", "duedate": "x"}]}
                ]
            },
            lambda c: c.assignments([1]),
        ),
        (
            "mod_assign_get_assignments",
            {
                "courses": [
                    {"id": 1, "assignments": [{"id": 1, "cmid": 2, "name": "n", "duedate": 10**20}]}
                ]
            },
            lambda c: c.assignments([1]),
        ),
        ("mod_assign_get_submission_status", [], lambda c: c.submitted(1)),
        ("mod_assign_get_submission_status", {"lastattempt": []}, lambda c: c.submitted(1)),
        ("mod_quiz_get_user_attempts", {"attempts": {}}, lambda c: c.quiz_finished(1)),
        ("mod_forum_get_forums_by_courses", {"x": 1}, lambda c: c.forums([1])),
        (
            "mod_forum_get_forum_discussions",
            {"discussions": [{"id": 1}]},
            lambda c: c.discussions(1),
        ),
        (
            "mod_forum_get_discussion_posts",
            {"posts": [{"id": 1, "author": "x"}]},
            lambda c: c.posts(1),
        ),
        ("core_course_get_contents", {"sections": []}, lambda c: c.contents(1)),
    ],
)
async def test_bad_shape_in_every_reader(fn: str, body: object, call) -> None:  # type: ignore[no-untyped-def]
    client, _, http = _client({fn: body})
    async with http:
        with pytest.raises(MoodleError) as info:
            await call(client)
    assert str(info.value) == "moodle: bad_shape"


async def test_non_json_body() -> None:
    page = httpx.Response(200, text="<html>login " + TOKEN + "</html>")
    client, _, http = _client({"core_webservice_get_site_info": page})
    async with http:
        with pytest.raises(MoodleError) as info:
            await client.site_info()
    assert str(info.value) == "moodle: non_json"
    assert info.value.__cause__ is None


async def test_token_not_in_error_text_on_http_500() -> None:
    reply = httpx.Response(500, text="boom " + TOKEN)
    client, _, http = _client({"core_webservice_get_site_info": reply})
    async with http:
        with pytest.raises(MoodleError) as info:
            await client.site_info()
    assert str(info.value) == "moodle: http_500"
    assert TOKEN not in repr(info.value)
    assert info.value.__cause__ is None
    assert info.value.__suppress_context__


async def test_transport_error_propagates_without_the_token() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    http = httpx.AsyncClient(transport=httpx.MockTransport(refuse))
    async with http:
        with pytest.raises(httpx.ConnectError) as info:
            await MoodleClient(http, BASE, TOKEN).site_info()
    assert TOKEN not in str(info.value)
    assert TOKEN not in str(info.value.request.url)


def test_repr_hides_the_token() -> None:
    client = MoodleClient(httpx.AsyncClient(), BASE, TOKEN)
    assert TOKEN not in repr(client)
    assert TOKEN not in str(client)


async def test_request_uses_thirty_second_timeout() -> None:
    seen: list[object] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.extensions["timeout"])
        return httpx.Response(200, json=_fixture("site_info"))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        await MoodleClient(http, BASE, TOKEN).site_info()
    assert seen == [{"connect": 30.0, "read": 30.0, "write": 30.0, "pool": 30.0}]


def test_url_helpers() -> None:
    assert assign_url(BASE, 101) == f"{BASE}/mod/assign/view.php?id=101"
    assert quiz_url(BASE, 201) == f"{BASE}/mod/quiz/view.php?id=201"
    assert discussion_url(BASE, 41) == f"{BASE}/mod/forum/discuss.php?d=41"


@pytest.mark.parametrize(
    "params",
    [
        {"wsfunction": "core_user_update_users"},
        {"wstoken": "other"},
        {"moodlewsrestformat": "xml"},
        {"wsfunction[0]": "core_user_update_users"},
        {"wstoken[x]": "other"},
    ],
)
async def test_reserved_params_cannot_change_what_is_sent(params: dict[str, str]) -> None:
    client, server, http = _client({"core_webservice_get_site_info": _fixture("site_info")})
    async with http:
        with pytest.raises(ValueError, match="moodle reserved parameter"):
            await client.call("core_webservice_get_site_info", **params)
    assert server.requests == []


async def test_similar_looking_param_names_are_allowed() -> None:
    client, server, http = _client({"core_course_get_contents": _fixture("contents")})
    async with http:
        await client.call("core_course_get_contents", courseid=3, wsfunctions=1)
    assert server.forms[0]["wsfunction"] == ["core_course_get_contents"]
    assert server.forms[0]["wsfunctions"] == ["1"]


@pytest.mark.parametrize(
    "key",
    [
        " wsfunction",
        "wsfunction ",
        "ws.function",
        "ws function",
        "WSFUNCTION",
        "wsfunction[]",
        "wsfunction[0",
        "",
        "wsfunctioné",
        "ｗsfunction",
        "1abc",
    ],
)
async def test_odd_param_keys_are_rejected_before_any_request(key: str) -> None:
    client, server, http = _client({"core_webservice_get_site_info": _fixture("site_info")})
    async with http:
        with pytest.raises(ValueError, match="moodle bad parameter"):
            await client.call("core_webservice_get_site_info", **{key: "core_user_update_users"})
    assert server.requests == []

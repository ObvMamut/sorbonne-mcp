from __future__ import annotations

from urllib.parse import parse_qs

import httpx
import pytest

from sorbonne_mcp import moodle
from sorbonne_mcp.moodle import MoodleAuthError, MoodleClient, MoodleError

BASE = "https://moodle.example.org"
OLD, NEW = "a" * 32, "b" * 32
SITE = {"userid": 42, "functions": [{"name": "f_one"}, {"name": "f_two"}], "uploadfiles": 1}


class Server:
    def __init__(self, *answers: object) -> None:
        self.answers = list(answers)
        self.forms: list[dict[str, list[str]]] = []
        self.urls: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.urls.append(str(request.url))
        self.forms.append(parse_qs(request.content.decode()))
        answer = self.answers.pop(0)
        return answer if isinstance(answer, httpx.Response) else httpx.Response(200, json=answer)

    def client(self, token: str | None = OLD, renew: object = None) -> MoodleClient:
        http = httpx.AsyncClient(transport=httpx.MockTransport(self))
        return MoodleClient(http, BASE, token, renew)  # type: ignore[arg-type]


class Renewals:
    def __init__(self) -> None:
        self.refused: list[str | None] = []

    async def __call__(self, refused: str | None) -> str:
        self.refused.append(refused)
        return NEW


REFUSED = {"exception": "x", "errorcode": "invalidtoken", "message": "secret"}


async def test_a_refused_token_is_renewed_and_the_call_sent_again() -> None:
    server, renew = Server(REFUSED, SITE, SITE), Renewals()
    client = server.client(renew=renew)
    assert await client.site_info() == 42
    await client.site_info()
    assert renew.refused == [OLD]
    assert [form["wstoken"] for form in server.forms] == [[OLD], [NEW], [NEW]]


async def test_a_second_refusal_is_final() -> None:
    server, renew = Server(REFUSED, REFUSED), Renewals()
    with pytest.raises(MoodleAuthError):
        await server.client(renew=renew).site_info()
    assert renew.refused == [OLD]


async def test_no_token_is_renewed_before_any_call() -> None:
    server, renew = Server(SITE), Renewals()
    await server.client(token=None, renew=renew).site_info()
    assert renew.refused == [None]
    assert server.forms[0]["wstoken"] == [NEW]


async def test_other_errors_are_not_renewed() -> None:
    server, renew = Server({"exception": "x", "errorcode": "nopermissions"}), Renewals()
    with pytest.raises(MoodleError, match="nopermissions"):
        await server.client(renew=renew).site_info()
    assert renew.refused == []


async def test_functions_the_token_may_use() -> None:
    assert await Server(SITE).client().functions() == {"f_one", "f_two"}


def test_nested_parameters_and_booleans_are_encoded_the_moodle_way() -> None:
    assert moodle._encode({"a": [{"b": True, "c": [1, 2]}], "d": {"e": False}}) == {
        "a[0][b]": "1",
        "a[0][c][0]": "1",
        "a[0][c][1]": "2",
        "d[e]": "0",
    }


STATUS = {
    "lastattempt": {
        "submission": {
            "status": "draft",
            "timemodified": 1795500100,
            "plugins": [
                {
                    "type": "file",
                    "fileareas": [
                        {
                            "area": "submission_files",
                            "files": [
                                {
                                    "filename": "dm.pdf",
                                    "filesize": 9,
                                    "fileurl": f"{BASE}/webservice/pluginfile.php/1/dm.pdf",
                                }
                            ],
                        }
                    ],
                },
                {"type": "onlinetext", "editorfields": [{"name": "o", "text": "<p>My answer</p>"}]},
            ],
        },
        "canedit": True,
        "cansubmit": True,
        "gradingstatus": "graded",
        "extensionduedate": 1796000000,
    },
    "feedback": {
        "gradefordisplay": "15&nbsp;/ 20",
        "plugins": [
            {"type": "comments", "editorfields": [{"name": "c", "text": "<p>Good work</p>"}]}
        ],
    },
}


async def test_submission_details() -> None:
    server = Server(STATUS)
    found = await server.client().submission(11)
    assert server.forms[0]["assignid"] == ["11"]
    assert (found.status, found.grading, found.can_edit, found.can_submit) == (
        "draft",
        "graded",
        True,
        True,
    )
    assert [(f.name, f.size) for f in found.files] == [("dm.pdf", 9)]
    assert found.text == "My answer"
    assert found.feedback == "Good work"
    assert "15" in found.grade and "20" in found.grade
    assert found.extension is not None


async def test_submission_details_when_nothing_was_handed_in() -> None:
    found = await Server({"lastattempt": {}}).client().submission(11)
    assert found.status == "none" and found.files == () and found.grade == ""


async def test_conversations_and_messages() -> None:
    server = Server(
        {
            "conversations": [
                {
                    "id": 5,
                    "name": "",
                    "unreadcount": None,
                    "members": [{"id": 7, "fullname": "Prof Exemple"}],
                    "messages": [{"id": 1, "useridfrom": 7, "text": "<p>Hi</p>", "timecreated": 9}],
                }
            ]
        },
        {
            "id": 5,
            "members": [{"id": 7, "fullname": "Prof Exemple"}],
            "messages": [
                {"id": 2, "useridfrom": 42, "text": "Thanks", "timecreated": 20},
                {"id": 1, "useridfrom": 7, "text": "<p>Hi</p>", "timecreated": 9},
            ],
        },
    )
    client = server.client()
    (talk,) = await client.conversations(42, 10)
    assert (talk.id, talk.name, talk.unread, talk.last) == (5, "Prof Exemple", 0, "Hi")
    messages = await client.messages(42, 5, 10)
    assert [(m.sender, m.text) for m in messages] == [("Prof Exemple", "Hi"), ("me", "Thanks")]
    assert server.forms[1]["convid"] == ["5"] and server.forms[1]["newest"] == ["1"]


FILE = f"{BASE}/webservice/pluginfile.php/12/mod_resource/content/1/notes.pdf"


@pytest.mark.parametrize("url", [FILE, FILE.replace("/webservice", ""), FILE + "?forcedownload=1"])
async def test_download_keeps_the_token_out_of_the_url(url: str) -> None:
    server = Server(httpx.Response(200, content=b"%PDF"))
    assert await server.client().download(url) == ("notes.pdf", b"%PDF")
    assert server.urls[0].startswith(FILE) and OLD not in server.urls[0]
    assert server.forms[0]["token"] == [OLD]


@pytest.mark.parametrize(
    "url",
    [
        "https://evil.example/webservice/pluginfile.php/1/a.pdf",
        "http://moodle.example.org/webservice/pluginfile.php/1/a.pdf",
        f"{BASE}.evil.example/webservice/pluginfile.php/1/a.pdf",
        f"{BASE}/webservice/pluginfile.php/../rest/server.php",
        f"{BASE}/webservice/pluginfile.php/%2e%2e/rest/server.php",
        f"{BASE}/login/index.php",
        "https://moodle.example.org@evil.example/webservice/pluginfile.php/1/a.pdf",
        "https://moodle.example.org:x/webservice/pluginfile.php/1/a.pdf",
    ],
)
async def test_the_token_only_goes_to_moodle_files(url: str) -> None:
    server = Server()
    with pytest.raises(MoodleError, match="not_a_moodle_file"):
        await server.client().download(url)
    assert server.urls == []


async def test_a_download_error_is_not_taken_for_a_file() -> None:
    server, renew = Server(REFUSED, httpx.Response(200, content=b"%PDF")), Renewals()
    assert await server.client(renew=renew).download(FILE) == ("notes.pdf", b"%PDF")
    assert renew.refused == [OLD]
    for answer in (httpx.Response(303, headers={"location": "https://x.example"}), {"error": "x"}):
        with pytest.raises(MoodleError):
            await Server(answer).client().download(FILE)


async def test_an_oversized_download_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(moodle, "MAX_DOWNLOAD_BYTES", 3)
    with pytest.raises(MoodleError, match="too_large"):
        await Server(httpx.Response(200, content=b"%PDF")).client().download(FILE)

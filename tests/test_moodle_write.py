from __future__ import annotations

import json
import re
from urllib.parse import parse_qs

import httpx
import pytest

from sorbonne_mcp.moodle import MoodleClient, MoodleError, MoodleRefused

BASE = "https://moodle.example.org"
TOKEN = "a" * 32


class Server:
    """Answers per function; uploads get their own answer. Records everything sent."""

    def __init__(self, **answers: object) -> None:
        self.answers = answers
        self.forms: list[dict[str, str]] = []
        self.uploads: list[bytes] = []
        self.urls: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.urls.append(str(request.url))
        if request.url.path == "/webservice/upload.php":
            self.uploads.append(request.content)
            return httpx.Response(200, json=self.answers.get("upload", [{"itemid": 555}]))
        if "pluginfile.php" in request.url.path:
            return httpx.Response(200, content=b"OLD")
        form = {k: v[0] for k, v in parse_qs(request.content.decode(), True).items()}
        self.forms.append(form)
        return httpx.Response(200, text=json.dumps(self.answers[form["wsfunction"]]))

    def client(self) -> MoodleClient:
        return MoodleClient(httpx.AsyncClient(transport=httpx.MockTransport(self)), BASE, TOKEN)

    def sent(self, function: str) -> dict[str, str]:
        form = next(f for f in reversed(self.forms) if f["wsfunction"] == function)
        return {
            k: v
            for k, v in form.items()
            if k not in ("wstoken", "wsfunction", "moodlewsrestformat")
        }


def _status(files: list[str], text: str = "") -> dict[str, object]:
    listed = [
        {"filename": n, "filesize": 3, "fileurl": f"{BASE}/webservice/pluginfile.php/1/{n}"}
        for n in files
    ]
    plugins: list[dict[str, object]] = [
        {"type": "file", "fileareas": [{"area": "submission_files", "files": listed}]}
    ]
    if text:
        plugins.append({"type": "onlinetext", "editorfields": [{"name": "o", "text": text}]})
    return {"lastattempt": {"submission": {"status": "draft", "plugins": plugins}}}


async def test_files_go_into_one_new_draft_area() -> None:
    server = Server(upload=[{"itemid": 555}])
    assert await server.client().upload([("é.pdf", b"%PDF"), ("b.txt", b"hi")]) == 555
    first, second = server.uploads
    assert b"%PDF" in first and TOKEN.encode() in first and TOKEN not in "".join(server.urls)
    assert re.search(rb'name="itemid"\r\n\r\n0\r\n', first)
    assert re.search(rb'name="itemid"\r\n\r\n555\r\n', second)


@pytest.mark.parametrize(
    "answer",
    [
        [{"filename": "a", "errortype": "fileoversized", "error": "too big"}],
        {"exception": "x", "errorcode": "nofile"},
        {"error": "no", "errorcode": "invalidtoken"},
        [],
        "odd",
    ],
)
async def test_a_refused_upload_is_an_error(answer: object) -> None:
    with pytest.raises(MoodleError):
        await Server(upload=answer).client().upload([("a", b"1")])


SAVE = "mod_assign_save_submission"
STATUS = "mod_assign_get_submission_status"


async def test_saving_files_replaces_the_old_ones_and_keeps_the_text() -> None:
    server = Server(**{SAVE: [], STATUS: _status(["old.pdf"], "<p>My <b>text</b></p>")})
    await server.client().save_submission(11, files=[("new.pdf", b"NEW")])
    assert len(server.uploads) == 1 and b"NEW" in server.uploads[0]
    assert server.sent(SAVE) == {
        "assignmentid": "11",
        "plugindata[files_filemanager]": "555",
        "plugindata[onlinetext_editor][text]": "<p>My <b>text</b></p>",
        "plugindata[onlinetext_editor][format]": "1",
        "plugindata[onlinetext_editor][itemid]": "0",
    }


async def test_old_files_can_be_kept() -> None:
    server = Server(**{SAVE: [], STATUS: _status(["old.pdf"])})
    await server.client().save_submission(11, files=[("new.pdf", b"NEW")], keep_files=True)
    assert [b"OLD" in u for u in server.uploads] == [True, False]


async def test_group_work_is_kept_too() -> None:
    team = _status(["ours.pdf"], "<p>Our text</p>")["lastattempt"]
    assert isinstance(team, dict)
    own = {"status": "new", "plugins": [{"type": "file", "fileareas": [{"area": "x"}]}]}
    status = {"lastattempt": {"submission": own, "teamsubmission": team["submission"]}}
    server = Server(**{SAVE: [], STATUS: status})
    client = server.client()
    await client.save_submission(11, files=[("new.pdf", b"NEW")], keep_files=True)
    assert [b"OLD" in u for u in server.uploads] == [True, False]
    assert server.sent(SAVE)["plugindata[onlinetext_editor][text]"] == "<p>Our text</p>"
    shown = await client.submission(11)
    assert (shown.status, [f.name for f in shown.files]) == ("draft", ["ours.pdf"])


async def test_work_handed_in_by_the_group_counts_as_submitted() -> None:
    attempt = {"submission": {"status": "new"}, "teamsubmission": {"status": "submitted"}}
    assert await Server(**{STATUS: {"lastattempt": attempt}}).client().submitted(11) is True


async def test_saving_text_alone_keeps_the_files() -> None:
    server = Server(**{SAVE: [], STATUS: _status(["old.pdf"])})
    await server.client().save_submission(11, text="1 < 2\n\nDone")
    assert len(server.uploads) == 1 and b"OLD" in server.uploads[0]
    sent = server.sent(SAVE)
    assert sent["plugindata[onlinetext_editor][text]"] == "<p>1 &lt; 2</p>\n<p>Done</p>"


async def test_moodle_warnings_are_failures_with_their_reason() -> None:
    warning = [{"warningcode": "couldnotsavesubmission", "message": "Closed since Monday"}]
    server = Server(**{SAVE: warning, STATUS: _status([])})
    with pytest.raises(MoodleRefused, match="couldnotsavesubmission") as info:
        await server.client().save_submission(11, text="x")
    assert info.value.detail == "Closed since Monday" and "Monday" not in str(info.value)


async def test_submit_for_grading() -> None:
    server = Server(mod_assign_submit_for_grading=[])
    await server.client().submit_for_grading(11, True)
    assert server.sent("mod_assign_submit_for_grading") == {
        "assignmentid": "11",
        "acceptsubmissionstatement": "1",
    }


async def test_forum_posts() -> None:
    server = Server(
        mod_forum_add_discussion={"discussionid": 8, "warnings": []},
        mod_forum_get_discussion_post={"post": {"id": 3, "subject": "Q", "replysubject": "Re: Q"}},
        mod_forum_add_discussion_post={"postid": 4, "warnings": []},
        mod_forum_update_discussion_post={"status": True, "warnings": []},
        mod_forum_delete_post={"status": True, "warnings": []},
    )
    client = server.client()
    assert await client.start_discussion(7, "Q", "a\nb", [("a.pdf", b"1")]) == 8
    sent = server.sent("mod_forum_add_discussion")
    assert sent["message"] == "<p>a<br>b</p>"
    assert (sent["options[0][name]"], sent["options[0][value]"]) == ("attachmentsid", "555")
    assert await client.reply_to_post(3, "Yes", []) == 4
    sent = server.sent("mod_forum_add_discussion_post")
    assert (sent["postid"], sent["subject"], sent["message"]) == ("3", "Re: Q", "<p>Yes</p>")
    assert not any(key.startswith("options") for key in sent)
    await client.edit_post(4, "No", None)
    sent = server.sent("mod_forum_update_discussion_post")
    assert sent == {"postid": "4", "message": "<p>No</p>", "messageformat": "1"}
    await client.delete_post(4)
    assert server.sent("mod_forum_delete_post") == {"postid": "4"}


async def test_a_false_status_is_a_failure() -> None:
    server = Server(mod_forum_delete_post={"status": False, "warnings": []})
    with pytest.raises(MoodleError, match="not_done"):
        await server.client().delete_post(4)


async def test_messages() -> None:
    server = Server(
        core_message_send_messages_to_conversation=[{"id": 1}],
        core_message_send_instant_messages=[{"msgid": 2}],
        core_message_message_search_users={
            "contacts": [{"id": 7, "fullname": "Prof Exemple"}],
            "noncontacts": [{"id": 9, "fullname": "Autre Exemple"}],
        },
    )
    client = server.client()
    await client.send_to_conversation(5, "hi")
    assert server.sent("core_message_send_messages_to_conversation") == {
        "conversationid": "5",
        "messages[0][text]": "hi",
        "messages[0][textformat]": "2",
    }
    await client.send_to_user(7, "hi")
    assert server.sent("core_message_send_instant_messages")["messages[0][touserid]"] == "7"
    assert await client.find_users(42, "exemple") == {7: "Prof Exemple", 9: "Autre Exemple"}
    server.answers["core_message_send_instant_messages"] = [
        {"msgid": -1, "errormessage": "Blocked"}
    ]
    with pytest.raises(MoodleRefused) as info:
        await client.send_to_user(7, "hi")
    assert info.value.detail == "Blocked"


async def test_calendar() -> None:
    stored = {"id": 31, "name": "Revise", "timestart": 1796000000, "timeduration": 3600}
    server = Server(
        core_calendar_create_calendar_events={"events": [stored], "warnings": []},
        core_calendar_get_calendar_events={
            "events": [{**stored, "eventtype": "user", "description": "<p>ch. 1</p>"}]
        },
        core_calendar_delete_calendar_events=None,
    )
    client = server.client()
    assert await client.create_event("Revise", 1796000000, 3600, "ch. 1") == 31
    sent = server.sent("core_calendar_create_calendar_events")
    assert sent["events[0][eventtype]"] == "user" and sent["events[0][timeduration]"] == "3600"
    (event,) = await client.events([3], 1795000000, 1797000000)
    assert (event.id, event.name, event.kind, event.text) == (31, "Revise", "user", "ch. 1")
    assert server.sent("core_calendar_get_calendar_events")["events[courseids][0]"] == "3"
    await client.delete_event(31)
    assert server.sent("core_calendar_delete_calendar_events") == {
        "events[0][eventid]": "31",
        "events[0][repeat]": "0",
    }


async def test_completion() -> None:
    name = "core_completion_update_activity_completion_status_manually"
    server = Server(**{name: {"status": True, "warnings": []}})
    await server.client().set_completed(311, True)
    assert server.sent(name) == {"cmid": "311", "completed": "1"}

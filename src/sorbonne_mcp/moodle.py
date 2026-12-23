"""Moodle web-service client, for reading and writing.

The token travels in the POST form body, never in the URL, and only to the configured site. A
refused token is renewed once, through the `renew` callback, and the call sent again: Moodle
refuses a token before it does anything. Nothing else is ever sent twice. An error's text is a
fixed `moodle: <code>` and never carries the token, a server message or a response body.
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, NoReturn
from urllib.parse import unquote

import httpx

from sorbonne_mcp._text import html_to_text, text_to_html

TIMEOUT_S = 30.0
UPLOAD_TIMEOUT_S = 100.0
MAX_DOWNLOAD_BYTES = 100_000_000
# PHP rewrites odd variable names (leading spaces dropped, dots and spaces turned into `_`), so a
# parameter key must be a plain lowercase name with optional `[index]` suffixes, nothing else.
_PARAM_KEY = re.compile(r"[a-z][a-z0-9_]*(\[[A-Za-z0-9_]+\])*", re.ASCII)
_RESERVED_NAMES = frozenset({"wstoken", "wsfunction", "moodlewsrestformat"})
DISCUSSIONS_PER_PAGE = 20
_FUNCTION = re.compile(r"[a-z][a-z0-9_]{0,99}", re.ASCII)
_HTML, _PLAIN = 1, 2  # Moodle text formats
_ENDPOINT = "/webservice/rest/server.php"
_AUTH_CODES = frozenset({"invalidtoken", "invalidtimedtoken"})
# Moodle error codes are short lowercase identifiers; anything else is not echoed.
_ERROR_CODE = re.compile(r"[a-z0-9_]{1,64}", re.ASCII)
# Grade report rows that sum other rows, not something graded on its own.
_TOTALS = frozenset({"course", "category"})
# A formatted grade that says nothing: the raw value is shown instead.
_NO_TEXT = frozenset({"", "-"})
GRADE_TEXT_MAX = 40  # a displayed grade or percentage, as stored


class MoodleError(Exception):
    """A Moodle call failed. The text is `moodle: <code>` and nothing else."""

    def __init__(self, code: str) -> None:
        super().__init__(f"moodle: {code}")


class MoodleRefused(MoodleError):
    """Moodle answered, but did not do it. `detail` is its explanation: untrusted text."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(code)
        self.detail = detail


class MoodleAuthError(MoodleError):
    """The token was rejected (`invalidtoken` or `invalidtimedtoken`)."""


@dataclass(frozen=True)
class Course:
    id: int
    shortname: str
    fullname: str = ""


@dataclass(frozen=True)
class Assignment:
    id: int
    cmid: int
    course_id: int
    name: str
    due: datetime | None
    intro: str
    files: tuple[File, ...] = ()


@dataclass(frozen=True)
class Quiz:
    id: int
    cmid: int
    course_id: int
    name: str
    close: datetime | None


@dataclass(frozen=True)
class Forum:
    id: int
    course_id: int
    name: str


@dataclass(frozen=True)
class Discussion:
    id: int
    name: str
    modified: datetime


@dataclass(frozen=True)
class Post:
    id: int
    author: str
    subject: str
    text: str
    created: datetime


@dataclass(frozen=True)
class File:
    name: str
    url: str
    size: int


@dataclass(frozen=True)
class Module:
    """One activity or resource; `id` is the course-module id."""

    id: int
    kind: str
    name: str
    url: str
    files: tuple[File, ...]


@dataclass(frozen=True)
class Section:
    id: int
    name: str
    summary: str
    modules: tuple[Module, ...]

    @property
    def files(self) -> tuple[str, ...]:
        return tuple(file.name for module in self.modules for file in module.files)


@dataclass(frozen=True)
class Submission:
    """What the user handed in for an assignment, and what came back."""

    status: str
    grading: str
    can_edit: bool
    can_submit: bool
    modified: datetime | None
    extension: datetime | None
    files: tuple[File, ...]
    text: str
    grade: str
    feedback: str


@dataclass(frozen=True)
class Conversation:
    id: int
    name: str
    unread: int
    last: str


@dataclass(frozen=True)
class CalendarEvent:
    id: int
    name: str
    kind: str
    course_id: int
    start: datetime
    minutes: int
    text: str


@dataclass(frozen=True)
class Message:
    id: int
    sender: str
    text: str
    sent: datetime


@dataclass(frozen=True)
class GradeItem:
    """One gradable item as the user's grade report shows it; `grade` "" means not graded.

    `grade`, `max` and `percent` are display text; `raw_grade` (None when not graded) and
    `raw_max` (None when unknown) are Moodle's numbers, which stay the same whatever the display.
    """

    id: int
    name: str
    grade: str
    max: str
    percent: str
    graded_at: datetime | None
    raw_grade: float | None = None
    raw_max: float | None = None


def assign_url(base: str, cmid: int) -> str:
    return f"{base.rstrip('/')}/mod/assign/view.php?id={cmid}"


def quiz_url(base: str, cmid: int) -> str:
    return f"{base.rstrip('/')}/mod/quiz/view.php?id={cmid}"


def discussion_url(base: str, discussion_id: int) -> str:
    return f"{base.rstrip('/')}/mod/forum/discuss.php?d={discussion_id}"


def _bad_shape() -> NoReturn:
    raise MoodleError("bad_shape") from None


def _dict(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        _bad_shape()
    return value


def _list(value: object) -> list[Any]:
    if not isinstance(value, list):
        _bad_shape()
    return value


def _field[T](obj: dict[str, Any], key: str, kind: type[T]) -> T:
    value = obj.get(key)
    # bool is an int subclass, but never a Moodle id or timestamp.
    if not isinstance(value, kind) or isinstance(value, bool):
        _bad_shape()
    return value


def _opt[T](obj: dict[str, Any], key: str, kind: type[T], default: T) -> T:
    """An optional field: absent or null is `default`; any other type is a bad shape."""
    value = obj.get(key)
    if value is None:
        return default
    if not isinstance(value, kind):
        _bad_shape()
    return value


def _opt_number(obj: dict[str, Any], key: str) -> float | None:
    """An optional int or float field (never a bool): absent or null is None."""
    value = obj.get(key)
    if value is None:
        return None
    if not isinstance(value, int | float) or isinstance(value, bool):
        _bad_shape()
    return value


def _opt_text(obj: dict[str, Any], key: str) -> str:
    """An HTML field as plain text. Absent or null is empty; any other non-string is a bad shape."""
    value = obj.get(key)
    if value is None:
        return ""
    if not isinstance(value, str):
        _bad_shape()
    return html_to_text(value)


def _epoch(obj: dict[str, Any], key: str) -> datetime | None:
    """A UTC epoch-seconds field. Absent, null or 0 is None."""
    value = obj.get(key)
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool):
        _bad_shape()
    if value == 0:
        return None
    try:
        return datetime.fromtimestamp(value, UTC)
    except (OverflowError, OSError, ValueError):
        _bad_shape()


def _required_epoch(obj: dict[str, Any], key: str) -> datetime:
    """A timestamp the data type cannot leave empty: 0 or absent falls back to the epoch."""
    return _epoch(obj, key) or datetime.fromtimestamp(0, UTC)


def _each[T](items: object, parse: Callable[[dict[str, Any]], T]) -> list[T]:
    return [parse(_dict(item)) for item in _list(items)]


def _encode(params: dict[str, Any]) -> dict[str, str]:
    """PHP form fields: `a[0][b]=1` for `{"a": [{"b": True}]}`."""
    form: dict[str, str] = {}

    def add(key: str, value: object) -> None:
        if isinstance(value, dict):
            for name, item in value.items():
                add(f"{key}[{name}]", item)
        elif isinstance(value, list | tuple):
            for index, item in enumerate(value):
                add(f"{key}[{index}]", item)
        else:
            form[key] = str(int(value)) if isinstance(value, bool) else str(value)

    for key, value in params.items():
        add(key, value)
    return form


def _check_warnings(answer: object) -> None:
    """Moodle reports some refusals as a list of warnings in a normal answer."""
    warnings = answer.get("warnings") if isinstance(answer, dict) else answer
    for warning in _each(warnings or [], lambda w: w):
        code = warning.get("warningcode")
        known = isinstance(code, str) and _ERROR_CODE.fullmatch(code)
        raise MoodleRefused(str(code) if known else "refused", _opt_text(warning, "message"))


def _check_done(answer: object) -> None:
    _check_warnings(answer)
    if not _dict(answer).get("status"):
        raise MoodleError("not_done")


def _attached(item: int | None) -> dict[str, Any]:
    return {} if item is None else {"options": [{"name": "attachmentsid", "value": item}]}


def _error(body: object) -> MoodleError | None:
    """The error a response body reports, or None."""
    if not isinstance(body, dict) or not ("exception" in body or "errorcode" in body):
        return None
    code = body.get("errorcode")
    if not isinstance(code, str) or not _ERROR_CODE.fullmatch(code):
        code = "unknown"
    return MoodleAuthError(code) if code in _AUTH_CODES else MoodleError(code)


class MoodleClient:
    """One Moodle site. The caller owns the `httpx.AsyncClient`."""

    def __init__(
        self,
        http: httpx.AsyncClient,
        url: str,
        token: str | None,
        renew: Callable[[str | None], Awaitable[str]] | None = None,
    ) -> None:
        self._http = http
        self._url = url.rstrip("/")
        self._token = token
        self._renew = renew

    def __repr__(self) -> str:
        return f"MoodleClient(url={self._url!r})"

    async def call(self, fn: str, /, **params: Any) -> Any:
        if not _FUNCTION.fullmatch(fn):
            raise MoodleError("bad_function")
        encoded = _encode(params)
        for key in encoded:
            if not _PARAM_KEY.fullmatch(key):
                raise MoodleError("bad_parameter")
            if key.partition("[")[0] in _RESERVED_NAMES:
                raise MoodleError("reserved_parameter")

        async def send(token: str) -> Any:
            # The reserved keys come last, so nothing above can override them.
            form = {
                **encoded,
                "wstoken": token,
                "wsfunction": fn,
                "moodlewsrestformat": "json",
            }
            # A transport failure propagates as the httpx error: the token is in the body only.
            response = await self._http.post(self._url + _ENDPOINT, data=form, timeout=TIMEOUT_S)
            if response.status_code != 200:
                raise MoodleError(f"http_{response.status_code}") from None
            try:
                body = response.json()
            except ValueError:
                raise MoodleError("non_json") from None
            if (error := _error(body)) is not None:
                raise error
            return body

        return await self._with_token(send)

    async def _with_token[T](self, send: Callable[[str], Awaitable[T]]) -> T:
        """`send(token)`, once more with a renewed token when Moodle refuses this one."""
        if self._token is None:
            if self._renew is None:
                raise MoodleAuthError("invalidtoken")
            self._token = await self._renew(None)
        used = self._token
        try:
            return await send(used)
        except MoodleAuthError:
            if self._renew is None:
                raise
        if self._token == used:  # else another call renewed it meanwhile
            self._token = await self._renew(used)
        return await send(self._token)

    async def download(self, url: str) -> tuple[str, bytes]:
        """The name and content of a course or submission file. The token goes in the form body,
        and only to Moodle."""
        target = self._file_url(url)

        async def send(token: str) -> bytes:
            data = bytearray()
            async with self._http.stream(
                "POST", target, data={"token": token}, timeout=TIMEOUT_S, follow_redirects=False
            ) as response:
                if response.status_code != 200:
                    raise MoodleError(f"http_{response.status_code}")
                async for chunk in response.aiter_bytes():
                    data += chunk
                    if len(data) > MAX_DOWNLOAD_BYTES:
                        raise MoodleError("too_large")
                kind = response.headers.get("content-type", "")
            if kind.startswith("application/json"):  # Moodle reports errors with a 200
                try:
                    body = json.loads(bytes(data))
                except ValueError:
                    body = None
                if (error := _error(body)) is not None:
                    raise error
                if isinstance(body, dict) and "error" in body:
                    raise MoodleError("download_refused")
            return bytes(data)

        content = await self._with_token(send)
        return unquote(target).rpartition("/")[2], content

    def _file_url(self, url: str) -> str:
        """`url` as Moodle's token-taking file address; refused unless it is a file of this site."""
        base = self._url + "/"
        path = url.partition("?")[0].partition("#")[0]
        rest = path[len(base) :].removeprefix("webservice/") if path.startswith(base) else ""
        parts = unquote(rest).split("/")
        if parts[0] != "pluginfile.php" or len(parts) < 3 or {"..", "."} & set(parts):
            raise MoodleError("not_a_moodle_file")
        return f"{base}webservice/{rest}"

    async def site_info(self) -> int:
        info = _dict(await self.call("core_webservice_get_site_info"))
        return _field(info, "userid", int)

    async def functions(self) -> set[str]:
        """The web-service functions this token may call."""
        info = _dict(await self.call("core_webservice_get_site_info"))
        return set(_each(info.get("functions") or [], lambda f: _field(f, "name", str)))

    async def may_upload(self) -> bool:
        info = _dict(await self.call("core_webservice_get_site_info"))
        return bool(info.get("uploadfiles"))

    async def courses(self, userid: int) -> list[Course]:
        data = await self.call("core_enrol_get_users_courses", userid=userid)
        return _each(
            data,
            lambda c: Course(
                _field(c, "id", int), _field(c, "shortname", str), _opt(c, "fullname", str, "")
            ),
        )

    async def assignments(self, course_ids: list[int]) -> list[Assignment]:
        data = _dict(await self.call("mod_assign_get_assignments", courseids=course_ids))
        found: list[Assignment] = []
        for course in _each(data.get("courses"), lambda c: c):
            course_id = _field(course, "id", int)
            for raw in _each(course.get("assignments"), lambda a: a):
                found.append(
                    Assignment(
                        id=_field(raw, "id", int),
                        cmid=_field(raw, "cmid", int),
                        course_id=course_id,
                        name=_field(raw, "name", str),
                        due=_epoch(raw, "duedate"),
                        intro=_opt_text(raw, "intro"),
                        files=tuple(_each(raw.get("introattachments") or [], _file)),
                    )
                )
        return found

    async def submitted(self, assign_id: int) -> bool:
        data = _dict(await self.call("mod_assign_get_submission_status", assignid=assign_id))
        last = data.get("lastattempt")
        if last is None:
            return False
        submission = _dict(last).get("submission")
        if submission is None:
            return False
        return _dict(submission).get("status") == "submitted"

    async def submission(self, assign_id: int) -> Submission:
        data = _dict(await self.call("mod_assign_get_submission_status", assignid=assign_id))
        last = _dict(data.get("lastattempt") or {})
        # A group assignment has its submission under `teamsubmission`.
        handed_in = _dict(last.get("submission") or last.get("teamsubmission") or {})
        feedback = _dict(data.get("feedback") or {})
        return Submission(
            status=_opt(handed_in, "status", str, "none"),
            grading=_opt(last, "gradingstatus", str, ""),
            can_edit=_opt(last, "canedit", bool, False),
            can_submit=_opt(last, "cansubmit", bool, False),
            modified=_epoch(handed_in, "timemodified"),
            extension=_epoch(last, "extensionduedate"),
            files=tuple(_submission_files(handed_in)),
            text=_plugin_text(handed_in),
            grade=_display(feedback, "gradefordisplay"),
            feedback=_plugin_text(feedback),
        )

    async def quizzes(self, course_ids: list[int]) -> list[Quiz]:
        data = _dict(await self.call("mod_quiz_get_quizzes_by_courses", courseids=course_ids))
        return _each(
            data.get("quizzes"),
            lambda q: Quiz(
                id=_field(q, "id", int),
                cmid=_field(q, "coursemodule", int),
                course_id=_field(q, "course", int),
                name=_field(q, "name", str),
                close=_epoch(q, "timeclose"),
            ),
        )

    async def quiz_finished(self, quiz_id: int) -> bool:
        data = _dict(await self.call("mod_quiz_get_user_attempts", quizid=quiz_id, status="all"))
        attempts = _each(data.get("attempts"), lambda a: a)
        return any(attempt.get("state") == "finished" for attempt in attempts)

    async def forums(self, course_ids: list[int]) -> list[Forum]:
        data = await self.call("mod_forum_get_forums_by_courses", courseids=course_ids)
        return _each(
            data,
            lambda f: Forum(
                id=_field(f, "id", int),
                course_id=_field(f, "course", int),
                name=_field(f, "name", str),
            ),
        )

    async def discussions(self, forum_id: int) -> list[Discussion]:
        """The first page of a forum, newest first: Moodle's default sort is by last change."""
        data = _dict(
            await self.call(
                "mod_forum_get_forum_discussions",
                forumid=forum_id,
                page=0,
                perpage=DISCUSSIONS_PER_PAGE,
            )
        )
        # `id` is the first post's id; `discussion` is the discussion's own id.
        return _each(
            data.get("discussions"),
            lambda d: Discussion(
                id=_field(d, "discussion", int),
                name=_field(d, "name", str),
                modified=_required_epoch(d, "timemodified"),
            ),
        )

    async def posts(self, discussion_id: int) -> list[Post]:
        data = _dict(await self.call("mod_forum_get_discussion_posts", discussionid=discussion_id))
        return _each(
            data.get("posts"),
            lambda p: Post(
                id=_field(p, "id", int),
                author=_field(_dict(p.get("author")), "fullname", str),
                subject=_field(p, "subject", str),
                text=_opt_text(p, "message"),
                created=_required_epoch(p, "timecreated"),
            ),
        )

    async def contents(self, course_id: int) -> list[Section]:
        data = await self.call("core_course_get_contents", courseid=course_id)
        return _each(data, _section)

    async def conversations(self, userid: int, limit: int) -> list[Conversation]:
        data = _dict(
            await self.call("core_message_get_conversations", userid=userid, limitnum=limit)
        )

        def parse(raw: dict[str, Any]) -> Conversation:
            names = _names(raw)
            messages = _each(raw.get("messages") or [], lambda m: _opt_text(m, "text"))
            return Conversation(
                id=_field(raw, "id", int),
                name=_opt(raw, "name", str, "") or ", ".join(names.values()),
                unread=_opt(raw, "unreadcount", int, 0),
                last=messages[0] if messages else "",
            )

        return _each(data.get("conversations"), parse)

    async def messages(self, userid: int, conversation_id: int, limit: int) -> list[Message]:
        """The newest `limit` messages of a conversation, oldest first."""
        data = _dict(
            await self.call(
                "core_message_get_conversation_messages",
                currentuserid=userid,
                convid=conversation_id,
                limitnum=limit,
                newest=True,
            )
        )
        names = {**_names(data), userid: "me"}
        found = _each(
            data.get("messages"),
            lambda m: Message(
                id=_field(m, "id", int),
                sender=names.get(_field(m, "useridfrom", int), "someone"),
                text=_opt_text(m, "text"),
                sent=_required_epoch(m, "timecreated"),
            ),
        )
        return found[::-1]

    async def grade_items(self, course_id: int, userid: int) -> list[GradeItem]:
        """The user's grade items in one course, without the course and category totals."""
        data = _dict(
            await self.call("gradereport_user_get_grade_items", courseid=course_id, userid=userid)
        )
        users = _list(data.get("usergrades"))
        if not users:
            return []
        items = _each(_dict(users[0]).get("gradeitems"), _grade_item)
        return [item for item in items if item is not None]

    # --- writing ---------------------------------------------------------------------------

    async def upload(self, files: Sequence[tuple[str, bytes]]) -> int:
        """Put files into one new draft area and return its id, which other calls attach."""
        item = 0  # 0 asks Moodle for a new area; the first answer names it
        for name, content in files:

            async def send(
                token: str, name: str = name, content: bytes = content, item: int = item
            ) -> int:
                response = await self._http.post(
                    self._url + "/webservice/upload.php",
                    data={"token": token, "itemid": str(item), "filepath": "/"},
                    files={"file": (name, content, "application/octet-stream")},
                    timeout=UPLOAD_TIMEOUT_S,
                )
                if response.status_code != 200:
                    raise MoodleError(f"http_{response.status_code}")
                try:
                    body = response.json()
                except ValueError:
                    raise MoodleError("non_json") from None
                if (error := _error(body)) is not None:
                    raise error
                entries = _each(body, lambda e: e)
                if not entries:
                    raise MoodleError("upload_failed")
                if "error" in entries[0]:
                    raise MoodleRefused("upload_failed", _opt_text(entries[0], "error"))
                return _field(entries[0], "itemid", int)

            item = await self._with_token(send)
        return item

    async def save_submission(
        self,
        assign_id: int,
        *,
        files: Sequence[tuple[str, bytes]] | None = None,
        text: str | None = None,
        keep_files: bool = False,
    ) -> None:
        """Save the user's work. New files replace the old ones unless `keep_files`. What is not
        given stays: it is sent again, because Moodle takes a missing part for an empty one."""
        data = _dict(await self.call("mod_assign_get_submission_status", assignid=assign_id))
        handed_in = _dict(_dict(data.get("lastattempt") or {}).get("submission") or {})
        new = list(files or [])
        if files is None or keep_files:
            names = {name for name, _ in new}
            old = [f for f in _submission_files(handed_in) if f.name not in names]
            new = [(f.name, (await self.download(f.url))[1]) for f in old] + new
        plugins: dict[str, Any] = {}
        if new:
            plugins["files_filemanager"] = await self.upload(new)
        html = text_to_html(text) if text is not None else _online_text(handed_in)
        if html:
            plugins["onlinetext_editor"] = {"text": html, "format": _HTML, "itemid": 0}
        if not plugins:
            raise MoodleError("nothing_to_save")
        _check_warnings(
            await self.call(
                "mod_assign_save_submission", assignmentid=assign_id, plugindata=plugins
            )
        )

    async def submit_for_grading(self, assign_id: int, accept_statement: bool) -> None:
        _check_warnings(
            await self.call(
                "mod_assign_submit_for_grading",
                assignmentid=assign_id,
                acceptsubmissionstatement=accept_statement,
            )
        )

    async def start_discussion(
        self, forum_id: int, subject: str, text: str, files: Sequence[tuple[str, bytes]] = ()
    ) -> int:
        item = await self.upload(files) if files else None
        answer = await self.call(
            "mod_forum_add_discussion",
            forumid=forum_id,
            subject=subject,
            message=text_to_html(text),
            **_attached(item),
        )
        _check_warnings(answer)
        return _field(_dict(answer), "discussionid", int)

    async def reply_to_post(
        self, post_id: int, text: str, files: Sequence[tuple[str, bytes]] = ()
    ) -> int:
        parent = _dict(await self.call("mod_forum_get_discussion_post", postid=post_id))
        subject = _field(_dict(parent.get("post")), "replysubject", str)
        item = await self.upload(files) if files else None
        answer = await self.call(
            "mod_forum_add_discussion_post",
            postid=post_id,
            subject=subject,
            message=text_to_html(text),
            messageformat=_HTML,
            **_attached(item),
        )
        _check_warnings(answer)
        return _field(_dict(answer), "postid", int)

    async def edit_post(self, post_id: int, text: str, subject: str | None) -> None:
        changed = {} if subject is None else {"subject": subject}
        _check_done(
            await self.call(
                "mod_forum_update_discussion_post",
                postid=post_id,
                message=text_to_html(text),
                messageformat=_HTML,
                **changed,
            )
        )

    async def delete_post(self, post_id: int) -> None:
        """Delete a post; the first post of a discussion takes the whole discussion with it."""
        _check_done(await self.call("mod_forum_delete_post", postid=post_id))

    async def find_users(self, userid: int, name: str) -> dict[int, str]:
        data = _dict(
            await self.call("core_message_message_search_users", userid=userid, search=name)
        )
        found = [*_list(data.get("contacts") or []), *_list(data.get("noncontacts") or [])]
        return {_field(_dict(u), "id", int): _opt(_dict(u), "fullname", str, "") for u in found}

    async def send_to_conversation(self, conversation_id: int, text: str) -> None:
        await self.call(
            "core_message_send_messages_to_conversation",
            conversationid=conversation_id,
            messages=[{"text": text, "textformat": _PLAIN}],
        )

    async def send_to_user(self, userid: int, text: str) -> None:
        answer = await self.call(
            "core_message_send_instant_messages",
            messages=[{"touserid": userid, "text": text, "textformat": _PLAIN}],
        )
        for result in _each(answer, lambda r: r):
            if _field(result, "msgid", int) < 0:
                raise MoodleRefused("message_not_sent", _opt_text(result, "errormessage"))

    async def events(self, course_ids: list[int], start: int, end: int) -> list[CalendarEvent]:
        """Calendar entries of the user, the site and these courses, between two epoch times."""
        data = _dict(
            await self.call(
                "core_calendar_get_calendar_events",
                events={"courseids": course_ids},
                options={
                    "userevents": True,
                    "siteevents": True,
                    "timestart": start,
                    "timeend": end,
                },
            )
        )
        return _each(
            data.get("events"),
            lambda e: CalendarEvent(
                id=_field(e, "id", int),
                name=_field(e, "name", str),
                kind=_opt(e, "eventtype", str, ""),
                course_id=_opt(e, "courseid", int, 0),
                start=_required_epoch(e, "timestart"),
                minutes=_opt(e, "timeduration", int, 0) // 60,
                text=_opt_text(e, "description"),
            ),
        )

    async def create_event(self, name: str, start: int, seconds: int, text: str) -> int:
        """Add an entry to the user's own calendar; its id."""
        event = {
            "name": name,
            "description": text_to_html(text),
            "format": _HTML,
            "eventtype": "user",
            "timestart": start,
            "timeduration": seconds,
        }
        answer = _dict(await self.call("core_calendar_create_calendar_events", events=[event]))
        _check_warnings(answer)
        created = _list(answer.get("events"))
        if not created:
            raise MoodleError("not_done")
        return _field(_dict(created[0]), "id", int)

    async def delete_event(self, event_id: int) -> None:
        await self.call(
            "core_calendar_delete_calendar_events", events=[{"eventid": event_id, "repeat": False}]
        )

    async def set_completed(self, cmid: int, completed: bool) -> None:
        _check_done(
            await self.call(
                "core_completion_update_activity_completion_status_manually",
                cmid=cmid,
                completed=completed,
            )
        )


def _submission_files(handed_in: dict[str, Any]) -> list[File]:
    return [
        _file(raw)
        for plugin in _each(handed_in.get("plugins") or [], lambda p: p)
        for area in _each(plugin.get("fileareas") or [], lambda a: a)
        for raw in _each(area.get("files") or [], lambda f: f)
        if plugin.get("type") == "file"
    ]


def _online_text(handed_in: dict[str, Any]) -> str:
    """The submitted text as Moodle stores it (HTML)."""
    for plugin in _each(handed_in.get("plugins") or [], lambda p: p):
        if plugin.get("type") == "onlinetext":
            for field in _each(plugin.get("editorfields") or [], lambda f: f):
                return _opt(field, "text", str, "")
    return ""


def _file(raw: dict[str, Any]) -> File:
    return File(
        name=_field(raw, "filename", str),
        url=_opt(raw, "fileurl", str, ""),
        size=_opt(raw, "filesize", int, 0),
    )


def _module(raw: dict[str, Any]) -> Module:
    contents = _each(raw.get("contents") or [], lambda c: c)
    return Module(
        id=_field(raw, "id", int),
        kind=_opt(raw, "modname", str, ""),
        name=_opt(raw, "name", str, ""),
        url=_opt(raw, "url", str, ""),
        files=tuple(_file(item) for item in contents if item.get("type") == "file"),
    )


def _section(raw: dict[str, Any]) -> Section:
    return Section(
        id=_field(raw, "id", int),
        name=_field(raw, "name", str),
        summary=_opt_text(raw, "summary"),
        modules=tuple(_each(raw.get("modules") or [], _module)),
    )


def _names(raw: dict[str, Any]) -> dict[int, str]:
    members = _each(raw.get("members") or [], lambda m: m)
    return {_field(m, "id", int): _opt(m, "fullname", str, "") for m in members}


def _plugin_text(raw: dict[str, Any]) -> str:
    """The text a submission or a feedback carries, from all its plugins."""
    texts = [
        _opt_text(field, "text")
        for plugin in _each(raw.get("plugins") or [], lambda p: p)
        for field in _each(plugin.get("editorfields") or [], lambda f: f)
    ]
    return "\n\n".join(text for text in texts if text)


def _short(value: float) -> str:
    """A number with at most two decimals and no trailing zeros: 20 is "20", 15.5 is "15.5"."""
    return f"{value:.2f}".rstrip("0").rstrip(".")


def _invisible(ch: str) -> bool:
    """A Unicode category C character: control, format, surrogate, private use or unassigned."""
    return unicodedata.category(ch)[0] == "C"


def _display(obj: dict[str, Any], key: str) -> str:
    """A grade report display field as one short line of plain text.

    Moodle can put HTML there (a link around the grade, or only an icon), so it goes through
    the shared HTML-to-text helper first. Every control or format character (a zero-width space,
    a direction mark) is a space, so a display with nothing visible is empty and a "-" wrapped in
    direction marks is "-". Absent or null is empty.
    """
    shown = html_to_text(_opt(obj, key, str, ""))
    text = " ".join("".join(" " if _invisible(ch) else ch for ch in shown).split())
    return text if len(text) <= GRADE_TEXT_MAX else text[: GRADE_TEXT_MAX - 1] + "…"


def _grade_item(raw: dict[str, Any]) -> GradeItem | None:
    """One row of the grade report; None for a course or category total.

    Graded means a numeric `graderaw` on a grade that is not hidden: Moodle shows a student "-"
    (or nothing) for an empty or hidden grade. `feedback` is never read.
    """
    item_id = _field(raw, "id", int)
    if _field(raw, "itemtype", str) in _TOTALS:
        return None
    raw_grade = _opt_number(raw, "graderaw")
    formatted = _display(raw, "gradeformatted")
    percent = _display(raw, "percentageformatted")
    hidden = _opt(raw, "gradeishidden", bool, False)
    grade_max = _opt_number(raw, "grademax")
    if raw_grade is not None and not hidden:
        grade = formatted if formatted not in _NO_TEXT else _short(raw_grade)
        percent = "" if percent == "-" else percent
    else:
        raw_grade = None
        grade = percent = ""
    return GradeItem(
        id=item_id,
        name=_opt(raw, "itemname", str, ""),
        grade=grade,
        max="" if grade_max is None else _short(grade_max),
        percent=percent,
        graded_at=_epoch(raw, "gradedategraded"),
        raw_grade=raw_grade,
        raw_max=grade_max,
    )

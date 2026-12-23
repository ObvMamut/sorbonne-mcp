"""The Moodle tools. Each method is one tool; its docstring is what the model reads."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Coroutine
from datetime import datetime, time, timedelta
from typing import Any

from mcp.server.fastmcp.exceptions import ToolError

from sorbonne_mcp._text import one_line, wrap_untrusted
from sorbonne_mcp.moodle import (
    Course,
    File,
    GradeItem,
    MoodleAuthError,
    MoodleError,
    assign_url,
    discussion_url,
    quiz_url,
)
from sorbonne_mcp.server import App, Tool, check_range, parse_day, parse_moment

_CONCURRENT_CALLS = 4
_SOURCE = "Moodle"
_MAX_JSON = 60_000


async def _all[T](jobs: list[Coroutine[Any, Any, T]]) -> list[T]:
    """Run the calls, a few at a time so the site is not flooded, and keep their order."""
    slots = asyncio.Semaphore(_CONCURRENT_CALLS)

    async def run(job: Coroutine[Any, Any, T]) -> T:
        async with slots:
            return await job

    try:
        async with asyncio.TaskGroup() as group:
            tasks = [group.create_task(run(job)) for job in jobs]
    except ExceptionGroup as failures:
        raise failures.exceptions[0] from None  # the others were cancelled because of it
    return [task.result() for task in tasks]


def _file_line(file: File) -> str:
    return f"  file: {one_line(file.name)} ({file.size} bytes) url={one_line(file.url)}"


def _fenced(lines: list[str], empty: str) -> str:
    return wrap_untrusted(_SOURCE, "\n".join(lines)) if lines else empty


class MoodleTools:
    def __init__(self, app: App) -> None:
        self._app = app
        self._moodle = app.moodle
        self._url = app.config.moodle.url
        self._user: int | None = None

    def reading(self) -> list[Tool]:
        return [
            self.moodle_courses,
            self.moodle_course,
            self.moodle_deadlines,
            self.moodle_assignment,
            self.moodle_grades,
            self.moodle_forums,
            self.moodle_discussions,
            self.moodle_discussion,
            self.moodle_conversations,
            self.moodle_messages,
            self.moodle_find_user,
            self.moodle_calendar,
            self.moodle_download,
        ]

    def adding(self) -> list[Tool]:
        return [
            self.moodle_start_discussion,
            self.moodle_reply,
            self.moodle_send_message,
            self.moodle_create_event,
            self.moodle_set_completed,
        ]

    def destroying(self) -> list[Tool]:
        return [
            self.moodle_save_submission,
            self.moodle_submit_for_grading,
            self.moodle_edit_post,
            self.moodle_delete_post,
            self.moodle_delete_event,
            self.moodle_call,
        ]

    async def _user_id(self) -> int:
        if self._user is None:
            self._user = await self._moodle.site_info()
        return self._user

    async def _courses(self, only: int | None = None) -> dict[int, Course]:
        courses = {c.id: c for c in await self._moodle.courses(await self._user_id())}
        if only is None:
            return courses
        if only not in courses:
            raise ToolError("no course with that course_id; moodle_courses lists them")
        return {only: courses[only]}

    async def moodle_courses(self) -> str:
        """List the user's Moodle courses with their ids."""
        return _fenced(
            [
                f"id={c.id} | {one_line(c.shortname)} | {one_line(c.fullname)}"
                for c in (await self._courses()).values()
            ],
            "No courses.",
        )

    async def moodle_course(self, course_id: int) -> str:
        """Show one course: its sections, activities and files. A file's url works with
        moodle_download."""
        lines: list[str] = []
        for section in await self._moodle.contents(course_id):
            lines.append(f"## {one_line(section.name)}")
            if section.summary:
                lines.append(section.summary)
            for module in section.modules:
                link = f" {one_line(module.url)}" if module.url else ""
                lines.append(f"- [{module.kind}] {one_line(module.name)} (cmid={module.id}){link}")
                lines.extend(_file_line(file) for file in module.files)
        return _fenced(lines, "The course is empty.")

    async def moodle_deadlines(self, days: int = 14, overdue_days: int = 0) -> str:
        """List assignments and quizzes due in the next `days` days (0 to 365) in every course,
        and whether each is already handed in. `overdue_days` also includes past due dates."""
        now = self._app.clock()
        first = now - timedelta(days=check_range(overdue_days, "overdue_days", 0, 365))
        last = now + timedelta(days=check_range(days, "days", 0, 365))
        courses = await self._courses()
        if not courses:
            return "No courses."
        assignments, quizzes = await asyncio.gather(
            self._moodle.assignments(list(courses)), self._moodle.quizzes(list(courses))
        )
        due_work = [a for a in assignments if a.due and first <= a.due <= last]
        due_quizzes = [q for q in quizzes if q.close and first <= q.close <= last]
        states = await _all(
            [self._moodle.submitted(a.id) for a in due_work]
            + [self._moodle.quiz_finished(q.id) for q in due_quizzes]
        )
        rows = [
            (a.due, a.course_id, a.name, f"assignment_id={a.id}", assign_url(self._url, a.cmid))
            for a in due_work
        ] + [
            (q.close, q.course_id, q.name, f"quiz_id={q.id}", quiz_url(self._url, q.cmid))
            for q in due_quizzes
        ]
        lines = []
        for (due, course_id, name, ident, url), done in sorted(
            zip(rows, states, strict=True), key=lambda pair: str(pair[0][0])
        ):
            course = courses.get(course_id)
            label = one_line(course.shortname) if course else f"course {course_id}"
            state = "submitted" if done else "NOT submitted"
            lines.append(
                f"{self._app.when(due)} | {label} | {one_line(name)} | {state} | {ident} | {url}"
            )
        return _fenced(lines, "Nothing is due in that period.")

    async def moodle_assignment(self, assignment_id: int) -> str:
        """Show one assignment: instructions, attached files, due date, and what the user handed
        in with its grade and feedback."""
        courses = await self._courses()
        found = [a for a in await self._moodle.assignments(list(courses)) if a.id == assignment_id]
        if not found:
            raise ToolError("no assignment with that assignment_id; moodle_deadlines lists them")
        work, sent = found[0], await self._moodle.submission(assignment_id)
        lines = [
            f"{one_line(courses[work.course_id].shortname)} | {one_line(work.name)}",
            assign_url(self._url, work.cmid),
            f"Due: {self._app.when(work.due)}",
        ]
        if sent.extension:
            lines.append(f"Extended to: {self._app.when(sent.extension)}")
        lines += [_file_line(file) for file in work.files]
        lines += ["", work.intro or "(no instructions)", "", f"Status: {one_line(sent.status)}"]
        if sent.modified and sent.status != "none":
            lines.append(f"Last changed: {self._app.when(sent.modified)}")
        lines.append(f"Can still be edited: {'yes' if sent.can_edit else 'no'}")
        lines += [_file_line(file) for file in sent.files]
        if sent.text:
            lines += ["Submitted text:", sent.text]
        if sent.grading:
            lines.append(f"Grading: {one_line(sent.grading)}")
        if sent.grade:
            lines.append(f"Grade: {sent.grade}")
        if sent.feedback:
            lines += ["Feedback:", sent.feedback]
        return _fenced(lines, "")

    async def moodle_grades(self, course_id: int | None = None) -> str:
        """List the user's grades in one course, or in all of them. Ungraded items are left out."""
        courses, user = await self._courses(course_id), await self._user_id()

        async def report(course_id: int) -> list[GradeItem] | MoodleError:
            try:
                return await self._moodle.grade_items(course_id, user)
            except MoodleAuthError:
                raise
            except MoodleError as exc:  # a course may keep its grade report to itself
                return exc

        reports = await _all([report(c) for c in courses])
        lines = []
        for course, items in zip(courses.values(), reports, strict=True):
            if isinstance(items, MoodleError):
                reason = str(items).removeprefix("moodle: ")
                lines.append(f"{one_line(course.shortname)}: not available ({reason})")
                continue
            for item in items:
                if not item.grade:
                    continue
                score = f"{item.grade}/{item.max}" if item.max else item.grade
                percent = f" ({item.percent})" if item.percent else ""
                lines.append(
                    f"{one_line(course.shortname)} | {one_line(item.name)}: {score}{percent}"
                )
        return _fenced(lines, "No grades yet.")

    async def moodle_forums(self, course_id: int | None = None) -> str:
        """List the forums of one course, or of all of them, with their ids."""
        courses = await self._courses(course_id)
        if not courses:
            return "No courses."
        lines = []
        for forum in await self._moodle.forums(list(courses)):
            course = courses.get(forum.course_id)
            label = one_line(course.shortname) if course else f"course {forum.course_id}"
            lines.append(f"forum_id={forum.id} | {label} | {one_line(forum.name)}")
        return _fenced(lines, "No forums.")

    async def moodle_discussions(self, forum_id: int) -> str:
        """List the 20 most recently active discussions of a forum."""
        return _fenced(
            [
                f"discussion_id={d.id} | {self._app.when(d.modified)} | {one_line(d.name)}"
                f" | {discussion_url(self._url, d.id)}"
                for d in await self._moodle.discussions(forum_id)
            ],
            "No discussions.",
        )

    async def moodle_discussion(self, discussion_id: int) -> str:
        """Read every post of a forum discussion, oldest first."""
        posts = sorted(await self._moodle.posts(discussion_id), key=lambda p: p.created)
        blocks = [
            f"post_id={p.id} | {self._app.when(p.created)} | {one_line(p.author)}"
            f" | {one_line(p.subject)}\n{p.text}\n"
            for p in posts
        ]
        return _fenced(blocks, "No posts.")

    async def moodle_conversations(self, limit: int = 20) -> str:
        """List the user's most recent Moodle message conversations (1 to 50)."""
        check_range(limit, "limit", 1, 50)
        return _fenced(
            [
                f"conversation_id={c.id} | {one_line(c.name)} | {c.unread} unread"
                f" | {one_line(c.last)[:200]}"
                for c in await self._moodle.conversations(await self._user_id(), limit)
            ],
            "No conversations.",
        )

    async def moodle_messages(self, conversation_id: int, limit: int = 30) -> str:
        """Read the newest messages (1 to 100) of a Moodle conversation, oldest first."""
        check_range(limit, "limit", 1, 100)
        user = await self._user_id()
        return _fenced(
            [
                f"{self._app.when(m.sent)} | {one_line(m.sender)}: {m.text}"
                for m in await self._moodle.messages(user, conversation_id, limit)
            ],
            "No messages.",
        )

    async def moodle_download(self, url: str) -> str:
        """Download a Moodle file, by the url another tool gave for it (up to 100 MB)."""
        name, content = await self._moodle.download(url)
        return self._app.files.deliver(name, content)

    async def moodle_find_user(self, name: str) -> str:
        """Find people on Moodle by name, to get the user_id moodle_send_message takes."""
        found = await self._moodle.find_users(await self._user_id(), name)
        return _fenced([f"user_id={i} | {one_line(n)}" for i, n in found.items()], "Nobody found.")

    async def moodle_calendar(self, start: str | None = None, days: int = 30) -> str:
        """List Moodle calendar entries (the user's own, the site's and the courses') over `days`
        days (1 to 366) from `start` (YYYY-MM-DD, default today)."""
        check_range(days, "days", 1, 366)
        tz = self._app.tz
        first = parse_day(start, "start") if start else self._app.clock().astimezone(tz).date()
        begin = datetime.combine(first, time(), tz)
        courses = await self._courses()
        events = await self._moodle.events(
            list(courses), int(begin.timestamp()), int((begin + timedelta(days=days)).timestamp())
        )
        lines = []
        for event in sorted(events, key=lambda e: e.start):
            course = courses.get(event.course_id)
            parts = [
                f"event_id={event.id}",
                self._app.when(event.start),
                *([f"{event.minutes} min"] if event.minutes else []),
                one_line(course.shortname) if course else event.kind,
                one_line(event.name),
                *([one_line(event.text)[:200]] if event.text else []),
            ]
            lines.append(" | ".join(parts))
        return _fenced(lines, "No calendar entries in that period.")

    async def moodle_save_submission(
        self,
        assignment_id: int,
        files: list[str] | None = None,
        text: str | None = None,
        keep_existing_files: bool = False,
    ) -> str:
        """Hand in work for an assignment: files, online text (plain text), or both. New files
        REPLACE those already there unless keep_existing_files is true; a part that is not given
        stays as it is. On many assignments saving is already the final hand-in; on others it
        makes a draft that moodle_submit_for_grading then submits. The answer shows the state
        Moodle reports afterwards."""
        if files is None and text is None:
            raise ToolError("give files, text or both")
        contents = None if files is None else self._app.read_files(files)
        await self._moodle.save_submission(
            assignment_id, files=contents, text=text, keep_files=keep_existing_files
        )
        return "Saved.\n" + await self.moodle_assignment(assignment_id)

    async def moodle_submit_for_grading(
        self, assignment_id: int, accept_statement: bool = False
    ) -> str:
        """Submit a saved draft for grading. This is usually FINAL: the work can no longer be
        changed. Some assignments require accept_statement, by which the user declares that the
        work is their own; only set it when the user said so."""
        await self._moodle.submit_for_grading(assignment_id, accept_statement)
        return "Submitted for grading.\n" + await self.moodle_assignment(assignment_id)

    async def moodle_start_discussion(
        self, forum_id: int, subject: str, message: str, attachments: list[str] | None = None
    ) -> str:
        """Start a discussion in a forum, in the user's name and visible to the course. The
        message is plain text."""
        files = self._app.read_files(attachments or [])
        created = await self._moodle.start_discussion(forum_id, subject, message, files)
        return f"Posted: discussion_id={created} {discussion_url(self._url, created)}"

    async def moodle_reply(
        self, post_id: int, message: str, attachments: list[str] | None = None
    ) -> str:
        """Reply to a forum post, in the user's name and visible to the course. The message is
        plain text."""
        files = self._app.read_files(attachments or [])
        return f"Posted: post_id={await self._moodle.reply_to_post(post_id, message, files)}"

    async def moodle_edit_post(self, post_id: int, message: str, subject: str | None = None) -> str:
        """Replace the text of one of the user's forum posts (plain text), and its subject when
        one is given. Moodle allows this for a short time after posting."""
        await self._moodle.edit_post(post_id, message, subject)
        return "The post was changed."

    async def moodle_delete_post(self, post_id: int) -> str:
        """Delete one of the user's forum posts. Deleting the first post of a discussion deletes
        the whole discussion."""
        await self._moodle.delete_post(post_id)
        return "The post was deleted."

    async def moodle_send_message(
        self, text: str, conversation_id: int | None = None, user_id: int | None = None
    ) -> str:
        """Send a private Moodle message, to a conversation (moodle_conversations) or to a person
        (moodle_find_user)."""
        if conversation_id is not None and user_id is None:
            await self._moodle.send_to_conversation(conversation_id, text)
        elif user_id is not None and conversation_id is None:
            await self._moodle.send_to_user(user_id, text)
        else:
            raise ToolError("give either conversation_id or user_id")
        return "Message sent."

    async def moodle_create_event(
        self, title: str, start: str, minutes: int = 0, description: str = ""
    ) -> str:
        """Add an entry to the user's own Moodle calendar. `start` looks like 2026-12-31T14:00,
        in local time."""
        check_range(minutes, "minutes", 0, 60 * 24 * 31)
        moment = parse_moment(start, "start", self._app.tz)
        if not isinstance(moment, datetime):
            moment = datetime.combine(moment, time(), self._app.tz)
        created = await self._moodle.create_event(
            title, int(moment.timestamp()), minutes * 60, description
        )
        return f"Created: event_id={created}, {self._app.when(moment)}"

    async def moodle_delete_event(self, event_id: int) -> str:
        """Delete an entry of the user's own Moodle calendar."""
        await self._moodle.delete_event(event_id)
        return "The calendar entry was deleted."

    async def moodle_set_completed(self, cmid: int, completed: bool = True) -> str:
        """Mark an activity as done or not done, where the course lets students do that. The cmid
        comes from moodle_course."""
        await self._moodle.set_completed(cmid, completed)
        return f"Marked as {'done' if completed else 'not done'}."

    async def moodle_call(self, function: str, parameters: dict[str, Any] | None = None) -> str:
        """Call any other Moodle web-service function the user's account may use, by its official
        name, for what no other tool covers. It can change or delete things, depending on the
        function. Parameters nest as in Moodle's documentation. The answer is JSON, cut at
        60000 characters."""
        answer = json.dumps(
            await self._moodle.call(function, **(parameters or {})), ensure_ascii=False
        )
        cut = f"\n[{len(answer) - _MAX_JSON} more characters]" if len(answer) > _MAX_JSON else ""
        return wrap_untrusted(_SOURCE, answer[:_MAX_JSON] + cut)

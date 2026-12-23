"""The Moodle tools. Each method is one tool; its docstring is what the model reads."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from datetime import timedelta
from typing import Any

from mcp.server.fastmcp.exceptions import ToolError

from sorbonne_mcp._text import one_line, wrap_untrusted
from sorbonne_mcp.moodle import Course, File, assign_url, discussion_url, quiz_url
from sorbonne_mcp.server import App, check_range

_CONCURRENT_CALLS = 4
_SOURCE = "Moodle"


async def _all[T](jobs: list[Coroutine[Any, Any, T]]) -> list[T]:
    """Run the calls, a few at a time so the site is not flooded, and keep their order."""
    slots = asyncio.Semaphore(_CONCURRENT_CALLS)

    async def run(job: Coroutine[Any, Any, T]) -> T:
        async with slots:
            return await job

    async with asyncio.TaskGroup() as group:
        tasks = [group.create_task(run(job)) for job in jobs]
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

    def read_tools(self) -> list[Callable[..., Awaitable[str]]]:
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
            self.moodle_download,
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
        reports = await _all([self._moodle.grade_items(c, user) for c in courses])
        lines = []
        for course, items in zip(courses.values(), reports, strict=True):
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

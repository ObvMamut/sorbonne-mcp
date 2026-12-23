"""A stand-in for a Zimbra server: canned answers per request, and a record of what was sent."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from sorbonne_mcp.soap import SoapClient
from sorbonne_mcp.zimbra import Zimbra

HOST = "mail.school.example"
USER = "me@school.example"
Answer = dict[str, Any] | httpx.Response | Exception


def fault(code: str) -> httpx.Response:
    detail = {"Reason": {"Text": "server text"}, "Detail": {"Error": {"Code": code}}}
    return httpx.Response(500, json={"Body": {"Fault": detail}})


FOLDERS: dict[str, Any] = {
    "folder": [
        {
            "id": "1",
            "absFolderPath": "/",
            "folder": [
                {"id": "2", "absFolderPath": "/Inbox", "u": 3, "n": 9},
                {"id": "5", "absFolderPath": "/Sent", "n": 4},
                {
                    "id": "300",
                    "absFolderPath": "/Cours",
                    "view": "message",
                    "folder": [{"id": "301", "absFolderPath": "/Cours/L1", "view": "message"}],
                },
                {"id": "10", "absFolderPath": "/Calendar", "view": "appointment"},
                {"id": "7", "absFolderPath": "/Contacts", "view": "contact"},
            ],
            "link": [{"id": "400", "absFolderPath": "/Shared timetable", "view": "appointment"}],
        }
    ]
}

MAIL: dict[str, Any] = {
    "id": "4221",
    "l": "2",
    "d": 1797925715000,
    "f": "u",
    "su": "Oral exam",
    "mid": "<m1@school.example>",
    "e": [
        {"t": "f", "a": "prof@school.example", "p": "Prof Exemple"},
        {"t": "t", "a": "me@school.example", "p": "Me"},
        {"t": "t", "a": "peer@school.example"},
        {"t": "c", "a": "office@school.example"},
    ],
    "mp": [
        {
            "part": "TEXT",
            "ct": "multipart/mixed",
            "mp": [
                {
                    "part": "1",
                    "ct": "multipart/alternative",
                    "mp": [
                        {
                            "part": "1.1",
                            "ct": "text/plain",
                            "body": True,
                            "content": "Monday at 10.",
                        },
                        {"part": "1.2", "ct": "text/html"},
                    ],
                },
                {
                    "part": "2",
                    "ct": "application/pdf",
                    "cd": "attachment",
                    "filename": "plan.pdf",
                    "s": 8,
                },
            ],
        }
    ],
}


class Zcs:
    def __init__(self, **answers: Answer | list[Answer]) -> None:
        self.answers: dict[str, Answer | list[Answer]] = {
            "GetFolder": FOLDERS,
            "GetInfo": {"name": USER},
            **answers,
        }
        self.sent: list[tuple[str, dict[str, Any]]] = []
        self.requests: list[httpx.Request] = []
        self.logins = 0
        self.uploads: list[tuple[str, bytes]] = []
        self.password: Callable[[], Any] = self._password

    @asynccontextmanager
    async def _password(self) -> AsyncIterator[str]:
        yield "pw-SECRET"

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path == "/service/upload":
            self.uploads.append((request.headers["content-disposition"], request.content))
            return httpx.Response(200, text=f'200,\'null\',[{{"aid":"aid-{len(self.uploads)}"}}]')
        if path == "/service/home/~/":
            return httpx.Response(200, content=b"%PDF-1.4")
        ((full, body),) = json.loads(request.content)["Body"].items()
        name = full.removesuffix("Request")
        body.pop("_jsns")
        if name == "Auth":
            self.logins += 1
            answer = self.answers.get("Auth", {"authToken": [{"_content": f"tok-{self.logins}"}]})
        else:
            self.sent.append((name, body))
            answer = self.answers[name]
        if isinstance(answer, list):
            answer = answer.pop(0)
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, httpx.Response):
            return answer
        return httpx.Response(200, json={"Body": {f"{name}Response": answer}})

    @property
    def http(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self))

    def soap(self) -> SoapClient:
        return SoapClient(HOST, USER, self.http, lambda: self.password())

    def client(self) -> Zimbra:
        return Zimbra(self.soap(), USER, ZoneInfo("Europe/Paris"))

    def last(self, name: str) -> dict[str, Any]:
        return next(body for sent, body in reversed(self.sent) if sent == name)

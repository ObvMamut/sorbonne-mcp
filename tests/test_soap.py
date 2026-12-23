from __future__ import annotations

import json

import httpx
import pytest

from sorbonne_mcp.soap import SoapClient
from sorbonne_mcp.zimbra import ZimbraAuthError, ZimbraError

LOGIN = {"Body": {"AuthResponse": {"authToken": [{"_content": "tok-1"}], "lifetime": 1000}}}


def _fault(code: str) -> httpx.Response:
    fault = {"Reason": {"Text": "server text"}, "Detail": {"Error": {"Code": code}}}
    return httpx.Response(500, json={"Body": {"Fault": fault}})


class Server:
    def __init__(self, *answers: object) -> None:
        self.answers = list(answers)
        self.bodies: list[dict[str, dict[str, dict[str, object]]]] = []
        self.urls: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.urls.append(str(request.url))
        self.bodies.append(json.loads(request.content))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer if isinstance(answer, httpx.Response) else httpx.Response(200, json=answer)

    def client(self) -> SoapClient:
        http = httpx.AsyncClient(transport=httpx.MockTransport(self))
        return SoapClient("mail.example.org", http)


async def test_login_then_call() -> None:
    server = Server(LOGIN, {"Body": {"GetFolderResponse": {"folder": [{"id": "1"}]}}})
    client = server.client()
    await client.login("me@school.example", "pw-SECRET")
    assert await client.call("GetFolder", {"depth": 1}) == {"folder": [{"id": "1"}]}
    assert server.urls == ["https://mail.example.org/service/soap"] * 2
    auth = server.bodies[0]["Body"]["AuthRequest"]
    assert auth["account"] == {"by": "name", "_content": "me@school.example"}
    assert auth["password"] == {"_content": "pw-SECRET"}
    context = server.bodies[1]["Header"]["context"]
    assert context["authToken"] == {"_content": "tok-1"}
    assert server.bodies[1]["Body"] == {"GetFolderRequest": {"_jsns": "urn:zimbraMail", "depth": 1}}


async def test_a_wrong_password_is_an_auth_error() -> None:
    with pytest.raises(ZimbraAuthError):
        await Server(_fault("account.AUTH_FAILED")).client().login("me", "pw")


@pytest.mark.parametrize(
    ("answer", "text"),
    [
        (_fault("mail.NO_SUCH_MSG"), "zimbra: mail.NO_SUCH_MSG"),
        (_fault("bad <b>text</b>"), "zimbra: unknown fault"),
        (httpx.Response(404, text="nope"), "zimbra: http 404"),
        (httpx.Response(200, text="<html>"), "zimbra: bad response"),
        (httpx.Response(200, json=[1]), "zimbra: bad response"),
        ({"Body": {}}, "zimbra: bad response"),
        (httpx.ConnectError("pw-SECRET"), "zimbra: network"),
        (
            {"Body": {"AuthResponse": {"twoFactorAuthRequired": {"_content": True}}}},
            "zimbra: two-factor login required",
        ),
    ],
)
async def test_failures_have_fixed_texts(answer: object, text: str) -> None:
    with pytest.raises(ZimbraError) as info:
        await Server(answer).client().login("me", "pw")
    assert str(info.value) == text and not isinstance(info.value, ZimbraAuthError)


async def test_a_call_before_login_is_a_bug() -> None:
    server = Server()
    with pytest.raises(RuntimeError):
        await server.client().call("GetFolder", {})
    assert server.urls == []

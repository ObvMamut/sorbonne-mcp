from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
import pytest

from sorbonne_mcp.soap import ZimbraAuthError, ZimbraError, ZimbraNetworkError
from tests.zcs import HOST, USER, Zcs, fault


async def test_the_first_call_signs_in_and_later_ones_reuse_the_session() -> None:
    server = Zcs()
    soap = server.soap()
    await soap.call("GetFolder", {"depth": 1})
    await soap.call("GetFolder", {})
    assert server.logins == 1
    assert {str(r.url) for r in server.requests} == {f"https://{HOST}/service/soap"}
    auth = json.loads(server.requests[0].content)["Body"]["AuthRequest"]
    assert auth["account"] == {"by": "name", "_content": USER}
    assert auth["password"] == {"_content": "pw-SECRET"}
    second = json.loads(server.requests[1].content)
    assert second["Header"]["context"]["authToken"] == {"_content": "tok-1"}
    assert second["Body"] == {"GetFolderRequest": {"_jsns": "urn:zimbraMail", "depth": 1}}


@pytest.mark.parametrize("code", ["service.AUTH_EXPIRED", "service.AUTH_REQUIRED"])
async def test_an_expired_session_signs_in_again_once(code: str) -> None:
    server = Zcs(NoOp=[fault(code), {"ok": 1}])
    assert await server.soap().call("NoOp", {}) == {"ok": 1}
    assert server.logins == 2 and len(server.sent) == 2
    server = Zcs(NoOp=[fault(code), fault(code)])
    with pytest.raises(ZimbraError, match="session"):
        await server.soap().call("NoOp", {})
    assert len(server.sent) == 2


async def test_a_wrong_password_is_seen_by_the_guard_that_lent_it() -> None:
    server = Zcs(Auth=fault("account.AUTH_FAILED"))
    seen: list[BaseException] = []

    @asynccontextmanager
    async def guard() -> AsyncIterator[str]:
        try:
            yield "pw"
        except ZimbraAuthError as exc:
            seen.append(exc)
            raise

    server.password = guard
    with pytest.raises(ZimbraAuthError):
        await server.soap().call("NoOp", {})
    assert len(seen) == 1 and server.logins == 1 and server.sent == []


@pytest.mark.parametrize(
    ("answer", "text"),
    [
        (fault("mail.NO_SUCH_MSG"), "zimbra: mail.NO_SUCH_MSG"),
        (fault("bad <b>text</b>"), "zimbra: unknown fault"),
        (httpx.Response(404, text="nope"), "zimbra: http 404"),
        (httpx.Response(200, text="<html>"), "zimbra: bad response"),
        (httpx.Response(200, json=[1]), "zimbra: bad response"),
        (httpx.Response(200, json={"Body": {}}), "zimbra: bad response"),
        ({"twoFactorAuthRequired": {"_content": True}}, "zimbra: two-factor login required"),
    ],
)
async def test_failures_have_fixed_texts(answer: object, text: str) -> None:
    server = Zcs(Auth=answer)  # type: ignore[arg-type]
    with pytest.raises(ZimbraError) as info:
        await server.soap().call("NoOp", {})
    assert str(info.value) == text and not isinstance(info.value, ZimbraAuthError)


async def test_a_network_failure_is_its_own_kind_and_is_not_retried() -> None:
    server = Zcs(SendMsg=httpx.ReadTimeout("pw-SECRET"))
    with pytest.raises(ZimbraNetworkError) as info:
        await server.soap().call("SendMsg", {})
    assert "pw-SECRET" not in repr(info.value) and len(server.sent) == 1


async def test_upload_returns_the_attachment_id() -> None:
    server = Zcs()
    assert await server.soap().upload('no"te é.pdf', b"%PDF") == "aid-1"
    request = server.requests[-1]
    assert request.url.path == "/service/upload" and request.headers["cookie"].endswith("tok-1")
    disposition, content = server.uploads[0]
    assert content == b"%PDF"
    # Zimbra's own web client writes characters beyond ASCII this way.
    assert disposition == 'attachment; filename="no_te &#233;.pdf"'


async def test_download_uses_the_session_cookie_not_the_url() -> None:
    server = Zcs()
    assert await server.soap().download("4221", "2") == b"%PDF-1.4"
    request = server.requests[-1]
    assert dict(request.url.params) == {"auth": "co", "id": "4221", "part": "2"}
    assert request.headers["cookie"] == "ZM_AUTH_TOKEN=tok-1" and "tok-1" not in str(request.url)

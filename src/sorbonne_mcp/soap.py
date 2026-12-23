"""Zimbra's SOAP API, spoken as JSON, plus its two file addresses (upload and download).

An error's text is fixed (`zimbra: <reason>`). It never carries the password, a server message or
a response body, and the underlying exception is never chained.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from typing import Any

import httpx

from sorbonne_mcp.logs import register_secret

TIMEOUT_S = 60.0
MAX_DOWNLOAD_BYTES = 50_000_000
MAIL = "urn:zimbraMail"
# Zimbra fault codes look like `mail.NO_SUCH_MSG`; anything else is not echoed.
_FAULT_CODE = re.compile(r"[a-z]{1,20}\.[A-Z_]{1,60}", re.ASCII)
_EXPIRED_CODES = frozenset({"service.AUTH_EXPIRED", "service.AUTH_REQUIRED"})
_AID = re.compile(r'"aid"\s*:\s*"([A-Za-z0-9:_-]+)"', re.ASCII)
_COOKIE = "ZM_AUTH_TOKEN"


class ZimbraError(Exception):
    """A Zimbra call failed. The text is `zimbra: <reason>` with a fixed reason."""


class ZimbraNetworkError(ZimbraError):
    """No answer came back, so a change may or may not have been made."""

    def __init__(self) -> None:
        super().__init__("zimbra: network")


class ZimbraAuthError(ZimbraError):
    """The server rejected the password."""

    def __init__(self) -> None:
        super().__init__("zimbra: login rejected")


class _SessionExpired(ZimbraError):
    def __init__(self) -> None:
        super().__init__("zimbra: session refused")


def dig(value: object, *path: str | int) -> Any:
    """The nested value, or None when any step is missing or of another type."""
    for step in path:
        if isinstance(step, str) and isinstance(value, dict):
            value = value.get(step)
        elif isinstance(step, int) and isinstance(value, list) and len(value) > step:
            value = value[step]
        else:
            return None
    return value


class SoapClient:
    """A session opened on first use and reused. `password` lends the password for one login, and
    sees a `ZimbraAuthError` when that login is refused.

    A request is sent again only when the server refused the session, which it does before it
    acts. Any other failure is final, so nothing is ever done twice.
    """

    def __init__(
        self,
        host: str,
        user: str,
        http: httpx.AsyncClient,
        password: Callable[[], AbstractAsyncContextManager[str]],
    ) -> None:
        self._base = f"https://{host}/service"
        self._user = user
        self._http = http
        self._password = password
        self._token: str | None = None
        self._login_lock = asyncio.Lock()

    async def call(self, name: str, body: dict[str, Any], namespace: str = MAIL) -> dict[str, Any]:
        """Send `<name>Request` and return the content of `<name>Response`."""
        return await self._with_session(lambda token: self._send(name, namespace, body, token))

    async def upload(self, name: str, content: bytes) -> str:
        """Hand a file to the server; the id returned goes into a message's `attach`."""
        visible = re.sub(r'[\x00-\x1f\x7f"\\]', "_", name)[:150] or "file"
        # Beyond ASCII, a character reference, as Zimbra's own web client writes it.
        plain = visible.encode("ascii", "xmlcharrefreplace").decode()

        async def send(token: str) -> str:
            response = await self._request(
                "POST",
                f"{self._base}/upload",
                token,
                params={"fmt": "raw,extended"},
                content=content,
                headers={
                    "content-type": "application/octet-stream",
                    "content-disposition": f'attachment; filename="{plain}"',
                },
            )
            found = _AID.search(response.text)
            if response.status_code != 200 or not response.text.startswith("200") or not found:
                raise ZimbraError("zimbra: upload refused")
            return found.group(1)

        return await self._with_session(send)

    async def download(self, message_id: str, part: str) -> bytes:
        async def send(token: str) -> bytes:
            data = bytearray()
            try:
                async with self._http.stream(
                    "GET",
                    f"{self._base}/home/~/",
                    params={"auth": "co", "id": message_id, "part": part},
                    headers={"cookie": f"{_COOKIE}={token}"},
                    timeout=TIMEOUT_S,
                    follow_redirects=False,
                ) as response:
                    self._check_status(response)
                    async for chunk in response.aiter_bytes():
                        data += chunk
                        if len(data) > MAX_DOWNLOAD_BYTES:
                            raise ZimbraError("zimbra: attachment too large")
            except httpx.HTTPError:
                raise ZimbraNetworkError() from None
            return bytes(data)

        return await self._with_session(send)

    async def _with_session[T](self, send: Callable[[str], Awaitable[T]]) -> T:
        used = await self._session(None)
        try:
            return await send(used)
        except _SessionExpired:
            pass
        return await send(await self._session(used))

    async def _session(self, refused: str | None) -> str:
        """The current session, after a new login when there is none or it is the refused one."""
        async with self._login_lock:
            if self._token is None or self._token == refused:
                self._token = None
                async with self._password() as password:
                    self._token = await self._login(password)
            return self._token

    async def _login(self, password: str) -> str:
        answer = await self._send(
            "Auth",
            "urn:zimbraAccount",
            {"account": {"by": "name", "_content": self._user}, "password": {"_content": password}},
            None,
        )
        if answer.get("twoFactorAuthRequired"):
            raise ZimbraError("zimbra: two-factor login required")
        token = dig(answer, "authToken", 0, "_content")
        if not isinstance(token, str) or not token:
            raise ZimbraError("zimbra: bad response")
        register_secret(token, key="zimbra_session")
        return token

    @staticmethod
    def _check_status(response: httpx.Response) -> None:
        if response.status_code == 401:
            raise _SessionExpired()
        if response.status_code != 200:
            raise ZimbraError(f"zimbra: http {response.status_code}")

    async def _request(self, method: str, url: str, token: str | None, **kw: Any) -> httpx.Response:
        headers = dict(kw.pop("headers", {}))
        if token is not None:
            headers["cookie"] = f"{_COOKIE}={token}"
        try:
            response = await self._http.request(
                method, url, headers=headers, timeout=TIMEOUT_S, follow_redirects=False, **kw
            )
        except httpx.HTTPError:
            raise ZimbraNetworkError() from None
        if response.status_code == 401:
            raise _SessionExpired()
        return response

    async def _send(
        self, name: str, namespace: str, body: dict[str, Any], token: str | None
    ) -> dict[str, Any]:
        context: dict[str, Any] = {"_jsns": "urn:zimbra", "format": {"type": "js"}}
        if token is not None:
            context["authToken"] = {"_content": token}
        envelope = {
            "Header": {"context": context},
            "Body": {f"{name}Request": {"_jsns": namespace, **body}},
        }
        response = await self._request("POST", f"{self._base}/soap", None, json=envelope)
        try:
            answer = response.json()
        except ValueError:
            answer = None
        if (fault := dig(answer, "Body", "Fault")) is not None:
            code = dig(fault, "Detail", "Error", "Code")
            if code == "account.AUTH_FAILED":
                raise ZimbraAuthError()
            if code in _EXPIRED_CODES:
                raise _SessionExpired()
            known = isinstance(code, str) and _FAULT_CODE.fullmatch(code)
            raise ZimbraError(f"zimbra: {code if known else 'unknown fault'}")
        self._check_status(response)
        content = dig(answer, "Body", f"{name}Response")
        if not isinstance(content, dict):
            raise ZimbraError("zimbra: bad response")
        return content

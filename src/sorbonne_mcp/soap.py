"""Zimbra's SOAP API, spoken as JSON. Error texts are fixed, as in `zimbra`."""

from __future__ import annotations

import re
from typing import Any

import httpx

from sorbonne_mcp.logs import register_secret
from sorbonne_mcp.zimbra import ZimbraAuthError, ZimbraError

TIMEOUT_S = 30.0
# Zimbra fault codes look like `mail.NO_SUCH_MSG`; anything else is not echoed.
_FAULT_CODE = re.compile(r"[a-z]{1,20}\.[A-Z_]{1,60}", re.ASCII)


def _dig(value: object, *path: str | int) -> Any:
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
    """One logged-in session. The caller owns the `httpx.AsyncClient`. Nothing is ever retried."""

    def __init__(self, host: str, http: httpx.AsyncClient) -> None:
        self._url = f"https://{host}/service/soap"
        self._http = http
        self._token: str | None = None

    async def login(self, user: str, password: str) -> None:
        answer = await self._send(
            "Auth",
            "urn:zimbraAccount",
            {"account": {"by": "name", "_content": user}, "password": {"_content": password}},
        )
        if answer.get("twoFactorAuthRequired"):
            raise ZimbraError("zimbra: two-factor login required")
        token = _dig(answer, "authToken", 0, "_content")
        if not isinstance(token, str) or not token:
            raise ZimbraError("zimbra: bad response")
        register_secret(token, key="zimbra_session")
        self._token = token

    async def call(
        self, name: str, body: dict[str, Any], namespace: str = "urn:zimbraMail"
    ) -> dict[str, Any]:
        """Send `<name>Request` and return the content of `<name>Response`."""
        if self._token is None:
            raise RuntimeError("SoapClient.login comes first")
        return await self._send(name, namespace, body)

    async def _send(self, name: str, namespace: str, body: dict[str, Any]) -> dict[str, Any]:
        context: dict[str, Any] = {"_jsns": "urn:zimbra", "format": {"type": "js"}}
        if self._token is not None:
            context["authToken"] = {"_content": self._token}
        envelope = {
            "Header": {"context": context},
            "Body": {f"{name}Request": {"_jsns": namespace, **body}},
        }
        try:
            response = await self._http.post(
                self._url, json=envelope, timeout=TIMEOUT_S, follow_redirects=False
            )
        except httpx.HTTPError:
            raise ZimbraError("zimbra: network") from None
        try:
            answer = response.json()
        except ValueError:
            answer = None
        if (fault := _dig(answer, "Body", "Fault")) is not None:
            code = _dig(fault, "Detail", "Error", "Code")
            if code == "account.AUTH_FAILED":
                raise ZimbraAuthError()
            known = isinstance(code, str) and _FAULT_CODE.fullmatch(code)
            raise ZimbraError(f"zimbra: {code if known else 'unknown fault'}")
        if response.status_code != 200:
            raise ZimbraError(f"zimbra: http {response.status_code}")
        content = _dig(answer, "Body", f"{name}Response")
        if not isinstance(content, dict):
            raise ZimbraError("zimbra: bad response")
        return content

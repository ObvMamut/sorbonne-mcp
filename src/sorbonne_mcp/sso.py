"""Renew the Moodle mobile token by logging in through the school's CAS single sign-on.

One credential POST per attempt, never retried here; `auth.LoginGuard` keeps a rejected password
from being sent again. Errors carry fixed `sso: <reason>` texts only. The password and the token
are never logged, never put in an exception message and never in argv; the password travels only
in the POST body.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import logging
import re
import secrets
from collections.abc import Mapping
from dataclasses import dataclass, field
from html import unescape
from html.parser import HTMLParser
from urllib.parse import urldefrag, urljoin, urlsplit

import httpx

from sorbonne_mcp.logs import register_secret

log = logging.getLogger(__name__)

TIMEOUT_S = 30.0
MAX_REDIRECTS = 25
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0"

_TOKEN_LINK = re.compile(r"moodlemobile://token=([A-Za-z0-9+/=]+)")
_TOKEN = re.compile(r"[0-9a-f]{32}", re.ASCII)
_CONFIRM_LINK = re.compile(r'href="([^"]*tool/mobile/launch\.php[^"]*confirmed[^"]*)"')
# Inputs that are not text fields: they carry state or trigger the submit.
_NON_TEXT_TYPES = frozenset({"hidden", "submit", "button", "image", "reset", "checkbox", "radio"})


class SsoError(Exception):
    """Renewal failed. The text is a fixed `sso: <reason>` and nothing else."""


class SsoRejected(SsoError):
    """The school login refused the password. Never retry until the password changes."""

    def __init__(self) -> None:
        super().__init__("sso: password rejected")


@dataclass
class _Form:
    action: str
    inputs: dict[str, str] = field(default_factory=dict)
    types: dict[str, str] = field(default_factory=dict)


class _FormParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.forms: list[_Form] = []
        self._cur: _Form | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k: (v or "") for k, v in attrs}
        if tag == "form":
            self._cur = _Form(action=a.get("action", ""))
            self.forms.append(self._cur)
        elif tag in ("input", "button") and self._cur is not None and a.get("name"):
            name = a["name"]
            typ = a.get("type", "submit" if tag == "button" else "text").lower()
            if typ in ("checkbox", "radio") and "checked" not in a:
                self._cur.types.setdefault(name, typ)
                return
            self._cur.inputs[name] = a.get("value", "")
            self._cur.types[name] = typ

    def handle_endtag(self, tag: str) -> None:
        if tag == "form":
            self._cur = None


def _forms(html: str) -> list[_Form]:
    parser = _FormParser()
    parser.feed(html)
    parser.close()
    return parser.forms


def _password_form(html: str) -> _Form | None:
    return next((f for f in _forms(html) if "password" in f.types.values()), None)


def _check_status(response: httpx.Response) -> None:
    if response.status_code >= 400:
        raise SsoError(f"sso: http {response.status_code}")


def _join(base: str, ref: str) -> str | None:
    """`urljoin`, or None when the result is not a usable http(s) URL."""
    try:
        url = urljoin(base, ref)
        httpx.URL(url)
        scheme = urlsplit(url).scheme
    except (ValueError, httpx.InvalidURL):
        return None
    return url if scheme in ("http", "https") else None


async def _follow(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    data: Mapping[str, str] | None = None,
) -> tuple[httpx.Response, str | None]:
    """Send the request and follow redirects by hand; stop at a `moodlemobile://token=` link."""
    for hops in range(MAX_REDIRECTS + 1):
        try:
            response = await client.request(method, url, data=data)
        except httpx.InvalidURL:
            break
        except httpx.RemoteProtocolError as exc:
            # httpx builds the next request itself, so a malformed Location lands here.
            if not isinstance(exc.__context__, httpx.InvalidURL):
                raise
            break
        method, data = "GET", None  # only the first request carries a body
        location = response.headers.get("location")
        if response.is_redirect and location:
            if location.startswith("moodlemobile://"):
                match = _TOKEN_LINK.match(location)
                if match is None:
                    raise SsoError("sso: bad token link")
                return response, match.group(1)
            if hops == MAX_REDIRECTS:
                break
            joined = _join(str(response.url), location)
            if joined is None:
                break
            url = joined
            continue
        match = _TOKEN_LINK.search(response.text)
        return response, (match.group(1) if match else None)
    raise SsoError("sso: no token link")


def _login_data(
    form: _Form, page: httpx.URL, login: str, password: str
) -> tuple[str, dict[str, str]]:
    """The POST target and body, or `form changed` (raised before anything is sent)."""
    texts = {n for n, t in form.types.items() if t not in _NON_TEXT_TYPES}
    if texts != {"user", "password"} or form.types["password"] != "password":
        raise SsoError("sso: form changed")
    joined = _join(str(page), form.action or str(page))
    if joined is None:
        raise SsoError("sso: form changed")
    target = urlsplit(urldefrag(joined).url)
    here = urlsplit(str(page))
    if here.scheme != "https" or (target.scheme, target.netloc) != (here.scheme, here.netloc):
        raise SsoError("sso: form changed")  # the password only ever goes to the page that asked
    data = dict(form.inputs)
    data["user"] = login
    data["password"] = password
    if "timezone" in data and not data["timezone"]:
        data["timezone"] = "1"  # LemonLDAP fills this from JS (UTC offset in hours)
    return target.geturl(), data


def _decode_link(b64: str, moodle: str, passport: str) -> str:
    try:
        decoded = base64.b64decode(b64 + "=" * (-len(b64) % 4)).decode()
    except (binascii.Error, UnicodeDecodeError):
        raise SsoError("sso: bad token link") from None
    parts = decoded.split(":::")
    token = parts[1] if len(parts) > 1 else ""
    if not _TOKEN.fullmatch(token):
        raise SsoError("sso: bad token link")
    expected = hashlib.md5((moodle + passport).encode(), usedforsecurity=False).hexdigest()
    if parts[0] != expected:
        log.warning("sso: token link signature mismatch")
    return token


async def _flow(client: httpx.AsyncClient, moodle: str, login: str, password: str) -> str:
    passport = str(secrets.randbelow(10**9))
    launch = (
        f"{moodle}/admin/tool/mobile/launch.php?service=moodle_mobile_app"
        f"&passport={passport}&urlscheme=moodlemobile"
    )
    response, link = await _follow(client, "GET", launch)
    if link is None:
        _check_status(response)
        response, link = await _follow(client, "GET", f"{moodle}/login/index.php?authCAS=CAS")
    if link is None:
        _check_status(response)
        form = _password_form(response.text)
        if form is None:
            raise SsoError("sso: form changed")
        sso_host = response.url.host
        target, data = _login_data(form, response.url, login, password)
        response, link = await _follow(
            client, "POST", target, data=data
        )  # the only credential POST
        if link is None:
            if response.url.host == sso_host and _password_form(response.text) is not None:
                raise SsoRejected
            _check_status(response)
    if link is None:
        # Logged in but no token yet: launch again, and follow a confirmation link if one shows.
        response, link = await _follow(client, "GET", launch)
        if link is None:
            _check_status(response)
            confirm = _CONFIRM_LINK.search(response.text)
            if confirm is not None:
                url = _join(str(response.url), unescape(confirm.group(1)))
                if url is not None and urlsplit(url).netloc == urlsplit(moodle).netloc:
                    response, link = await _follow(client, "GET", url)
    if link is None:
        raise SsoError("sso: no token link")
    token = _decode_link(link, moodle, passport)
    register_secret(token)
    return token


async def renew_token(
    moodle_url: str,
    login: str,
    password: str,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> str:
    """Log in through the SSO once and return the Moodle mobile token."""
    register_secret(password, key="password")
    moodle = moodle_url.rstrip("/")
    try:
        async with httpx.AsyncClient(
            transport=transport,
            timeout=TIMEOUT_S,
            headers={"User-Agent": USER_AGENT},
            follow_redirects=False,
        ) as client:
            return await _flow(client, moodle, login, password)
    except httpx.HTTPError:
        pass  # raised below, outside the handler, so no URL rides along as exception context
    raise SsoError("sso: network")

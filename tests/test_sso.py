from __future__ import annotations

import base64
import hashlib
import logging
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest

from sorbonne_mcp import sso
from sorbonne_mcp.sso import SsoError, SsoRejected, renew_token

FIXTURES = Path(__file__).parent / "fixtures" / "school"
BASE = "https://moodle.example.org"
SSO_HOST = "sso.example.org"
SSO_LOGIN = f"https://{SSO_HOST}/cas/login?service=https%3A%2F%2Fmoodle.example.org%2Flogin%2F"
PASSPORT = 123456789
PASSWORD = "p4ss-w0rd-never-logged"
TOKEN = "0123456789abcdef0123456789abcdef"
LOGIN = "student01"


def _html(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def _link(token: str = TOKEN, *, passport: int = PASSPORT, sig: str | None = None) -> str:
    sig = sig or hashlib.md5(f"{BASE}{passport}".encode(), usedforsecurity=False).hexdigest()
    raw = f"{sig}:::{token}:::private".encode()
    return "moodlemobile://token=" + base64.b64encode(raw).decode()


class Site:
    """Moodle and the CAS portal behind one MockTransport."""

    def __init__(
        self,
        *,
        login_page: str | None = None,
        post_to: str | None = None,
        link: str | None = None,
        launch_body: str | None = None,
        post_status: int = 200,
        login_redirect_status: int = 302,
        sso_login: str = SSO_LOGIN,
    ) -> None:
        self.post_status = post_status  # status of the page shown after a failed login
        self.login_redirect_status = login_redirect_status  # status of the redirect after a login
        self.sso_login = sso_login
        self.login_page = login_page if login_page is not None else _html("cas_login.html")
        self.post_to = post_to  # None: a successful login via ticket
        self.link = link if link is not None else _link()
        self.launch_body = launch_body
        self.requests: list[httpx.Request] = []
        self.logged_in = False
        self.launch_hits = 0

    @property
    def posts(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.method == "POST"]

    @property
    def password_posts(self) -> list[httpx.Request]:
        return [r for r in self.posts if b"password=" in r.content]

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = request.url
        if url.host == SSO_HOST:
            return self._sso(request)
        path = url.path
        if path.endswith("/admin/tool/mobile/launch.php"):
            self.launch_hits += 1
            if "MoodleSession=s1" not in request.headers.get("cookie", ""):
                return httpx.Response(302, headers={"location": f"{BASE}/login/index.php"})
            if self.launch_body is not None:
                return httpx.Response(200, text=self.launch_body)
            return httpx.Response(303, headers={"location": self.link})
        if path == "/login/index.php":
            if url.params.get("ticket"):
                return httpx.Response(
                    302,
                    headers={
                        "location": f"{BASE}/admin/tool/mobile/launch.php",
                        "set-cookie": "MoodleSession=s1; Path=/",
                    },
                )
            if url.params.get("authCAS") == "CAS":
                return httpx.Response(302, headers={"location": self.sso_login})
            return httpx.Response(200, text="<html>Moodle login</html>")
        return httpx.Response(404)

    def _sso(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text=self.login_page)
        if self.post_to is not None:
            return httpx.Response(self.post_status, text=self.post_to)
        self.logged_in = True
        return httpx.Response(
            self.login_redirect_status,
            headers={"location": f"{BASE}/login/index.php?ticket=ST-1"},
        )

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)


@pytest.fixture(autouse=True)
def _fixed_passport(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sso.secrets, "randbelow", lambda n: PASSPORT)


async def _renew(site: Site) -> str:
    return await renew_token(BASE, LOGIN, PASSWORD, transport=site.transport)


async def test_renew_success_decodes_token():
    site = Site()
    result = await _renew(site)
    assert result == TOKEN
    assert len(site.password_posts) == 1
    assert len(site.posts) == 1
    form = parse_qs(site.posts[0].content.decode())
    assert form["user"] == [LOGIN]
    assert form["password"] == [PASSWORD]
    assert form["timezone"] == ["1"]
    assert form["lmAuth"] == ["1_LDAP"] and form["skin"] == ["bootstrap"]
    assert form["inProgress"] == ["1"] and "url" in form
    assert site.posts[0].url.host == SSO_HOST
    first = site.requests[0].url
    assert first.path == "/admin/tool/mobile/launch.php"
    assert dict(first.params) == {
        "service": "moodle_mobile_app",
        "passport": str(PASSPORT),
        "urlscheme": "moodlemobile",
    }
    assert "Firefox" in site.requests[0].headers["user-agent"]


async def test_token_link_in_a_page_body():
    site = Site(launch_body=f'<a href="x">go</a> {_link()}</p>')
    assert (await _renew(site)) == TOKEN


async def test_signature_mismatch_only_warns(caplog: pytest.LogCaptureFixture):
    site = Site(link=_link(sig="0" * 32))
    with caplog.at_level(logging.WARNING, logger="sorbonne_mcp.sso"):
        assert (await _renew(site)) == TOKEN
    assert [r.levelno for r in caplog.records] == [logging.WARNING]


@pytest.mark.parametrize("field", ["username2", "login"])
async def test_unexpected_form_fields_never_post(field: str):
    page = _html("cas_login.html").replace('name="user"', f'name="{field}"')
    site = Site(login_page=page)
    with pytest.raises(SsoError, match=r"^sso: form changed$"):
        await _renew(site)
    assert site.posts == []


async def test_extra_text_field_never_posts():
    page = _html("cas_login.html").replace(
        '<button type="submit"', '<input name="otp" type="text" /><button type="submit"'
    )
    site = Site(login_page=page)
    with pytest.raises(SsoError, match=r"^sso: form changed$"):
        await _renew(site)
    assert site.posts == []


async def test_no_password_form_is_form_changed():
    site = Site(login_page="<html><p>maintenance</p></html>")
    with pytest.raises(SsoError, match=r"^sso: form changed$"):
        await _renew(site)
    assert site.posts == []


async def test_form_action_elsewhere_never_posts():
    page = _html("cas_login.html").replace('action="#"', 'action="https://evil.example.net/x"')
    site = Site(login_page=page)
    with pytest.raises(SsoError, match=r"^sso: form changed$"):
        await _renew(site)
    assert site.posts == []


async def test_rejected_when_form_shown_again():
    site = Site(post_to=_html("cas_rejected.html"))
    with pytest.raises(SsoRejected, match=r"^sso: password rejected$") as info:
        await _renew(site)
    assert isinstance(info.value, SsoError)
    assert len(site.posts) == 1
    assert site.launch_hits == 1  # no second launch after a rejection


async def test_rejected_on_a_401_with_the_form_again():
    site = Site(post_to=_html("cas_rejected.html"), post_status=401)
    with pytest.raises(SsoRejected):
        await _renew(site)
    assert len(site.password_posts) == 1


async def test_307_after_the_post_is_followed_as_a_get():
    site = Site(login_redirect_status=307)
    assert (await _renew(site)) == TOKEN
    assert len(site.password_posts) == 1 and len(site.posts) == 1
    post = site.requests.index(site.posts[0])
    assert site.requests[post + 1].method == "GET"
    assert site.requests[post + 1].content == b""


async def test_login_form_over_http_never_posts():
    site = Site(sso_login=SSO_LOGIN.replace("https://", "http://"))
    with pytest.raises(SsoError, match=r"^sso: form changed$"):
        await _renew(site)
    assert site.posts == []


async def test_bad_token_link():
    for link in (_link(token="NOT-A-TOKEN"), _link(token=TOKEN.upper()), _link(token=TOKEN[:-1])):
        site = Site(link=link)
        with pytest.raises(SsoError, match=r"^sso: bad token link$"):
            await _renew(site)
    site = Site(link="moodlemobile://token=!!!")
    with pytest.raises(SsoError, match=r"^sso: bad token link$"):
        await _renew(site)
    garbage = "moodlemobile://token=" + base64.b64encode(b"no-separators").decode()
    with pytest.raises(SsoError, match=r"^sso: bad token link$"):
        await _renew(Site(link=garbage))


async def test_no_token_link_after_fallback():
    site = Site(launch_body="<html>You are logged in</html>")
    with pytest.raises(SsoError, match=r"^sso: no token link$"):
        await _renew(site)
    assert len(site.posts) == 1
    assert site.launch_hits == 3  # the first launch, the one after login, and the fallback


async def test_confirmation_link_is_followed():
    # After login the first launch shows a confirmation page; the confirmed link yields the token.
    site = Site()
    original = site.handler

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("launch.php") and "MoodleSession=s1" in request.headers.get(
            "cookie", ""
        ):
            if "confirmed" in request.url.query.decode():
                return httpx.Response(303, headers={"location": site.link})
            return httpx.Response(
                200,
                text='<a href="/admin/tool/mobile/launch.php?service=moodle_mobile_app'
                '&amp;confirmed=1">Open</a>',
            )
        return original(request)

    result = await renew_token(BASE, LOGIN, PASSWORD, transport=httpx.MockTransport(handler))
    assert result == TOKEN


def _hop_transport(hops: int) -> httpx.MockTransport:
    """launch.php redirects through `hops` plain redirects, then answers with the token link."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/launch.php"):
            n = 0
        else:
            n = int(request.url.path.rsplit("/", 1)[1])
        if n == hops:
            return httpx.Response(303, headers={"location": _link()})
        return httpx.Response(302, headers={"location": f"{BASE}/hop/{n + 1}"})

    return httpx.MockTransport(handler)


async def test_exactly_25_redirects_are_followed():
    result = await renew_token(BASE, LOGIN, PASSWORD, transport=_hop_transport(25))
    assert result == TOKEN
    with pytest.raises(SsoError, match=r"^sso: no token link$"):
        await renew_token(BASE, LOGIN, PASSWORD, transport=_hop_transport(26))


async def test_redirect_loop_is_no_token_link():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": str(request.url)})

    with pytest.raises(SsoError, match=r"^sso: no token link$"):
        await renew_token(BASE, LOGIN, PASSWORD, transport=httpx.MockTransport(handler))


@pytest.mark.parametrize(
    "location", ["https://[bad/", "host:abc", "https://moodle.example.org:abc/x"]
)
async def test_malformed_location_is_no_token_link(location: str):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": location})

    transport = httpx.MockTransport(handler)
    with pytest.raises(SsoError, match=r"^sso: no token link$") as info:
        await renew_token(BASE, LOGIN, PASSWORD, transport=transport)
    assert info.value.__context__ is None


async def test_http_status_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="down")

    with pytest.raises(SsoError, match=r"^sso: http 503$"):
        await renew_token(BASE, LOGIN, PASSWORD, transport=httpx.MockTransport(handler))


async def test_network_error_carries_no_url():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"cannot reach {request.url}?secret=1", request=request)

    with pytest.raises(SsoError, match=r"^sso: network$") as info:
        await renew_token(BASE, LOGIN, PASSWORD, transport=httpx.MockTransport(handler))
    assert info.value.__cause__ is None and info.value.__context__ is None


async def test_network_error_after_the_post_is_still_one_post():
    site = Site()
    original = site.handler

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/login/index.php" and request.url.params.get("ticket"):
            raise httpx.ReadTimeout("slow", request=request)
        return original(request)

    with pytest.raises(SsoError, match=r"^sso: network$"):
        await renew_token(BASE, LOGIN, PASSWORD, transport=httpx.MockTransport(handler))
    assert len(site.posts) == 1

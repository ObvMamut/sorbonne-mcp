from __future__ import annotations

import asyncio
import stat
from datetime import UTC, datetime, timedelta

import pytest

from sorbonne_mcp import auth
from sorbonne_mcp.auth import AuthError, LoginGuard, TokenKeeper
from sorbonne_mcp.config import (
    MOODLE_TOKEN,
    PASSWORD,
    MoodleSettings,
    Paths,
    read_secret,
    write_secret,
)
from sorbonne_mcp.sso import SsoError, SsoRejected
from sorbonne_mcp.zimbra import ZimbraAuthError

NOW = datetime(2026, 12, 23, 9, 0, tzinfo=UTC)
MOODLE = MoodleSettings(url="https://moodle.example.org", sso_login="12345678")
OLD, NEW = "a" * 32, "b" * 32


class Portal:
    """Stands in for `sso.renew_token`: counts the logins and answers or raises."""

    def __init__(self, answer: str | Exception = NEW) -> None:
        self.answer = answer
        self.passwords: list[str] = []

    async def __call__(self, url: str, login: str, password: str) -> str:
        self.passwords.append(password)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def _keeper(
    paths: Paths, portal: Portal, *, settings: MoodleSettings = MOODLE, now: datetime = NOW
) -> TokenKeeper:
    return TokenKeeper(paths, settings, LoginGuard(paths), login=portal, clock=lambda: now)


@pytest.fixture(autouse=True)
def _password(paths: Paths) -> None:
    write_secret(paths, PASSWORD, "pw-1")


async def test_guard_hands_out_the_password(paths: Paths) -> None:
    async with LoginGuard(paths).password() as password:
        assert password == "pw-1"


@pytest.mark.parametrize("rejection", [ZimbraAuthError(), SsoRejected()])
async def test_a_rejection_stops_every_login_until_the_password_changes(
    paths: Paths, rejection: Exception
) -> None:
    with pytest.raises(type(rejection)):
        async with LoginGuard(paths).password():
            raise rejection
    # A fresh guard stands for another server process: the pause is on disk.
    with pytest.raises(AuthError, match="sorbonne-mcp setup"):
        async with LoginGuard(paths).password():
            pytest.fail("the password was handed out again")
    write_secret(paths, PASSWORD, "pw-2")
    async with LoginGuard(paths).password() as password:
        assert password == "pw-2"


async def test_other_errors_do_not_pause(paths: Paths) -> None:
    with pytest.raises(OSError):
        async with LoginGuard(paths).password():
            raise OSError
    async with LoginGuard(paths).password():
        pass


async def test_an_unreadable_state_file_fails_closed(paths: Paths) -> None:
    paths.state.write_text("{not json")
    with pytest.raises(AuthError):
        async with LoginGuard(paths).password():
            pytest.fail("the password was handed out")
    write_secret(paths, PASSWORD, "pw-2")
    async with LoginGuard(paths).password():
        pass


async def test_logins_run_one_at_a_time_across_guards(paths: Paths) -> None:
    inside = asyncio.Event()
    leave = asyncio.Event()
    order: list[str] = []

    async def first() -> None:
        async with LoginGuard(paths).password():
            inside.set()
            await leave.wait()
            order.append("first")

    async def second() -> None:
        await inside.wait()
        async with LoginGuard(paths).password():
            order.append("second")

    tasks = [asyncio.create_task(first()), asyncio.create_task(second())]
    await inside.wait()
    await asyncio.sleep(0.2)
    assert order == []
    leave.set()
    await asyncio.gather(*tasks)
    assert order == ["first", "second"]


async def test_renew_stores_the_new_token_privately(paths: Paths) -> None:
    write_secret(paths, MOODLE_TOKEN, OLD)
    portal = Portal()
    assert await _keeper(paths, portal).renew(OLD) == NEW
    assert read_secret(paths, MOODLE_TOKEN) == NEW
    assert stat.S_IMODE((paths.root / MOODLE_TOKEN).stat().st_mode) == 0o600
    assert portal.passwords == ["pw-1"]


async def test_a_token_renewed_by_another_process_is_reused(paths: Paths) -> None:
    write_secret(paths, MOODLE_TOKEN, NEW)
    portal = Portal()
    assert await _keeper(paths, portal).renew(OLD) == NEW
    assert portal.passwords == []


async def test_a_failed_renewal_is_not_repeated_at_once(paths: Paths) -> None:
    write_secret(paths, MOODLE_TOKEN, OLD)
    portal = Portal(SsoError("sso: network"))
    with pytest.raises(SsoError):
        await _keeper(paths, portal).renew(OLD)
    with pytest.raises(AuthError, match="minutes"):
        await _keeper(paths, portal, now=NOW + timedelta(minutes=1)).renew(OLD)
    assert len(portal.passwords) == 1
    write_secret(paths, PASSWORD, "pw-2")  # a new password is tried at once
    with pytest.raises(SsoError):
        await _keeper(paths, portal, now=NOW + timedelta(minutes=1)).renew(OLD)
    with pytest.raises(SsoError):
        await _keeper(paths, portal, now=NOW + timedelta(minutes=1) + auth.RENEW_EVERY).renew(OLD)
    assert portal.passwords == ["pw-1", "pw-2", "pw-2"]


async def test_a_rejected_renewal_pauses_zimbra_too(paths: Paths) -> None:
    write_secret(paths, MOODLE_TOKEN, OLD)
    with pytest.raises(SsoRejected):
        await _keeper(paths, Portal(SsoRejected())).renew(OLD)
    with pytest.raises(AuthError):
        async with LoginGuard(paths).password():
            pytest.fail("the password was handed out")


async def test_a_missing_token_is_fetched(paths: Paths) -> None:
    assert await _keeper(paths, Portal()).token() == NEW
    assert await _keeper(paths, Portal(SsoError("unused"))).token() == NEW

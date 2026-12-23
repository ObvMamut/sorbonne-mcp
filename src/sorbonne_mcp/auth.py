"""The one door to the school password, shared by every running copy of this server.

The password opens Moodle, Zimbra and everything else at the university, and repeated failures
can lock the account. So a login holds a file lock, and one rejection stops all of them until
the password file changes. Both live on disk because each Claude session starts its own server.
"""

from __future__ import annotations

import asyncio
import fcntl
import json
import logging
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

from sorbonne_mcp.config import (
    MOODLE_TOKEN,
    PASSWORD,
    ConfigError,
    MoodleSettings,
    Paths,
    read_secret,
    secret_stamp,
    write_private,
    write_secret,
)
from sorbonne_mcp.sso import SsoRejected, renew_token
from sorbonne_mcp.zimbra import ZimbraAuthError

log = logging.getLogger(__name__)

RENEW_EVERY = timedelta(minutes=10)
_LOCK_POLL_S = 0.05


class AuthError(Exception):
    """A login that was not attempted. The text is fixed and safe to show."""


class LoginGuard:
    def __init__(self, paths: Paths) -> None:
        self._paths = paths

    def _load(self) -> dict[str, Any] | None:
        """The stored state; None when it exists but cannot be read."""
        try:
            state = json.loads(self._paths.state.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError):
            return None
        return state if isinstance(state, dict) else None

    def _save(self, **changes: str) -> None:
        state = {**(self._load() or {}), **changes}
        write_private(self._paths, self._paths.state.name, json.dumps(state))

    def last_renewal(self) -> tuple[datetime, str] | None:
        """When a renewal was last tried, and the stamp of the password it used."""
        state = self._load() or {}
        try:
            return datetime.fromisoformat(state["renewal_at"]), str(state["renewal_stamp"])
        except (KeyError, TypeError, ValueError):
            return None

    def record_renewal(self, now: datetime) -> None:
        self._save(renewal_at=now.isoformat(), renewal_stamp=secret_stamp(self._paths, PASSWORD))

    @asynccontextmanager
    async def locked(self) -> AsyncIterator[None]:
        """Hold the lock every login takes, in this process and in the others."""
        self._paths.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(self._paths.lock, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
        try:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    await asyncio.sleep(_LOCK_POLL_S)
            yield
        finally:
            os.close(fd)  # also releases the lock

    @asynccontextmanager
    async def password(self) -> AsyncIterator[str]:
        """The password, for the length of one use of it. A rejection raised inside pauses it."""
        async with self.locked():
            with self._password() as password:
                yield password

    def _password(self) -> _Use:
        # The stamp is taken before the read, so it can only be older than the password used: a
        # rejection is never recorded against a newer password.
        stamp = secret_stamp(self._paths, PASSWORD)
        state = self._load()
        if state is None:  # unreadable: assume the worst, once
            self._save(rejected=stamp)
        if state is None or state.get("rejected") == stamp:
            raise AuthError(
                "the school login rejected the stored password, so logins are stopped to protect "
                "the account; run `sorbonne-mcp setup` with the current password"
            )
        return _Use(read_secret(self._paths, PASSWORD), lambda: self._save(rejected=stamp))


class _Use:
    """One use of the password: `rejected` runs when a login inside it is refused."""

    def __init__(self, password: str, rejected: Callable[[], None]) -> None:
        self._password = password
        self._rejected = rejected

    def __enter__(self) -> str:
        return self._password

    def __exit__(self, kind: object, exc: BaseException | None, trace: object) -> None:
        if isinstance(exc, ZimbraAuthError | SsoRejected):
            self._rejected()
            log.warning("school password rejected; logins are stopped")


class TokenKeeper:
    """The Moodle token: read from disk, renewed through the school login when Moodle refuses it."""

    def __init__(
        self,
        paths: Paths,
        settings: MoodleSettings,
        guard: LoginGuard,
        *,
        login: Callable[[str, str, str], Awaitable[str]] = renew_token,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._paths = paths
        self._settings = settings
        self._guard = guard
        self._login = login
        self._clock = clock

    def _stored(self) -> str | None:
        try:
            return read_secret(self._paths, MOODLE_TOKEN)
        except ConfigError:
            return None

    async def token(self) -> str:
        return self._stored() or await self.renew(None)

    async def renew(self, refused: str | None) -> str:
        """A token other than `refused`: the stored one if another process got there first."""
        async with self._guard.password() as password:
            stored = self._stored()
            if stored is not None and stored != refused:
                return stored
            now = self._clock()
            last = self._guard.last_renewal()
            if last and last[1] == secret_stamp(self._paths, PASSWORD):
                if now - last[0] < RENEW_EVERY:
                    raise AuthError(
                        "Moodle's token was refused and renewing it was tried less than "
                        "10 minutes ago; try again later"
                    )
            self._guard.record_renewal(now)  # before the network call: a crash counts
            token = await self._login(self._settings.url, self._settings.sso_login, password)
            write_secret(self._paths, MOODLE_TOKEN, token)
            return token

"""The server over HTTP, for a machine that is always on (a NAS).

One access token opens it. It is meant for a private network (Tailscale) and never for the open
internet: it speaks plain HTTP and leaves encryption to that network.
"""

from __future__ import annotations

import hmac
import secrets
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import quote, urlsplit

from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from sorbonne_mcp._text import one_line
from sorbonne_mcp.config import ConfigError, Paths, read_secret, write_secret
from sorbonne_mcp.files import save_new
from sorbonne_mcp.server import App, build_server

ACCESS_TOKEN = "access_token"
LINK_LIFETIME = timedelta(minutes=10)


def access_token(paths: Paths) -> str:
    """The token clients must send, made on first use."""
    try:
        return read_secret(paths, ACCESS_TOKEN)
    except ConfigError:
        write_secret(paths, ACCESS_TOKEN, secrets.token_urlsafe(32))
        return read_secret(paths, ACCESS_TOKEN)


@dataclass
class LinkedFiles:
    """Downloads handed over as links: unguessable, good for one use and for ten minutes."""

    folder: Path
    url: str
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    _links: dict[str, tuple[Path, str, datetime]] = field(default_factory=dict, init=False)

    def __post_init__(self) -> None:
        self.folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        for left_over in self.folder.iterdir():  # links do not survive a restart
            left_over.unlink()

    def deliver(self, name: str, content: bytes) -> str:
        self._drop_expired()
        path = save_new(self.folder, name, content)
        link = secrets.token_urlsafe(24)
        self._links[link] = (path, name, self.clock() + LINK_LIFETIME)
        return (
            f"Ready for one download within 10 minutes ({len(content)} bytes): "
            f"{self.url.rstrip('/')}/files/{link} (save it as {one_line(path.name)!r})"
        )

    def take(self, link: str) -> tuple[str, bytes] | None:
        self._drop_expired()
        found = self._links.pop(link, None)
        if found is None:
            return None
        path, name, _ = found
        try:
            return name, path.read_bytes()
        except OSError:
            return None
        finally:
            path.unlink(missing_ok=True)

    def _drop_expired(self) -> None:
        now = self.clock()
        for link in [link for link, (_, _, until) in self._links.items() if until <= now]:
            self._links.pop(link)[0].unlink(missing_ok=True)


class _AccessGate:
    """Refuse everything without the access token, except a file link and the health check."""

    def __init__(self, app: ASGIApp, token: str) -> None:
        self._app = app
        self._expected = f"Bearer {token}".encode()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            path = scope["path"]
            given = dict(scope["headers"]).get(b"authorization", b"")
            is_open = path == "/health" or path.startswith("/files/")
            if not is_open and not hmac.compare_digest(given, self._expected):
                refusal = PlainTextResponse("access token required", status_code=401)
                await refusal(scope, receive, send)
                return
        await self._app(scope, receive, send)


def http_app(app: App, files: LinkedFiles, url: str) -> Starlette:
    server = build_server(
        app,
        # One user and no server-to-client messages: no session state to keep or lose.
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(
            allowed_hosts=[urlsplit(url).netloc, "127.0.0.1:*", "localhost:*"],
            allowed_origins=[url],
        ),
    )

    async def health(request: Request) -> Response:
        return PlainTextResponse("ok")

    async def file(request: Request) -> Response:
        found = files.take(request.path_params["link"])
        if found is None:
            return PlainTextResponse("this link has expired or was already used", status_code=404)
        name, content = found
        return Response(
            content,
            media_type="application/octet-stream",
            headers={
                "content-disposition": f"attachment; filename*=UTF-8''{quote(one_line(name))}",
                "x-content-type-options": "nosniff",
            },
        )

    starlette = server.streamable_http_app()
    starlette.add_route("/health", health, methods=["GET"])
    starlette.add_route("/files/{link}", file, methods=["GET"])
    starlette.add_middleware(_AccessGate, token=access_token(app.paths))
    return starlette

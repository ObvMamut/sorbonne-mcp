"""The server over HTTP, for a machine that is always on (a NAS).

One access token opens it. It speaks plain HTTP and leaves encryption to what is in front of it.
The full server is meant for a private network (Tailscale) and never for the open internet. The
read-only one has its own token and none of the tools that change anything, so it can be put
behind a public HTTPS address.
"""

from __future__ import annotations

import hmac
import secrets
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import quote, urlsplit

from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from sorbonne_mcp._text import one_line
from sorbonne_mcp.config import ConfigError, Paths, read_secret, write_secret
from sorbonne_mcp.files import MAX_UPLOAD_BYTES, save_new
from sorbonne_mcp.server import App, build_server

ACCESS_TOKEN = "access_token"
READ_ONLY_TOKEN = "read_only_token"
LINK_LIFETIME = timedelta(minutes=10)


def access_token(paths: Paths, *, read_only: bool = False) -> str:
    """The token clients of the full or the read-only server must send, made on first use."""
    name = READ_ONLY_TOKEN if read_only else ACCESS_TOKEN
    try:
        return read_secret(paths, name)
    except ConfigError:
        write_secret(paths, name, secrets.token_urlsafe(32))
        return read_secret(paths, name)


@dataclass
class LinkedFiles:
    """Files handed over as links: unguessable, good for one use and for ten minutes.

    An uploaded file stays readable until it expires, so that a failed send can be tried again.
    """

    folder: Path
    url: str
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    _links: dict[str, tuple[Path, str, datetime]] = field(default_factory=dict, init=False)
    _awaited: dict[str, tuple[str, datetime]] = field(default_factory=dict, init=False)
    _uploads: dict[str, tuple[Path, str, datetime]] = field(default_factory=dict, init=False)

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

    def upload_link(self, name: str) -> str:
        self._drop_expired()
        link = secrets.token_urlsafe(24)
        self._awaited[link] = (name, self.clock() + LINK_LIFETIME)
        return (
            f"Within 10 minutes, send the file with: curl -T <path> "
            f"{self.url.rstrip('/')}/files/{link} "
            f"and then give {link} in the tool's list of files or attachments."
        )

    def awaits(self, link: str) -> bool:
        self._drop_expired()
        return link in self._awaited

    def receive(self, link: str, content: bytes) -> bool:
        self._drop_expired()
        awaited = self._awaited.pop(link, None)
        if awaited is None:
            return False
        path = save_new(self.folder, awaited[0], content)
        self._uploads[link] = (path, awaited[0], self.clock() + LINK_LIFETIME)
        return True

    def read(self, reference: str) -> tuple[str, bytes]:
        self._drop_expired()
        if reference in self._awaited:
            raise ToolError("that file has not been uploaded yet")
        if reference not in self._uploads:
            raise ToolError("no such file, or it expired; file_upload_link makes a new link")
        path, name, _ = self._uploads[reference]
        return name, path.read_bytes()

    def _drop_expired(self) -> None:
        now = self.clock()
        for links in (self._links, self._uploads):
            for link in [link for link, (_, _, until) in links.items() if until <= now]:
                links.pop(link)[0].unlink(missing_ok=True)
        for link in [link for link, (_, until) in self._awaited.items() if until <= now]:
            del self._awaited[link]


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


def http_app(app: App, files: LinkedFiles, url: str, *, read_only: bool = False) -> Starlette:
    server = build_server(
        app,
        read_only=read_only,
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

    async def file_upload_link(name: str) -> str:
        """Get a one-time link to send a file from the user's machine to this server, before
        attaching or submitting it. `name` is the file name that the recipient will see."""
        return files.upload_link(name)

    if not read_only:
        server.tool(annotations=ToolAnnotations(destructiveHint=False))(file_upload_link)

    async def upload(request: Request) -> Response:
        link = request.path_params["link"]
        gone = PlainTextResponse("this link has expired or was already used", status_code=404)
        if not files.awaits(link):  # before reading anything a stranger may send
            return gone
        content = bytearray()
        async for chunk in request.stream():
            content += chunk
            if len(content) > MAX_UPLOAD_BYTES:
                return PlainTextResponse("the file is too large", status_code=413)
        if not files.receive(link, bytes(content)):
            return gone
        return PlainTextResponse("received\n", status_code=201)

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
    if not read_only:
        starlette.add_route("/files/{link}", upload, methods=["PUT"])
    starlette.add_middleware(_AccessGate, token=access_token(app.paths, read_only=read_only))
    return starlette

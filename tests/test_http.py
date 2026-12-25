from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from mcp.server.fastmcp.exceptions import ToolError

from sorbonne_mcp.config import Config, MoodleSettings, Paths, ZimbraSettings, write_secret
from sorbonne_mcp.http import LinkedFiles, access_token, http_app
from sorbonne_mcp.server import App

URL = "http://nas.example:8790"
CONFIG = Config(
    MoodleSettings("https://moodle.example.org", "1"),
    ZimbraSettings("mail.example.org", "me@school.example"),
)
INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "t", "version": "1"},
    },
}
ACCEPT = {"accept": "application/json, text/event-stream"}


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 23, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def files(tmp_path: Path) -> LinkedFiles:
    return LinkedFiles(tmp_path / "links", URL, clock=Clock())


@asynccontextmanager
async def _client(
    paths: Paths, files: LinkedFiles, *, base: str = URL, public: bool = False
) -> AsyncIterator[httpx.AsyncClient]:
    school = App(CONFIG, paths, httpx.AsyncClient(), files)
    app = http_app(school, files, URL, public=public)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=base) as client:
            yield client


def test_the_access_token_is_long_private_and_stable(paths: Paths) -> None:
    token = access_token(paths)
    assert len(token) >= 40 and access_token(paths) == token
    assert (paths.root / "access_token").stat().st_mode & 0o777 == 0o600


async def test_only_the_access_token_opens_the_server(paths: Paths, files: LinkedFiles) -> None:
    token = access_token(paths)
    async with _client(paths, files) as client:
        for header in ({}, {"authorization": "Bearer wrong"}, {"authorization": token}):
            answer = await client.post("/mcp", json=INIT, headers={**ACCEPT, **header})
            assert answer.status_code == 401, header
        answer = await client.post(
            "/mcp", json=INIT, headers={**ACCEPT, "authorization": f"Bearer {token}"}
        )
        assert answer.status_code == 200 and "sorbonne" in answer.text
        assert (await client.get("/anything")).status_code == 401


async def test_the_public_server_has_its_own_token_and_every_tool(
    paths: Paths, files: LinkedFiles
) -> None:
    full, public = access_token(paths), access_token(paths, public=True)
    assert full != public and access_token(paths, public=True) == public
    assert (paths.root / "public_token").stat().st_mode & 0o777 == 0o600

    async def ask(
        client: httpx.AsyncClient, token: str, method: str, **params: object
    ) -> httpx.Response:
        body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        headers = {**ACCEPT, "authorization": f"Bearer {token}"}
        return await client.post("/mcp", json=body, headers=headers)

    async with _client(paths, files) as client:
        assert (await ask(client, public, "tools/list")).status_code == 401
        everything = (await ask(client, full, "tools/list")).json()["result"]["tools"]
        assert len(everything) == 41
    async with _client(paths, files, public=True) as client:
        assert (await ask(client, full, "tools/list")).status_code == 401
        assert (await ask(client, public, "tools/list")).json()["result"]["tools"] == everything
        answer = await ask(
            client, public, "tools/call", name="file_upload_link", arguments={"name": "a.pdf"}
        )
        link = answer.json()["result"]["content"][0]["text"].split("/files/")[1].split()[0]
        assert (await client.put(f"/files/{link}", content=b"x")).status_code == 201
    assert files.read(link) == ("a.pdf", b"x")


async def test_a_token_given_out_for_reading_does_not_open_the_public_server(
    paths: Paths, files: LinkedFiles
) -> None:
    write_secret(paths, "read_only_token", "given-out-when-the-server-could-only-read")
    headers = {**ACCEPT, "authorization": "Bearer given-out-when-the-server-could-only-read"}
    async with _client(paths, files, public=True) as client:
        assert (await client.post("/mcp", json=INIT, headers=headers)).status_code == 401


async def test_another_host_name_is_refused(paths: Paths, files: LinkedFiles) -> None:
    headers = {**ACCEPT, "authorization": f"Bearer {access_token(paths)}"}
    async with _client(paths, files, base="http://evil.example:8790") as client:
        assert (await client.post("/mcp", json=INIT, headers=headers)).status_code == 421


async def test_health_says_nothing_else(paths: Paths, files: LinkedFiles) -> None:
    async with _client(paths, files) as client:
        answer = await client.get("/health")
        assert (answer.status_code, answer.text) == (200, "ok")


async def test_a_file_link_works_once_without_the_access_token(
    paths: Paths, files: LinkedFiles
) -> None:
    text = files.deliver("cours é.pdf", b"%PDF")
    link = next(word for word in text.split() if word.startswith(URL)).strip("'")
    async with _client(paths, files) as client:
        answer = await client.get(link)
        assert answer.content == b"%PDF"
        assert answer.headers["content-disposition"].startswith("attachment")
        assert (await client.get(link)).status_code == 404
        assert (await client.get("/files/guess")).status_code == 404
    assert os.listdir(files.folder) == []


async def test_an_unused_link_expires_and_its_file_goes(paths: Paths, files: LinkedFiles) -> None:
    text = files.deliver("a.pdf", b"1")
    link = next(word for word in text.split() if word.startswith(URL)).strip("'")
    assert isinstance(files.clock, Clock)
    files.clock.now += timedelta(minutes=11)
    async with _client(paths, files) as client:
        assert (await client.get(link)).status_code == 404
    assert os.listdir(files.folder) == []


async def test_an_upload_link_takes_one_file(paths: Paths, files: LinkedFiles) -> None:
    text = files.upload_link("dm é.pdf")
    link = next(word for word in text.split() if word.startswith(URL)).strip("'")
    reference = link.rpartition("/")[2]
    with pytest.raises(ToolError, match="not been uploaded"):
        files.read(reference)
    async with _client(paths, files) as client:
        assert (await client.get(link)).status_code == 404  # not a download
        assert (await client.put(link, content=b"%PDF")).status_code == 201
        assert (await client.put(link, content=b"other")).status_code == 404
        assert (await client.put(f"{URL}/files/guess", content=b"x")).status_code == 404
        assert (await client.get(link)).status_code == 404
    assert files.read(reference) == ("dm é.pdf", b"%PDF")
    assert files.read(reference) == ("dm é.pdf", b"%PDF")  # a failed send can be tried again
    assert isinstance(files.clock, Clock)
    files.clock.now += timedelta(minutes=11)
    with pytest.raises(ToolError, match="expired"):
        files.read(reference)
    assert os.listdir(files.folder) == []


async def test_an_oversized_upload_is_refused(
    paths: Paths, files: LinkedFiles, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("sorbonne_mcp.http.MAX_UPLOAD_BYTES", 3)
    text = files.upload_link("a.pdf")
    link = next(word for word in text.split() if word.startswith(URL)).strip("'")
    async with _client(paths, files) as client:
        assert (await client.put(link, content=b"%PDF")).status_code == 413
    assert os.listdir(files.folder) == []


def test_files_left_by_a_crash_are_cleared_at_start(tmp_path: Path) -> None:
    LinkedFiles(tmp_path / "links", URL).deliver("a.pdf", b"1")
    LinkedFiles(tmp_path / "links", URL)
    assert os.listdir(tmp_path / "links") == []

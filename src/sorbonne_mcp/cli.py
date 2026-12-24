"""The command line: `setup`, `probe`, `token`, and `serve` (the default)."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import logging
import sys
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import replace
from typing import Protocol

import httpx

from sorbonne_mcp.auth import AuthError, LoginGuard
from sorbonne_mcp.config import (
    MOODLE_TOKEN,
    PASSWORD,
    Config,
    ConfigError,
    MoodleSettings,
    Paths,
    ZimbraSettings,
    default_paths,
    load_config,
    save_config,
    write_secret,
)
from sorbonne_mcp.files import LocalFiles
from sorbonne_mcp.http import LinkedFiles, access_token, http_app
from sorbonne_mcp.logs import setup_logging
from sorbonne_mcp.moodle import MoodleError
from sorbonne_mcp.server import App, build_server
from sorbonne_mcp.soap import ZimbraAuthError, ZimbraError
from sorbonne_mcp.sso import SsoError, SsoRejected, renew_token

# The Moodle functions the tools need beyond the ordinary reads; `probe` tells which ones this
# site grants.
WANTED = (
    "mod_assign_save_submission",
    "mod_assign_submit_for_grading",
    "mod_forum_add_discussion",
    "mod_forum_add_discussion_post",
    "mod_forum_update_discussion_post",
    "mod_forum_delete_post",
    "core_message_send_messages_to_conversation",
    "core_message_send_instant_messages",
    "core_message_message_search_users",
    "core_message_get_conversations",
    "core_message_get_conversation_messages",
    "core_calendar_get_calendar_events",
    "core_calendar_create_calendar_events",
    "core_calendar_delete_calendar_events",
    "core_completion_update_activity_completion_status_manually",
)


class Terminal(Protocol):
    def ask(self, prompt: str) -> str: ...
    def ask_password(self, prompt: str) -> str: ...
    def say(self, text: str) -> None: ...


class _Console:
    def ask(self, prompt: str) -> str:
        return input(prompt)

    def ask_password(self, prompt: str) -> str:
        return getpass.getpass(prompt)

    def say(self, text: str) -> None:
        print(text)


class _Unattended:
    """Answers given as flags, in the order `setup` asks, and the password from stdin."""

    def __init__(self, answers: Sequence[str | None]) -> None:
        self._answers = list(answers)

    def ask(self, prompt: str) -> str:
        return self._answers.pop(0) or ""

    def ask_password(self, prompt: str) -> str:
        return sys.stdin.readline().rstrip("\r\n")

    def say(self, text: str) -> None:
        print(text)


def _local_files(config: Config, paths: Paths) -> LocalFiles:
    return LocalFiles(config.download_dir, private=paths.root)


async def setup(
    paths: Paths,
    terminal: Terminal,
    *,
    login: Callable[[str, str, str], Awaitable[str]] | None = None,
) -> int:
    """Ask for the addresses and the password, and store them only once Moodle accepted them."""
    try:
        old: Config | None = load_config(paths)
    except ConfigError:
        old = None

    def ask(label: str, current: str | None) -> str:
        shown = f" [{current}]" if current else ""
        return terminal.ask(f"{label}{shown}: ").strip() or current or ""

    moodle = MoodleSettings(
        url=ask("Moodle address (https://...)", old.moodle.url if old else None).rstrip("/"),
        sso_login=ask(
            "University login (the number you sign in with)", old.moodle.sso_login if old else None
        ),
    )
    zimbra = ZimbraSettings(
        host=ask("Zimbra host (for example mail.example.org)", old.zimbra.host if old else None),
        user=ask("Your full university e-mail address", old.zimbra.user if old else None),
    )
    config = replace(old, moodle=moodle, zimbra=zimbra) if old else Config(moodle, zimbra)
    try:
        save_config(paths, config)
        load_config(paths)
    except ConfigError as exc:
        terminal.say(f"Not saved: {exc}")
        return 1
    password = terminal.ask_password("University password (not shown): ")
    if not password:
        terminal.say("No password given; nothing was changed.")
        return 1
    guard = LoginGuard(paths)
    try:
        async with guard.locked():
            token = await (login or renew_token)(
                config.moodle.url, config.moodle.sso_login, password
            )
    except SsoRejected:
        terminal.say(
            "The university login refused this login and password; the password was not stored. "
            "Check both before trying again: repeated failures can lock the account."
        )
        return 1
    except SsoError as exc:
        terminal.say(f"The Moodle login did not work ({exc}); the password was not stored.")
        return 1
    write_secret(paths, PASSWORD, password)
    write_secret(paths, MOODLE_TOKEN, token)
    terminal.say("Moodle: signed in.")
    try:
        async with httpx.AsyncClient() as http:
            await App(config, paths, http, _local_files(config, paths)).zimbra.folders()
    except ZimbraAuthError:
        terminal.say(
            "Zimbra refused the login. Moodle accepted the same password, so check the e-mail "
            "address and run setup again."
        )
        return 1
    except ZimbraError as exc:
        terminal.say(f"Zimbra could not be checked ({exc}). Check the host and run setup again.")
        return 1
    terminal.say(f"Zimbra: signed in. Everything is stored in {paths.root}.")
    return 0


async def probe(app: App) -> list[str]:
    """What this account allows, as lines without personal data. Reads only."""
    lines: list[str] = []
    try:
        granted = await app.moodle.functions()
        lines.append(f"OK Moodle ({len(granted)} functions)")
        lines += [f"{'OK' if name in granted else 'MISSING'} {name}" for name in WANTED]
        upload = await app.moodle.may_upload()
        lines.append(f"{'OK' if upload else 'MISSING'} Moodle file upload")
    except httpx.HTTPError as exc:
        lines.append(f"FAIL Moodle: {type(exc).__name__}")
    except (AuthError, ConfigError, MoodleError, SsoError) as exc:
        lines.append(f"FAIL Moodle: {exc}")
    try:
        lines.append(f"OK Zimbra ({len(await app.zimbra.folders())} folders)")
    except (AuthError, ConfigError, ZimbraError) as exc:
        lines.append(f"FAIL Zimbra: {exc}")
    return lines


async def _serve_stdio(config: Config, paths: Paths) -> None:
    async with httpx.AsyncClient() as http:
        app = App(config, paths, http, _local_files(config, paths))
        await build_server(app).run_stdio_async()


async def _serve_http(
    config: Config, paths: Paths, host: str, port: int, url: str, read_only: bool
) -> None:
    import uvicorn

    async with httpx.AsyncClient() as http:
        # Each server clears its own folder when it starts, so two of them cannot share one.
        files = LinkedFiles(paths.root / ("links-read-only" if read_only else "links"), url)
        starlette = http_app(App(config, paths, http, files), files, url, read_only=read_only)
        # No access log: a file link is a secret and sits in the path.
        settings = uvicorn.Config(
            starlette, host=host, port=port, access_log=False, log_config=None
        )
        await uvicorn.Server(settings).serve()


async def _probe(config: Config, paths: Paths) -> int:
    async with httpx.AsyncClient() as http:
        lines = await probe(App(config, paths, http, _local_files(config, paths)))
    print("\n".join(lines))
    return 1 if any(line.startswith("FAIL") for line in lines) else 0


def _fail(text: str) -> int:
    print(text, file=sys.stderr)  # stdout carries the protocol
    return 1


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sorbonne-mcp", description=__doc__)
    commands = parser.add_subparsers(dest="command")
    store = commands.add_parser("setup", help="store the addresses and password, and check them")
    store.add_argument("--password-stdin", action="store_true", help="ask nothing: use the flags")
    for flag in ("--moodle-url", "--login", "--zimbra-host", "--zimbra-user"):
        store.add_argument(flag)
    commands.add_parser("probe", help="report what this account allows (reads only)")
    token = commands.add_parser("token", help="print the access token that HTTP clients must send")
    token.add_argument("--read-only", action="store_true", help="the read-only server's token")
    serve = commands.add_parser("serve", help="run the server (over stdio unless --http)")
    serve.add_argument("--http", action="store_true")
    serve.add_argument(
        "--read-only", action="store_true", help="with --http: offer nothing that changes anything"
    )
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8790)
    serve.add_argument("--url", help="the address clients use, e.g. http://nas:8790")
    args = parser.parse_args(argv)
    if args.command == "serve" and args.read_only and not args.http:
        parser.error("--read-only needs --http")
    setup_logging([], level=logging.WARNING)
    paths = default_paths()
    if args.command == "setup":
        if args.password_stdin:
            answers = (args.moodle_url, args.login, args.zimbra_host, args.zimbra_user)
            return asyncio.run(setup(paths, _Unattended(answers)))
        if not sys.stdin.isatty():
            return _fail("setup asks for a password: run it in a terminal of your own")
        try:
            return asyncio.run(setup(paths, _Console()))
        except (KeyboardInterrupt, EOFError):
            return _fail("\nstopped")
    if args.command == "token":
        print(access_token(paths, read_only=args.read_only))
        return 0
    try:
        config = load_config(paths)
    except ConfigError as exc:
        return _fail(f"sorbonne-mcp: {exc}")
    if args.command == "probe":
        return asyncio.run(_probe(config, paths))
    if args.command == "serve" and args.http:
        url = (args.url or f"http://{args.host}:{args.port}").rstrip("/")
        asyncio.run(_serve_http(config, paths, args.host, args.port, url, args.read_only))
    else:
        asyncio.run(_serve_stdio(config, paths))
    return 0

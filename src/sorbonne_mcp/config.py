"""Settings and secrets, all in one private directory (`~/.config/sorbonne-mcp` by default).

`config.toml` holds nothing secret. The password and the Moodle token are files of their own at
mode 600, read when they are needed and registered with the log scrubber.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from sorbonne_mcp.logs import register_secret

PASSWORD = "password"
MOODLE_TOKEN = "moodle_token"
_RUN_SETUP = "run `sorbonne-mcp setup` in a terminal"
_HOST = re.compile(r"[a-z0-9]([a-z0-9.-]*[a-z0-9])?", re.ASCII | re.IGNORECASE)


class ConfigError(Exception):
    """The configuration is missing or unusable. The text never carries a secret."""


@dataclass(frozen=True)
class MoodleSettings:
    url: str
    sso_login: str


@dataclass(frozen=True)
class ZimbraSettings:
    host: str
    user: str


@dataclass(frozen=True)
class Config:
    moodle: MoodleSettings
    zimbra: ZimbraSettings
    timezone: str = "Europe/Paris"
    download_dir: Path = field(default_factory=lambda: Path.home() / "Downloads" / "sorbonne")


@dataclass(frozen=True)
class Paths:
    root: Path

    @property
    def config(self) -> Path:
        return self.root / "config.toml"

    @property
    def state(self) -> Path:
        return self.root / "state.json"

    @property
    def lock(self) -> Path:
        return self.root / "login.lock"


def default_paths() -> Paths:
    if chosen := os.environ.get("SORBONNE_MCP_DIR"):
        return Paths(Path(chosen).expanduser())
    base = os.environ.get("XDG_CONFIG_HOME") or "~/.config"
    return Paths(Path(base).expanduser() / "sorbonne-mcp")


def _text(table: dict[str, Any], section: str, key: str) -> str:
    part = table.get(section)
    value = part.get(key) if isinstance(part, dict) else None
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"config.toml: [{section}] {key} is missing")
    return value.strip()


def check_config(config: Config) -> None:
    """Refuse a setting that could send the password somewhere unintended."""
    url = urlsplit(config.moodle.url)
    if url.scheme != "https" or not url.netloc or "@" in url.netloc or url.query or url.fragment:
        raise ConfigError("the Moodle address must look like https://moodle.example.org")
    if not _HOST.fullmatch(config.zimbra.host):
        raise ConfigError("the Zimbra host must be a host name, like mail.example.org")
    try:
        ZoneInfo(config.timezone)
    except (KeyError, ValueError, OSError):
        raise ConfigError("config.toml: unknown timezone") from None


def load_config(paths: Paths) -> Config:
    try:
        table = tomllib.loads(paths.config.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError(f"not set up yet: {_RUN_SETUP}") from None
    except (OSError, ValueError):
        raise ConfigError("config.toml cannot be read") from None
    timezone = table.get("timezone", "Europe/Paris")
    download_dir = table.get("download_dir")
    if not isinstance(timezone, str) or not isinstance(download_dir, str | None):
        raise ConfigError("config.toml: timezone and download_dir must be text")
    config = Config(
        moodle=MoodleSettings(
            url=_text(table, "moodle", "url").rstrip("/"),
            sso_login=_text(table, "moodle", "sso_login"),
        ),
        zimbra=ZimbraSettings(
            host=_text(table, "zimbra", "host"), user=_text(table, "zimbra", "user")
        ),
        timezone=timezone,
        **({"download_dir": Path(download_dir).expanduser()} if download_dir else {}),
    )
    check_config(config)
    return config


def save_config(paths: Paths, config: Config) -> None:
    check_config(config)
    # A JSON string without non-ASCII escapes is also a valid TOML basic string.
    lines = [
        f"timezone = {json.dumps(config.timezone)}",
        f"download_dir = {json.dumps(str(config.download_dir))}",
        "",
        "[moodle]",
        f"url = {json.dumps(config.moodle.url)}",
        f"sso_login = {json.dumps(config.moodle.sso_login)}",
        "",
        "[zimbra]",
        f"host = {json.dumps(config.zimbra.host)}",
        f"user = {json.dumps(config.zimbra.user)}",
    ]
    write_private(paths, paths.config.name, "\n".join(lines) + "\n")


def write_private(paths: Paths, name: str, text: str) -> None:
    """Replace one file of the private directory atomically (directory 700, file 600)."""
    paths.root.mkdir(parents=True, exist_ok=True, mode=0o700)
    paths.root.chmod(0o700)
    fd, tmp = tempfile.mkstemp(dir=paths.root, prefix=f".{name}.")  # created at mode 600
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(tmp, paths.root / name)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def write_secret(paths: Paths, name: str, value: str) -> None:
    register_secret(value, key=name)
    write_private(paths, name, value)


def read_secret(paths: Paths, name: str) -> str:
    try:
        value = (paths.root / name).read_text(encoding="utf-8").rstrip("\r\n")
    except (OSError, UnicodeError):
        value = ""
    if not value:
        raise ConfigError(f"the stored {name} is missing: {_RUN_SETUP}")
    register_secret(value, key=name)
    return value


def secret_stamp(paths: Paths, name: str) -> str:
    """Changes whenever the secret is written; used to notice a new password."""
    try:
        info = (paths.root / name).stat()
    except OSError:
        return "none"
    return f"{info.st_mtime_ns}:{info.st_ino}"

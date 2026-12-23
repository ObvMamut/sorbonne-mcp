from __future__ import annotations

import stat
from pathlib import Path

import pytest

from sorbonne_mcp import logs
from sorbonne_mcp.config import (
    PASSWORD,
    Config,
    ConfigError,
    MoodleSettings,
    Paths,
    ZimbraSettings,
    default_paths,
    load_config,
    read_secret,
    save_config,
    secret_stamp,
    write_secret,
)

CONFIG = Config(
    moodle=MoodleSettings(url="https://moodle.example.org", sso_login="12345678"),
    zimbra=ZimbraSettings(host="mail.example.org", user="you@school.example"),
)


def test_saved_config_loads_back(paths: Paths) -> None:
    save_config(paths, CONFIG)
    assert load_config(paths) == CONFIG
    assert stat.S_IMODE(paths.root.stat().st_mode) == 0o700


def test_missing_config_says_to_run_setup(paths: Paths) -> None:
    with pytest.raises(ConfigError, match="sorbonne-mcp setup"):
        load_config(paths)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("https://moodle", "http://moodle"),
        ('"mail.example.org"', '"mail.example.org/x"'),
        ('"Europe/Paris"', '"Mars/Base"'),
        ("url =", "urll ="),
        ("[moodle]", "[moodle"),
    ],
)
def test_bad_config_is_refused(paths: Paths, old: str, new: str) -> None:
    save_config(paths, CONFIG)
    text = paths.config.read_text()
    assert old in text
    paths.config.write_text(text.replace(old, new))
    with pytest.raises(ConfigError):
        load_config(paths)


def test_secret_is_private_scrubbed_and_leaves_no_temp_file(paths: Paths) -> None:
    write_secret(paths, PASSWORD, "first-pw")
    write_secret(paths, PASSWORD, "second-pw")
    assert read_secret(paths, PASSWORD) == "second-pw"
    assert stat.S_IMODE((paths.root / PASSWORD).stat().st_mode) == 0o600
    assert stat.S_IMODE(paths.root.stat().st_mode) == 0o700
    assert [p.name for p in paths.root.iterdir()] == [PASSWORD]
    assert "second-pw" in logs.registered_secrets()


def test_missing_secret_says_to_run_setup(paths: Paths) -> None:
    with pytest.raises(ConfigError, match="sorbonne-mcp setup"):
        read_secret(paths, PASSWORD)


def test_stamp_changes_with_the_secret(paths: Paths) -> None:
    before = secret_stamp(paths, PASSWORD)
    write_secret(paths, PASSWORD, "pw")
    assert secret_stamp(paths, PASSWORD) != before


def test_default_paths(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("SORBONNE_MCP_DIR", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    assert default_paths().root == tmp_path / "sorbonne-mcp"
    monkeypatch.setenv("SORBONNE_MCP_DIR", str(tmp_path / "x"))
    assert default_paths().root == tmp_path / "x"

from __future__ import annotations

import stat
from pathlib import Path

import pytest

from sorbonne_mcp.files import save_new


def test_an_existing_file_is_never_overwritten(tmp_path: Path) -> None:
    folder = tmp_path / "new" / "dir"
    first = save_new(folder, "notes.pdf", b"1")
    second = save_new(folder, "notes.pdf", b"23")
    assert first.name == "notes.pdf" and first.read_bytes() == b"1"
    assert second.name == "notes (2).pdf" and second.read_bytes() == b"23"
    assert stat.S_IMODE(first.stat().st_mode) == 0o600


@pytest.mark.parametrize(
    ("given", "saved"),
    [
        ("../../etc/passwd", "passwd"),
        ("a\\b.pdf", "b.pdf"),
        (".bashrc", "bashrc"),
        ("", "file"),
        ("..", "file"),
        ("a\x00\u202eb\n.pdf", "ab.pdf"),
        ("é" * 300 + ".pdf", "é" * 90 + ".pdf"),
    ],
)
def test_a_hostile_name_stays_in_the_folder(tmp_path: Path, given: str, saved: str) -> None:
    assert save_new(tmp_path, given, b"x") == tmp_path / saved

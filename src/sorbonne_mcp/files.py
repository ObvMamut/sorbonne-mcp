"""Files in and out: saved under a name somebody else chose, or read from the user's disk."""

from __future__ import annotations

import os
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from mcp.server.fastmcp.exceptions import ToolError

MAX_UPLOAD_BYTES = 100_000_000
_MAX_STEM_BYTES = 180
_MAX_SUFFIX = 20


class Files(Protocol):
    """How files travel between the server and the client."""

    def deliver(self, name: str, content: bytes) -> str:
        """Hand a file over; the sentence that tells the client where it is."""
        ...

    def read(self, reference: str) -> tuple[str, bytes]:
        """The name and content of a file the client refers to."""
        ...


@dataclass(frozen=True)
class LocalFiles:
    """The server runs on the user's own machine: files are simply paths.

    `private` is this server's own directory. It holds the password, so nothing in it can be
    attached to anything.
    """

    folder: Path
    private: Path

    def deliver(self, name: str, content: bytes) -> str:
        return f"Saved to {save_new(self.folder, name, content)} ({len(content)} bytes)."

    def read(self, reference: str) -> tuple[str, bytes]:
        path = Path(reference).expanduser()
        if not path.is_absolute():
            raise ToolError("give each file as an absolute path")
        path = path.resolve()
        if path.is_relative_to(self.private.resolve()):
            raise ToolError("that file belongs to this server and cannot be sent")
        try:
            if not path.is_file():
                raise ToolError(f"no such file: {reference}")
            if path.stat().st_size > MAX_UPLOAD_BYTES:
                raise ToolError("that file is larger than 100 MB")
            return path.name, path.read_bytes()
        except OSError:
            raise ToolError(f"cannot read the file: {reference}") from None


def _safe_name(name: str) -> str:
    """One visible path component: no directories, no hidden file, no invisible characters."""
    last = name.replace("\\", "/").rpartition("/")[2]
    last = "".join(ch for ch in last if unicodedata.category(ch)[0] != "C").strip().lstrip(".")
    stem, dot, suffix = last.rpartition(".")
    if not dot or len(suffix) > _MAX_SUFFIX:
        stem, dot, suffix = last, "", ""
    stem = stem.encode()[:_MAX_STEM_BYTES].decode(errors="ignore")
    return f"{stem}{dot}{suffix}" or "file"


def save_new(folder: Path, name: str, content: bytes) -> Path:
    """Write `content` to a new file (mode 600) in `folder`; `name (2).ext` when it is taken."""
    folder.mkdir(parents=True, exist_ok=True)
    safe = Path(_safe_name(name))
    path = folder / safe
    number = 1
    while True:
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            break
        except FileExistsError:
            number += 1
            path = folder / f"{safe.stem} ({number}){safe.suffix}"
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return path

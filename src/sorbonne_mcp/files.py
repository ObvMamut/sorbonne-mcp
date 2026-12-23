"""Save a downloaded file under a name somebody else chose, without overwriting anything."""

from __future__ import annotations

import os
import unicodedata
from pathlib import Path

_MAX_STEM_BYTES = 180
_MAX_SUFFIX = 20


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

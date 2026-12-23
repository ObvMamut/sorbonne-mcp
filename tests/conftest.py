from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from sorbonne_mcp import logs
from sorbonne_mcp.config import Paths


@pytest.fixture(autouse=True)
def _clean_secret_registry() -> Iterator[None]:
    logs._reset_registry([])
    yield
    logs._reset_registry([])


@pytest.fixture
def paths(tmp_path: Path) -> Paths:
    return Paths(tmp_path / "conf")

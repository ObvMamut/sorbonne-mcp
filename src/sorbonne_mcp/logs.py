"""Process-wide log scrubbing: one registry of secret values, one stderr handler.

Secrets learned at runtime (a refreshed access token, for example) are registered here and
scrubbed from every log line from then on. Logs go to stderr only: in the MCP server, stdout
carries the protocol frames.
"""

from __future__ import annotations

import logging
import sys
import threading
from collections.abc import Sequence

_HANDLER_TAG = "_sorbonne_handler"

_lock = threading.Lock()
_static: set[str] = set()  # registered without a key; they stay until the registry is reset
_keyed: dict[str, str] = {}  # key -> current value; re-registering a key replaces its value


def register_secret(value: str, key: str | None = None) -> None:
    """Scrub `value` from every log line from now on. Empty values are ignored.

    With a `key`, the value replaces whatever that key held before, so a rotating access
    token never piles up.
    """
    if not value:
        return
    with _lock:
        if key is None:
            _static.add(value)
        else:
            _keyed[key] = value


def registered_secrets() -> frozenset[str]:
    with _lock:
        return frozenset(_static | set(_keyed.values()))


def _reset_registry(secrets: Sequence[str]) -> None:
    with _lock:
        _static.clear()
        _keyed.clear()
        _static.update(s for s in secrets if s)


class SecretScrubber(logging.Filter):
    """Replace every registered secret with `***` in the message, args and any traceback text."""

    def __init__(self, secrets: Sequence[str] = ()) -> None:
        super().__init__()
        for secret in secrets:
            register_secret(secret)

    @staticmethod
    def _scrub(text: str) -> str:
        # Longest first so a secret that contains another is replaced whole.
        for secret in sorted(registered_secrets(), key=len, reverse=True):
            text = text.replace(secret, "***")
        return text

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = self._scrub(record.getMessage())
        record.args = None
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = self._scrub(record.exc_text)
        if record.stack_info:
            record.stack_info = self._scrub(record.stack_info)
        return True


def setup_logging(secrets: Sequence[str], level: int = logging.INFO) -> None:
    """Log to stderr. The scrubber sits on the root handler, so it sees every logger.

    Resets the secret registry to `secrets`. Calling it again replaces the handler.
    """
    _reset_registry(secrets)
    root = logging.getLogger()
    for existing in [h for h in root.handlers if getattr(h, _HANDLER_TAG, False)]:
        root.removeHandler(existing)
    handler = logging.StreamHandler(sys.stderr)
    setattr(handler, _HANDLER_TAG, True)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    handler.addFilter(SecretScrubber(secrets))
    root.addHandler(handler)
    root.setLevel(level)
    # httpx logs full request URLs at INFO, and a login redirect carries a ticket in its URL.
    for noisy in ("httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

import logging

from sorbonne_mcp.logs import register_secret, registered_secrets, setup_logging


def test_registered_secrets_are_scrubbed_at_log_time(capsys):
    setup_logging(["static-SECRET-1"])
    register_secret("dyn-SECRET-2")
    register_secret("at-OLD-3", key="google:main:access")
    register_secret("at-NEW-4", key="google:main:access")
    logging.getLogger("x").warning("a static-SECRET-1 b dyn-SECRET-2 c at-NEW-4")
    assert capsys.readouterr().err.rstrip().endswith("a *** b *** c ***")
    assert "at-OLD-3" not in registered_secrets()


def test_setup_logging_resets_registry():
    register_secret("old-SECRET")
    setup_logging([])
    assert "old-SECRET" not in registered_secrets()


def test_logs_go_to_stderr_only(capsys):
    setup_logging([], level=logging.WARNING)
    logging.getLogger("y").warning("hello")
    out = capsys.readouterr()
    assert out.out == "" and "hello" in out.err


def test_empty_secret_is_ignored():
    setup_logging([])
    register_secret("")
    register_secret("", key="k")
    assert registered_secrets() == frozenset()


def test_longest_secret_is_scrubbed_first(capsys):
    setup_logging(["abc"])
    register_secret("abcdef")
    logging.getLogger("z").warning("v abcdef w")
    assert capsys.readouterr().err.rstrip().endswith("v *** w")

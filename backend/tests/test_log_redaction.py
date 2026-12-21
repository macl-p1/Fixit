"""M1: signed archive tokens (``?t=``) never reach the dev server's request log.

The archive endpoint's token is a bearer credential while its lease lasts. Django's dev server
logs the full request line, query string included, through the ``django.server`` logger; the
filter rewrites the token before any handler sees it.
"""

import logging

import pytest

from apps.core.log_filters import RedactQueryTokens

TOKEN = "eyJydW4iOjF9:1tXyZ:abcDEF_123-xyz"


def record(msg: str, *args: object) -> logging.LogRecord:
    return logging.LogRecord("django.server", logging.INFO, __file__, 1, msg, args, None)


@pytest.mark.parametrize(
    "line",
    [
        f"GET /api/internal/sandbox/archive/?t={TOKEN} HTTP/1.1",
        f"GET /api/internal/sandbox/archive/?x=1&t={TOKEN} HTTP/1.1",
        f"GET /api/internal/sandbox/archive/?t={TOKEN}&x=1 HTTP/1.1",
    ],
)
def test_the_token_is_redacted_from_the_request_line(line: str) -> None:
    rec = record('"%s" %s %s', line, "200", "10240")
    assert RedactQueryTokens().filter(rec) is True  # redacts, never drops the line
    text = rec.getMessage()
    assert TOKEN not in text
    assert "t=<redacted>" in text
    assert '" 200 10240' in text


def test_other_lines_and_parameters_are_left_alone() -> None:
    rec = record('"%s" %s %s', "GET /api/investigations/?status=failed&type=x HTTP/1.1", "200", "5")
    RedactQueryTokens().filter(rec)
    assert rec.getMessage() == '"GET /api/investigations/?status=failed&type=x HTTP/1.1" 200 5'


def test_the_dev_server_logger_carries_the_filter() -> None:
    logger = logging.getLogger("django.server")
    assert any(isinstance(f, RedactQueryTokens) for f in logger.filters)


def test_a_logged_request_line_reaches_handlers_without_the_token() -> None:
    seen: list[str] = []

    class Capture(logging.Handler):
        def emit(self, rec: logging.LogRecord) -> None:
            seen.append(rec.getMessage())

    logger = logging.getLogger("django.server")
    handler = Capture()
    logger.addHandler(handler)
    try:
        logger.info(
            '"%s" %s %s', f"GET /api/internal/sandbox/archive/?t={TOKEN} HTTP/1.1", "200", "1"
        )
    finally:
        logger.removeHandler(handler)
    assert seen and all(TOKEN not in s for s in seen)

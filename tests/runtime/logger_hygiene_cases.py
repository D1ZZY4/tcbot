# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Logger hygiene: percent formatting, single emission, and safe time conversion."""

from __future__ import annotations

import logging
import sys

import pytest
from loguru import logger as loguru_logger

from tcbot import utils
from tcbot.utils.logger import (
    BotLogFormatter,
    _early_console_sink,
    _format_percent,
    _safe_time_parts,
    get_logger,
    set_record_sink,
    set_text_scrubber,
    setup,
)
from tcbot.utils.redaction import redact_credential_shapes


def test_setup_registers_one_loguru_sink() -> None:
    """Loguru forwards every record exactly once.

    The bridge hands the record to the stdlib handlers, which own the
    console format and the Telegram shipping. A second Loguru console
    sink printed every line twice, once as Loguru markup and once as the
    bracket format.
    """
    setup()
    handlers = loguru_logger._core.handlers  # type: ignore[reportAttributeAccessIssue]
    assert len(handlers) == 1


def test_format_percent_happy_path() -> None:
    assert _format_percent("hello %s", ("world",)) == "hello world"
    assert _format_percent("hello", ()) == "hello"


def test_format_percent_mismatch_falls_back() -> None:
    out = _format_percent("value %s %s", ("x",))
    assert "value" in out and "('x',)" in out


def test_format_percent_type_mismatch_falls_back() -> None:
    out = _format_percent("count %d", ("not-int",))
    assert "count %d" in out and "not-int" in out


def test_shim_never_raises_on_bad_format(caplog: object) -> None:
    log = get_logger("test.logger.hygiene")
    log.info("count %d", "not-int")


def test_safe_time_parts_epoch() -> None:
    assert _safe_time_parts(0) == ("00:00", "01/01/70")


def test_safe_time_parts_bad_timestamp_falls_back() -> None:
    assert _safe_time_parts(float("inf")) == ("--:--", "--/--/--")


def test_formatter_handles_bad_timestamp() -> None:
    record = logging.LogRecord("t", logging.INFO, __file__, 1, "hello", None, None)
    record.created = float("inf")
    out = BotLogFormatter().format(record)
    assert "hello" in out


def test_a_failing_sink_warning_reaches_stdlib_without_loguru_reentry(
    caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    """A sink outage must not vanish into Loguru's internal error dump."""
    setup()

    def _boom(_record: logging.LogRecord) -> None:
        raise RuntimeError("sink down")

    previous = utils.logger._record_sink
    set_record_sink(_boom)
    try:
        with caplog.at_level(logging.WARNING, logger="tcbot.utils.logger"):
            loguru_logger.error("trigger")
    finally:
        set_record_sink(previous)

    assert "Error log sink failed: sink down" in caplog.text
    assert "Logging error in Loguru" not in capsys.readouterr().err


def test_reporter_records_do_not_reenter_the_error_sink() -> None:
    """An ERROR from the reporter itself must never be shipped recursively."""
    setup()
    seen: list[str] = []

    def _record(record: logging.LogRecord) -> None:
        seen.append(record.getMessage())

    previous = utils.logger._record_sink
    set_record_sink(_record)
    try:
        get_logger("tcbot.error_reporter").error("reporter failed")
        get_logger("tcbot.modules.example").error("handler failed")
    finally:
        set_record_sink(previous)

    assert seen == ["handler failed"]


def test_formatter_handles_bad_percent_args() -> None:
    record = logging.LogRecord(
        "t", logging.INFO, __file__, 1, "count %d", ("not-int",), None
    )
    out = BotLogFormatter().format(record)
    assert "count" in out


def test_import_time_console_sink_redacts_credentials(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Lines emitted before setup() must not bypass shape redaction."""
    token = "123456789:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    _early_console_sink(type("M", (), {"record": {"message": f"login {token}"}})())

    out = capsys.readouterr().err
    assert token not in out
    assert "[REDACTED_TOKEN]" in out


def test_formatter_redacts_credentials_in_the_message() -> None:
    """A secret-shaped value in a log message never reaches the console."""
    token = "123456789:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    record = logging.LogRecord(
        "t", logging.ERROR, __file__, 1, f"login {token}", None, None
    )
    out = BotLogFormatter().format(record)
    assert token not in out
    assert "[REDACTED_TOKEN]" in out

    url_record = logging.LogRecord(
        "t", logging.ERROR, __file__, 1, "postgresql://user:hunter2@host/db", None, None
    )
    assert "hunter2" not in BotLogFormatter().format(url_record)


def test_formatter_uses_the_registered_exact_value_scrubber(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exact configured values are masked before a console line is emitted."""
    _ = monkeypatch
    previous = utils.logger._text_scrubber
    marker = "exact-secret-marker"
    set_text_scrubber(lambda text: text.replace(marker, "[REDACTED]"))
    try:
        record = logging.LogRecord("t", logging.INFO, __file__, 1, marker, None, None)
        assert marker not in BotLogFormatter().format(record)
    finally:
        set_text_scrubber(previous)


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        ('"token": "abc123"', "abc123"),
        ("{'password': 'hunter2'}", "hunter2"),
        ('api_key="sk-live-123"', "sk-live-123"),
        ("?access_token=xyz&x=1", "xyz"),
    ],
)
def test_quoted_key_credentials_are_redacted(text: str, secret: str) -> None:
    """A quoted key (JSON or a Python repr) must not hide its value."""
    out = redact_credential_shapes(text)
    assert secret not in out
    assert "[REDACTED]" in out


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        ("BOT_TOKEN=abc123secret", "abc123secret"),
        ("api_hash: deadbeefcafe", "deadbeefcafe"),
        ("DATABASE_URL=postgresql://u:p@h/db", "postgresql://u:p@h/db"),
        ("auth_key=rawkeymaterial", "rawkeymaterial"),
    ],
)
def test_prefixed_credential_keys_are_redacted(text: str, secret: str) -> None:
    """Separator-prefixed keys (``BOT_TOKEN=``) must not escape the shape."""
    out = redact_credential_shapes(text)
    assert secret not in out
    assert "[REDACTED]" in out


def test_a_word_that_is_not_an_assignment_stays_readable() -> None:
    """Redaction keys on a real ``key: value`` shape, not the bare word."""
    assert redact_credential_shapes("the token expired") == "the token expired"
    assert redact_credential_shapes("mytoken=abc") == "mytoken=abc"


def test_warning_with_exc_info_stays_a_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """exc_info attaches a traceback; it must not promote the level."""
    log = get_logger("test.logger.level")
    with caplog.at_level(logging.WARNING, logger="test.logger.level"):
        log.warning("task failed", exc_info=ValueError("boom"))
    assert caplog.records[-1].levelno == logging.WARNING


def test_formatter_redacts_credentials_in_the_traceback() -> None:
    """An exception message is redacted at the single console output border."""
    token = "123456789:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    try:
        raise RuntimeError(f"login failed for {token}")
    except RuntimeError:
        record = logging.LogRecord(
            "t", logging.ERROR, __file__, 1, "handler failed", None, sys.exc_info()
        )
    out = BotLogFormatter().format(record)
    assert token not in out
    assert "RuntimeError" in out

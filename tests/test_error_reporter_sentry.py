# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Sentry events are redacted with the same contract as Telegram reports."""

from __future__ import annotations

from tcbot.modules.helper.pipelines.errors import report as error_reporter


def test_sentry_event_strings_are_redacted_recursively() -> None:
    # * Synthetic values only: a regression must never print a live credential
    # * from the developer or CI environment into the test log.
    fake_token = "999888:ABCDEFghij1234567890XY"
    fake_dsn = "https://public:dsnsecret@example.invalid/1"
    fake_url = "postgresql://user:hunter2@host/db"
    event = {
        "level": "error",
        "message": {"formatted": f"failed with {fake_token}"},
        "exception": {"values": [{"value": f"dsn {fake_dsn}"}]},
        "breadcrumbs": {"values": [{"message": f"url {fake_url}"}]},
        "extra": {"attempt": 3},
    }

    scrubbed = error_reporter.scrub_sentry_event(event, None)

    assert scrubbed["level"] == "error"
    assert scrubbed["extra"] == {"attempt": 3}
    assert fake_token not in scrubbed["message"]["formatted"]
    assert "hunter2" not in scrubbed["breadcrumbs"]["values"][0]["message"]
    assert "dsnsecret" not in scrubbed["exception"]["values"][0]["value"]


def test_sentry_scrubber_replaces_credential_shaped_patterns() -> None:
    event = {
        "message": {
            "formatted": "token 123456:AAABBBCCCDDDEEEFFFGGGHHHIIIJJJKKK and "
            "postgres://user:pass@host/db"
        }
    }

    scrubbed = error_reporter.scrub_sentry_event(event, None)

    text = scrubbed["message"]["formatted"]
    assert "AAABBBCCCDDDEEEFFFGGGHHHIIIJJJKKK" not in text
    assert "user:pass" not in text


def test_sentry_scrubber_replaces_credential_assignments() -> None:
    """The same assignment and header shapes are redacted for Sentry."""
    event = {
        "message": {
            "formatted": "token=abc123&password=hunter2 "
            "authorization: Bearer eyJhbGciOiJIUzI1NiJ9"
        }
    }

    scrubbed = error_reporter.scrub_sentry_event(event, None)

    text = scrubbed["message"]["formatted"]
    assert "abc123" not in text
    assert "hunter2" not in text
    assert "eyJhbGciOiJIUzI1NiJ9" not in text

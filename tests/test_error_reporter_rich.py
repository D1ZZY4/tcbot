# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Error reports use a rich collapsible detail list on both delivery paths."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

from tcbot.modules.helper.pipelines.errors import report as error_reporter
from tcbot.utils.errors import redaction


def _report(exc: BaseException, context: str | None = None) -> dict[str, Any]:
    return error_reporter.build_error_report_payload(exc=exc, context=context)


def test_payload_uses_a_collapsible_details_block() -> None:
    try:
        raise ValueError("boom")
    except ValueError as exc:
        payload = _report(exc, context="extra")

    html = payload["html"]
    assert "<b>Error Report</b>" in html
    # * The headline carries the label and the first message line.
    assert "<p><b>[!] Code Bug</b> - boom</p>" in html
    assert "<details><summary><b>Traceback and details</b></summary>" in html
    # * The classification is a table inside the details block, not a list
    # * above the traceback.
    assert "<ul>" not in html
    assert "<td>Type</td><td>[!] Code Bug</td>" in html
    assert "<td>Message</td><td>boom</td>" in html
    assert "<td>Action</td><td>" in html
    assert "<pre><code>" in html
    assert html.index("<details>") < html.index("<td>Type</td>")
    assert "Context: " in html
    # * A rich payload never sets more than one content field.
    assert set(payload) == {"html"}


def test_payload_scrubs_secrets() -> None:
    # * Synthetic values only: a regression must never print a live credential
    # * from the developer or CI environment into the test log.
    fake_token = "999888:ABCDEFghij1234567890XY"
    fake_url = "postgresql://user:hunter2@host/db"
    payload = _report(ValueError(f"token {fake_token}"), context=fake_url)

    html = payload["html"]
    assert fake_token not in html
    assert "hunter2" not in html


def test_scrubber_replaces_exact_configured_values(monkeypatch: Any) -> None:
    """The configured-value pass redacts a secret that has no credential shape."""
    monkeypatch.setattr(
        redaction,
        "cfg",
        SimpleNamespace(
            bot_token="exact-secret-value",
            database_url="",
            api_hash="",
            redis_url="",
            sentry_dsn="",
        ),
    )

    scrubbed = redaction.scrub_text("prefix exact-secret-value suffix")

    assert "exact-secret-value" not in scrubbed
    assert "[REDACTED]" in scrubbed


def test_payload_scrubs_arbitrary_credential_assignments() -> None:
    """A provider or HTTP error can spell a secret as a key/value pair."""
    payload = _report(
        ValueError(
            "token=abc123&password=hunter2 authorization: Bearer eyJhbGciOiJIUzI1NiJ9"
        )
    )

    html = payload["html"]
    assert "abc123" not in html
    assert "hunter2" not in html
    assert "eyJhbGciOiJIUzI1NiJ9" not in html
    assert "[REDACTED]" in html


def test_delivery_sends_the_rich_payload(monkeypatch: Any) -> None:
    calls: list[dict[str, Any]] = []

    class _Bot:
        async def send_rich_message(
            self, chat_id: Any, rich_message: Any, **_kwargs: Any
        ) -> str:
            calls.append(
                {
                    "endpoint": "sendRichMessage",
                    "chat_id": chat_id,
                    "rich_message": {"html": rich_message.html},
                }
            )
            return "sent"

    monkeypatch.setattr(error_reporter, "_bot", _Bot())
    monkeypatch.setattr(error_reporter, "_chat_id", -100)
    monkeypatch.setattr(error_reporter, "_thread_id", None)

    asyncio.run(error_reporter.send_to_log_errors({"html": "<p>x</p>"}))

    assert calls
    assert calls[0]["endpoint"] == "sendRichMessage"
    assert calls[0]["rich_message"] == {"html": "<p>x</p>"}


def test_owner_dm_uses_the_rich_payload(monkeypatch: Any) -> None:
    calls: list[dict[str, Any]] = []

    class _Bot:
        async def send_rich_message(
            self, chat_id: Any, rich_message: Any, **_kwargs: Any
        ) -> str:
            calls.append(
                {
                    "endpoint": "sendRichMessage",
                    "chat_id": chat_id,
                    "rich_message": {"html": rich_message.html},
                }
            )
            return "sent"

    monkeypatch.setattr(error_reporter, "_bot", _Bot())
    monkeypatch.setattr(error_reporter, "_owner_id", 123)

    asyncio.run(error_reporter.send_to_owner({"html": "<p>owner</p>"}))

    assert calls == [
        {
            "endpoint": "sendRichMessage",
            "chat_id": 123,
            "rich_message": {"html": "<p>owner</p>"},
        }
    ]


def test_a_failed_owner_dm_falls_back_to_the_log_channel(monkeypatch: Any) -> None:
    calls: list[dict[str, Any]] = []

    class _Bot:
        async def send_rich_message(
            self, chat_id: Any, rich_message: Any, **_kwargs: Any
        ) -> str:
            if chat_id == 123:
                raise RuntimeError("owner unreachable")
            return "sent"

    async def _log(payload: dict[str, Any]) -> None:
        calls.append(payload)

    monkeypatch.setattr(error_reporter, "_bot", _Bot())
    monkeypatch.setattr(error_reporter, "_owner_id", 123)
    monkeypatch.setattr(error_reporter, "_chat_id", -100)
    monkeypatch.setattr(error_reporter, "_thread_id", None)
    monkeypatch.setattr(error_reporter, "send_to_log_errors", _log)

    asyncio.run(error_reporter.send_to_owner({"html": "<p>owner</p>"}))

    assert calls == [{"html": "<p>owner</p>"}]


def test_no_owner_fallback_when_the_log_channel_is_the_owner(monkeypatch: Any) -> None:
    calls: list[dict[str, Any]] = []

    class _Bot:
        async def send_rich_message(
            self, chat_id: Any, rich_message: Any, **_kwargs: Any
        ) -> str:
            raise RuntimeError("owner unreachable")

    async def _log(payload: dict[str, Any]) -> None:
        calls.append(payload)

    monkeypatch.setattr(error_reporter, "_bot", _Bot())
    monkeypatch.setattr(error_reporter, "_owner_id", 123)
    monkeypatch.setattr(error_reporter, "_chat_id", 123)
    monkeypatch.setattr(error_reporter, "_thread_id", None)
    monkeypatch.setattr(error_reporter, "send_to_log_errors", _log)

    asyncio.run(error_reporter.send_to_owner({"html": "<p>owner</p>"}))

    assert calls == []

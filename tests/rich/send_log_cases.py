# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""The federation log delivery contract."""

from __future__ import annotations

import dataclasses
import inspect
from typing import Any

import pytest
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from tcbot import cfg
from tcbot.modules.helper.rich import edit_msg as rich_edit
from tcbot.modules.helper.rich.edit_msg import send_log


class _FakeBot:
    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []

    async def send_message(self, chat_id: int, text: str, **kwargs: Any) -> Any:
        self.calls.append((chat_id, text, kwargs))
        return type("M", (), {"message_id": 1})()


@pytest.fixture
def _logs_destination(monkeypatch: pytest.MonkeyPatch) -> tuple[int, int]:
    """Point the federation log destination at a known chat and thread."""
    destination = (-1001234567890, 42)
    monkeypatch.setattr(rich_edit, "cfg", dataclasses.replace(cfg, logs=destination))
    return destination


async def test_send_log_posts_to_the_configured_destination(
    _logs_destination: tuple[int, int],
) -> None:
    """The log must land in the configured chat and thread."""
    bot = _FakeBot()
    await send_log(
        bot,  # type: ignore[arg-type]
        "audit text",
    )

    assert len(bot.calls) == 1
    chat_id, text, kwargs = bot.calls[0]
    assert chat_id == _logs_destination[0]
    assert text == "audit text"
    assert kwargs["message_thread_id"] == _logs_destination[1]
    assert "parse_mode" not in kwargs


async def test_send_log_forwards_the_reply_markup(
    _logs_destination: tuple[int, int],
) -> None:
    """A keyboard on the log post must reach Telegram unchanged."""
    markup = InlineKeyboardMarkup([[InlineKeyboardButton("Go", callback_data="go")]])
    bot = _FakeBot()
    await send_log(
        bot,  # type: ignore[arg-type]
        "audit text",
        reply_markup=markup,
    )

    assert '<tg-button type="callback_data"' in bot.calls[0][1]


async def test_send_log_renders_multiline_notices_as_rich_blocks(
    _logs_destination: tuple[int, int],
) -> None:
    """A joined log fragment keeps its paragraphs and lists at the transport."""
    bot = _FakeBot()
    await send_log(
        bot,  # type: ignore[arg-type]
        "Action complete\n- target: 42\n- result: ok",
    )

    text = bot.calls[0][1]
    assert "<p>Action complete</p>" in text
    assert "<ul>" in text
    assert text.count("<li>") == 2
    assert "\n" not in text


def test_send_log_has_no_parse_mode(_logs_destination: tuple[int, int]) -> None:
    """The rich transport owns formatting; a parse mode is not accepted."""
    assert "parse_mode" not in inspect.signature(send_log).parameters
    with pytest.raises(TypeError):
        send_log(
            _FakeBot(),  # type: ignore[arg-type]
            "audit text",
            parse_mode="HTML",  # type: ignore[call-arg]
        )

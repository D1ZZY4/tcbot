# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Rich transport regressions: chosen-chat buttons and keyboard clearing."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

from pyrogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    SwitchInlineQueryChosenChat,
)

from tcbot.modules.helper.rich.block import html_message
from tcbot.modules.helper.rich.button import buttons_from_markup
from tcbot.modules.helper.rich.edit_msg import edit_rich, safe_edit_message


def test_a_chosen_chat_switch_button_keeps_the_keyboard() -> None:
    """The query and flags live on the nested object, not on the cell."""
    markup = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "Pick a chat",
                    switch_inline_query_chosen_chat=SwitchInlineQueryChosenChat(
                        query="hello",
                        allow_user_chats=True,
                        allow_group_chats=True,
                    ),
                )
            ]
        ]
    )

    rows = buttons_from_markup(markup)

    assert rows is not None
    assert "switch_inline_query_chosen_chat" in rows[0]
    assert 'query="hello"' in rows[0]
    assert "allow-group-chats" in rows[0]


def test_edit_rich_clears_an_explicit_empty_keyboard() -> None:
    """An empty markup means remove the old keyboard, as safe_edit does."""
    calls: list[dict[str, Any]] = []

    class _Bot:
        async def edit_message_text(self, *args: Any, **kwargs: Any) -> Any:
            calls.append(kwargs)
            return SimpleNamespace(id=1)

    asyncio.run(
        edit_rich(
            _Bot(),  # type: ignore[arg-type]
            -1001,
            7,
            html_message("closed"),
            reply_markup=InlineKeyboardMarkup([]),
        )
    )

    assert calls
    markup = calls[0].get("reply_markup")
    assert isinstance(markup, InlineKeyboardMarkup)
    assert markup.inline_keyboard == []


def test_an_unconvertible_keyboard_is_cleared_on_edit() -> None:
    """A dropped keyboard must not leave the previous buttons attached."""
    calls: list[dict[str, Any]] = []

    class _Bot:
        async def edit_message_text(self, *args: Any, **kwargs: Any) -> Any:
            calls.append(kwargs)
            return SimpleNamespace(id=1)

    bad = InlineKeyboardMarkup([[InlineKeyboardButton("Gone", callback_data="x" * 65)]])
    asyncio.run(
        safe_edit_message(
            _Bot(),  # type: ignore[arg-type]
            -1001,
            7,
            "closed",
            reply_markup=bad,
        )
    )

    markup = calls[0].get("reply_markup")
    assert isinstance(markup, InlineKeyboardMarkup)
    assert markup.inline_keyboard == []

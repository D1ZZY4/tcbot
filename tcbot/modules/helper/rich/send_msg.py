# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Rich message sending through Kurigram's native MTProto transport."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from pyrogram.errors import ButtonUserInvalid, ButtonUserPrivacyRestricted
from pyrogram.types import ReplyParameters

from tcbot.modules.helper.rich.block import (
    _input_rich,
    _message_with_buttons,
    degrade_mention_buttons,
    text_message,
)
from tcbot.utils.logger import get_logger
from tcbot.utils.transport import TELEGRAM_ACTION_TIMEOUT

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from pyrogram import Client
    from pyrogram.types import InputRichMessage, Message

log = get_logger(__name__)


async def deliver_rich[T](
    payload: dict[str, Any],
    call: Callable[[InputRichMessage], Awaitable[T]],
    *,
    label: str,
) -> T:
    """Run one rich transport call, degrading refused profile mentions once.

    Telegram refuses a profile mention for a deleted account or a restrictive
    privacy setting with ``BUTTON_USER_INVALID``, which fails the whole call.
    The name, the ID field, and every other button are unaffected, so the same
    payload is retried once with the mention labels kept as plain text. Any
    other failure propagates unchanged, and a payload with no profile mention
    is never retried.
    """
    try:
        async with asyncio.timeout(TELEGRAM_ACTION_TIMEOUT):
            return await call(_input_rich(payload))
    except ButtonUserInvalid, ButtonUserPrivacyRestricted:
        degraded = degrade_mention_buttons(payload)
        if degraded is None:
            raise
        log.warning(
            "%s: Telegram refused a profile mention; resent with plain labels",
            label,
        )
        async with asyncio.timeout(TELEGRAM_ACTION_TIMEOUT):
            return await call(_input_rich(degraded))


async def send_rich(
    bot: Client,
    chat_id: int | str,
    message: dict[str, object],
    *,
    reply_markup: Any | None = None,
    message_thread_id: int | None = None,
    disable_notification: bool | None = None,
    reply_to_message_id: int | None = None,
) -> Message:
    """Send a rich message through Kurigram's native MTProto transport."""
    payload = _message_with_buttons(message, reply_markup)
    sent = await deliver_rich(
        payload,
        lambda rich: bot.send_rich_message(
            chat_id,
            rich,
            message_thread_id=message_thread_id,
            disable_notification=disable_notification,
            reply_parameters=(
                ReplyParameters(message_id=reply_to_message_id)
                if reply_to_message_id is not None
                else None
            ),
        ),
        label="send_rich",
    )
    if sent is None:
        raise RuntimeError("Telegram returned no message for the rich send")
    return sent


async def send_text(
    bot: Client,
    chat_id: int | str,
    text: str,
    *,
    reply_markup: Any | None = None,
    message_thread_id: int | None = None,
) -> Message:
    """Send a rendered fragment as a rich message.

    The fragment is converted by the shared block renderer, so a multi-line
    notice keeps its paragraphs and lists. Already-structured rich HTML is
    returned unchanged.
    """
    return await send_rich(
        bot,
        chat_id,
        text_message(text),
        reply_markup=reply_markup,
        message_thread_id=message_thread_id,
    )


__all__ = ["deliver_rich", "send_rich", "send_text"]

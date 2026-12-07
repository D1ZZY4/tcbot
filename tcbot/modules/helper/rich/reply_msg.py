# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Rich replies through Kurigram's bound reply transport."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from tcbot.modules.helper.rich.block import _message_with_buttons, text_message
from tcbot.modules.helper.rich.send_msg import deliver_rich
from tcbot.utils.dispatch import is_edit_target_gone_error
from tcbot.utils.logger import get_logger

if TYPE_CHECKING:
    from pyrogram.types import Message

log = get_logger(__name__)


async def reply_rich_result(
    msg: Message,
    text: str,
    *,
    reply_markup: Any | None = None,
    disable_notification: bool | None = None,
) -> Message:
    """Rich reply that returns the sent message so flows can record its id."""
    payload = _message_with_buttons(text_message(text), reply_markup)
    sent = await deliver_rich(
        payload,
        lambda rich: msg.reply_rich(
            rich,
            disable_notification=disable_notification,
        ),
        label="reply_rich",
    )
    if sent is None:
        raise RuntimeError("Telegram returned no message for the rich reply")
    return sent


async def reply_rich(
    msg: Message,
    text: str,
    *,
    log_label: str = "reply",
    reply_markup: Any | None = None,
    disable_notification: bool | None = None,
    media: list[Any] | None = None,
) -> None:
    """Send a rich reply, logging a transport failure instead of raising."""
    payload = _message_with_buttons(text_message(text), reply_markup)
    if media:
        payload["media"] = media
    try:
        await deliver_rich(
            payload,
            lambda rich: msg.reply_rich(
                rich,
                disable_notification=disable_notification,
            ),
            label=log_label,
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        if is_edit_target_gone_error(exc):
            log.debug("%s reply skipped: %s", log_label, exc)
        else:
            log.warning("%s reply failed: %s", log_label, exc)


__all__ = ["reply_rich", "reply_rich_result"]

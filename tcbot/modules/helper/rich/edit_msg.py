# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Rich message edits, callback answers, and the federation log transport."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from pyrogram.types import InlineKeyboardMarkup

from tcbot import cfg
from tcbot.modules.helper.rich.block import (
    markup_has_buttons,
    message_with_buttons,
    text_message,
)
from tcbot.modules.helper.rich.button import buttons_from_markup
from tcbot.modules.helper.rich.send_msg import deliver_rich, send_rich, send_text
from tcbot.utils.dispatch import (
    is_edit_not_modified_error,
    is_edit_target_gone_error,
    throw_if_cancelled,
)
from tcbot.utils.logger import get_logger
from tcbot.utils.transport import TELEGRAM_ACTION_TIMEOUT

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from pyrogram import Client
    from pyrogram.types import CallbackQuery, InputRichMessage, Message

log = get_logger(__name__)

# * Distinguishes "the caller passed no markup, keep the current keyboard" from
# * an explicit ``reply_markup=None`` that must remove it.
_KEEP_MARKUP = object()


def _keyboard_must_clear(markup: object | None) -> bool:
    """Return True when an edit must clear the old keyboard.

    A non-empty markup whose cells cannot become rich buttons is dropped by
    the payload builder. Sending no markup would leave the old keyboard
    attached, so the edit instead sends an explicit empty keyboard.
    """
    return (
        markup is not None
        and markup_has_buttons(markup)
        and buttons_from_markup(markup) is None
    )


def _markup_extra(markup: object) -> dict[str, Any]:
    """Return the keyboard override for one safe edit.

    No markup argument leaves the current keyboard untouched. An explicit
    ``None`` or an empty/unconvertible markup removes it, because omitting the
    field would silently keep buttons the caller meant to replace.
    """
    if markup is _KEEP_MARKUP:
        return {}
    if not markup_has_buttons(markup) or _keyboard_must_clear(markup):
        return {"reply_markup": InlineKeyboardMarkup([])}
    return {}


async def edit_rich(
    bot: Client,
    chat_id: int | str,
    message_id: int,
    message: dict[str, Any],
    *,
    reply_markup: Any | None = None,
    clear_markup: bool = False,
) -> Message:
    """Edit a message through Kurigram's native rich-message transport."""
    payload = message_with_buttons(message, reply_markup)
    extra: dict[str, Any] = {}
    # * An explicit empty markup is the caller's request to remove the old
    # * keyboard, exactly like the safe-edit helpers. Omitting the argument
    # * keeps the current keyboard.
    if clear_markup or (
        reply_markup is not None
        and (not markup_has_buttons(reply_markup) or _keyboard_must_clear(reply_markup))
    ):
        extra["reply_markup"] = InlineKeyboardMarkup([])
    return await deliver_rich(
        payload,
        lambda rich: bot.edit_message_text(
            chat_id,
            message_id,
            rich_message=rich,
            **extra,
        ),
        label="edit_rich",
    )


def _log_edit_failure(
    level: str, label: str | None, default_msg: str, exc: BaseException
) -> None:
    """Emit an edit-failure line at ``level`` using the call-site ``label``."""
    msg = f"{label} edit failed: %s" if label is not None else default_msg
    getattr(log, level)(msg, exc)


async def _edit_via(
    payload: dict[str, Any],
    do_edit: Callable[[InputRichMessage], Awaitable[object]],
    *,
    log_level: str,
    log_label: str | None,
    catch_all: bool,
    default_msg: str,
) -> bool:
    """Run one rich edit with the shared benign-error policy."""
    try:
        await deliver_rich(payload, do_edit, label=log_label or "edit")
        return True
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        if is_edit_not_modified_error(exc):
            return True
        if is_edit_target_gone_error(exc):
            return False
        if not catch_all:
            raise
        _log_edit_failure(log_level, log_label, default_msg, exc)
        return False


async def safe_edit(
    msg: Message,
    text: str,
    *,
    log_level: str = "warning",
    log_label: str | None = None,
    catch_all: bool = False,
    clear_markup: bool = False,
    reply_markup: Any = _KEEP_MARKUP,
) -> None:
    """Edit a message as a rich message; swallow harmless not-modified errors."""
    payload = message_with_buttons(
        text_message(text), None if reply_markup is _KEEP_MARKUP else reply_markup
    )
    extra = _markup_extra(reply_markup)
    if clear_markup:
        extra["reply_markup"] = InlineKeyboardMarkup([])
    await _edit_via(
        payload,
        lambda rich: msg.edit_text(rich_message=rich, **extra),
        log_level=log_level,
        log_label=log_label,
        catch_all=catch_all,
        default_msg="edit failed: %s",
    )


async def safe_edit_cb(
    q: CallbackQuery,
    text: str,
    *,
    log_level: str = "warning",
    log_label: str | None = None,
    catch_all: bool = False,
    clear_markup: bool = False,
    reply_markup: Any = _KEEP_MARKUP,
) -> bool:
    """Edit a callback-query message, returning whether the edit landed."""
    payload = message_with_buttons(
        text_message(text), None if reply_markup is _KEEP_MARKUP else reply_markup
    )
    extra = _markup_extra(reply_markup)
    if clear_markup:
        extra["reply_markup"] = InlineKeyboardMarkup([])
    return await _edit_via(
        payload,
        lambda rich: q.edit_message_text(rich_message=rich, **extra),
        log_level=log_level,
        log_label=log_label,
        catch_all=catch_all,
        default_msg="callback edit failed: %s",
    )


async def safe_edit_message(
    bot: Client,
    chat_id: int | None,
    message_id: int | None,
    text: str,
    *,
    log_level: str = "warning",
    log_label: str | None = None,
    catch_all: bool = False,
    clear_markup: bool = False,
    reply_markup: Any = _KEEP_MARKUP,
) -> bool:
    """Edit a message by chat/message ID, returning whether it landed."""
    if chat_id is None or message_id is None:
        return False
    payload = message_with_buttons(
        text_message(text), None if reply_markup is _KEEP_MARKUP else reply_markup
    )
    extra = _markup_extra(reply_markup)
    if clear_markup:
        extra["reply_markup"] = InlineKeyboardMarkup([])
    return await _edit_via(
        payload,
        lambda rich: bot.edit_message_text(
            chat_id, message_id, rich_message=rich, **extra
        ),
        log_level=log_level,
        log_label=log_label,
        catch_all=catch_all,
        default_msg="message edit failed: %s",
    )


async def clear_markup(bot: Client, chat_id: int | str, message_id: int) -> None:
    """Remove the inline keyboard from a message identified by chat and id."""
    try:
        async with asyncio.timeout(TELEGRAM_ACTION_TIMEOUT):
            await bot.edit_message_reply_markup(
                chat_id=chat_id,
                message_id=message_id,
                reply_markup=InlineKeyboardMarkup([]),
            )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        if is_edit_target_gone_error(exc) or is_edit_not_modified_error(exc):
            return
        log.warning("clear markup failed: %s", exc)


async def clear_markup_cb(q: CallbackQuery) -> None:
    """Remove the inline keyboard from a callback-query message."""
    try:
        async with asyncio.timeout(TELEGRAM_ACTION_TIMEOUT):
            await q.edit_message_reply_markup(reply_markup=InlineKeyboardMarkup([]))
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        if is_edit_target_gone_error(exc) or is_edit_not_modified_error(exc):
            return
        log.warning("clear markup failed: %s", exc)


def _first_answer(q: CallbackQuery) -> bool:
    """Return True once per query. Telegram rejects every later answer."""
    if getattr(q, "_tcbot_answered", False):
        return False
    setattr(q, "_tcbot_answered", True)  # noqa: B010
    return True


async def answer_alert(q: CallbackQuery, text: str) -> None:
    """Answer a callback query with a plain alert; never raises."""
    if not _first_answer(q):
        return
    try:
        async with asyncio.timeout(TELEGRAM_ACTION_TIMEOUT):
            await q.answer(text, show_alert=True)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.debug("callback alert answer failed: %s", exc)


async def answer_ack(q: CallbackQuery) -> None:
    """Acknowledge a callback query without a message; never raises."""
    if not _first_answer(q):
        return
    try:
        async with asyncio.timeout(TELEGRAM_ACTION_TIMEOUT):
            await q.answer()
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.debug("callback ack failed: %s", exc)


async def answer_and_edit(q: CallbackQuery, text: str, **kwargs: Any) -> None:
    """Answer a callback query and edit its message in parallel."""
    answer_r, edit_r = await asyncio.gather(
        answer_ack(q), safe_edit_cb(q, text, **kwargs), return_exceptions=True
    )
    throw_if_cancelled((answer_r, edit_r))
    if isinstance(answer_r, BaseException):
        log.debug("answer_and_edit answer failed: %s", answer_r)
    if isinstance(edit_r, BaseException):
        log.warning("answer_and_edit edit failed: %s", edit_r)


async def ack_and_render(
    q: CallbackQuery,
    data_coro: Awaitable[tuple[str, InlineKeyboardMarkup | None]],
    *,
    fallback: tuple[str, InlineKeyboardMarkup | None] | None = None,
) -> None:
    """Acknowledge the callback query and run the data coroutine in parallel.

    A failed render leaves the panel unchanged. A caller that can supply a
    localized error card passes it as *fallback*; callers without one keep the
    existing silent behavior.
    """
    ans, result = await asyncio.gather(answer_ack(q), data_coro, return_exceptions=True)
    throw_if_cancelled((ans, result))
    if isinstance(result, BaseException):
        log.error("ack_and_render data fetch failed: %s", result, exc_info=result)
        if fallback is not None:
            error_text, error_btn = fallback
            await safe_edit_cb(
                q,
                error_text,
                reply_markup=error_btn,
                log_level="debug",
                log_label="ack_and_render fallback",
                catch_all=True,
            )
        return
    text, btn = result
    await safe_edit_cb(q, text, reply_markup=btn)


def callback_text(data: str | bytes | None) -> str:
    """Normalize Kurigram callback data to text."""
    if data is None:
        return ""
    if isinstance(data, bytes):
        return data.decode("utf-8", "replace")
    return data


def callback_text_of(q: CallbackQuery) -> str:
    """Return one callback query's data as text."""
    return callback_text(q.data)


def callback_args(q: CallbackQuery, count: int) -> list[str] | None:
    """Return the callback payload arguments, or ``None`` when malformed."""
    data = callback_text_of(q)
    if not data:
        return None
    segments = data.split(":")
    if len(segments) != count:
        return None
    return segments[1:]


def callback_args_optional(q: CallbackQuery, count: int) -> list[str] | None:
    """Return the callback payload arguments, allowing one extra segment."""
    data = callback_text_of(q)
    if not data:
        return None
    segments = data.split(":")
    if len(segments) not in (count, count + 1):
        return None
    return segments[1:]


def callback_numbers(q: CallbackQuery, count: int) -> list[int] | None:
    """Return the callback payload arguments parsed as integers."""
    args = callback_args(q, count)
    if args is None:
        return None
    try:
        return [int(arg) for arg in args]
    except ValueError:
        return None


async def cb_error_edit(
    q: CallbackQuery,
    text: str,
    *,
    log_label: str,
    log_level: str = "warning",
) -> None:
    """Replace a callback message with a terminal notice and clear its buttons."""
    # * A refusal closes the prompt. Sending no markup leaves the old buttons
    # * attached, so a decided card still looks actionable to the tapper.
    await safe_edit_cb(
        q,
        text,
        log_level=log_level,
        log_label=log_label,
        catch_all=True,
        clear_markup=True,
    )


async def finish_prompt(
    q: CallbackQuery,
    text: str,
    *,
    bot: Client,
    log_label: str,
) -> bool:
    """Edit a prompt into its terminal state, falling back to a fresh message.

    Returns True when the prompt itself was edited. A refused edit is logged
    and the same text is sent to the chat, so a completed action never leaves
    a live keyboard behind or loses its result.
    """
    try:
        edited = await safe_edit_cb(
            q,
            text,
            reply_markup=None,
            log_level="debug",
            log_label=log_label,
            catch_all=True,
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.warning("%s edit failed: %s", log_label, exc)
        edited = False
    if edited:
        return True
    chat = getattr(getattr(q, "message", None), "chat", None)
    if chat is None:
        return False
    try:
        await send_text(bot, chat.id, text)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.warning("%s fallback send failed: %s", log_label, exc)
    return False


async def send_log(
    bot: Client, text: str, *, reply_markup: Any | None = None
) -> Message:
    """Post a federation log message to the configured logs destination."""
    chat_id, thread_id = cfg.logs
    return await send_rich(
        bot,
        chat_id,
        text_message(text),
        message_thread_id=thread_id,
        reply_markup=reply_markup,
    )


__all__ = [
    "ack_and_render",
    "answer_ack",
    "answer_alert",
    "answer_and_edit",
    "callback_args",
    "callback_args_optional",
    "callback_numbers",
    "callback_text",
    "callback_text_of",
    "cb_error_edit",
    "clear_markup",
    "clear_markup_cb",
    "edit_rich",
    "finish_prompt",
    "safe_edit",
    "safe_edit_cb",
    "safe_edit_message",
    "send_log",
]

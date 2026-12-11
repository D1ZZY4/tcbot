# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Numbered warning list reply."""

from __future__ import annotations

import asyncio

from tcbot import cfg
from tcbot import database as db
from tcbot.modules.helper import identity
from tcbot.modules.helper.context import Ctx, chat_id_of
from tcbot.modules.helper.locale import locale_for_update
from tcbot.modules.helper.menus import replies
from tcbot.modules.helper.rich.reply_msg import reply_rich
from tcbot.utils.dispatch import throw_if_cancelled
from tcbot.utils.i18n import Safe, t
from tcbot.utils.logger import get_logger
from tcbot.utils.text import truncate

log = get_logger(__name__)

# * Each warning row is a one-line preview; the role, count, and reason all
# * stay readable while 50 records remain far below the rich-message limit.
_WARN_REASON_PREVIEW_LEN: int = 300


async def execute_warnlist(
    ctx: Ctx,
    target_id: int,
    target_name: str,
) -> None:
    """Reply with the numbered list of active warnings for the target."""
    msg = ctx.effective_message
    if msg is None:
        return
    chat = ctx.effective_chat
    if chat is None:
        return
    chat_id = chat_id_of(chat)
    # * Locale, history, and count are independent reads with inputs at
    # * entry, so they settle in one layer. Precedence is preserved below:
    # * a warns failure replies retry, a count failure falls back to the
    # * fetched length. The render stays capped at the 50 most recent.
    locale_r, warns_r, total_r = await asyncio.gather(
        locale_for_update(ctx),
        db.warns_db.get_warns(target_id, chat_id, newest_first=True, limit=50),
        db.warns_db.warn_count(target_id, chat_id),
        return_exceptions=True,
    )
    throw_if_cancelled((locale_r, warns_r, total_r))
    if isinstance(locale_r, BaseException):
        raise locale_r
    locale = locale_r
    if isinstance(warns_r, BaseException):
        log.error(
            "get_warns read failed for target=%d chat=%d: %s",
            target_id,
            chat_id,
            warns_r,
            exc_info=warns_r,
        )
        await reply_rich(
            msg,
            replies.err_db_retry(locale, plain=True),
            log_label="execute_warnlist DB-fail",
        )
        return
    warns = warns_r
    total = len(warns) if isinstance(total_r, BaseException) else total_r
    count = max(total, len(warns))
    if count == 0:
        await reply_rich(
            msg,
            t(
                "warnings.none.body",
                locale,
                user=Safe(identity.display_ref(target_id, target_name, locale=locale)),
            ),
            log_label="execute_warnlist no-warns",
        )
        return
    header = t(
        "warnings.list.header",
        locale,
        user=Safe(identity.display_ref(target_id, target_name, locale=locale)),
        count=count,
        limit=cfg.warn_limit,
    )
    lines = [header]
    for i, w in enumerate(warns, 1):
        stored_reason = " ".join(str(w.get("reason") or "").split())
        reason = (
            truncate(stored_reason, _WARN_REASON_PREVIEW_LEN)
            if stored_reason
            else Safe(t("warnings.list.no_reason", locale))
        )
        lines.append(
            t(
                "warnings.list.item",
                locale,
                i=i,
                reason=reason,
            )
        )
    if count > len(warns):
        lines.append(
            t(
                "warnings.list.cap_notice",
                locale,
                shown=len(warns),
                total=count,
                plain=True,
            )
        )
    # * The transport converts a newline-separated fragment into rich blocks,
    # * so consecutive numbered rows become one ordered list.
    await reply_rich(
        msg, "\n".join(line.strip() for line in lines), log_label="execute_warnlist"
    )

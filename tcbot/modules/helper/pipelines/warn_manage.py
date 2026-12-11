# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Warning management: unwarn and reset-warns executors."""

from __future__ import annotations

import asyncio

from tcbot import cfg
from tcbot import database as db
from tcbot.modules.helper import guards, identity
from tcbot.modules.helper.context import Ctx, chat_id_of, display_name
from tcbot.modules.helper.locale import locale_for_update
from tcbot.modules.helper.logs.moderation import resetwarns_log, unwarn_log
from tcbot.modules.helper.menus import replies
from tcbot.modules.helper.rich.edit_msg import send_log
from tcbot.modules.helper.rich.reply_msg import reply_rich
from tcbot.utils.dispatch import throw_if_cancelled
from tcbot.utils.i18n import Safe, t
from tcbot.utils.logger import get_logger

log = get_logger(__name__)


async def execute_unwarn(
    ctx: Ctx,
    target_id: int,
    target_name: str,
) -> None:
    """Remove one warning from the target in the current group."""
    msg = ctx.effective_message
    if msg is None:
        return
    chat = ctx.effective_chat
    if chat is None:
        return
    chat_id = chat_id_of(chat)
    locale = await locale_for_update(ctx)
    admin = ctx.effective_user
    if admin is None:
        return
    # * Re-check the executor against the target at execution time: the
    # * entry command compared the two roles, but a demotion could land
    # * before this single-tap Unwarn runs.
    refusal = await guards.enforcement_refusal(
        admin.id,
        target_id,
        min_role="moderator",
        action="Unwarn",
        locale=locale,
    )
    if refusal is not None:
        await reply_rich(
            msg,
            refusal,
            log_label="execute_unwarn rank-refusal",
        )
        return
    try:
        count = await db.warns_db.warn_count(target_id, chat_id)
    except Exception:
        log.exception(
            "warn_count read failed for target=%d chat=%d", target_id, chat_id
        )
        await reply_rich(
            msg,
            replies.err_db_retry(locale, plain=True),
            log_label="execute_unwarn DB-fail",
        )
        return
    if count == 0:
        await reply_rich(
            msg,
            t(
                "warnings.none.body",
                locale,
                user=Safe(identity.display_ref(target_id, target_name, locale=locale)),
            ),
            log_label="execute_unwarn no-warns",
        )
        return
    chat_title = chat.title or str(chat_id)
    warn_limit = cfg.warn_limit
    admin = ctx.effective_user
    if admin is None:
        return
    # * The entry gate preceded the count reads; repeat it immediately
    # * before the removal so a demotion landing during those reads
    # * cannot still remove the warning.
    refusal = await guards.enforcement_refusal(
        admin.id,
        target_id,
        min_role="moderator",
        action="Unwarn",
        locale=locale,
    )
    if refusal is not None:
        await reply_rich(
            msg,
            refusal,
            log_label="execute_unwarn rank-refusal-final",
        )
        return
    try:
        removed = await db.warns_db.remove_last_warn(target_id, chat_id)
    except Exception:
        log.exception(
            "remove_last_warn DB write failed for target=%d chat=%d",
            target_id,
            chat_id,
        )
        await reply_rich(
            msg,
            replies.err_db_retry(locale, plain=True),
            log_label="execute_unwarn db_retry",
        )
        return
    if not removed:
        await reply_rich(
            msg,
            t(
                "warnings.none.body",
                locale,
                user=Safe(identity.display_ref(target_id, target_name, locale=locale)),
            ),
            log_label="execute_unwarn empty",
        )
        return
    try:
        new_count = await db.warns_db.warn_count(target_id, chat_id)
    except Exception:
        log.exception(
            "warn_count re-read failed for target=%d chat=%d",
            target_id,
            chat_id,
        )
        new_count = max(count - 1, 0)
    log_text = unwarn_log(
        target_id,
        target_name,
        admin.id,
        display_name(admin),
        new_count,
        warn_limit,
        chat_id,
        chat_title,
    )
    results = await asyncio.gather(
        send_log(
            ctx.bot,
            log_text,
        ),
        reply_rich(
            msg,
            replies.outcome_card(
                t("warnings.removed.title", locale, plain=True),
                [
                    (
                        t("checking.ban_info.table.user", locale, plain=True),
                        identity.display_ref(target_id, target_name, locale=locale),
                    ),
                    (
                        t("checking.warns.table.count", locale, plain=True),
                        f"{new_count}/{warn_limit}",
                    ),
                ],
                locale,
            ),
        ),
        return_exceptions=True,
    )
    throw_if_cancelled(results)
    if isinstance(results[0], BaseException):
        log.error("Unwarn log send failed: %s", results[0], exc_info=results[0])


async def execute_resetwarns(
    ctx: Ctx,
    target_id: int,
    target_name: str,
) -> None:
    """Clear all active warnings for the target in the current group."""
    msg = ctx.effective_message
    if msg is None:
        return
    admin = ctx.effective_user
    if admin is None:
        return
    chat = ctx.effective_chat
    if chat is None:
        return
    chat_id = chat_id_of(chat)
    chat_title = chat.title or str(chat_id)
    locale = await locale_for_update(ctx)
    admin = ctx.effective_user
    if admin is None:
        return
    refusal = await guards.enforcement_refusal(
        admin.id,
        target_id,
        min_role="moderator",
        action="Resetwarns",
        locale=locale,
    )
    if refusal is not None:
        await reply_rich(
            msg,
            refusal,
            log_label="execute_resetwarns rank-refusal",
        )
        return
    # * Repeat the gate immediately before the clear, mirroring unwarn: a
    # * demotion landing across the awaits above must not let the clear run.
    refusal = await guards.enforcement_refusal(
        admin.id,
        target_id,
        min_role="moderator",
        action="Resetwarns",
        locale=locale,
    )
    if refusal is not None:
        await reply_rich(
            msg,
            refusal,
            log_label="execute_resetwarns rank-refusal-final",
        )
        return
    removed = 0
    try:
        removed = await db.warns_db.clear_warns(target_id, chat_id)
    except Exception:
        log.exception("clear_warns failed for target=%d chat=%d", target_id, chat_id)
        await reply_rich(
            msg,
            replies.err_db_retry(locale, plain=True),
            log_label="execute_resetwarns DB-fail",
        )
        return
    if removed == 0:
        await reply_rich(
            msg,
            t(
                "warnings.none_clear.body",
                locale,
                user=Safe(identity.display_ref(target_id, target_name, locale=locale)),
            ),
            log_label="execute_resetwarns no-warns",
        )
        return
    log_text = resetwarns_log(
        target_id,
        target_name,
        admin.id,
        display_name(admin),
        removed,
        chat_id,
        chat_title,
    )
    results = await asyncio.gather(
        send_log(
            ctx.bot,
            log_text,
        ),
        reply_rich(
            msg,
            replies.outcome_card(
                t("warnings.cleared.title", locale, plain=True),
                [
                    (
                        t("checking.ban_info.table.user", locale, plain=True),
                        identity.display_ref(target_id, target_name, locale=locale),
                    ),
                    (
                        t("warnings.cleared.label", locale, plain=True),
                        str(removed),
                    ),
                ],
                locale,
            ),
        ),
        return_exceptions=True,
    )
    throw_if_cancelled(results)
    if isinstance(results[0], BaseException):
        # * This is a captured gather value, not an active exception; using
        # * log.exception here would attach a spurious "NoneType: None".
        log.error(
            "Reset-warns log send failed for target=%d: %s",
            target_id,
            results[0],
            exc_info=results[0],
        )


__all__ = ["execute_resetwarns", "execute_unwarn"]

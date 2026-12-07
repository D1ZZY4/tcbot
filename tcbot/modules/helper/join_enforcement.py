# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Join-enforcement notices and durable repair queueing."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from pyrogram import Client
from pyrogram.types import Chat, Message, User

from tcbot import cfg
from tcbot import database as db
from tcbot.database.types import as_int
from tcbot.modules.helper import buttons, identity
from tcbot.modules.helper.context import bot_identity, chat_id_of, display_name
from tcbot.modules.helper.locale import locale_for_user
from tcbot.modules.helper.rich.formats import code
from tcbot.modules.helper.rich.link import appeal_deep_link, message_link
from tcbot.modules.helper.rich.reply_msg import reply_rich_result
from tcbot.modules.helper.rich.send_msg import send_text
from tcbot.utils.dispatch import throw_if_cancelled
from tcbot.utils.i18n import Safe, t
from tcbot.utils.logger import get_logger

if TYPE_CHECKING:
    from collections.abc import Coroutine

    from tcbot.database.documents import ActiveMuteDoc, BanDoc

log = get_logger(__name__)


def _member_ref(member: User, locale: str) -> str:
    return identity.display_ref(
        member.id, display_name(member), member.username, locale
    )


async def _queue_join_repair(
    decision: BanDoc | ActiveMuteDoc, chat_id: int, user_id: int
) -> None:
    """Queue a durable apply when Telegram refused enforcement on join.

    The member is already in the chat, so leaving the failure in the log alone
    would keep an active ban or mute unenforced until an operator acts. A
    database outage while queueing is logged loudly; the original Telegram
    failure remains visible in the audit trail.
    """
    action_id = as_int(decision.get("id"))
    try:
        run_id = await db.moderation_delivery.queue_join_enforcement(action_id, chat_id)
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception(
            "Join repair queue failed for uid=%d in chat=%d", user_id, chat_id
        )
        return
    if run_id is None:
        log.warning(
            "Join repair not queued for uid=%d: decision %d is not actionable",
            user_id,
            action_id,
        )
        return
    log.info(
        "Queued join repair run %d for uid=%d in chat=%d", run_id, user_id, chat_id
    )


async def _shielded_repair(coro: Coroutine[Any, Any, None]) -> None:
    """Run a compensation write to completion after cancellation.

    The repair queueing is the only durable record that a cancelled
    enforcement may have landed, so a second cancellation during shutdown
    must not abort it. The shielded task keeps a strong reference here until
    it finishes; the caller re-raises its own cancellation afterwards.
    """
    task = asyncio.ensure_future(coro)
    try:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                if task.done():
                    break
    except Exception:
        # * The repair already logged its own ordinary failures; surface any
        # * escape here instead of replacing the caller's cancellation.
        log.exception("Join repair failed after cancellation")
        return
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        log.error("Join repair failed after cancellation: %s", exc, exc_info=exc)


async def _send_join_ban_notices(
    bot: Client,
    chat: Chat,
    member: User,
    ban: BanDoc,
    locale: str,
    *,
    reply_to: Message | None,
) -> None:
    """Send the group notice and target DM for a ban enforced on join.

    The group notice carries identity and links; the DM carries community,
    group and reason. A missing reference drops only its own button.
    """
    proof_id = int(ban.get("proof_message_id") or 0)
    log_id = int(ban.get("log_message_id") or 0)
    proof_chat, proof_thread = cfg.proofs
    logs_chat, logs_thread = cfg.logs
    log_url = message_link(logs_chat, log_id, logs_thread) if log_id else None
    proof_url = message_link(proof_chat, proof_id, proof_thread) if proof_id else None
    ban_id = str(ban.get("ban_id") or "")
    # * The bot identity and the member's DM locale are independent reads.
    identity_r, dm_locale_r = await asyncio.gather(
        bot_identity(bot), locale_for_user(member.id), return_exceptions=True
    )
    throw_if_cancelled((identity_r, dm_locale_r))
    if isinstance(identity_r, BaseException):
        raise identity_r
    if isinstance(dm_locale_r, BaseException):
        raise dm_locale_r
    bot_username = identity_r.username or ""
    dm_locale = dm_locale_r
    appeal_url = (
        appeal_deep_link(bot_username, ban_id) if bot_username and ban_id else None
    )
    keyboard = buttons.join_ban_btn(log_url, proof_url, appeal_url, locale)
    group_text = t(
        "greeting.notice.banned_group",
        locale,
        user=Safe(_member_ref(member, locale)),
        uid=Safe(code(str(member.id))),
        # * The template labels first and last name separately, so this row
        # * stays the given name even though display_name() now composes both.
        first=member.first_name or "-",
        last=member.last_name or "-",
        username=f"@{member.username}" if member.username else "-",
        ban=Safe(code(ban_id)) if ban_id else "-",
    )
    # * Build both sends after the last await so cancellation cannot abandon one.
    group_send = (
        reply_rich_result(reply_to, group_text, reply_markup=keyboard)
        if reply_to is not None
        else send_text(bot, chat_id_of(chat), group_text, reply_markup=keyboard)
    )
    dm_text = t(
        "greeting.notice.banned_dm",
        dm_locale,
        community=cfg.community_name,
        group=chat.title or str(chat_id_of(chat)),
        reason=ban.get("reason") or "-",
        ban=Safe(code(ban_id)) if ban_id else "-",
    )
    dm_send = send_text(
        bot,
        member.id,
        dm_text,
        reply_markup=buttons.join_ban_btn(log_url, proof_url, appeal_url, dm_locale),
    )
    group_result, dm_result = await asyncio.gather(
        group_send,
        dm_send,
        return_exceptions=True,
    )
    throw_if_cancelled((group_result, dm_result))
    if isinstance(group_result, BaseException):
        log.warning(
            "Join ban group notice failed for uid=%d in chat=%d: %s",
            member.id,
            chat_id_of(chat),
            group_result,
        )
    if isinstance(dm_result, BaseException):
        log.debug(
            "Join ban DM failed for uid=%d in chat=%d: %s",
            member.id,
            chat_id_of(chat),
            dm_result,
        )


_REPAIR_REASON: str = "Fail-closed removal: rejoin could not be delivered"


async def _repair_failed_removal(chat_id: int, user_id: int, source: str) -> None:
    """Record and queue the rejoin that a fail-closed removal could not finish.

    Both writes are best effort: they run while the ban store may still be
    down, and an outage here must not hide the original removal failure. Once
    the database is reachable, the queued reconcile run finishes the unban and
    the failed kick stays visible in the moderation history.
    """
    try:
        action_id = await db.kicks_db.log_repair_kick(
            user_id, chat_id, cfg.initial_owner_id, _REPAIR_REASON
        )
        await db.moderation_delivery.queue_kick_unban_repair(
            action_id, chat_id, cfg.initial_owner_id
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception(
            "Fail-closed repair queue failed on %s for uid=%d in chat=%d",
            source,
            user_id,
            chat_id,
        )

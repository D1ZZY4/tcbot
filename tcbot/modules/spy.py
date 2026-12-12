# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs
# © Copyright 2026 putraaxzy

"""spy handler: list the connected groups a user is currently a member of."""

from __future__ import annotations

import asyncio
from io import BytesIO
from typing import TYPE_CHECKING

from pyrogram.enums import ChatMemberStatus
from pyrogram.types import InputMediaPhoto, InputRichMessageMedia

from tcbot import cfg
from tcbot import database as db
from tcbot.modules.helper import decorators, extraction, guards
from tcbot.modules.helper.guards import StaffAccess
from tcbot.modules.helper.handlers import MessageHandler
from tcbot.modules.helper.identity import display_ref
from tcbot.modules.helper.locale import locale_for_update
from tcbot.modules.helper.menus import replies
from tcbot.modules.helper.rich.formats import code, footer, panel_header, paragraph
from tcbot.modules.helper.rich.list import bullet_list
from tcbot.modules.helper.rich.media import photo
from tcbot.modules.helper.rich.reply_msg import reply_rich
from tcbot.utils.dispatch import fan_out, is_benign_telegram_error, throw_if_cancelled
from tcbot.utils.i18n import Safe, t
from tcbot.utils.logger import get_logger
from tcbot.utils.prefixes import build_prefixed_filters, parse_cmd_args
from tcbot.utils.text import esc
from tcbot.utils.transport import TELEGRAM_ACTION_TIMEOUT, TELEGRAM_LOOKUP_TIMEOUT

if TYPE_CHECKING:
    from pyrogram import Client
    from pyrogram.types import ChatMember

    from tcbot.modules.helper.context import Ctx

log = get_logger(__name__)

__module_name__ = "Spy"


def get_help(locale: str | None = None) -> replies.HelpEntry:
    """Build this module's help entry in the given locale."""
    return replies.module_help(
        locale,
        name=__module_name__,
        overview=t("spy.help.overview", locale),
        commands=t("spy.help.commands.body", locale),
        who=replies.perm_moderator_above(locale, plain=False),
        where=replies.context_bot_or_group(locale),
        details=[("/spy", t("spy.help.spy.body", locale))],
        examples=t("spy.help.examples.body", locale),
    )


__help__: replies.HelpEntry = get_help()


def is_present(member: ChatMember) -> bool:
    """Return True when ``member`` is currently inside the chat."""
    if member.status == ChatMemberStatus.RESTRICTED:
        return bool(member.is_member)
    return member.status in (
        ChatMemberStatus.OWNER,
        ChatMemberStatus.ADMINISTRATOR,
        ChatMemberStatus.MEMBER,
    )


async def _get_member(bot: Client, chat_id: int, user_id: int) -> ChatMember:
    async with asyncio.timeout(TELEGRAM_LOOKUP_TIMEOUT):
        return await bot.get_chat_member(chat_id, user_id)


async def profile_photo(bot: Client, user_id: int) -> InputRichMessageMedia | None:
    """Return the user's current profile photo ready to attach, or None."""
    try:
        async with asyncio.timeout(TELEGRAM_ACTION_TIMEOUT):
            async for chat_photo in bot.get_chat_photos(user_id, limit=1):
                # This file id only allows a download, so the bytes are re-uploaded.
                data = await bot.download_media(chat_photo.big_file_id, in_memory=True)
                if isinstance(data, BytesIO):
                    return InputRichMessageMedia(id="pp", media=InputMediaPhoto(data))
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.debug("profile photo of %d unavailable: %s", user_id, exc)
    return None


async def memberships(
    bot: Client, user_id: int
) -> tuple[list[dict[str, object]], int, int]:
    """Return (groups the user is in, groups checked, groups unreadable)."""
    groups = db.groups_db.with_primary_groups(
        await db.groups_db.active_groups(), (cfg.main_group,)
    )
    results = await fan_out([_get_member(bot, g["chat_id"], user_id) for g in groups])
    throw_if_cancelled(results)

    found = []
    unchecked = 0
    for group, result in zip(groups, results, strict=True):
        if not isinstance(result, BaseException):
            if is_present(result):
                found.append(group)
        elif not is_benign_telegram_error(result):
            # Not a participant is a real answer. Anything else is unknown.
            unchecked += 1
    return found, len(groups), unchecked


@decorators.ratelimiter(decorators.THROTTLE_FEDERATION)
@decorators.log_execution
async def cmd_spy(ctx: Ctx) -> None:
    """List the connected groups the target is a member of."""
    msg = ctx.effective_message
    if msg is None:
        return
    user = ctx.effective_user
    # * Locale and staff access read different stores independently, so
    # * they settle together; failures keep propagating as before.
    locale_r, access_r = await asyncio.gather(
        locale_for_update(ctx),
        guards.staff_access(user.id if user else None, min_role="moderator"),
        return_exceptions=True,
    )
    throw_if_cancelled((locale_r, access_r))
    if isinstance(locale_r, BaseException):
        raise locale_r
    if isinstance(access_r, BaseException):
        raise access_r
    locale = locale_r
    access = access_r
    if access is StaffAccess.DENIED:
        await reply_rich(msg, replies.refuse_rank_insufficient(locale, plain=True))
        return
    if access is not StaffAccess.ALLOWED:
        await reply_rich(msg, replies.refuse_role_lookup(locale, plain=True))
        return

    target_id, target_name = await extraction.extract_target(
        ctx, parse_cmd_args(msg.text), ctx.bot, prefer_explicit=True
    )
    if not target_id:
        await reply_rich(msg, replies.err_cannot_resolve(locale, plain=True))
        return

    # * The avatar depends only on the target, so it fetches alongside the
    # * membership fan-out instead of after it.
    memberships_r, avatar_r = await asyncio.gather(
        memberships(ctx.bot, target_id),
        profile_photo(ctx.bot, target_id),
        return_exceptions=True,
    )
    throw_if_cancelled((memberships_r, avatar_r))
    if isinstance(memberships_r, BaseException):
        raise memberships_r
    found, total, unchecked = memberships_r
    if isinstance(avatar_r, BaseException):
        log.debug("profile photo of %d unavailable: %s", target_id, avatar_r)
        avatar = None
    else:
        avatar = avatar_r
    # * A private-chat panel cannot use a tg://user mention button: only a
    # * known username becomes a button there, every other id is its label.
    _raw_chat_type = getattr(getattr(ctx, "effective_chat", None), "type", None)
    _chat_type = getattr(_raw_chat_type, "value", _raw_chat_type)
    user_ref = Safe(
        display_ref(
            target_id,
            target_name,
            locale=locale,
            mention_url=_chat_type != "private",
        )
    )

    text = photo("tg://photo?id=pp") if avatar else ""
    text += panel_header(t("spy.result.title", locale, plain=True), cfg.community_name)
    text += paragraph(
        t("spy.result.summary", locale, user=user_ref, found=len(found), total=total)
    )
    if found:
        text += bullet_list(
            [esc(g["title"] or "") or code(g["chat_id"]) for g in found]
        )
    else:
        text += paragraph(t("spy.result.none", locale))
    if unchecked:
        text += footer(
            t("spy.result.unchecked", locale, plain=True, unchecked=unchecked)
        )
    await reply_rich(msg, text, log_label="spy", media=[avatar] if avatar else None)


__handlers__ = [MessageHandler(build_prefixed_filters("spy"), cmd_spy)]

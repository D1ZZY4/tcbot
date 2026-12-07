# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Start command handler and main-menu callback handlers."""

from __future__ import annotations

import asyncio
from typing import Any

from pyrogram.types import CallbackQuery

from tcbot import cfg
from tcbot import database as db
from tcbot.modules.helper import buttons, decorators
from tcbot.modules.helper.context import Ctx, chat_id_of
from tcbot.modules.helper.handlers import CallbackQueryHandler, MessageHandler
from tcbot.modules.helper.locale import locale_for_update
from tcbot.modules.helper.menus import replies
from tcbot.modules.helper.menus.info import (
    about_msg,
    about_section_labels,
    render_groups,
)
from tcbot.modules.helper.rich.edit_msg import ack_and_render, answer_ack, safe_edit_cb
from tcbot.modules.helper.rich.formats import divider, highlight, page_title, quote
from tcbot.modules.helper.rich.list import bullet_list
from tcbot.modules.helper.rich.reply_msg import reply_rich
from tcbot.modules.helper.rich.style import italic
from tcbot.utils.dispatch import throw_if_cancelled
from tcbot.utils.i18n import Safe, t
from tcbot.utils.logger import get_logger
from tcbot.utils.prefixes import build_prefixed_filters
from tcbot.utils.text import esc

log = get_logger(__name__)


# ────────────────────────── Start Message ───────────────────────── #


def _start_blocks(botname: str, locale: str | None, *, private: bool) -> str:
    """Build the welcome card from real rich blocks in the requested locale.

    All prose lives in the catalog. The fragments built here are pre-formatted
    rich HTML so the template can keep the order without double escaping.
    """
    if private:
        title_key = "start.private.title"
        intro_key = "start.private.intro"
        hint_key = "start.private.hint"
        body_key = "start.private.body"
    else:
        title_key = "start.group.title"
        intro_key = "start.group.intro"
        hint_key = "start.group.hint"
        body_key = "start.group.body"
    title = page_title(t(title_key, locale, botname=botname, plain=True))
    intro = quote(esc(t(intro_key, locale, community=cfg.community_name, plain=True)))
    fragments: dict[str, Any] = {
        "title": Safe(title),
        "divider": Safe(divider()),
        "intro": Safe(intro),
    }
    if private:
        fragments["capabilities"] = Safe(
            bullet_list(
                [
                    t("start.private.cap_bans", locale),
                    t("start.private.cap_mutes", locale),
                    t("start.private.cap_kicks", locale),
                    t("start.private.cap_moderation", locale),
                ]
            )
        )
        fragments["usage"] = Safe(
            highlight(t("start.private.usage", locale, plain=True))
        )
    fragments["hint"] = Safe(italic(t(hint_key, locale, plain=True)))
    return t(body_key, locale, **fragments)


def _private_start_text(botname: str, locale: str | None = None) -> str:
    """Build the PM start message for the given plain-text bot display name."""
    return _start_blocks(botname, locale, private=True)


def _group_start_text(botname: str, locale: str | None = None) -> str:
    """Build the group start message for the given plain-text bot display name."""
    return _start_blocks(botname, locale, private=False)


# ──────────────────────── Command Handlers ──────────────────────── #


@decorators.ratelimiter(decorators.THROTTLE_READ)
@decorators.log_execution
async def cmd_start(ctx: Ctx) -> None:
    """Respond to /start in private chats and groups.

    In group context sends a minimal message with a PM deep-link. In private
    context dispatches to the relevant info handler when a deep-link argument is
    present (``ban_<id>``), otherwise shows the full welcome message.
    """
    msg = ctx.effective_message
    chat = ctx.effective_chat
    if msg is None or chat is None:
        return

    text = (msg.text or "").strip()
    parts = text.split(None, 1)
    arg = parts[1].strip() if len(parts) > 1 else ""
    # * The cached own identity and the reader's locale are independent; one
    # * cold locale lookup used to sit entirely in front of the first reply.
    identity_r, locale_r = await asyncio.gather(
        ctx.bot_identity(), locale_for_update(ctx), return_exceptions=True
    )
    throw_if_cancelled((identity_r, locale_r))
    if isinstance(locale_r, BaseException):
        raise locale_r
    if isinstance(identity_r, BaseException):
        raise identity_r
    identity, locale = identity_r, locale_r
    botname = identity.first_name or ""

    # * Kurigram reports a forum-enabled supergroup with the "forum" value.
    if getattr(chat.type, "value", chat.type) in ("group", "supergroup", "forum"):
        bot_username = identity.username or ""
        await reply_rich(
            msg,
            _group_start_text(botname, locale),
            log_label="cmd_start group",
            reply_markup=buttons.group_start_btn(bot_username, locale),
        )
        return

    if arg == "about":
        await reply_rich(
            msg,
            about_msg(locale),
            log_label="cmd_start about",
            reply_markup=buttons.about_sections_btn(
                about_section_labels(locale), locale
            ),
        )
        return

    # * appeal<ban_id> deep links are handled by the ConversationHandler in appeals.py
    await reply_rich(
        msg,
        _private_start_text(botname, locale),
        log_label="cmd_start PM",
        reply_markup=buttons.main_menu_btn(locale),
    )


# ──────────────────────── Callback Handlers ─────────────────────── #


@decorators.ratelimiter(decorators.THROTTLE_CALLBACK)
@decorators.log_execution
async def on_back_to_start(ctx: Ctx) -> None:
    """Return to the main menu when the Back button is tapped in a sub-menu."""
    q = ctx.callback_query
    if q is None:
        return

    async def _load() -> tuple[str, Any]:
        # * The cached own identity and the reader's locale are independent.
        identity_r, locale_r = await asyncio.gather(
            ctx.bot_identity(), locale_for_update(ctx), return_exceptions=True
        )
        throw_if_cancelled((identity_r, locale_r))
        if isinstance(locale_r, BaseException):
            raise locale_r
        if isinstance(identity_r, BaseException):
            raise identity_r
        identity, locale = identity_r, locale_r
        botname = identity.first_name or ""
        return _private_start_text(botname, locale), buttons.main_menu_btn(locale)

    await ack_and_render(q, _load())


async def _show_groups(q: CallbackQuery, ctx: Ctx, *, detailed: bool) -> None:
    """Shared renderer for all group-menu callbacks."""
    # * The acknowledgement, the locale, and active_groups() are independent;
    # * the tap is answered while the reads run.
    answer_r, locale_r, groups_r = await asyncio.gather(
        answer_ack(q),
        locale_for_update(ctx),
        db.groups_db.active_groups(),
        return_exceptions=True,
    )
    throw_if_cancelled((answer_r, locale_r, groups_r))
    if isinstance(locale_r, BaseException):
        raise locale_r
    locale = locale_r
    if isinstance(groups_r, BaseException):
        # * Never render an empty list from a failed read: during an outage
        # * that would claim no groups are connected. Keep the back keyboard
        # * so re-tapping the menu retries the fetch.
        log.warning("_show_groups groups fetch failed: %s", groups_r)
        await safe_edit_cb(
            q,
            replies.err_groups_load_failed(locale, plain=False),
            reply_markup=buttons.back_to_start_btn(locale),
            log_level="debug",
            log_label="_show_groups load-failed",
            catch_all=True,
        )
        return
    groups = groups_r
    if not groups:
        # * Already answered in the gather above; answering again would raise
        # * BadRequest (query already answered). Edit in place like the list
        # * branch below (the old msg.reply_text referenced an undefined name,
        # * so the empty state never rendered at all).
        await safe_edit_cb(
            q,
            # * Rich mode: this edit carries rich HTML, so the configured
            # * community name must be escaped rather than passed through raw.
            t(
                "groups.menu.empty",
                locale,
                community=cfg.community_name,
            ),
            reply_markup=buttons.back_to_start_btn(locale),
            log_level="debug",
            log_label="_show_groups no-groups",
            catch_all=True,
        )
        return
    await safe_edit_cb(
        q,
        render_groups(groups, detailed=detailed, locale=locale),
        reply_markup=buttons.groups_menu_btn(detailed=detailed, locale=locale),
        log_level="debug",
        log_label="_show_groups list",
        catch_all=True,
    )


@decorators.ratelimiter(decorators.THROTTLE_CALLBACK)
@decorators.log_execution
async def on_menu_groups(ctx: Ctx) -> None:
    """Show the connected-groups list in simple view from the start menu."""
    q = ctx.callback_query
    if q is None:
        return
    await _show_groups(q, ctx, detailed=False)


@decorators.ratelimiter(decorators.THROTTLE_CALLBACK)
@decorators.log_execution
async def on_menu_groups_details(ctx: Ctx) -> None:
    """Show the connected-groups list with full group IDs visible."""
    q = ctx.callback_query
    if q is None:
        return
    await _show_groups(q, ctx, detailed=True)


@decorators.ratelimiter(decorators.THROTTLE_CALLBACK)
@decorators.log_execution
async def on_close(ctx: Ctx) -> None:
    """Dismiss a read-only panel by deleting the message it lives on.

    Deletion is private-chat only: in a group any member can tap the
    button, and the panel carries no opener record to check the tap
    against, so a group tap is acknowledged and ignored instead of
    letting any member dismiss a shared staff panel.
    """
    q = ctx.callback_query
    if q is None:
        return
    await answer_ack(q)
    if q.message is None:
        return
    chat = getattr(q.message, "chat", None)
    if chat is None or getattr(chat.type, "value", chat.type) != "private":
        return
    try:
        await ctx.bot.delete_messages(chat_id_of(chat), q.message.id)
    except Exception as exc:
        log.debug("Close button could not delete the panel: %s", exc)


# ──────────────────────────── Handlers ──────────────────────────── #

_START_CMDS = build_prefixed_filters("start")

__handlers__ = [
    MessageHandler(_START_CMDS, cmd_start),
    CallbackQueryHandler(on_back_to_start, pattern=r"^back_to_start$"),
    CallbackQueryHandler(on_close, pattern=r"^close_msg$"),
    CallbackQueryHandler(on_menu_groups, pattern=r"^(menu_groups|menu_groups_simple)$"),
    CallbackQueryHandler(on_menu_groups_details, pattern=r"^menu_groups_details$"),
]

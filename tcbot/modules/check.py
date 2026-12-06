# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""checkme and check handlers: self ban status and comprehensive user-profile view."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from pyrogram.types import CallbackQuery, InlineKeyboardMarkup

from tcbot import cfg
from tcbot import database as db
from tcbot.modules.helper import buttons, decorators, extraction, guards
from tcbot.modules.helper.ban_info import build_ban_detail, build_ban_summary
from tcbot.modules.helper.context import Ctx, display_name
from tcbot.modules.helper.guards import StaffAccess
from tcbot.modules.helper.handlers import CallbackQueryHandler, MessageHandler
from tcbot.modules.helper.locale import locale_for_update
from tcbot.modules.helper.menus import replies
from tcbot.modules.helper.menus.check import Check
from tcbot.modules.helper.rich.edit_msg import (
    ack_and_render,
    answer_ack,
    answer_alert,
    callback_args,
    callback_numbers,
    cb_error_edit,
    safe_edit_cb,
)
from tcbot.modules.helper.rich.formats import (
    centered_text,
    divider,
    page_title,
    paragraph,
)
from tcbot.modules.helper.rich.reply_msg import reply_rich
from tcbot.modules.helper.rich.style import bold
from tcbot.utils.dispatch import throw_if_cancelled
from tcbot.utils.i18n import Safe, t
from tcbot.utils.logger import get_logger
from tcbot.utils.prefixes import build_prefixed_filters, parse_cmd_args

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from tcbot.database.documents import BanDoc

log = get_logger(__name__)


# ────────────────────── Module & Help Message ───────────────────── #

__module_name__ = "Check"


def get_help(locale: str | None = None) -> replies.HelpEntry:
    """Build this module's help entry in the given locale."""
    return replies.module_help(
        locale,
        name=__module_name__,
        overview=t("checking.help.overview", locale),
        commands=t("checking.help.commands.body", locale),
        who=replies.context_anyone(locale),
        where=replies.context_bot_or_group(locale),
        details=[
            ("/checkme", t("checking.help.checkme.body", locale)),
            ("/check", t("checking.help.check.body", locale)),
        ],
        examples=t("checking.help.examples.body", locale),
    )


__help__: replies.HelpEntry = get_help()


# ───────────────────────── Self-check (/checkme) ─────────────────────── #


async def _ban_id_from_query(q: CallbackQuery) -> str | None:
    """Parse the ban id from checkme callback data, answering on malformed taps."""
    args = callback_args(q, 2)
    if args is None:
        await answer_ack(q)
        return None
    return args[0]


async def _fetch_ban_for_callback(
    q: CallbackQuery, ban_id: str, ctx: Ctx, *, log_label: str
) -> tuple[str, BanDoc | None]:
    """Resolve the render locale and fetch the ban record together.

    The locale read and the ban fetch are independent, so they run in one
    gather. A failed ban read answers with the retry alert in the resolved
    locale and returns ``None`` (the live card stays untouched so the
    appeal button remains actionable); the caller answers the query
    before it edits on the success path, because an early ack would make
    the retry alert impossible to show. Cancellation always propagates.
    """
    locale_r, ban_r = await asyncio.gather(
        locale_for_update(ctx),
        db.bans_db.get_ban(ban_id),
        return_exceptions=True,
    )
    throw_if_cancelled((locale_r, ban_r))
    if isinstance(locale_r, BaseException):
        raise locale_r
    locale = locale_r
    if isinstance(ban_r, BaseException):
        log.warning("%s ban lookup failed for %s: %s", log_label, ban_id, ban_r)
        await answer_alert(q, t("checking.error.status_retry", locale, plain=True))
        return locale, None
    return locale, ban_r


@decorators.ratelimiter(decorators.THROTTLE_READ)
@decorators.log_execution
async def cmd_checkme(ctx: Ctx) -> None:
    """Show the caller's federation status (ban / staff role / clean record).

    Fetches the caller role and active ban in parallel. Returns
    role-aware replies for staff members and regular users.
    Provides an appeal deep-link when the caller is actively banned.
    """
    user = ctx.effective_user
    msg = ctx.effective_message
    if user is None or msg is None:
        return
    locale = await locale_for_update(ctx)
    # * Bots and the anonymous-admin placeholder hold no federation records;
    # * without this guard an anonymous-admin /checkme would get a misleading
    # * "You're clean" verdict for an ID that can never be banned or staffed.
    if user.is_bot:
        await reply_rich(
            msg,
            t("checking.error.bot_sender", locale, plain=True),
            log_label="checkme bot-sender",
        )
        return
    fname = display_name(user)

    # * No identity.classify() call: executor == target always yields
    # * kind="self", so its owner/admin branches could never fire. The
    # * effective role and the configured Owner flag classify staff below.
    user_role, ban, owner = await asyncio.gather(
        db.users_roles.get_effective_role(user.id),
        db.bans_db.get_active_ban(user.id),
        db.users_roles.is_owner(user.id),
        return_exceptions=True,
    )
    throw_if_cancelled((user_role, ban, owner))
    # * Never render a clean bill of health from a failed read: during an
    # * outage a coerced role would hide the caller's staff panel and a
    # * coerced ban would tell a banned user "You're clean". Fail closed with
    # * a retry notice for either lookup instead.
    if isinstance(user_role, BaseException) or isinstance(ban, BaseException):
        log.warning(
            "checkme lookup failed for user=%d: role=%s ban=%s", user.id, user_role, ban
        )
        await reply_rich(
            msg,
            t("checking.error.status_retry", locale, plain=True),
            log_label=f"checkme retry for user {user.id}",
        )
        return
    # * The configured Owner is staff even without a stored role assignment.
    # * A failed owner read is display enrichment only: the role read above
    # * already covers every assigned tier.
    if owner is True:
        user_role = "owner"

    # * If the caller has an active ban, ALWAYS show the ban summary with
    # * the appeal button -- even for staff. A banned staff member still
    # * needs the appeal link, and the staff-flavoured early-returns below
    # * would otherwise tell them "you're fine" while they are banned.
    if ban is not None:
        text, proof_link = await build_ban_summary(ban, user.id, fname, None, locale)
        await reply_rich(
            msg,
            text,
            log_label="checkme banned",
            reply_markup=buttons.checkme_ban_btn(
                (await ctx.bot_identity()).username or "",
                str(ban.get("ban_id", "")),
                proof_link,
                locale,
            ),
        )
        return

    status_title = page_title(
        t("checking.checkme.status_title", locale, plain=True),
        community=cfg.community_name,
    )
    if user_role in ("owner", "admin", "developer", "moderator"):
        role_label = db.users_roles.role_label(user_role)
        text = "\n".join(
            (
                status_title,
                divider(),
                centered_text(
                    bold(t("checking.checkme.staff_badge", locale, plain=True)),
                    raw=True,
                ),
                paragraph(
                    t(
                        "checking.checkme.staff_body",
                        locale,
                        community=Safe(bold(cfg.community_name)),
                        role=Safe(bold(role_label)),
                    )
                ),
            )
        )
        await reply_rich(
            msg,
            text,
            log_label=f"checkme staff for user {user.id}",
        )
        return

    # * ban is None on this path: the active-ban branch above always returns.
    text = "\n".join(
        (
            status_title,
            divider(),
            centered_text(
                bold(t("checking.checkme.clean_badge", locale, plain=True)),
                raw=True,
            ),
            paragraph(
                t(
                    "checking.checkme.clean_body",
                    locale,
                    community=Safe(bold(cfg.community_name)),
                )
            ),
        )
    )
    await reply_rich(
        msg,
        text,
        log_label=f"checkme clean for user {user.id}",
    )


@decorators.ratelimiter(decorators.THROTTLE_CALLBACK)
@decorators.log_execution
async def on_checkme_detail(ctx: Ctx) -> None:
    """Show detailed ban information from the /checkme ban card.

    Fetches the ban record, answers the query and builds the detail view in
    parallel, then edits the message to the full detail card with a back button.
    """
    q = ctx.callback_query
    if q is None:
        return
    ban_id = await _ban_id_from_query(q)
    if ban_id is None:
        return
    locale, ban = await _fetch_ban_for_callback(
        q, ban_id, ctx, log_label="checkme_detail"
    )
    if ban is None:
        return
    # * Crafted taps on another user's card must not render it.
    if ban.get("target_user_id", 0) != q.from_user.id:
        log.debug("checkme_detail ownership mismatch ban=%s", ban_id)
        await answer_ack(q)
        return
    if not ban.get("is_active"):
        await answer_ack(q)
        await cb_error_edit(
            q,
            t("checking.error.ban_inactive", locale, plain=True),
            log_label="checkme_detail error",
        )
        return

    # * Acknowledge before building: the retry alert path above owns the
    # * failure branches, so the success path answers first and builds after.
    await answer_ack(q)
    text, proof_link = await build_ban_detail(ban, locale=locale)
    # * The detail card is a normal navigation, not a refusal: it keeps the
    # * back keyboard and renders as rich HTML like every other card.
    await safe_edit_cb(
        q,
        text,
        reply_markup=buttons.checkme_detail_back_btn(ban_id, proof_link, locale),
    )


@decorators.ratelimiter(decorators.THROTTLE_CALLBACK)
@decorators.log_execution
async def on_checkme_back(ctx: Ctx) -> None:
    """Return to the ban summary card from the detail view.

    Fetches the ban record, answers the query and resolves display names in
    parallel, then edits the message back to the summary card with the appeal
    and detail keyboard.
    """
    q = ctx.callback_query
    if q is None:
        return
    ban_id = await _ban_id_from_query(q)
    if ban_id is None:
        return
    locale, ban = await _fetch_ban_for_callback(
        q, ban_id, ctx, log_label="checkme_back"
    )
    if ban is None:
        return
    if ban.get("target_user_id", 0) != q.from_user.id:
        log.debug("checkme_back ownership mismatch ban=%s", ban_id)
        await answer_ack(q)
        return
    if not ban.get("is_active"):
        await answer_ack(q)
        await cb_error_edit(
            q,
            t("checking.error.ban_inactive", locale, plain=True),
            log_label="checkme_back error",
        )
        return

    uid = ban.get("target_user_id", 0)
    aid = ban.get("actor_user_id", 0)
    admin_fallback = t("checking.profile.admin_fallback", locale, plain=True)
    # * The acknowledgement joins the name reads: the tapper stops waiting
    # * while the summary is built, and a build failure still propagates.
    _ack_r, fname, admin_fname = await asyncio.gather(
        answer_ack(q),
        db.users_cache.get_first_name(uid, ""),
        db.users_cache.get_first_name(aid, admin_fallback),
        return_exceptions=True,
    )
    throw_if_cancelled((_ack_r, fname, admin_fname))
    if isinstance(fname, BaseException):
        fname = ""
    if isinstance(admin_fname, BaseException):
        admin_fname = admin_fallback
    text, proof_link = await build_ban_summary(ban, uid, fname, admin_fname, locale)
    await safe_edit_cb(
        q,
        text,
        reply_markup=buttons.checkme_ban_btn(
            (await ctx.bot_identity()).username or "", ban_id, proof_link, locale
        ),
    )


# ───────────────────────── Profile (/check) ────────────────────────── #


async def _gated_locale(ctx: Ctx, q: CallbackQuery) -> str | None:
    """Resolve locale and moderator access together for /check surfaces.

    History drill-downs are staff surfaces like ``/warns`` and the stats
    ban lists, so a non-staff tap is refused with one alert and no render.
    The locale and access reads are independent and run in one gather.
    """
    tapper = ctx.effective_user
    locale_r, access_r = await asyncio.gather(
        locale_for_update(ctx),
        guards.staff_access(
            tapper.id if tapper is not None else None, min_role="moderator"
        ),
        return_exceptions=True,
    )
    throw_if_cancelled((locale_r, access_r))
    if isinstance(locale_r, BaseException):
        raise locale_r
    locale = locale_r
    if access_r is StaffAccess.ALLOWED:
        return locale
    # * A failed lookup (including a captured exception) is a retry, never a
    # * rank denial; only a proven insufficient tier is a denial.
    if access_r is StaffAccess.DENIED:
        await answer_alert(q, replies.refuse_rank_insufficient(locale, plain=True))
    else:
        await answer_alert(q, replies.refuse_role_lookup(locale, plain=True))
    return None


@decorators.ratelimiter(decorators.THROTTLE_READ)
@decorators.log_execution
async def cmd_check(ctx: Ctx) -> None:
    """Show a comprehensive profile (identity + bans + warns + kicks + mutes + appeals)."""
    msg = ctx.effective_message
    if msg is None:
        return
    user = ctx.effective_user
    locale_r, access_r = await asyncio.gather(
        locale_for_update(ctx),
        guards.staff_access(
            user.id if user is not None else None, min_role="moderator"
        ),
        return_exceptions=True,
    )
    throw_if_cancelled((locale_r, access_r))
    if isinstance(locale_r, BaseException):
        raise locale_r
    locale = locale_r
    if access_r is not StaffAccess.ALLOWED:
        notice = (
            replies.refuse_rank_insufficient(locale, plain=True)
            if access_r is StaffAccess.DENIED
            else replies.refuse_role_lookup(locale, plain=True)
        )
        await reply_rich(msg, notice, log_label="check access-denied")
        return
    args = parse_cmd_args(msg.text)
    # * Read-only view: a typed target always beats the quoted message,
    # * so /check shows who was asked about, never who was quoted. When
    # * the arg resolves to nobody, the reply target still stands.
    target_id, target_fname = await extraction.extract_target(
        ctx, args, ctx.bot, prefer_explicit=True
    )
    if not target_id:
        await reply_rich(
            msg,
            replies.err_cannot_resolve(locale, plain=True),
            log_label="check resolve-fail",
        )
        return

    # * Refresh cache with whatever we just resolved so future renders
    # * have a real name. Skip when the resolved name is a bare numeric ID
    # * (extract_target fell back to str(target_id) because bot.get_chat
    # * returned nothing) -- in that case Check.profile renders the localized
    # * unknown label and the background identity refresh repairs the profile
    # * for the next read.
    # * The refresh only writes when the name actually changed: an
    # * unconditional write cost a database round trip and evicted the
    # * mention cache on every /check.
    if target_fname and not db.users_cache.is_placeholder_name(target_fname):
        try:
            await db.users_cache.refresh_display_name(target_id, target_fname)
        except Exception as exc:
            log.debug("users_cache upsert failed for %d: %s", target_id, exc)

    text, kb = await Check.profile(
        ctx.bot,
        target_id,
        executor_id=user.id if user is not None else None,
        locale=locale,
    )
    await reply_rich(
        msg, text, log_label=f"check for target={target_id}", reply_markup=kb
    )


@decorators.ratelimiter(decorators.THROTTLE_CALLBACK_DEEP)
@decorators.log_execution
async def on_check_main(ctx: Ctx) -> None:
    """Render the top-level profile summary for the checked user."""
    q = ctx.callback_query
    if q is None:
        return
    numbers = callback_numbers(q, 2)
    if numbers is None:
        await answer_ack(q)
        return
    target_id = numbers[0]
    tapper = ctx.effective_user
    locale = await _gated_locale(ctx, q)
    if locale is None:
        return
    await ack_and_render(
        q,
        Check.profile(
            ctx.bot,
            target_id,
            executor_id=tapper.id if tapper is not None else None,
            locale=locale,
        ),
    )


# ─────────────────────── Paged history lists ───────────────────────── #
# * The drill-down lists of the check card share one entry sequence:
# * parse the page payload, answer a malformed payload, and render the
# * list. One owner keeps a stale button from reaching a handler that
# * did not guard the payload shape.


async def _render_paged_list(
    ctx: Ctx,
    render: Callable[
        [int, int, str | None], Awaitable[tuple[str, InlineKeyboardMarkup]]
    ],
) -> None:
    """Render one paged history list of the checked user."""
    q = ctx.callback_query
    if q is None:
        return
    numbers = callback_numbers(q, 3)
    if numbers is None:
        await answer_ack(q)
        return
    target_id, page = numbers
    locale = await _gated_locale(ctx, q)
    if locale is None:
        return
    await ack_and_render(q, render(target_id, page, locale))


@decorators.ratelimiter(decorators.THROTTLE_CALLBACK_DEEP)
@decorators.log_execution
async def on_check_bans(ctx: Ctx) -> None:
    """Render a paginated list for the checked user."""
    await _render_paged_list(ctx, Check.bans_list)


@decorators.ratelimiter(decorators.THROTTLE_CALLBACK_DEEP)
@decorators.log_execution
async def on_check_ban_item(ctx: Ctx) -> None:
    """Render the full detail view for a single federation ban record."""
    q = ctx.callback_query
    if q is None:
        return
    args = callback_args(q, 3)
    if args is None:
        await answer_ack(q)
        return
    try:
        target_id = int(args[0])
    except ValueError:
        await answer_ack(q)
        return
    ban_id = args[1]
    locale = await _gated_locale(ctx, q)
    if locale is None:
        return
    await ack_and_render(q, Check.ban_detail(target_id, ban_id, locale))


@decorators.ratelimiter(decorators.THROTTLE_CALLBACK_DEEP)
@decorators.log_execution
async def on_check_warns(ctx: Ctx) -> None:
    """Render the per-group warning summary for the checked user."""
    q = ctx.callback_query
    if q is None:
        return
    numbers = callback_numbers(q, 2)
    if numbers is None:
        await answer_ack(q)
        return
    target_id = numbers[0]
    locale = await _gated_locale(ctx, q)
    if locale is None:
        return
    await ack_and_render(q, Check.warns_by_group(target_id, locale))


@decorators.ratelimiter(decorators.THROTTLE_CALLBACK_DEEP)
@decorators.log_execution
async def on_check_warn_chat(ctx: Ctx) -> None:
    """Render a paginated list of warnings for the checked user in a specific group."""
    q = ctx.callback_query
    if q is None:
        return
    numbers = callback_numbers(q, 4)
    if numbers is None:
        await answer_ack(q)
        return
    target_id, chat_id, page = numbers
    locale = await _gated_locale(ctx, q)
    if locale is None:
        return
    await ack_and_render(
        q,
        Check.warns_in_group(target_id, chat_id, page, locale),
    )


@decorators.ratelimiter(decorators.THROTTLE_CALLBACK_DEEP)
@decorators.log_execution
async def on_check_kicks(ctx: Ctx) -> None:
    """Render a paginated list for the checked user."""
    await _render_paged_list(ctx, Check.kicks_list)


@decorators.ratelimiter(decorators.THROTTLE_CALLBACK_DEEP)
@decorators.log_execution
async def on_check_mutes(ctx: Ctx) -> None:
    """Render a paginated list for the checked user."""
    await _render_paged_list(ctx, Check.mutes_list)


@decorators.ratelimiter(decorators.THROTTLE_CALLBACK_DEEP)
@decorators.log_execution
async def on_check_appeals(ctx: Ctx) -> None:
    """Render a paginated list for the checked user."""
    await _render_paged_list(ctx, Check.appeals_list)


# ──────────────────────────── Handlers ──────────────────────────── #

_CHECKME_CMDS = build_prefixed_filters("checkme") | build_prefixed_filters("cme")
_CHECK_CMDS = build_prefixed_filters("check") | build_prefixed_filters("c")

__handlers__ = [
    MessageHandler(_CHECKME_CMDS, cmd_checkme),
    MessageHandler(_CHECK_CMDS, cmd_check),
    CallbackQueryHandler(on_checkme_detail, pattern=r"^checkme_detail:"),
    CallbackQueryHandler(on_checkme_back, pattern=r"^checkme_back:"),
    CallbackQueryHandler(on_check_main, pattern=r"^check_main:\d+$"),
    CallbackQueryHandler(on_check_bans, pattern=r"^check_bans:\d+:\d+$"),
    CallbackQueryHandler(on_check_ban_item, pattern=r"^check_ban_item:\d+:[a-z0-9]+$"),
    CallbackQueryHandler(on_check_warns, pattern=r"^check_warns:\d+$"),
    CallbackQueryHandler(
        on_check_warn_chat, pattern=r"^check_warn_chat:\d+:-?\d+:\d+$"
    ),
    CallbackQueryHandler(on_check_kicks, pattern=r"^check_kicks:\d+:\d+$"),
    CallbackQueryHandler(on_check_mutes, pattern=r"^check_mutes:\d+:\d+$"),
    CallbackQueryHandler(on_check_appeals, pattern=r"^check_appeals:\d+:\d+$"),
]

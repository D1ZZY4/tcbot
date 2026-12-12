# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""``/tcstats`` command and callback handlers: federation-wide overview and drill-downs."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from pyrogram import ContinuePropagation, filters
from pyrogram.types import CallbackQuery, InlineKeyboardMarkup, Message

from tcbot.modules.helper import buttons, decorators, guards
from tcbot.modules.helper.context import Ctx, chat_id_of
from tcbot.modules.helper.handlers import CallbackQueryHandler, MessageHandler
from tcbot.modules.helper.locale import locale_for_update
from tcbot.modules.helper.menus import replies
from tcbot.modules.helper.menus.stats import Stats
from tcbot.modules.helper.menus.stats.search import (
    CAPPED_KEY,
    CHAT_KEY,
    MSG_KEY,
    RESULTS_KEY,
    SEARCH_DEADLINE_KEY,
    SEARCH_KEY,
    SEARCH_QUERY_MAX,
)
from tcbot.modules.helper.rich.edit_msg import (
    ack_and_render,
    answer_ack,
    answer_alert,
    answer_and_edit,
    callback_numbers,
    safe_edit_message,
)
from tcbot.modules.helper.rich.reply_msg import reply_rich
from tcbot.modules.helper.rich.send_msg import send_text
from tcbot.utils.dispatch import throw_if_cancelled
from tcbot.utils.i18n import t
from tcbot.utils.logger import get_logger
from tcbot.utils.prefixes import ALL_PREFIXES_CMD_FILTER, build_prefixed_filters
from tcbot.utils.time_and_date import monotonic

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from tcbot.database.users_roles import RoleName

log = get_logger(__name__)


__module_name__ = "Stats"


def get_help(locale: str | None = None) -> replies.HelpEntry:
    """Build this module's help entry in the given locale."""
    return replies.module_help(
        locale,
        name=__module_name__,
        overview=t("stats.help.overview", locale),
        commands=t("stats.help.commands.body", locale),
        who=replies.context_anyone(locale),
        where=replies.context_bot_or_group(locale),
        what=t("stats.help.what.body", locale),
        target=False,
        details=[
            (
                t("stats.help.drills.title", locale, plain=True),
                t("stats.help.drills.body", locale),
            )
        ],
        examples=t("stats.help.examples.body", locale),
    )


__help__: replies.HelpEntry = get_help()


async def _ack_stats(
    q: CallbackQuery,
    data_coro: Awaitable[tuple[str, InlineKeyboardMarkup | None]],
    locale: str,
) -> None:
    """Render a stats pane, or a localized error card when enrichment fails."""
    await ack_and_render(
        q,
        data_coro,
        fallback=(t("stats.error.db_fail", locale), buttons.stats_back_btn(locale)),
    )


# ────────────────────────── Command entry ────────────────────────── #


async def _gated_locale(
    q: CallbackQuery,
    ctx: Ctx,
    user_id: int | None,
    *,
    min_role: RoleName,
    denial: Callable[[str | None], str],
) -> str | None:
    """Return the render locale when the tapper may open a gated stats pane.

    ``min_role`` names the lowest rank that passes; the shared gate owns
    the comparison so the rank table stays the single source of truth.
    The locale and the access reads are independent, so they run together
    and the tapper waits one round trip. The single callback answer stays
    reserved for the denial alert or the render acknowledgement, never
    both. A lookup outage fails closed with a retry alert; cancellation
    propagates.
    """
    locale_r, access_r = await asyncio.gather(
        locale_for_update(ctx),
        guards.staff_access(user_id, min_role=min_role),
        return_exceptions=True,
    )
    throw_if_cancelled((locale_r, access_r))
    if isinstance(locale_r, BaseException):
        raise locale_r
    locale = locale_r
    if (
        isinstance(access_r, BaseException)
        or access_r is guards.StaffAccess.LOOKUP_FAILED
    ):
        if isinstance(access_r, BaseException):
            log.warning("stats pane access check failed: %s", access_r)
        await answer_alert(q, t("stats.error.access_retry", locale, plain=True))
        return None
    if access_r is not guards.StaffAccess.ALLOWED:
        await answer_alert(q, denial(locale))
        return None
    return locale


async def _require_owner_list(
    q: CallbackQuery, user_id: int | None, ctx: Ctx
) -> str | None:
    """Return the render locale when the tapper may open the Users list.

    Owner only: the list carries every cached user ID. A denied
    tapper gets the Owner-only alert and ``None``. Lookup outages fail
    closed with a retry alert; cancellation propagates.
    """
    return await _gated_locale(
        q,
        ctx,
        user_id,
        min_role="owner",
        denial=lambda loc: replies.perm_owner_only(loc, plain=True),
    )


async def _require_staff_pane(q: CallbackQuery, ctx: Ctx) -> str | None:
    """Return the render locale when the tapper may open a staff pane.

    The staff roster, the connected-group list, and the federation ban
    list enumerate federation-wide records, so they stay behind the staff
    gate. The overview counts stay public. A denied tapper gets the
    staff-only alert and ``None``.
    """
    tapper = ctx.effective_user
    return await _gated_locale(
        q,
        ctx,
        tapper.id if tapper is not None else None,
        min_role="moderator",
        denial=lambda loc: t("stats.error.staff_only", loc, plain=True),
    )


async def _require_staff_input(msg: Message, ctx: Ctx) -> str | None:
    """Return the render locale when the sender may run the ban search.

    The free-text search reads the federation ban list, so it carries the
    same gate as the ban pane it belongs to. The notice is a plain reply
    because the input path has no callback query to alert on.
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
    # * A captured exception is a failed lookup, never a rank denial.
    access = (
        access_r
        if isinstance(access_r, guards.StaffAccess)
        else guards.StaffAccess.LOOKUP_FAILED
    )
    if access is guards.StaffAccess.LOOKUP_FAILED:
        await reply_rich(
            msg,
            t("stats.error.access_retry", locale, plain=True),
            log_label="stats search access-fail",
        )
        return None
    if access is not guards.StaffAccess.ALLOWED:
        await reply_rich(
            msg,
            t("stats.error.staff_only", locale, plain=True),
            log_label="stats search staff-only",
        )
        return None
    return locale


@decorators.ratelimiter(decorators.THROTTLE_READ)
@decorators.log_execution
async def cmd_stats(ctx: Ctx) -> None:
    """Send the federation overview message."""
    msg = ctx.effective_message
    if msg is None:
        return
    # * A plain command ends any armed search prompt: otherwise the next typed
    # * line within the deadline would be deleted and rendered into the old
    # * panel.
    Stats.clear_search(ctx)
    user = ctx.effective_user
    text, btn = await Stats.main(
        viewer_id=user.id if user is not None else None,
        locale=await locale_for_update(ctx),
    )
    await reply_rich(msg, text, log_label="cmd_stats", reply_markup=btn)


# ────────────────────────── Search callbacks ───────────────────────── #


@decorators.ratelimiter(decorators.THROTTLE_CALLBACK)
@decorators.log_execution
async def on_stats_bans_search(ctx: Ctx) -> None:
    """Open the user search prompt within the stats ban view."""
    q = ctx.callback_query
    if q is None:
        return
    locale = await _require_staff_pane(q, ctx)
    if locale is None:
        return
    text, btn = Stats.open_search(ctx, q, locale)
    await answer_and_edit(q, text, reply_markup=btn)


@decorators.ratelimiter(decorators.THROTTLE_CALLBACK)
@decorators.log_execution
async def on_bans_search_input(ctx: Ctx) -> None:
    """Free-text query message handler; only reacts when the search panel is active."""
    if ctx.user_data is None or not ctx.user_data.get(SEARCH_KEY):
        raise ContinuePropagation()
    # * Handler groups are parallel layers, not fallbacks: this handler still
    # * runs after a moderation conversation consumed the same plain text.
    # * A reason typed for an active ban/kick/mute/warn flow must never be
    # * treated as a search query (and deleted) just because a stats prompt is
    # * open. The scope keys are the flow's own prefix namespace.
    if any(
        key.startswith(("ban_", "kick_", "mute_", "warn_", "appeal_"))
        for key in ctx.user_data
    ):
        raise ContinuePropagation()
    deadline = ctx.user_data.get(SEARCH_DEADLINE_KEY)
    if not isinstance(deadline, int | float) or monotonic() >= deadline:
        # * A prompt from an earlier panel must not own a later group message.
        Stats.clear_search(ctx)
        raise ContinuePropagation()
    msg = ctx.effective_message
    if msg is None:
        return
    locale = await _require_staff_input(msg, ctx)
    if locale is None:
        ctx.user_data.pop(SEARCH_KEY, None)
        return
    ctx.user_data.pop(SEARCH_KEY, None)
    # * The panel card may live in another chat; only the stored panel chat
    # * accepts input, so a message elsewhere is neither deleted nor rendered
    # * into the wrong card. Pending state stays for the right chat.
    panel_chat = ctx.user_data.get(CHAT_KEY)
    if panel_chat is not None and chat_id_of(msg.chat) != panel_chat:
        ctx.user_data[SEARCH_KEY] = True
        return
    query = (msg.text or "").strip()
    if not query or len(query) > SEARCH_QUERY_MAX:
        # * Keep the prompt live but do not turn ordinary text into a query
        # * and do not delete the sender's message.
        ctx.user_data[SEARCH_KEY] = True
        return

    outcome, _deleted = await asyncio.gather(
        Stats.search_run(query),
        msg.delete(),
        return_exceptions=True,
    )
    throw_if_cancelled((outcome, _deleted))
    if isinstance(outcome, BaseException):
        # * An outage must not render as "no bans match this query": the
        # * operator would read a failed search as a clean result.
        # * The query is member-authored text. ERROR records reach the staff
        # * channel, so log its shape rather than its contents.
        log.error(
            "Stats search failed for a %d-character query: %s",
            len(query),
            outcome,
            exc_info=outcome,
        )
        await _search_notice(ctx, msg, locale)
        return
    results, capped = outcome

    try:
        text, btn = await Stats.search_results(query, results, locale, capped=capped)
    except asyncio.CancelledError:
        raise
    except Exception:
        # * A DB failure while rendering the found rows is the same outage as
        # * a failed lookup. Without this branch the open-search prompt stayed
        # * on screen and further text was ignored because SEARCH_KEY was gone.
        log.exception("Stats search render failed for a %d-character query", len(query))
        await _search_notice(ctx, msg, locale)
        return

    ctx.user_data[RESULTS_KEY] = results
    ctx.user_data[CAPPED_KEY] = capped
    ctx.user_data["stats_last_query"] = query

    chat_id = ctx.user_data.get(CHAT_KEY)
    msg_id = ctx.user_data.get(MSG_KEY)
    edited = False
    if chat_id is not None and msg_id is not None:
        edited = await safe_edit_message(
            ctx.bot,
            chat_id,
            msg_id,
            text,
            reply_markup=btn,
            log_level="debug",
            log_label="Stats search result",
            catch_all=True,
        )
    if not edited:
        # * A missing or stale panel message makes the edit return False. The
        # * query message is already deleted, so send results to its chat
        # * instead of dropping them with no response at all.
        try:
            await send_text(ctx.bot, chat_id_of(msg.chat), text, reply_markup=btn)
        except Exception as exc:
            log.debug("Stats search result fallback failed: %s", exc)


async def _search_notice(ctx: Ctx, msg: Message, locale: str) -> None:
    """Deliver the search failure notice to the open panel or its chat."""
    user_data = ctx.user_data or {}
    chat_id = user_data.get(CHAT_KEY)
    msg_id = user_data.get(MSG_KEY)
    if chat_id is not None and msg_id is not None:
        updated = await safe_edit_message(
            ctx.bot,
            chat_id,
            msg_id,
            t("stats.error.db_fail", locale),
            log_level="debug",
            log_label="Stats search error",
            catch_all=True,
        )
        if updated:
            return
    try:
        await send_text(
            ctx.bot, chat_id_of(msg.chat), t("stats.error.db_fail", locale, plain=True)
        )
    except Exception as exc:
        log.debug("Stats search error notice failed: %s", exc)


@decorators.ratelimiter(decorators.THROTTLE_CALLBACK)
@decorators.log_execution
async def on_stats_search_back(ctx: Ctx) -> None:
    """Leave the search results and return to the ban list.

    The results keyboard is the only surface with this button, so re-rendering
    the stored results here made Back a self-loop with no way out except New
    Search and Cancel. Back now clears the search state like Cancel does.
    """
    q = ctx.callback_query
    if q is None:
        return
    locale = await _require_staff_pane(q, ctx)
    if locale is None:
        return
    Stats.clear_search(ctx)
    await _ack_stats(q, Stats.bans_list(0, locale), locale)


@decorators.ratelimiter(decorators.THROTTLE_CALLBACK)
@decorators.log_execution
async def on_stats_search_cancel(ctx: Ctx) -> None:
    """Clear the active search and return to the first page of the ban list."""
    q = ctx.callback_query
    if q is None:
        return
    locale = await _require_staff_pane(q, ctx)
    if locale is None:
        return
    Stats.clear_search(ctx)
    await _ack_stats(q, Stats.bans_list(0, locale), locale)


# ────────────────────────── Drill-down callbacks ───────────────────── #


@decorators.ratelimiter(decorators.THROTTLE_CALLBACK)
@decorators.log_execution
async def on_stats_main(ctx: Ctx) -> None:
    """Render the top-level stats menu."""
    q = ctx.callback_query
    if q is None:
        return
    tapper = ctx.effective_user
    # * Ack in parallel with the locale read (the start-menu groups pattern):
    # * the localized fallback card needs the locale, the spinner does not.
    # * The ack inside _ack_stats then no-ops through the answer-once guard.
    ack_r, locale_r = await asyncio.gather(
        answer_ack(q),
        locale_for_update(ctx),
        return_exceptions=True,
    )
    throw_if_cancelled((ack_r, locale_r))
    if isinstance(locale_r, BaseException):
        raise locale_r
    locale = locale_r
    Stats.clear_search(ctx)
    await _ack_stats(
        q,
        Stats.main(viewer_id=tapper.id if tapper is not None else None, locale=locale),
        locale,
    )


@decorators.ratelimiter(decorators.THROTTLE_CALLBACK)
@decorators.log_execution
async def on_stats_admins(ctx: Ctx) -> None:
    """Render the current staff roster page."""
    q = ctx.callback_query
    if q is None:
        return
    locale = await _require_staff_pane(q, ctx)
    if locale is None:
        return
    Stats.clear_search(ctx)
    await _ack_stats(q, Stats.staff_roster(locale, bot=ctx.bot), locale)


@decorators.ratelimiter(decorators.THROTTLE_CALLBACK)
@decorators.log_execution
async def on_stats_users(ctx: Ctx) -> None:
    """Render a paginated list of cached users."""
    q = ctx.callback_query
    if q is None:
        return
    numbers = callback_numbers(q, 2)
    if numbers is None:
        await answer_ack(q)
        return
    page = numbers[0]
    tapper = ctx.effective_user
    locale = await _require_owner_list(
        q, tapper.id if tapper is not None else None, ctx
    )
    if locale is None:
        return
    Stats.clear_search(ctx)
    await _ack_stats(q, Stats.users_list(page, locale), locale)


@decorators.ratelimiter(decorators.THROTTLE_CALLBACK)
@decorators.log_execution
async def on_stats_chats(ctx: Ctx) -> None:
    """Render a paginated list of connected groups."""
    q = ctx.callback_query
    if q is None:
        return
    locale = await _require_staff_pane(q, ctx)
    if locale is None:
        return
    numbers = callback_numbers(q, 2)
    if numbers is None:
        await answer_ack(q)
        return
    page = numbers[0]
    Stats.clear_search(ctx)
    await _ack_stats(q, Stats.chats_list(page, locale), locale)


@decorators.ratelimiter(decorators.THROTTLE_CALLBACK)
@decorators.log_execution
async def on_stats_bans(ctx: Ctx) -> None:
    """Render a paginated ban-list page and clear any active search state."""
    q = ctx.callback_query
    if q is None:
        return
    locale = await _require_staff_pane(q, ctx)
    if locale is None:
        return
    numbers = callback_numbers(q, 2)
    if numbers is None:
        await answer_ack(q)
        return
    page = numbers[0]
    Stats.clear_search(ctx)
    await _ack_stats(q, Stats.bans_list(page, locale), locale)


# ──────────────────────────── Handlers ──────────────────────────── #

_STATS_CMDS = build_prefixed_filters("tcstats") | build_prefixed_filters("tcs")


def _deferred_message_handler(filter_, callback):
    """Register a free-text handler in a later Kurigram group."""
    handler = MessageHandler(filter_, callback)
    # * Kurigram handlers have no declared group attribute; the registry reads
    # * this label with getattr. Use object.__setattr__ so both the type checker
    # * and Ruff agree that this is an intentional dynamic registration label.
    object.__setattr__(handler, "handler_group", 5)
    return handler


# * The search prompt uses a later group so group-0 flows get the first
# * chance to claim free text. Kurigram still visits every group unless a
# * handler stops propagation, so ownership is checked again inside the
# * callback together with a short prompt deadline.
_search_input_handler = _deferred_message_handler(
    filters.text & ~ALL_PREFIXES_CMD_FILTER,
    on_bans_search_input,
)

__handlers__ = [
    MessageHandler(_STATS_CMDS, cmd_stats),
    CallbackQueryHandler(on_stats_main, pattern=r"^stats_main$"),
    CallbackQueryHandler(on_stats_admins, pattern=r"^stats_admins$"),
    CallbackQueryHandler(on_stats_users, pattern=r"^stats_users:\d+$"),
    CallbackQueryHandler(on_stats_chats, pattern=r"^stats_chats:\d+$"),
    CallbackQueryHandler(on_stats_bans, pattern=r"^stats_bans:\d+$"),
    CallbackQueryHandler(on_stats_bans_search, pattern=r"^stats_bans_search$"),
    CallbackQueryHandler(on_stats_search_back, pattern=r"^stats_search_back$"),
    CallbackQueryHandler(on_stats_search_cancel, pattern=r"^stats_search_cancel$"),
    # * Registered in every chat because the panel can be opened from a
    # * group. Its own Kurigram group keeps it behind group-0 conversations; it
    # * also returns immediately unless SEARCH_KEY is set and the message
    # * comes from the chat that owns the panel.
    _search_input_handler,
]

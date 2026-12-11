# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Group connect command handler: manages federation group onboarding."""

from __future__ import annotations

import asyncio

from pyrogram.types import ChatMember

from tcbot import cfg
from tcbot import database as db
from tcbot.database.types import as_int
from tcbot.modules.helper import decorators
from tcbot.modules.helper.context import Ctx, chat_id_of, display_name
from tcbot.modules.helper.handlers import (
    CallbackQueryHandler,
    ChatMemberHandler,
    MessageHandler,
)
from tcbot.modules.helper.identity import is_anon_admin
from tcbot.modules.helper.locale import locale_for_update
from tcbot.modules.helper.menus import replies
from tcbot.modules.helper.pipelines.connect_added import connection
from tcbot.modules.helper.rich.edit_msg import safe_edit
from tcbot.modules.helper.rich.formats import code
from tcbot.modules.helper.rich.reply_msg import reply_rich, reply_rich_result
from tcbot.modules.helper.rich.send_msg import send_text
from tcbot.utils.dispatch import fan_out, gather_bounded, throw_if_cancelled
from tcbot.utils.i18n import Safe, t
from tcbot.utils.logger import get_logger
from tcbot.utils.prefixes import build_prefixed_filters
from tcbot.utils.transport import TELEGRAM_LOOKUP_TIMEOUT

log = get_logger(__name__)

# * Connect runtime prose lives in connecting.toml [state].


# ────────────────────── Module & Help Message ───────────────────── #

__module_name__ = "Connect"


def get_help(locale: str | None = None) -> replies.HelpEntry:
    """Build this module's help entry in the given locale."""
    return replies.module_help(
        locale,
        name=__module_name__,
        overview=t("connecting.help.overview", locale, community=cfg.community_name),
        commands=t("connecting.help.commands.body", locale),
        who=t("connecting.help.who.body", locale),
        where=t("connecting.help.where.body", locale, community=cfg.community_name),
        what=t("connecting.help.what.body", locale, community=cfg.community_name),
        target=False,
        details=[
            (
                t("connecting.help.permissions.title", locale, plain=True),
                t("connecting.help.permissions.body", locale),
            ),
            (
                t("connecting.help.notes.title", locale, plain=True),
                t("connecting.help.notes.body", locale),
            ),
        ],
        examples=t("connecting.help.examples.body", locale),
    )


__help__: replies.HelpEntry = get_help()


# ───────────── Command to Connect a Group </tcconnect> ──────────── #


@decorators.ratelimiter(decorators.THROTTLE_FEDERATION)
@decorators.log_execution
async def cmd_tcconnect(ctx: Ctx) -> None:
    """Request to connect the current group to the federation.

    Group-only command. Checks creator status, existing connection, and pending
    requests in parallel (Telegram lookup is bounded to avoid stalls). On
    success, the group is connected right away: the command requires Telegram
    group ownership in the group, which is the authorization, so no
    separate owner approval step exists.
    """
    chat = ctx.effective_chat
    user = ctx.effective_user
    locale = await locale_for_update(ctx)
    msg = ctx.effective_message
    if chat is None or user is None or msg is None:
        return

    # * A connected destination is a supergroup or a forum. A basic group has
    # * no per-user ban or mute primitive (Telegram applies basic-group
    # * restrictions to every member), so it cannot enforce federation
    # * decisions; a channel has no member list at all. Both are refused
    # * before any Telegram or database work.
    chat_type = getattr(chat.type, "value", chat.type)
    if chat_type == "group":
        await reply_rich(
            msg,
            replies.err_supergroup_only(locale, plain=True),
            log_label="cmd_tctc supergroup-required",
        )
        return
    if chat_type not in ("supergroup", "forum"):
        await reply_rich(
            msg,
            replies.err_group_only(locale, plain=True),
            log_label="cmd_tctc group-only",
        )
        return

    # * The main group and the log/proof/appeal destinations belong to the
    # * deployment, not to the federation. They are never managed groups:
    # * the main group already hosts moderation commands as the primary
    # * origin, and the others are record-keeping destinations.
    if cfg.is_infrastructure_chat(chat_id_of(chat)):
        await reply_rich(
            msg,
            t("connecting.state.infrastructure_chat", locale, plain=True),
            log_label="cmd_tctc infrastructure",
        )
        return

    # * Anonymous admins (posting as the group) cannot be attributed to a
    # * real federation account, so refuse the connection request up front
    # * instead of submitting one under the placeholder ID.
    if is_anon_admin(user):
        # * A forum admin often posts as the group. The placeholder names
        # * no real account, so the request cannot be attributed; tell the
        # * admin how to send it from their own account instead of calling
        # * them a non-admin.
        await reply_rich(
            msg,
            t("connecting.state.anon_admin", locale, plain=True),
            log_label="cmd_tctc anon-admin",
        )
        return

    # * All four calls are independent; fire them in one round-trip. The bot
    # * id lookup lives inside a coroutine so it cannot suspend while the
    # * gather argument list is still being built, which would leave the
    # * already-created sibling coroutines unawaited on cancellation.
    async def _bot_member() -> ChatMember:
        bot_id = (await ctx.bot_identity()).id
        return await asyncio.wait_for(
            ctx.bot.get_chat_member(chat_id_of(chat), bot_id),
            timeout=TELEGRAM_LOOKUP_TIMEOUT,
        )

    member, is_connected, pending, bot_member = await asyncio.gather(
        asyncio.wait_for(
            ctx.bot.get_chat_member(chat_id_of(chat), user.id),
            timeout=TELEGRAM_LOOKUP_TIMEOUT,
        ),
        db.groups_db.is_connected(chat_id_of(chat), fresh=True),
        db.groups_db.get_pending(chat_id_of(chat)),
        _bot_member(),
        return_exceptions=True,
    )
    throw_if_cancelled((member, is_connected, pending, bot_member))
    if isinstance(member, BaseException):
        log.debug(
            "get_chat_member failed for %d/%d: %s", chat_id_of(chat), user.id, member
        )
        await reply_rich(
            msg,
            replies.err_role_verify(locale, plain=True),
            log_label="cmd_tctc role-verify",
        )
        return

    # * Only the group creator may enroll the group: connecting replays
    # * every active federation ban and mute into it, so the direct
    # * command carries the same owner-only rule as the wizard buttons.
    if getattr(member.status, "value", member.status) != "owner":
        await reply_rich(
            msg,
            t("connecting.state.admin_required", locale, plain=True),
            log_label="cmd_tctc admin-required",
        )
        return

    # * Primary groups are required enforcement destinations, not managed
    # * groups; connecting them would add an ID to the connected-group
    # * registry that the fan-out paths include anyway.
    if cfg.is_primary_group(chat_id_of(chat)):
        await reply_rich(
            msg,
            t("connecting.state.primary_group", locale, plain=True),
            log_label="cmd_tctc primary-group",
        )
        return

    # * Fail closed on a DB outage: without the connection/pending facts
    # * the handler cannot tell a fresh request from a duplicate, so it
    # * must not coerce them to False/None and proceed to complete_join.
    if isinstance(is_connected, BaseException):
        log.warning(
            "is_connected check failed for chat %d: %s", chat_id_of(chat), is_connected
        )
        await reply_rich(
            msg,
            t("connecting.state.connect_failed", locale, plain=True),
            log_label="cmd_tctc status-failed",
        )
        return
    if isinstance(pending, BaseException):
        log.warning(
            "get_pending check failed for chat %d: %s", chat_id_of(chat), pending
        )
        await reply_rich(
            msg,
            t("connecting.state.connect_failed", locale, plain=True),
            log_label="cmd_tctc pending-failed",
        )
        return

    if is_connected:
        await reply_rich(
            msg,
            connection.already_connected_message(locale),
            log_label="cmd_tctc already-connected",
        )
        return

    if pending:
        await reply_rich(
            msg,
            t("connecting.state.pending_request", locale, plain=True),
            log_label="cmd_tctc pending-request",
        )
        return

    if isinstance(bot_member, BaseException):
        log.debug(
            "Could not verify bot permissions for %d: %s", chat_id_of(chat), bot_member
        )
        await reply_rich(
            msg,
            replies.err_role_verify(locale, plain=True),
            log_label="cmd_tctc perms-verify",
        )
        return

    if not connection.check_perms(bot_member):
        await reply_rich(
            msg,
            connection.perms_required_message(locale),
            log_label="cmd_tctc perms-required",
        )
        return

    # * Run complete_join first so that we only send a "connected" confirmation
    # * when the DB write (add_group) actually succeeded.  Sending the reply in
    # * parallel was an optimistic pattern that silently swallowed add_group
    # * failures and left the user with a false confirmation.
    try:
        blind = await connection.complete_join(
            chat_id_of(chat), chat.title or "", user.id, display_name(user), ctx.bot
        )
    except Exception:
        log.exception("complete_join failed for chat %d", chat_id_of(chat))
        await reply_rich(
            msg,
            t("connecting.state.connect_failed", locale, plain=True),
            log_label="connect failure",
        )
        return
    # * A blind replay ran without ban/mute data: say so instead of
    # * confirming success, so the owner re-syncs instead of trusting a gap.
    await reply_rich(
        msg,
        connection.connected_blind_message(
            locale, title=chat.title or "", chat_id=chat_id_of(chat)
        )
        if blind
        else connection.connected_message(
            locale, title=chat.title or "", chat_id=chat_id_of(chat)
        ),
        log_label=f"connected for chat {chat_id_of(chat)}",
    )


# ─────────── Bulk reconnect scan </tcreconnect> ─────────── #


@decorators.ratelimiter(decorators.THROTTLE_FEDERATION)
@decorators.owner_only
@decorators.log_execution
async def cmd_reconnect(ctx: Ctx) -> None:
    """Re-send the connect prompt to joined groups that are not connected.

    Enumerates every supergroup or forum the bot is still a member of from
    its dialog list, skips infrastructure chats, already connected groups,
    and groups with a pending prompt, then sends the same verification page
    the add-time prompt sends. A group the bot left cannot be rejoined this
    way: only its admins can add the bot back.
    """
    msg = ctx.effective_message
    user = ctx.effective_user
    bot = ctx.bot
    if msg is None or user is None:
        return
    locale = await locale_for_update(ctx)
    status = await reply_rich_result(
        msg,
        t("connecting.reconnect.started", locale, plain=True),
    )
    scanned = 0
    connected = 0
    pending = 0
    prompted = 0
    failed = 0
    try:
        chats: list[object] = []
        async for dialog in bot.get_dialogs():
            chat = getattr(dialog, "chat", None)
            if chat is None:
                continue
            chat_type = getattr(chat.type, "value", chat.type)
            if chat_type not in ("supergroup", "forum"):
                continue
            if cfg.is_infrastructure_chat(chat_id_of(chat)):
                continue
            chats.append(chat)
        scanned = len(chats)
        connected_ids = {
            as_int(g.get("chat_id")) for g in await db.groups_db.active_groups()
        }
        unconnected = [c for c in chats if chat_id_of(c) not in connected_ids]
        connected = scanned - len(unconnected)
        pending_reads = await gather_bounded(
            [db.groups_db.get_pending(chat_id_of(c)) for c in unconnected]
        )
        throw_if_cancelled(pending_reads)
        to_prompt: list[object] = []
        for chat, stored in zip(unconnected, pending_reads, strict=True):
            if isinstance(stored, BaseException):
                failed += 1
                log.warning(
                    "tcreconnect pending read failed for %d: %s",
                    chat_id_of(chat),
                    stored,
                )
            elif stored:
                pending += 1
            else:
                to_prompt.append(chat)
        sends = await fan_out(
            [
                send_text(
                    bot,
                    chat_id_of(chat),
                    connection.verify_prompt(0, locale),
                    reply_markup=connection.verify_keyboard(0, locale),
                )
                for chat in to_prompt
            ]
        )
        throw_if_cancelled(sends)
        prompt_rows: list[tuple[object, object]] = []
        for chat, sent in zip(to_prompt, sends, strict=True):
            if isinstance(sent, BaseException):
                failed += 1
                log.warning(
                    "tcreconnect prompt failed for %d: %s",
                    chat_id_of(chat),
                    sent,
                )
            else:
                prompt_rows.append((chat, sent))
        writes = await gather_bounded(
            [
                db.groups_db.add_pending(
                    chat_id_of(chat),
                    getattr(chat, "title", None) or "",
                    user.id,
                    getattr(sent, "id", 0),
                )
                for chat, sent in prompt_rows
            ]
        )
        throw_if_cancelled(writes)
        for (chat, _sent), written in zip(prompt_rows, writes, strict=True):
            if isinstance(written, BaseException):
                failed += 1
                log.error(
                    "tcreconnect pending write failed for %d: %s",
                    chat_id_of(chat),
                    written,
                    exc_info=written,
                )
            else:
                prompted += 1
    except Exception:
        log.exception("tcreconnect scan failed")
        failed += 1
    summary = t(
        "connecting.reconnect.done",
        locale,
        scanned=Safe(code(str(scanned))),
        connected=Safe(code(str(connected))),
        pending=Safe(code(str(pending))),
        prompted=Safe(code(str(prompted))),
        failed=Safe(code(str(failed))),
    )
    try:
        await safe_edit(status, summary)
    except Exception:
        await reply_rich(msg, summary, log_label="tcreconnect report")


# ──────────────────────────── Handlers ──────────────────────────── #

_CONNECT_CMDS = build_prefixed_filters("tcconnect") | build_prefixed_filters("tccon")
_RECONNECT_CMDS = build_prefixed_filters("tcreconnect")


# * The wizard buttons are visible to every group member, and each tap used
# * to pay a Telegram membership probe before the owner check. Throttle at
# * the registration site so repeated taps stop at the bucket, not at the
# * probe. The join decision enrols or leaves a federation group (with
# * replay fan-out), so it shares the federation tier with /tcconnect;
# * verify paging is navigation.
@decorators.ratelimiter(decorators.THROTTLE_FEDERATION)
@decorators.log_execution
async def on_join_decision(ctx: Ctx) -> None:
    """Rate-limit a connect decision tap before the owner proof runs."""
    await connection.on_join_decision(ctx)


@decorators.ratelimiter(decorators.THROTTLE_CALLBACK)
@decorators.log_execution
async def on_verify_step(ctx: Ctx) -> None:
    """Rate-limit a connect wizard page tap before the owner proof runs."""
    await connection.on_verify_step(ctx)


__handlers__ = [
    ChatMemberHandler(connection.on_bot_added),
    MessageHandler(_CONNECT_CMDS, cmd_tcconnect),
    MessageHandler(_RECONNECT_CMDS, cmd_reconnect),
    CallbackQueryHandler(
        on_join_decision,
        pattern=rf"^({connection.join_callback}|{connection.cancel_callback})$",
    ),
    CallbackQueryHandler(
        on_verify_step,
        pattern=rf"^{connection.verify_callback}_\d+$",
    ),
]

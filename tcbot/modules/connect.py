# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Group connect command handler: manages federation group onboarding."""

from __future__ import annotations

import asyncio

from pyrogram.types import ChatMember

from tcbot import cfg
from tcbot import database as db
from tcbot.modules.helper import decorators
from tcbot.modules.helper.context import Ctx, chat_id_of, display_name
from tcbot.modules.helper.handlers import (
    CallbackQueryHandler,
    ChatMemberHandler,
    MessageHandler,
)
from tcbot.modules.helper.identity import is_anon_admin
from tcbot.modules.helper.locale import locale_for_update
from tcbot.modules.helper.messages import replies, reply_rich
from tcbot.modules.helper.pipelines.connect_added import connection
from tcbot.utils.dispatch import throw_if_cancelled
from tcbot.utils.i18n import t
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

    Group-only command. Checks admin status, existing connection, and pending
    requests in parallel (Telegram lookup is bounded to avoid stalls). On
    success, the group is connected right away: the command requires Telegram
    administrator rights in the group, which is the authorization, so no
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
            parse_mode=None,
        )
        return
    if chat_type not in ("supergroup", "forum"):
        await reply_rich(
            msg,
            replies.err_group_only(locale, plain=True),
            log_label="cmd_tctc group-only",
            parse_mode=None,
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
            parse_mode=None,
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
            parse_mode=None,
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
            parse_mode=None,
        )
        return

    if getattr(member.status, "value", member.status) not in (
        "administrator",
        "owner",
    ):
        await reply_rich(
            msg,
            t("connecting.state.admin_required", locale, plain=True),
            log_label="cmd_tctc admin-required",
            parse_mode=None,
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
            parse_mode=None,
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
            parse_mode=None,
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
            parse_mode=None,
        )
        return

    if is_connected:
        await reply_rich(
            msg,
            connection.already_connected_message(locale),
            log_label="cmd_tctc already-connected",
            parse_mode=None,
        )
        return

    if pending:
        await reply_rich(
            msg,
            t("connecting.state.pending_request", locale, plain=True),
            log_label="cmd_tctc pending-request",
            parse_mode=None,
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
            parse_mode=None,
        )
        return

    if not connection.check_perms(bot_member):
        await reply_rich(
            msg,
            connection.perms_required_message(locale),
            log_label="cmd_tctc perms-required",
            parse_mode=None,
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
            parse_mode=None,
        )
        return
    # * A blind replay ran without ban/mute data: say so instead of
    # * confirming success, so the owner re-syncs instead of trusting a gap.
    await reply_rich(
        msg,
        connection.connected_blind_message(locale)
        if blind
        else connection.connected_message(locale),
        log_label=f"connected for chat {chat_id_of(chat)}",
        parse_mode=None,
    )


# ──────────────────────────── Handlers ──────────────────────────── #

_CONNECT_CMDS = build_prefixed_filters("tcconnect") | build_prefixed_filters("tccon")

__handlers__ = [
    ChatMemberHandler(connection.on_bot_added),
    MessageHandler(_CONNECT_CMDS, cmd_tcconnect),
    CallbackQueryHandler(
        connection.on_join_decision,
        pattern=rf"^({connection.join_callback}|{connection.cancel_callback})$",
    ),
    CallbackQueryHandler(
        connection.on_verify_step,
        pattern=rf"^{connection.verify_callback}_\d+$",
    ),
]

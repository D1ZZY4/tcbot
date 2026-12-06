# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Promotion queue commands: submit a request, list the backlog, decide cards."""

from __future__ import annotations

import asyncio

from tcbot import database as db
from tcbot.modules.helper import decorators, identity
from tcbot.modules.helper.context import Ctx, display_name
from tcbot.modules.helper.handlers import CallbackQueryHandler, MessageHandler
from tcbot.modules.helper.locale import locale_for_update
from tcbot.modules.helper.pipelines.promote_decision import execute_promo_decision
from tcbot.modules.helper.pipelines.promote_steps import Promote
from tcbot.modules.helper.rich.formats import code
from tcbot.modules.helper.rich.reply_msg import reply_rich
from tcbot.modules.helper.rich.style import bold
from tcbot.utils.dispatch import throw_if_cancelled
from tcbot.utils.i18n import Safe, t
from tcbot.utils.logger import get_logger
from tcbot.utils.prefixes import build_prefixed_filters

log = get_logger(__name__)

# * The promotion list is a backlog view. Rendering every queued request used
# * to overflow Telegram's 32,768-character rich limit at 200 rows. Twenty
# * rows stay readable on a phone; deciding them reveals the next page.
_PROMOTE_LIST_RENDER_CAP: int = 20


# ───────────────────── Promotion queue commands ────────────────── #


@decorators.ratelimiter(decorators.THROTTLE_BULK)
@decorators.log_execution
async def cmd_promote_request(ctx: Ctx) -> None:
    """Submit a promotion request to the Owner.

    Checks the caller's existing role and any pending request in parallel.
    Rejects if the user already holds a federation role (no request needed) or
    already has an open request, then calls ``Promote.request_admin`` to create
    a new queue entry and notify the Owner.

    Note: identity.classify is intentionally not used here because the caller is
    the subject of the request (executor_id == target_id), which would always
    produce an ``Identity("self")`` refusal - incorrect for a self-submission flow.
    """
    user = ctx.effective_user
    msg = ctx.effective_message
    if user is None or msg is None:
        return
    locale = await locale_for_update(ctx)

    # * Reject anonymous admins: a request from the group placeholder would
    # * reach the Owner with no attributable sender. Real humans send from
    # * their own account.
    if identity.is_anon_admin(user):
        await reply_rich(
            msg,
            t("admins.request.anon_admin", locale, plain=True),
            log_label="cmd_promote_request anon-admin",
        )
        return
    if user.is_bot:
        await reply_rich(
            msg,
            t("admins.error.bot_target", locale, plain=True),
            log_label="cmd_promote_request bot-target",
        )
        return

    existing_role, existing = await asyncio.gather(
        db.users_roles.get_effective_role(user.id, fresh=True),
        db.queues_db.get_request(user.id),
        return_exceptions=True,
    )
    # * Fail closed like promote/demote: an outage must not green-light a
    # * request from an already-staff user or duplicate the queue.
    for _lookup in (existing_role, existing):
        if isinstance(_lookup, asyncio.CancelledError):
            raise _lookup
    if isinstance(existing_role, BaseException) or isinstance(existing, BaseException):
        log.warning(
            "cmd_promote_request lookup failed for user=%d: role=%s request=%s",
            user.id,
            existing_role,
            existing,
        )
        await reply_rich(
            msg,
            t("admins.error.role_lookup_failed", locale, plain=True),
            log_label="cmd_promote_request lookup-fail",
        )
        return
    if existing_role:
        label = db.users_roles.role_label(existing_role)
        await reply_rich(
            msg,
            t("admins.request.already_role", locale, role=label),
            log_label="cmd_promote_request already-role",
        )
        return

    if existing:
        await reply_rich(
            msg,
            t(
                "admins.request.existing",
                locale,
                id=Safe(
                    code(
                        existing.get("request_id")
                        or t("admins.request.unknown_id", locale, plain=True)
                    )
                ),
            ),
            log_label="cmd_promote_request existing-request",
        )
        return
    _, reply = await Promote.request_admin(
        ctx.bot,
        user.id,
        user.id,
        display_name(user),
        user.username or "",
        locale,
    )
    await reply_rich(msg, reply, log_label="cmd_promote_request result")


@decorators.ratelimiter(decorators.THROTTLE_MODERATION)
@decorators.staff_only
@decorators.log_execution
async def cmd_promote_list(ctx: Ctx) -> None:
    """Reply with a formatted list of all pending promotion requests."""
    msg = ctx.effective_message
    if msg is None:
        return
    # * The render locale and the backlog reads are independent.
    locale_r, pending_r, total_r = await asyncio.gather(
        locale_for_update(ctx),
        db.queues_db.all_pending(),
        db.queues_db.pending_count(),
        return_exceptions=True,
    )
    throw_if_cancelled((locale_r, pending_r, total_r))
    if isinstance(locale_r, BaseException):
        raise locale_r
    locale = locale_r
    if isinstance(pending_r, BaseException) or isinstance(total_r, BaseException):
        log.warning(
            "all_pending/pending_count failed during promote_list: %s / %s",
            pending_r,
            total_r,
        )
        await reply_rich(
            msg,
            t("admins.error.role_lookup_failed", locale, plain=True),
            log_label="cmd_promote_list db-error",
        )
        return
    pending, total_pending = pending_r, total_r
    if not pending:
        await reply_rich(
            msg,
            t("admins.error.no_pending", locale, plain=True),
            log_label="cmd_promote_list no-pending",
        )
        return
    lines = [
        t(
            "admins.list.header",
            locale,
            title=Safe(
                bold(
                    t(
                        "admins.list.header_text",
                        locale,
                        n=max(total_pending, len(pending)),
                        plain=True,
                    )
                )
            ),
        )
        + "\n"
    ]
    # * all_pending returns at most 200 rows, so surface the true backlog
    # * count when the list is truncated. The render cap is smaller than the
    # * query cap because 200 rows can exceed the rich-message limit.
    render_rows = pending[:_PROMOTE_LIST_RENDER_CAP]
    if total_pending > len(render_rows):
        lines.append(
            t(
                "admins.list.cap_notice",
                locale,
                shown=len(render_rows),
                total=total_pending,
            )
        )
    for req in render_rows:
        target_id = req.get("target_user_id", 0)
        target_fname = req.get("first_name")
        uname_val = req.get("username")
        uname = (
            f"@{uname_val}"
            if uname_val
            else t("admins.list.no_username", locale, plain=True)
        )
        lines.append(
            t(
                "admins.list.row",
                locale,
                user=Safe(
                    identity.display_ref(target_id, target_fname, uname_val, locale)
                ),
                id=Safe(code(str(target_id))),
                uname=uname,
                req=Safe(
                    code(
                        req.get("request_id")
                        or t("admins.request.unknown_id", locale, plain=True)
                    )
                ),
            )
        )
    await reply_rich(msg, "\n".join(lines), log_label="cmd_promote_list result")


# ────────────────────── Promotion decisions ────────────────────── #


@decorators.ratelimiter(decorators.THROTTLE_STAFF)
@decorators.log_execution
async def on_promo_decision(ctx: Ctx) -> None:
    """Handle approve / reject decisions on promotion request cards.

    Owner-only callback; the executor (owner re-check, request fetch,
    approve/reject writes, notifications) lives in
    ``promote_decision.execute_promo_decision``.
    """
    await execute_promo_decision(ctx)


# ──────────────────────────── Handlers ──────────────────────────── #

_PMTREQ_CMDS = build_prefixed_filters("tcpromoterequests") | build_prefixed_filters(
    "tcreqs"
)
_PMTLIST_CMDS = build_prefixed_filters("tcpromotelist") | build_prefixed_filters(
    "tcplist"
)

__handlers__ = [
    MessageHandler(_PMTREQ_CMDS, cmd_promote_request),
    MessageHandler(_PMTLIST_CMDS, cmd_promote_list),
    CallbackQueryHandler(on_promo_decision, pattern=r"^(promo_approve|promo_reject):"),
]

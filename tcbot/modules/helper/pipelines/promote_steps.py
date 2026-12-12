# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Promotion and role-change steps: the single owner of the grant table."""

from __future__ import annotations

import asyncio

from pyrogram import Client

from tcbot import cfg
from tcbot import database as db
from tcbot.modules.helper import decorators, identity
from tcbot.modules.helper.context import Ctx, display_name
from tcbot.modules.helper.guards import (
    action_owner_mismatch,
    banned_target_refusal,
    cancel_owner_mismatch,
    check_callback_executor,
    outranks,
)
from tcbot.modules.helper.locale import locale_for_update, locale_for_user
from tcbot.modules.helper.logs.roles import promoted
from tcbot.modules.helper.menus import replies
from tcbot.modules.helper.pipelines.promote_request import (
    assign_admin,
    assign_subrole,
    request_admin,
)
from tcbot.modules.helper.rich.edit_msg import (
    answer_ack,
    callback_args_optional,
    cb_error_edit,
    finish_prompt,
    send_log,
)
from tcbot.modules.helper.rich.send_msg import send_text
from tcbot.utils.dispatch import throw_if_cancelled
from tcbot.utils.i18n import Safe, t
from tcbot.utils.logger import get_logger

log = get_logger(__name__)


async def _executor_role_at_mutation(
    admin_id: int, locale: str | None, *, log_label: str
) -> tuple[str | None, str | None]:
    """Re-read the executor role immediately before a privileged write.

    The ban guard between entry and the write is a database round trip. A
    demotion landing there makes the entry-time rank stale, so the grant must
    bind to a second fresh read instead. The executor's own active ban is
    read in the same wave: a ban landing after the entry check must not
    still grant rank on the entry-time verdict. Returns ``(role,
    error_text)``; an error text means the executor could not be verified
    and the caller must refuse.
    """
    role_r, ban_r = await asyncio.gather(
        db.users_roles.get_effective_role(admin_id, fresh=True),
        db.bans_db.get_active_ban(admin_id),
        return_exceptions=True,
    )
    throw_if_cancelled((role_r, ban_r))
    if isinstance(role_r, BaseException) or isinstance(ban_r, BaseException):
        log.warning(
            "%s executor recheck failed for %d: role=%s ban=%s",
            log_label,
            admin_id,
            role_r,
            ban_r,
        )
        return None, t("admins.error.role_lookup_failed", locale)
    if ban_r is not None:
        log.warning("%s executor %d holds an active ban", log_label, admin_id)
        return None, replies.refuse_banned_executor(locale, plain=True)
    return role_r, None


class Promote:
    """All federation-promotion logic."""

    @staticmethod
    def available_roles_for(executor_role: str | None) -> list[str]:
        """Return the tiers an executor with the given role may hand out."""
        if executor_role == "owner":
            return ["admin", "developer", "moderator"]
        if executor_role == "admin":
            return ["developer", "moderator"]
        return []

    @classmethod
    async def request_admin(
        cls,
        bot: Client,
        admin_id: int,
        target_id: int,
        target_fname: str,
        target_username: str | None = None,
        locale: str | None = None,
    ) -> tuple[bool, str]:
        """Enqueue an Admin promotion request and notify the Owner."""
        return await request_admin(
            bot, admin_id, target_id, target_fname, target_username, locale
        )

    @classmethod
    async def execute(
        cls,
        bot: Client,
        admin_id: int,
        admin_fname: str,
        target_id: int,
        target_fname: str,
        role: str,
        locale: str | None = None,
    ) -> tuple[bool, str]:
        """Execute a role assignment. Returns (success, reply text).

        Current roles are read fresh at the mutation point so a demotion or
        ownership transfer during earlier lookups cannot still grant rank.
        A failed lookup refuses the grant.
        """
        role_results = await asyncio.gather(
            db.users_roles.get_effective_role(admin_id, fresh=True),
            db.users_roles.get_effective_role(target_id, fresh=True),
            return_exceptions=True,
        )
        throw_if_cancelled(role_results)
        executor_result, target_result = role_results
        if isinstance(executor_result, BaseException):
            log.warning(
                "Promote.execute executor role lookup failed for %d: %s",
                admin_id,
                executor_result,
            )
            return False, t("admins.error.role_lookup_failed", locale)
        if isinstance(target_result, BaseException):
            log.warning(
                "Promote.execute target role lookup failed for %d: %s",
                target_id,
                target_result,
            )
            return False, t("admins.error.role_lookup_failed", locale)
        current_role = target_result
        if current_role == "owner":
            return False, t("admins.promote.target_is_owner", locale)
        if db.users_roles.role_rank(current_role) >= db.users_roles.role_rank(role):
            return False, t(
                "admins.promote.holds_role",
                locale,
                role=db.users_roles.role_label(current_role),
            )
        refusal = await banned_target_refusal(
            target_id, locale, log_label="promote ban-guard"
        )
        if refusal is not None:
            return False, refusal
        fresh_executor, error = await _executor_role_at_mutation(
            admin_id, locale, log_label="promote.execute"
        )
        if error is not None:
            return False, error
        # * The branch itself uses the mutation-point role: a rank gained or
        # * lost during the ban guard must change which path is authorised.
        if role == "admin":
            if fresh_executor == "owner":
                return await assign_admin(
                    bot,
                    admin_id,
                    admin_fname,
                    target_id,
                    target_fname,
                    locale,
                    current_role=current_role,
                )
            if fresh_executor == "admin":
                return await cls.request_admin(
                    bot, admin_id, target_id, target_fname, locale=locale
                )
            return False, t("admins.promote.no_assign_perms", locale)
        if role not in cls.available_roles_for(fresh_executor):
            return False, t("admins.promote.no_assign_perms", locale)
        return await assign_subrole(
            bot,
            admin_id,
            admin_fname,
            target_id,
            target_fname,
            current_role,
            role,
            locale,
        )


# ───────────────────────── Role change steps ──────────────────────── #


def is_role_change_request(
    current_role: str | None, requested_role: str | None, executor_role: str | None
) -> bool:
    """Return True when a promote-style request against a roled target is a change."""
    if current_role not in db.users_roles.STAFF_ROLES:
        return False
    if requested_role is None:
        return True
    return requested_role in Promote.available_roles_for(executor_role)


async def change_role_for_staff(
    bot: Client,
    admin_id: int,
    admin_fname: str,
    target_id: int,
    target_fname: str,
    role: str,
    locale: str | None = None,
) -> tuple[bool, str]:
    """Move an existing staff member to another assignable role."""
    role_results = await asyncio.gather(
        db.users_roles.get_effective_role(admin_id, fresh=True),
        db.users_roles.get_effective_role(target_id, fresh=True),
        return_exceptions=True,
    )
    throw_if_cancelled(role_results)
    executor_result, current_result = role_results
    if isinstance(executor_result, BaseException) or isinstance(
        current_result, BaseException
    ):
        log.warning(
            "change_role lookup failed: executor=%d target=%d", admin_id, target_id
        )
        return False, t("admins.error.role_lookup_failed", locale)
    executor_role, current_role = executor_result, current_result
    target_ref = Safe(identity.display_ref(target_id, target_fname, locale=locale))
    if current_role == "owner":
        return False, t("admins.promote.target_is_owner", locale)
    if not current_role:
        return False, t("admins.role_change.no_role", locale, user=target_ref)
    if role == current_role:
        return False, t(
            "admins.role_change.same_role",
            locale,
            user=target_ref,
            role=db.users_roles.role_label(role),
        )
    if role not in Promote.available_roles_for(executor_role):
        return False, t("admins.promote.no_assign_perms", locale)
    if executor_role != "owner" and not outranks(executor_role, current_role):
        return False, t("admins.role_change.not_outranked", locale)
    refusal = await banned_target_refusal(
        target_id, locale, log_label="change_role ban-guard"
    )
    if refusal is not None:
        return False, refusal
    fresh_executor, error = await _executor_role_at_mutation(
        admin_id, locale, log_label="change_role_for_staff"
    )
    if error is not None:
        return False, error
    if role not in Promote.available_roles_for(fresh_executor):
        return False, t("admins.promote.no_assign_perms", locale)
    if fresh_executor != "owner" and not outranks(fresh_executor, current_role):
        return False, t("admins.role_change.not_outranked", locale)
    try:
        await db.users_roles.change_role(
            target_id, role, admin_id, expected_role=current_role
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("change_role failed for target=%d role=%s", target_id, role)
        return False, t("admins.role_change.fail", locale)
    role_label = db.users_roles.role_label(role)
    target_locale = await locale_for_user(target_id)
    notice = await asyncio.gather(
        send_log(
            bot,
            promoted(target_id, target_fname, role, admin_id, admin_fname),
        ),
        send_text(
            bot,
            target_id,
            t(
                "admins.role_change.dm",
                target_locale,
                role=role_label,
                community=cfg.community_name,
            ),
        ),
        return_exceptions=True,
    )
    throw_if_cancelled(notice)
    for result in notice:
        if isinstance(result, BaseException):
            log.warning("change_role notice failed for %d: %s", target_id, result)
    return True, t(
        "admins.role_change.done",
        locale,
        user=target_ref,
        role=role_label,
        community=cfg.community_name,
    )


# ───────────────────────── Role-change callbacks ───────────────────── #


@decorators.ratelimiter(decorators.THROTTLE_STAFF)
@decorators.log_execution
async def on_role_change_btn(ctx: Ctx) -> None:
    """Apply the role chosen in the picker with fresh rank checks."""
    q = ctx.callback_query
    if q is None:
        return
    args = callback_args_optional(q, 3)
    if args is None:
        await answer_ack(q)
        return
    role, target_id_str = args[0], args[1]
    try:
        target_id = int(target_id_str)
    except ValueError:
        await answer_ack(q)
        return
    if await action_owner_mismatch(q, ctx, min_parts=3):
        return
    admin = ctx.effective_user
    if admin is None:
        await answer_ack(q)
        return
    if await check_callback_executor(ctx, q, admin) is None:
        return
    if role not in db.users_roles.STAFF_ROLES:
        await cb_error_edit(
            q,
            replies.err_unknown_role(await locale_for_update(ctx), plain=True),
            log_label="on_role_change_btn unknown-role",
        )
        return
    # * The render locale and the target name are independent reads.
    locale, target_fname = await asyncio.gather(
        locale_for_update(ctx),
        db.users_cache.get_first_name(target_id, str(target_id)),
    )
    # * The callback reaches the role write directly, so it needs the
    # * proven-bot gate. A bot that already holds a staff role is
    # * classified by that role, not as a bot, so the identity table alone
    # * does not refuse it.
    bot_refusal = await identity.bot_grant_refusal(
        ctx, target_id, ctx.bot, role, locale
    )
    if bot_refusal is not None:
        await cb_error_edit(q, bot_refusal, log_label="on_role_change_btn bot-gate")
        return
    # * The callback reaches the role write directly, so it needs the
    # * protected-identity gate. The rank checks inside
    # * change_role_for_staff do not cover the bot, Telegram, or anonymous
    # * admin identities.
    try:
        ident = await identity.classify(ctx.bot, admin.id, target_id, target_fname)
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("identity.classify failed during role-change callback")
        await cb_error_edit(
            q,
            t("admins.error.role_lookup_failed", locale, plain=True),
            log_label="on_role_change_btn classify-failed",
        )
        return
    refusal = identity.refuse_message("demote", ident, locale)
    if refusal is not None:
        await cb_error_edit(q, refusal, log_label="on_role_change_btn refusal")
        return
    _, text = await change_role_for_staff(
        ctx.bot,
        admin.id,
        display_name(admin),
        target_id,
        target_fname,
        role,
        locale,
    )
    await finish_prompt(q, text, bot=ctx.bot, log_label="on_role_change_btn result")


@decorators.ratelimiter(decorators.THROTTLE_STAFF)
@decorators.log_execution
async def on_role_change_cancel(ctx: Ctx) -> None:
    """Dismiss the role-change picker without changing anything."""
    q = ctx.callback_query
    if q is None:
        return
    if await cancel_owner_mismatch(q, ctx):
        return
    admin = ctx.effective_user
    if admin is None:
        await answer_ack(q)
        return
    if await check_callback_executor(ctx, q, admin) is None:
        return
    await finish_prompt(
        q,
        t("admins.error.cancelled", await locale_for_update(ctx), plain=True),
        bot=ctx.bot,
        log_label="on_role_change_cancel",
    )

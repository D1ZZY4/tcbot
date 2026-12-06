# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Admin management handlers: promote, demote, transfer ownership, and manage requests."""

from __future__ import annotations

import asyncio

from tcbot import database as db
from tcbot.modules.helper import buttons, decorators, extraction, identity
from tcbot.modules.helper.context import Ctx, chat_id_of, display_name
from tcbot.modules.helper.demote_actions import Demote
from tcbot.modules.helper.guards import (
    action_owner_mismatch,
    can_demote_admin,
    can_demote_staff,
    cancel_owner_mismatch,
    check_callback_executor,
    require_federation_origin,
)
from tcbot.modules.helper.handlers import CallbackQueryHandler, MessageHandler
from tcbot.modules.helper.locale import locale_for_update
from tcbot.modules.helper.menus import replies
from tcbot.modules.helper.menus.promote import role_change_prompt
from tcbot.modules.helper.pipelines import promote_steps as role_change
from tcbot.modules.helper.pipelines.promote_decision import execute_promo_decision
from tcbot.modules.helper.pipelines.promote_steps import Promote
from tcbot.modules.helper.pipelines.transfer_owner import execute_transfer
from tcbot.modules.helper.rich.edit_msg import (
    answer_ack,
    callback_args_optional,
    cb_error_edit,
    safe_edit_cb,
)
from tcbot.modules.helper.rich.reply_msg import reply_rich
from tcbot.modules.helper.rich.style import bold
from tcbot.modules.helper.targets import (
    classify_and_load_role,
    refuse_unverified_explicit_token,
    resolve_executor_target,
)
from tcbot.utils.dispatch import throw_if_cancelled
from tcbot.utils.i18n import Safe, bold, code, t
from tcbot.utils.logger import get_logger
from tcbot.utils.prefixes import build_prefixed_filters, parse_cmd_args

log = get_logger(__name__)

# * The promotion list is a backlog view. Rendering every queued request used
# * to overflow Telegram's 32,768-character rich limit at 200 rows. Twenty
# * rows stay readable on a phone; deciding them reveals the next page.
_PROMOTE_LIST_RENDER_CAP: int = 20

__module_name__ = "Admin"


def get_help(locale: str | None = None) -> replies.HelpEntry:
    """Build this module's help entry in the given locale."""
    return replies.module_help(
        locale,
        name=__module_name__,
        overview=t("admins.help.overview", locale),
        commands=t("admins.help.commands.body", locale),
        who=t(
            "admins.help.who.body",
            locale,
            perm=Safe(replies.perm_owner_only(locale, plain=False)),
        ),
        where=replies.context_bot_or_group(locale),
        details=[
            (
                t("admins.help.roles.title", locale, plain=True),
                t("admins.help.roles.body", locale),
            ),
            ("/tcpromote", t("admins.help.promote.body", locale)),
            ("/tcdemote", t("admins.help.demote.body", locale)),
            ("/transferowner", t("admins.help.transferowner.body", locale)),
        ],
        examples=t("admins.help.examples.body", locale),
    )


__help__: replies.HelpEntry = get_help()


# ────────────────────────── Promote command ────────────────────────── #


@decorators.ratelimiter(decorators.THROTTLE_MODERATION)
@decorators.staff_only
@decorators.log_execution
async def cmd_promote(ctx: Ctx) -> None:
    """Assign a federation role to a user (admin / developer / moderator).

    Fetches the executor role and resolves the target in parallel. Then fetches
    identity classification and the target's current role in a second parallel
    gather, since both are independent reads. When a role name is given inline,
    executes the promotion immediately via ``Promote.execute``. When no role is
    given, shows a role-selection keyboard. Identity and rank checks prevent
    self-promotion or promoting above one's own rank.
    """
    admin = ctx.effective_user
    msg = ctx.effective_message
    if admin is None or msg is None or msg.chat is None:
        return
    locale = await locale_for_update(ctx)
    if not await require_federation_origin(
        msg,
        chat_id=chat_id_of(msg.chat),
        chat_type=msg.chat.type,
        locale=locale,
        allow_private=True,
        log_label="cmd_promote origin",
    ):
        return
    args = parse_cmd_args(msg.text)

    has_explicit_target = extraction.first_arg_is_explicit(args)
    # * A bare role token with no reply target is ambiguous: name search
    # * could resolve "developer" to an unrelated cached user and promote
    # * a stranger. Ask for an explicit target instead.
    if (
        not has_explicit_target
        and args
        and extraction.reply_uid(msg) is None
        and args[0].lstrip("@").lower() in db.users_roles.ROLE_ALIASES
    ):
        await reply_rich(
            msg,
            t("admins.error.promote_needs_target", locale, plain=True),
            log_label="cmd_promote needs-target",
        )
        return
    resolved = await resolve_executor_target(
        ctx, msg, admin.id, args, ctx.bot, action="promote", locale=locale
    )
    if resolved is None:
        return
    executor_role, target_id, target_fname = resolved
    if extraction.first_arg_looks_like_target(
        args
    ) and await refuse_unverified_explicit_token(
        msg, args[0], target_id, locale=locale, action="promote"
    ):
        return
    remaining_args = args[1:] if has_explicit_target else args
    role_arg = remaining_args[0].lower() if remaining_args else ""
    role = db.users_roles.ROLE_ALIASES.get(role_arg)

    classified = await classify_and_load_role(
        ctx.bot,
        admin.id,
        target_id,
        target_fname,
        msg,
        action="promote",
        locale=locale,
    )
    if classified is None:
        return
    ident, entry_role = classified

    # * The shared bot gate also fails Admin grants closed on unknown.
    bot_refusal = await identity.bot_grant_refusal(
        ctx, target_id, ctx.bot, role, locale
    )
    if bot_refusal is not None:
        await reply_rich(msg, bot_refusal, log_label="cmd_promote bot-gate")
        return

    # * A user who already holds a role is a role change, not a fresh grant.
    # * /tcpromote <target> <role> is the natural way staff try to move an
    # * Admin to Moderator; the old promote identity refusal rejected every
    # * Admin target before the change could run. Route these through the
    # * role-change workflow, and show its picker when no role was given.
    if role_change.is_role_change_request(entry_role, role, executor_role):
        refusal = identity.refuse_message("demote", ident, locale)
        if refusal is not None:
            await reply_rich(msg, refusal, log_label="cmd_promote change-refusal")
            return
        if role is not None:
            _, text = await role_change.change_role_for_staff(
                ctx.bot,
                admin.id,
                display_name(admin),
                target_id,
                target_fname or str(target_id),
                role,
                locale,
            )
            await reply_rich(msg, text, log_label="cmd_promote role-change result")
        else:
            await role_change_prompt(
                ctx,
                executor_role=executor_role,
                target_id=target_id,
                target_fname=target_fname,
                locale=locale,
            )
        return

    refusal = identity.refuse_message("promote", ident, locale)
    if refusal is not None:
        await reply_rich(msg, refusal, log_label="cmd_promote refusal")
        return

    if role:
        _, text = await Promote.execute(
            ctx.bot,
            admin.id,
            display_name(admin),
            target_id,
            target_fname or str(target_id),
            role,
            locale,
        )
        await reply_rich(msg, text, log_label="cmd_promote result")
        return

    available = Promote.available_roles_for(executor_role)
    if not available:
        await reply_rich(
            msg,
            t("admins.error.no_assign_perms", locale, plain=True),
            log_label="cmd_promote no-perms",
        )
        return
    await reply_rich(
        msg,
        t(
            "admins.promote_ui.role_picker",
            locale,
            user=Safe(
                identity.display_ref(target_id, target_fname, ident.username, locale)
            ),
        ),
        log_label="cmd_promote role-picker",
        reply_markup=buttons.promote_role_btn(target_id, available, locale, admin.id),
    )


@decorators.ratelimiter(decorators.THROTTLE_STAFF)
@decorators.log_execution
async def on_promote_role_btn(ctx: Ctx) -> None:
    """Handle the role-selection inline button from /tcpromote.

    New prompts carry the opener as ``promo_role:{role}:{target}:{executor}``
    so only that staffer can act; a different tapper gets an alert and the
    prompt stays live. Legacy three-part callbacks from in-flight buttons
    act as the tapper. Verifies the executor still holds staff rank; rejects
    with alert if expired. Fetches the target's name and current role in
    parallel, then delegates to ``Promote.execute`` and edits the prompt to
    the result.
    """
    q = ctx.callback_query
    if q is None:
        return
    if q.data is None:
        await answer_ack(q)
        return
    admin = ctx.effective_user
    if admin is None:
        await answer_ack(q)
        return
    locale = await locale_for_update(ctx)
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

    if await check_callback_executor(ctx, q, admin) is None:
        return

    bot_refusal = await identity.bot_grant_refusal(
        ctx, target_id, ctx.bot, role, locale
    )
    if bot_refusal is not None:
        await cb_error_edit(q, bot_refusal, log_label="on_promote_role_btn bot-gate")
        return

    if role not in db.users_roles.STAFF_ROLES:
        await cb_error_edit(
            q,
            replies.err_unknown_role(locale, plain=True),
            log_label="admins promote unknown-role",
        )
        return
    target_fname_r, current_role = await asyncio.gather(
        db.users_cache.get_first_name(target_id, str(target_id)),
        db.users_roles.get_effective_role(target_id, fresh=True),
        return_exceptions=True,
    )
    throw_if_cancelled((target_fname_r, current_role))
    target_fname = (
        target_fname_r
        if not isinstance(target_fname_r, BaseException)
        else str(target_id)
    )
    # * The picker callback only has the target ID (no reply context), so a
    # * cache miss renders the raw ID. Resolve live before the Done text
    # * when the cached name is the numeric fallback.
    if db.users_cache.is_placeholder_name(target_fname):
        try:
            live_fname, _, _ = await extraction.sync_user_identity(ctx.bot, target_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.debug(
                "promote callback live identity failed for %d: %s",
                target_id,
                exc,
            )
        else:
            if not db.users_cache.is_placeholder_name(live_fname):
                target_fname = live_fname
    if isinstance(current_role, BaseException):
        log.error(
            "target role lookup failed during promote callback for target=%d: %s",
            target_id,
            current_role,
            exc_info=current_role,
        )
        await cb_error_edit(
            q,
            t("admins.error.role_lookup_failed", locale, plain=True),
            log_label="on_promote_role_btn role-lookup-failed",
        )
        return

    # * Same identity refusal the command path applies: the callback reaches
    # * the same promotion, so it must not grant rank to the anonymous-admin
    # * placeholder or a Telegram service account.
    try:
        ident = await identity.classify(ctx.bot, admin.id, target_id, target_fname)
    except Exception:
        # * An unresolvable role must refuse the promotion, never promote
        # * on an unknown target.
        log.exception("identity.classify failed during promote callback")
        await cb_error_edit(
            q,
            t("admins.error.role_lookup_failed", locale, plain=True),
            log_label="on_promote_role_btn classify-failed",
        )
        return
    refusal = identity.refuse_message("promote", ident, locale)
    if refusal is not None:
        await cb_error_edit(
            q,
            refusal,
            log_label="on_promote_role_btn refusal",
        )
        return

    _, text = await Promote.execute(
        ctx.bot,
        admin.id,
        display_name(admin),
        target_id,
        target_fname,
        role,
        locale,
    )
    await safe_edit_cb(
        q,
        text,
        reply_markup=None,
        log_level="debug",
        log_label="on_promote_role_btn result",
        catch_all=True,
    )


@decorators.ratelimiter(decorators.THROTTLE_STAFF)
@decorators.log_execution
async def on_promote_role_cancel(ctx: Ctx) -> None:
    """Acknowledge the cancel button and replace the role-selection prompt with a cancellation notice.

    New prompts carry the opener as ``promo_role_cancel:{target}:{executor}``
    so only that staffer can collapse the picker; a different tapper gets an
    alert and the prompt stays live. Legacy two-part callbacks from
    in-flight buttons name no owner, so the staff-rank check is the only
    gate there: a non-staffer can never collapse the prompt.
    """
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
    await safe_edit_cb(
        q,
        t(
            "admins.error.promote_cancelled",
            await locale_for_update(ctx),
            plain=True,
        ),
        reply_markup=None,
        log_level="debug",
        log_label="on_promote_role_cancel",
        catch_all=True,
    )


# ────────────────────────── Demote command ─────────────────────────── #


@decorators.ratelimiter(decorators.THROTTLE_MODERATION)
@decorators.staff_only
@decorators.log_execution
async def cmd_demote(ctx: Ctx) -> None:
    """Remove a user's federation role.

    Fetches the executor role and resolves the target in parallel. Then fetches
    identity classification and the target's current role in a second parallel
    gather, since both are independent reads. Shows a confirmation keyboard for
    the target's current role. Identity guards prevent demoting the Owner or
    self without the correct flow.
    """
    admin = ctx.effective_user
    msg = ctx.effective_message
    if admin is None or msg is None or msg.chat is None:
        return
    locale = await locale_for_update(ctx)
    if not await require_federation_origin(
        msg,
        chat_id=chat_id_of(msg.chat),
        chat_type=msg.chat.type,
        locale=locale,
        allow_private=True,
        log_label="cmd_demote origin",
    ):
        return
    args = parse_cmd_args(msg.text)

    resolved = await resolve_executor_target(
        ctx, msg, admin.id, args, ctx.bot, action="demote", locale=locale
    )
    if resolved is None:
        return
    executor_role, target_id, target_fname = resolved
    # * An unverified typed token must not silently demote the quoted user.
    explicit_token = extraction.first_arg_looks_like_target(args)
    if explicit_token and await refuse_unverified_explicit_token(
        msg, args[0], target_id, locale=locale, action="demote"
    ):
        return

    classified = await classify_and_load_role(
        ctx.bot,
        admin.id,
        target_id,
        target_fname,
        msg,
        action="demote",
        locale=locale,
    )
    if classified is None:
        return
    ident, target_role = classified
    refusal = identity.refuse_message("demote", ident, locale)
    if refusal is not None:
        await reply_rich(msg, refusal, log_label="cmd_demote refusal")
        return

    if not target_role:
        await reply_rich(
            msg,
            t("admins.error.no_removable_role", locale, plain=True),
            log_label="cmd_demote no-role",
        )
        return

    if not can_demote_admin(executor_role, target_role):
        await reply_rich(
            msg,
            t("admins.error.owner_demote_only", locale, plain=True),
            log_label="cmd_demote owner-only",
        )
        return

    role_label = db.users_roles.role_label(target_role)
    await reply_rich(
        msg,
        t(
            "admins.demote.confirm",
            locale,
            user=Safe(
                identity.display_ref(target_id, target_fname, ident.username, locale)
            ),
            role=Safe(bold(role_label)),
        ),
        log_label="cmd_demote confirm-prompt",
        reply_markup=buttons.demote_confirm_btn(target_id, locale, admin.id),
    )


@decorators.ratelimiter(decorators.THROTTLE_STAFF)
@decorators.log_execution
async def on_demote_confirm(ctx: Ctx) -> None:
    """Confirm the demote action from the inline keyboard.

    New prompts carry the opener as ``demote_confirm:{target}:{executor}``
    so only that staffer can act; a different tapper gets an alert and the
    prompt stays live. Legacy two-part callbacks from in-flight buttons
    act as the tapper. Re-validates the executor's rank; rejects with alert
    if insufficient. Answers the query, fetches the target's current role
    and mention data in parallel, then executes ``Demote.execute`` and
    edits the prompt to the result.
    """
    q = ctx.callback_query
    if q is None:
        return
    if q.data is None:
        await answer_ack(q)
        return
    admin = ctx.effective_user
    if admin is None:
        await answer_ack(q)
        return
    args = callback_args_optional(q, 2)
    if args is None:
        await answer_ack(q)
        return
    try:
        target_id = int(args[0])
    except ValueError:
        await answer_ack(q)
        return
    locale = await locale_for_update(ctx)
    if await action_owner_mismatch(q, ctx, min_parts=2):
        return
    executor_role = await check_callback_executor(ctx, q, admin)
    if executor_role is None:
        return

    target_role, mention_data = await asyncio.gather(
        db.users_roles.get_effective_role(target_id, fresh=True),
        db.users_cache.get_user_mention_data(target_id),
        return_exceptions=True,
    )
    throw_if_cancelled((target_role, mention_data))
    if isinstance(target_role, BaseException):
        log.error(
            "target role lookup failed during demote callback for target=%d: %s",
            target_id,
            target_role,
            exc_info=target_role,
        )
        await cb_error_edit(
            q,
            t("admins.error.role_lookup_failed", locale, plain=True),
            log_label="on_demote_confirm role-lookup-failed",
        )
        return
    if isinstance(mention_data, BaseException):
        target_fname, target_uname = str(target_id), None
    else:
        target_fname, target_uname = mention_data

    if not target_role or target_role == "owner":
        await cb_error_edit(
            q,
            t("admins.error.no_longer_removable", locale, plain=True),
            log_label="on_demote_confirm no-longer-removable",
        )
        return

    if not can_demote_admin(executor_role, target_role):
        await cb_error_edit(
            q,
            t("admins.error.owner_demote_only", locale, plain=True),
            log_label="on_demote_confirm owner-only",
        )
        return

    # * Same identity refusal the command path applies: the callback reaches
    # * the same demotion, so it must not strip the role of the anonymous
    # * admin placeholder, a Telegram service account, or the tapper.
    try:
        ident = await identity.classify(ctx.bot, admin.id, target_id, target_fname)
    except Exception:
        # * An unresolvable role must refuse the demotion, never act on an
        # * unknown target.
        log.exception("identity.classify failed during demote callback")
        await cb_error_edit(
            q,
            t("admins.error.role_lookup_failed", locale, plain=True),
            log_label="on_demote_confirm classify-failed",
        )
        return
    refusal = identity.refuse_message("demote", ident, locale)
    if refusal is not None:
        await cb_error_edit(
            q,
            refusal,
            log_label="on_demote_confirm refusal",
        )
        return

    # * Both ranks are read at the mutation point. A confirmation card can
    # * stay open while the target is promoted to Admin, and the earlier read
    # * would then still show a moderator: an Admin executor could strip a
    # * peer Admin, a removal reserved for the Owner. Either lookup failure
    # * fails closed like every other role read.
    role_results = await asyncio.gather(
        db.users_roles.get_effective_role(admin.id, fresh=True),
        db.users_roles.get_effective_role(target_id, fresh=True),
        return_exceptions=True,
    )
    throw_if_cancelled(role_results)
    executor_result, target_result = role_results
    if isinstance(executor_result, BaseException) or isinstance(
        target_result, BaseException
    ):
        log.error(
            "role re-read failed during demote callback for admin=%d target=%d: %s / %s",
            admin.id,
            target_id,
            executor_result,
            target_result,
            exc_info=next(
                r
                for r in (executor_result, target_result)
                if isinstance(r, BaseException)
            ),
        )
        await cb_error_edit(
            q,
            t("admins.error.role_lookup_failed", locale, plain=True),
            log_label="on_demote_confirm role-reread-failed",
        )
        return
    live_executor_role, live_target_role = executor_result, target_result
    if live_target_role is None:
        await cb_error_edit(
            q,
            t("admins.error.no_longer_removable", locale, plain=True),
            log_label="on_demote_confirm role-gone",
        )
        return
    if not can_demote_staff(live_executor_role, live_target_role):
        await cb_error_edit(
            q,
            t("admins.error.owner_demote_only", locale, plain=True),
            log_label="on_demote_confirm rank-changed",
        )
        return

    try:
        removed = await Demote.execute(
            ctx.bot,
            target_id,
            target_fname,
            live_target_role,
            admin.id,
            display_name(admin),
            trigger=None,
        )
    except Exception:
        log.exception(
            "Demote.execute raised for target=%d in on_demote_confirm", target_id
        )
        removed = False
    if not removed:
        await cb_error_edit(
            q,
            t("admins.error.role_clear_failed", locale, plain=True),
            log_label="on_demote_confirm role-clear-failed",
        )
        return

    role_label = db.users_roles.role_label(live_target_role)
    await safe_edit_cb(
        q,
        t(
            "admins.demote.done",
            locale,
            user=Safe(
                identity.display_ref(target_id, target_fname, target_uname, locale)
            ),
            role=role_label,
        ),
        reply_markup=None,
        log_level="debug",
        log_label="on_demote_confirm success",
        catch_all=True,
    )


@decorators.ratelimiter(decorators.THROTTLE_STAFF)
@decorators.log_execution
async def on_demote_cancel(ctx: Ctx) -> None:
    """Acknowledge the cancel button and collapse the demotion confirmation prompt.

    New prompts carry the opener as ``demote_cancel:{target}:{executor}``
    so only that staffer can collapse the confirmation; a different tapper
    gets an alert and the prompt stays live. Legacy two-part callbacks from
    in-flight buttons name no owner, so the staff-rank check is the only
    gate there: a non-staffer can never collapse the prompt.
    """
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
    await safe_edit_cb(
        q,
        t("admins.error.cancelled", await locale_for_update(ctx), plain=True),
        reply_markup=None,
        log_level="debug",
        log_label="on_demote_cancel",
        catch_all=True,
    )


# ────────────────────── Transfer command ────────────────────── #


@decorators.ratelimiter(decorators.THROTTLE_BULK)
@decorators.owner_only
@decorators.log_execution
async def cmd_transfer(ctx: Ctx) -> None:
    """Transfer federation ownership to another user.

    Validates the origin and the target and hands the transfer to
    ``transfer_owner.execute_transfer``, which replaces the owner record
    first and keeps the previous Owner as Admin.
    """
    msg = ctx.effective_message
    if msg is None or msg.chat is None:
        return
    locale = await locale_for_update(ctx)
    if not await require_federation_origin(
        msg,
        chat_id=chat_id_of(msg.chat),
        chat_type=msg.chat.type,
        locale=locale,
        allow_private=True,
        log_label="cmd_transfer origin",
    ):
        return
    await execute_transfer(ctx)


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
                id=Safe(code(existing.get("request_id", "unknown"))),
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
                req=Safe(code(req.get("request_id", "unknown"))),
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

_PMT_CMDS = build_prefixed_filters("tcpromote") | build_prefixed_filters("tcp")
_DMT_CMDS = build_prefixed_filters("tcdemote") | build_prefixed_filters("tcd")
_TF_CMDS = build_prefixed_filters("transferowner") | build_prefixed_filters("tfowner")
_PMTREQ_CMDS = build_prefixed_filters("tcpromoterequests") | build_prefixed_filters(
    "tcreqs"
)
_PMTLIST_CMDS = build_prefixed_filters("tcpromotelist") | build_prefixed_filters(
    "tcplist"
)

__handlers__ = [
    MessageHandler(_PMT_CMDS, cmd_promote),
    MessageHandler(_DMT_CMDS, cmd_demote),
    MessageHandler(_TF_CMDS, cmd_transfer),
    MessageHandler(_PMTREQ_CMDS, cmd_promote_request),
    MessageHandler(_PMTLIST_CMDS, cmd_promote_list),
    CallbackQueryHandler(on_promo_decision, pattern=r"^(promo_approve|promo_reject):"),
    CallbackQueryHandler(
        on_promote_role_btn, pattern=r"^promo_role:[a-z]+:\d+(:\d+)?$"
    ),
    CallbackQueryHandler(
        on_promote_role_cancel, pattern=r"^promo_role_cancel:\d+(:\d+)?$"
    ),
    CallbackQueryHandler(
        role_change.on_role_change_btn, pattern=r"^role_change:[a-z]+:\d+(:\d+)?$"
    ),
    CallbackQueryHandler(
        role_change.on_role_change_cancel, pattern=r"^role_change_cancel:\d+(:\d+)?$"
    ),
    CallbackQueryHandler(on_demote_confirm, pattern=r"^demote_confirm:\d+(:\d+)?$"),
    CallbackQueryHandler(on_demote_cancel, pattern=r"^demote_cancel:\d+(:\d+)?$"),
]

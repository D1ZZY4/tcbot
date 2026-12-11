# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Approve / reject decisions on promotion request cards."""

from __future__ import annotations

import asyncio

from pyrogram.types import CallbackQuery

from tcbot import cfg
from tcbot import database as db
from tcbot.modules.helper import identity
from tcbot.modules.helper.context import Ctx, display_name
from tcbot.modules.helper.guards import banned_target_refusal
from tcbot.modules.helper.locale import locale_for_update, locale_for_user
from tcbot.modules.helper.logs.promotions import (
    promote_approved_log,
    promote_rejected_log,
    promote_request_log,
)
from tcbot.modules.helper.menus import replies
from tcbot.modules.helper.rich.edit_msg import (
    answer_ack,
    answer_alert,
    callback_text_of,
    cb_error_edit,
    safe_edit_cb,
    send_log,
)
from tcbot.modules.helper.rich.send_msg import send_text
from tcbot.utils.dispatch import throw_if_cancelled
from tcbot.utils.i18n import t
from tcbot.utils.logger import get_logger

log = get_logger(__name__)


async def _still_owner(q: CallbackQuery, locale: str | None, admin_id: int) -> bool:
    """Re-check Owner rank right before an irreversible promotion decision.

    The entry check reads ownership alongside the request fetch. A transfer
    across the later awaits must not let a demoted reviewer grant Admin.
    """
    try:
        owner = await db.users_roles.is_owner(admin_id, fresh=True)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.warning("promo decision owner re-read failed for %d: %s", admin_id, exc)
        await answer_alert(q, t("admins.error.role_lookup_failed", locale, plain=True))
        return False
    if not owner:
        await answer_alert(q, replies.perm_owner_only(locale, plain=True))
    return bool(owner)


async def execute_promo_decision(ctx: Ctx) -> None:
    """Handle approve / reject decisions on promotion request cards.

    Owner-only callback. Answers the query and fetches the request record in
    parallel. On approve, executes ``Promote.execute`` and updates the card. On
    reject, marks the request resolved and edits the card to show the rejection.
    """
    q = ctx.callback_query
    if q is None:
        return
    data = callback_text_of(q)
    if not data:
        await answer_ack(q)
        return
    admin = ctx.effective_user
    if admin is None:
        await answer_ack(q)
        return
    try:
        action, request_id = data.split(":", 1)
    except ValueError:
        await answer_ack(q)
        return
    # * request_id is known from data, so the record fetch fires
    # * speculatively alongside the ownership check. The locale resolves in
    # * the same batch so one resolution per handler keeps the catalog off the
    # * critical path. The query is answered per branch, never here: Telegram
    # * accepts one answer, so an early ack would swallow every alert below.
    locale, is_owner, req_result = await asyncio.gather(
        locale_for_update(ctx),
        db.users_roles.is_owner(admin.id, fresh=True),
        db.queues_db.get_request_by_id(request_id),
        return_exceptions=True,
    )
    throw_if_cancelled((locale, is_owner, req_result))
    if isinstance(locale, BaseException):
        locale = None
    if isinstance(is_owner, BaseException):
        log.warning("promote_decision owner check failed: %s", is_owner)
        # * The card is shared, so a refused tap must leave its buttons in
        # * place: an edit would let any reader destroy the Owner's only
        # * decision surface.
        await answer_alert(q, t("admins.error.role_lookup_failed", locale, plain=True))
        return
    if not is_owner:
        await answer_alert(q, replies.perm_owner_only(locale, plain=True))
        return
    if isinstance(req_result, BaseException):
        log.error(
            "get_request_by_id failed for %s: %s",
            request_id,
            req_result,
            exc_info=req_result,
        )
        # * A transient read failure is not a resolved request. Editing the
        # * card here would destroy the Owner's only decision surface.
        await answer_alert(q, replies.err_db_retry(locale, plain=True))
        return
    if not req_result:
        await answer_ack(q)
        await cb_error_edit(
            q,
            t("admins.error.request_not_found", locale, plain=True),
            log_level="debug",
            log_label="promote_decision not-found",
        )
        return
    req = req_result
    # * A concurrent tap may have resolved the request after our fetch.
    if req.get("status") != "pending":
        await answer_ack(q)
        await cb_error_edit(
            q,
            t("admins.error.request_not_found", locale, plain=True),
            log_label="promote_decision resolved",
        )
        return
    target_id = req.get("target_user_id", 0)
    target_fname = req.get("first_name", str(target_id))

    if action == "promo_approve":
        # * A request can outlive an ownership transfer. Approving it would
        # * rewrite the owner assignment as Admin, so the Owner role is
        # * refused here and the request stays pending.
        try:
            target_role = await db.users_roles.get_effective_role(target_id, fresh=True)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("promo_approve target role lookup failed for %d", target_id)
            await answer_alert(
                q, t("admins.error.role_lookup_failed", locale, plain=True)
            )
            return
        if target_role == "owner":
            await answer_alert(
                q, t("admins.promote.target_is_owner", locale, plain=True)
            )
            return
        # * A banned target must not gain rank through a queued request.
        ban_refusal = await banned_target_refusal(
            target_id, locale, log_label="promo_approve ban-guard"
        )
        if ban_refusal is not None:
            # * The refusal rejects this attempt, not the request. Keep the
            # * card live so the Owner can still reject the request.
            await answer_alert(q, ban_refusal)
            return
        # * A queued request can outlive the target becoming a bot (or the
        # * request can be filed before the bot is verified). Approving it
        # * would grant privilege to a non-actor; leave the request pending
        # * for the Owner to reject. An Admin grant also fails closed when
        # * the target cannot be proven human.
        bot_refusal = await identity.bot_grant_refusal(
            ctx, target_id, ctx.bot, "admin", locale
        )
        if bot_refusal is not None:
            await answer_alert(q, bot_refusal)
            return
        if not await _still_owner(q, locale, admin.id):
            return
        # * The claim and the grant share one transaction. A split pair could
        # * commit a terminal decision and then fail the grant, leaving a
        # * request no reviewer could decide again.
        try:
            granted = await db.queues_db.resolve_and_grant_admin(
                request_id,
                target_id,
                admin.id,
                expected_role=target_role,
                expect_no_role=target_role is None,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("approve decision failed for request %s", request_id)
            # * The transaction did not commit; the request is still pending
            # * and the card must stay decidable for a retry.
            await answer_alert(q, t("admins.decision.approve_fail", locale, plain=True))
            return
        if not granted:
            # * False covers two outcomes: a concurrent decision resolved the
            # * request, or this reviewer no longer holds the Owner tier. Only
            # * the first closes the card; the second must leave it live for
            # * the real Owner instead of destroying the only decision surface.
            still_pending = False
            try:
                current = await db.queues_db.get_request_by_id(request_id)
            except Exception as exc:
                log.warning(
                    "promo_approve post-check read failed for %s: %s", request_id, exc
                )
                current = None
            if current is not None:
                still_pending = current.get("status") == "pending"
            if still_pending:
                await answer_alert(q, replies.perm_owner_only(locale, plain=True))
                return
            await answer_ack(q)
            await cb_error_edit(
                q,
                t("admins.error.request_not_found", locale, plain=True),
                log_label="promo_approve already-resolved",
            )
            return
        await answer_ack(q)
        # * The assignment already revoked the previous role in the same
        # * transaction; a second revocation would strip the new admin role.
        try:
            await db.users_cache.upsert_user(target_id, None, target_fname)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning(
                "promo_approve cleanup failed for target=%d: %s", target_id, exc
            )
        log_text = promote_approved_log(
            target_id,
            target_fname,
            admin.id,
            display_name(admin),
            request_id,
        )
        # * Rebuild the card from the stored request. Reading the plain
        # * message text lost the rich structure and let a member name with
        # * markup rewrite the staff card.
        decision_text = promote_request_log(
            target_id,
            target_fname,
            req.get("username"),
            request_id,
            decision="Approved",
            decided_by_id=admin.id,
            decided_by_fname=display_name(admin),
            requested_at=req.get("requested_at"),
        )
        target_locale = await locale_for_user(target_id)
        notify_results = await asyncio.gather(
            safe_edit_cb(q, decision_text, reply_markup=None),
            send_text(
                ctx.bot,
                target_id,
                t(
                    "admins.decision.approve_dm",
                    target_locale,
                    community=cfg.community_name,
                ),
            ),
            send_log(ctx.bot, log_text),
            return_exceptions=True,
        )
        throw_if_cancelled(notify_results)
        for i, r in enumerate(notify_results):
            if isinstance(r, BaseException):
                log.debug("promo_approve notify[%d] failed: %s", i, r)

    elif action == "promo_reject":
        if not await _still_owner(q, locale, admin.id):
            return
        # * Resolve first and atomically: only the winner may mutate the UI.
        # * The claim re-checks ownership under the transfer lock, mirroring
        # * approve, so a transfer landing after the pre-check cannot leave
        # * a just-demoted reviewer terminally rejecting the request.
        try:
            resolved = await db.queues_db.resolve_and_reject(request_id, admin.id)
        except Exception:
            log.exception("resolve(rejected) failed for request %s", request_id)
            # * A failed write leaves the request pending; keep the card.
            await answer_alert(q, t("admins.decision.reject_fail", locale, plain=True))
            return
        if not resolved:
            # * False covers a concurrent decision and lost ownership. Only
            # * the first closes the card; the second keeps it live.
            still_pending = False
            try:
                current = await db.queues_db.get_request_by_id(request_id)
            except Exception as exc:
                log.warning(
                    "promo_reject post-check read failed for %s: %s", request_id, exc
                )
                current = None
            if current is not None:
                still_pending = current.get("status") == "pending"
            if still_pending:
                await answer_alert(q, replies.perm_owner_only(locale, plain=True))
                return
            await answer_ack(q)
            await cb_error_edit(
                q,
                t("admins.error.request_not_found", locale, plain=True),
                log_label="promo_reject already-resolved",
            )
            return
        await answer_ack(q)
        log_text = promote_rejected_log(
            target_id,
            target_fname,
            admin.id,
            display_name(admin),
            request_id,
        )
        decision_text = promote_request_log(
            target_id,
            target_fname,
            req.get("username"),
            request_id,
            decision="Rejected",
            decided_by_id=admin.id,
            decided_by_fname=display_name(admin),
            requested_at=req.get("requested_at"),
        )
        target_locale = await locale_for_user(target_id)
        reject_results = await asyncio.gather(
            safe_edit_cb(q, decision_text, reply_markup=None),
            send_text(
                ctx.bot,
                target_id,
                t("admins.decision.reject_dm", target_locale, plain=True),
            ),
            send_log(ctx.bot, log_text),
            return_exceptions=True,
        )
        throw_if_cancelled(reject_results)
        for i, r in enumerate(reject_results):
            if isinstance(r, BaseException):
                log.debug("promo_reject notify[%d] failed: %s", i, r)

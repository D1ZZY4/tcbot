# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Kick executor and its conversation-scope adapter."""

from __future__ import annotations

import asyncio

from pyrogram.types import Message

from tcbot import cfg, telegram_actions
from tcbot import database as db
from tcbot.modules.helper import buttons, guards, identity
from tcbot.modules.helper.context import Ctx, chat_id_of, display_name
from tcbot.modules.helper.demote_actions import demote_before_enforcement
from tcbot.modules.helper.locale import locale_for_update
from tcbot.modules.helper.logs.moderation import kick_log
from tcbot.modules.helper.menus import replies
from tcbot.modules.helper.pipelines.proof_post import (
    ProofUpload,
    upload_proof_for_action,
)
from tcbot.modules.helper.rich.edit_msg import safe_edit_message, send_log
from tcbot.modules.helper.rich.reply_msg import reply_rich
from tcbot.modules.helper.rich.send_msg import send_text
from tcbot.modules.helper.scope import flow_scope
from tcbot.utils.dispatch import (
    is_benign_telegram_error,
    is_permanent_telegram_error,
    throw_if_cancelled,
)
from tcbot.utils.errors.exceptions import UnresolvableTarget
from tcbot.utils.i18n import Safe, t
from tcbot.utils.logger import get_logger
from tcbot.utils.transport import TELEGRAM_ACTION_TIMEOUT

log = get_logger(__name__)


# ────────────────────────── Kick executor ───────────────────────── #


async def _active_restriction_refusal(
    target_id: int,
    target_name: str,
    locale: str,
) -> str | None:
    """Return the refusal when a kick would lift an active federation decision.

    A kick is a ban followed by an unban, and ``channels.EditBanned`` replaces
    the complete rights object. Kicking a banned or muted target would clear
    that restriction in this chat, so the command must defer to the authorized
    unban or unmute path. A failed read refuses as well: an unknown state must
    not risk lifting a restriction.
    """
    ban_r, mute_r = await asyncio.gather(
        db.bans_db.get_active_ban(target_id),
        db.mutes_db.get_active_mute(target_id),
        return_exceptions=True,
    )
    throw_if_cancelled((ban_r, mute_r))
    user = Safe(identity.display_ref(target_id, target_name, locale=locale))
    if isinstance(ban_r, BaseException) or isinstance(mute_r, BaseException):
        log.warning(
            "Kick cross-state read failed for target=%d: ban=%s mute=%s",
            target_id,
            ban_r,
            mute_r,
        )
        return t("kicking.error.cross_state_unavailable", locale, user=user)
    if ban_r is not None:
        return t("kicking.error.active_ban", locale, user=user)
    if mute_r is not None:
        return t("kicking.error.active_mute", locale, user=user)
    return None


async def execute_kick(
    ctx: Ctx,
    target_id: int,
    target_name: str,
    reason_text: str,
    proof_msgs: list[Message] | None = None,
    prompt_chat: int | None = None,
    prompt_id: int | None = None,
) -> None:
    """Kick (ban then immediately unban) a user from the current group."""
    msg = ctx.effective_message
    effective_user = ctx.effective_user
    effective_chat = ctx.effective_chat
    if effective_user is None or effective_chat is None or msg is None:
        log.warning("Kick executor called without user, chat, or message")
        return
    chat_id = chat_id_of(effective_chat)
    admin_id = effective_user.id
    admin_fname = display_name(effective_user)
    locale = await locale_for_update(ctx)

    # * Re-check the executor against the target before anything is
    # * recorded. The entry command compared the two roles, but the proof
    # * window can stay open for a minute, and a target promoted in that
    # * window must not be actioned by a moderator who no longer outranks
    # * them. The check runs before the audit row and the proof upload so
    # * a refused kick leaves no record and no orphan proof behind.
    # * The rank refusal and the cross-state reads are independent pure
    # * reads; settle them in one layer and reapply refusal-first precedence.
    refusal_r, cross_r = await asyncio.gather(
        guards.enforcement_refusal(
            admin_id,
            target_id,
            min_role="moderator",
            action="Kick",
            locale=locale,
        ),
        _active_restriction_refusal(target_id, target_name, locale),
        return_exceptions=True,
    )
    throw_if_cancelled((refusal_r, cross_r))
    if isinstance(refusal_r, BaseException):
        raise refusal_r
    if isinstance(cross_r, BaseException):
        raise cross_r
    if refusal_r is not None:
        await reply_rich(
            msg,
            refusal_r,
            log_label="execute_kick rank-refusal",
        )
        return
    if cross_r is not None:
        await reply_rich(
            msg,
            cross_r,
            log_label="execute_kick cross-state refusal",
        )
        return

    # * Optional proof is archived with the decision, so it has to land
    # * before the audit row; a failed upload degrades to a kick without
    # * evidence.
    proof_upload: ProofUpload | None = None
    if proof_msgs:
        try:
            proof_upload = await upload_proof_for_action(
                ctx.bot, proof_msgs, target_id, admin_id, admin_fname
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            log.warning("Kick proof upload skipped for target=%d", target_id)

    # * The proof upload can outlive a demotion or a target promotion.
    # * Repeat the fresh gate immediately before the audit record.
    refusal = await guards.enforcement_refusal(
        admin_id,
        target_id,
        min_role="moderator",
        action="Kick",
        locale=locale,
    )
    if refusal is not None:
        await reply_rich(
            msg,
            refusal,
            log_label="execute_kick rank-refusal after proof",
        )
        return

    # * Audit first: the DB kick record must exist before enforcement.
    # * A failed write aborts with a retry reply instead of leaving an
    # * enforced but unaudited kick that /check can never see.
    kick_action_id: int | None = None
    kick_delivered = False
    ban_landed = False
    ban_in_flight = False
    repair_queued = False

    async def _queue_unban_repair() -> None:
        """Queue durable repair once when a landed ban was never lifted."""
        nonlocal repair_queued
        if kick_action_id is None or not ban_landed or kick_delivered or repair_queued:
            return
        try:
            repair_run = await db.moderation_delivery.queue_kick_unban_repair(
                kick_action_id, chat_id, admin_id
            )
        except Exception:
            # * The flag stays unset: the repair is not durable, and the
            # * failure must stay visible instead of claiming queued.
            log.exception("Kick repair queue failed for action=%s", kick_action_id)
        else:
            repair_queued = True
            if repair_run is not None:
                log.warning(
                    "Kick left target=%d banned in %d; repair run %s queued",
                    target_id,
                    chat_id,
                    repair_run,
                )

    try:
        kick_action_id = await db.kicks_db.log_kick(
            target_id,
            chat_id,
            reason_text,
            admin_id,
            proof_items=proof_upload.documents() if proof_upload else None,
            proof_expected_count=(
                proof_upload.expected_item_count if proof_upload else 0
            ),
            destination_chat_id=cfg.proofs[0],
            destination_thread_id=cfg.proofs[1],
        )
    except Exception:
        log.exception("log_kick DB write failed for target=%d", target_id)
        await reply_rich(
            msg,
            replies.err_db_retry(locale, plain=True),
            log_label="execute_kick log-failed",
        )
        return
    try:
        # * The demote belongs inside the protected block: the audit row now
        # * exists, so cancellation here must still mark it failed instead of
        # * leaving a completed kick with no enforcement and no repair.
        # * Best-effort by design: a lookup failure must not skip enforcement.
        enforced_role = await demote_before_enforcement(
            ctx.bot,
            target_id,
            target_name,
            trigger="kick",
            executor_id=admin_id,
            executor_fname=admin_fname,
        )
        if enforced_role == "owner":
            # * A target promoted to Owner after the entry gates is protected:
            # * the helper refuses the demote and returns "owner" so the ban
            # * must not land. Mark the audit row failed and report the refusal.
            log.warning(
                "Kick refused: target=%d became Owner before enforcement", target_id
            )
            try:
                await db.kicks_db.mark_kick_failed(kick_action_id)
            except Exception:
                log.exception(
                    "Kick status ctx failed on Owner refusal for action=%s",
                    kick_action_id,
                )
            await reply_rich(
                msg,
                t(
                    "identity.refuse.kick.owner",
                    locale,
                    line=Safe(
                        identity.display_ref(target_id, target_name, locale=locale)
                    ),
                ),
                log_label="Kick Owner protection",
            )
            return
        # * Verify the demote landed before touching Telegram, mirroring
        # * ban and mute: a merely kicked staff holder who rejoins clean
        # * gets no join-time repair, so a surviving role would keep
        # * federation rank until a manual demote. A failed verify read
        # * aborts fail closed and fails the audit row, like the worker:
        # * the late gate below cannot see a surviving lower role.
        try:
            live_role = await db.users_roles.get_effective_role(target_id, fresh=True)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception(
                "Kick demote verify read failed for target=%d; "
                "aborting before enforcement",
                target_id,
            )
            try:
                await db.kicks_db.mark_kick_failed(kick_action_id)
            except Exception:
                log.exception(
                    "Kick status ctx failed on demote verify read failure "
                    "for action=%s",
                    kick_action_id,
                )
            await reply_rich(
                msg,
                replies.err_db_retry(locale, plain=True),
                log_label="Kick demote verify read failure",
            )
            return
        if live_role:
            log.warning(
                "Kick refused: target=%d still holds role %s after the demote gate",
                target_id,
                live_role,
            )
            try:
                await db.kicks_db.mark_kick_failed(kick_action_id)
            except Exception:
                log.exception(
                    "Kick status ctx failed on demote verify refusal for action=%s",
                    kick_action_id,
                )
            await reply_rich(
                msg,
                t(
                    "identity.refuse.kick.owner",
                    locale,
                    line=Safe(
                        identity.display_ref(target_id, target_name, locale=locale)
                    ),
                )
                if live_role == "owner"
                else replies.err_db_retry(locale, plain=True),
                log_label="Kick demote verify refusal",
            )
            return
        # * The demote gate awaits a fresh role read, a role write, a log send
        # * and a DM. Those awaits are not covered by the gate after the proof
        # * upload, so a moderator demoted in that window could still land the
        # * kick. Re-run the gate before touching Telegram and fail the audit
        # * row when it refuses.
        late_refusal = await guards.enforcement_refusal(
            admin_id,
            target_id,
            min_role="moderator",
            action="Kick",
            locale=locale,
            supplied_target_role=live_role,
        )
        if late_refusal is not None:
            try:
                await db.kicks_db.mark_kick_failed(kick_action_id)
            except Exception:
                log.exception(
                    "Kick status ctx failed on late rank refusal for action=%s",
                    kick_action_id,
                )
            await reply_rich(
                msg,
                late_refusal,
                log_label="execute_kick rank-refusal after demote",
            )
            return
        # * A ban or mute can land during the proof, demote, or rank window.
        # * Re-read at the mutation point so this kick cannot lift it.
        cross_refusal = await _active_restriction_refusal(
            target_id, target_name, locale
        )
        if cross_refusal is not None:
            if kick_action_id is not None:
                try:
                    await db.kicks_db.mark_kick_failed(kick_action_id)
                except Exception:
                    log.exception(
                        "Kick status ctx failed on cross-state refusal for action=%s",
                        kick_action_id,
                    )
            await reply_rich(
                msg,
                cross_refusal,
                log_label="execute_kick cross-state refusal after demote",
            )
            return
        ban_in_flight = True
        try:
            await asyncio.wait_for(
                telegram_actions.ban_member(ctx.bot, chat_id, target_id),
                timeout=TELEGRAM_ACTION_TIMEOUT,
            )
        except TimeoutError:
            # * A deadline cancels only the local RPC: Telegram may already
            # * have applied the ban. Treat it as landed so the repair path
            # * unbans defensively instead of stranding the target.
            ban_landed = True
            ban_in_flight = False
            raise
        except asyncio.CancelledError:
            # * Keep the flag for the outer cancellation handler: the ban may
            # * have landed before the cancellation was delivered.
            raise
        except Exception:
            ban_in_flight = False
            raise
        ban_in_flight = False
        # * Only a ban that actually landed can leave the target stranded.
        # * Without this flag a failed ban queued a no-op repair that the
        # * worker settled as success, flipping the audit row back to
        # * "completed" for a kick that never happened.
        ban_landed = True
        proof_link: str | None = proof_upload.link if proof_upload else None
        proof_btn = buttons.action_proof_btn(target_id, proof_link, locale)
        chat_title = effective_chat.title or str(chat_id)
        log_text = kick_log(
            target_id,
            target_name,
            admin_id,
            admin_fname,
            reason_text,
            chat_id,
            chat_title,
        )
        # * Two independent side-effects run in parallel: the unban that
        # * converts the ban into a "kick" (user can rejoin) and the
        # * federation log-channel post. The audit write already landed
        # * above, so a failure here can never leave an unaudited kick.
        # * The user-facing reply runs *after* the unban completes so we
        # * know whether the unban failed -- otherwise the admin would see
        # * "kicked" while the user is still banned.
        unban_result, log_send_result = await asyncio.gather(
            asyncio.wait_for(
                telegram_actions.unban_member(ctx.bot, chat_id, target_id),
                timeout=TELEGRAM_ACTION_TIMEOUT,
            ),
            send_log(
                ctx.bot,
                log_text,
                reply_markup=proof_btn,
            ),
            return_exceptions=True,
        )
        throw_if_cancelled((unban_result, log_send_result))
        if isinstance(unban_result, BaseException):
            # * One bounded retry: a transient refusal otherwise strands
            # * the user banned with only a kick log (the ban record
            # * repairs it, which a kick never records).
            log.debug(
                "unban_chat_member retrying once for target=%d: %s",
                target_id,
                unban_result,
            )
            try:
                if isinstance(unban_result, UnresolvableTarget):
                    # * Terminal by construction: a second identical RPC
                    # * cannot land, so fall into the stranded handling.
                    raise unban_result
                await asyncio.wait_for(
                    telegram_actions.unban_member(ctx.bot, chat_id, target_id),
                    timeout=TELEGRAM_ACTION_TIMEOUT,
                )
                log.info("kick unban retry succeeded for target=%d", target_id)
                unban_result = True
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # * Either refusal can strand the target: the first error may
                # * be benign while the retry is not, or the reverse. Repair
                # * unless BOTH are known-benign "nothing to do" responses.
                log.warning(
                    "unban_chat_member failed after kick for target=%d: %s",
                    target_id,
                    exc,
                )
                stranded = not is_benign_telegram_error(
                    unban_result
                ) or not is_benign_telegram_error(exc)
                if kick_action_id and stranded:
                    # * The record started completed when the ban landed, but
                    # * the rejoin step did not. Mark it failed before the
                    # * repair queue so history never claims a finished kick
                    # * while the target is still banned.
                    try:
                        await db.kicks_db.mark_kick_failed(kick_action_id)
                    except Exception:
                        log.exception(
                            "Kick status ctx failed for action=%s",
                            kick_action_id,
                        )
                    await _queue_unban_repair()
        kick_delivered = not isinstance(unban_result, BaseException)
        if kick_delivered and kick_action_id is not None:
            # * The pair landed: close the audit row and retire the dormant
            # * reconcile run queued with it. Either step failing leaves the
            # * durable run to finish both (its unban is benign and its
            # * close is the same transition), so failures are logged here
            # * instead of failing a kick that already landed.
            try:
                await db.kicks_db.mark_kick_completed(kick_action_id)
            except Exception:
                log.exception("Kick completion failed for action=%s", kick_action_id)
            try:
                dormant_run = await db.moderation_delivery.run_id_by_idempotency_key(
                    f"moderation:{kick_action_id}:kick-unban:v1"
                )
                if dormant_run is not None:
                    await db.moderation_delivery.cancel_run(
                        dormant_run,
                        error_detail="kick completed by the executor",
                        expected=True,
                    )
            except Exception:
                log.exception(
                    "Kick dormant reconcile cancel failed for action=%s",
                    kick_action_id,
                )
        if isinstance(log_send_result, BaseException):
            log.error(
                "Kick log send failed: %s", log_send_result, exc_info=log_send_result
            )
        unban_warning = (
            Safe(t("kicking.warn.unban", locale))
            if isinstance(unban_result, BaseException)
            else Safe("")
        )
        summary = replies.outcome_card(
            t("kicking.summary.title", locale, plain=True),
            [
                (
                    t("checking.ban_info.table.user", locale, plain=True),
                    identity.display_ref(target_id, target_name, locale=locale),
                ),
                (
                    t("checking.ban_info.table.reason", locale, plain=True),
                    t(
                        "common.outcome.reason",
                        locale,
                        reason=replies.display_reason(reason_text, locale),
                    ),
                ),
                (
                    t("common.outcome.result", locale, plain=True),
                    Safe(f"{t('kicking.rejoin.body', locale)}{unban_warning}"),
                ),
            ],
            locale,
        )
        # * Edit the proof prompt in place like the mute executor: a fresh
        # * reply for every kick doubles the chat noise and buries the
        # * prompt. Falls back to a reply when the prompt is gone/unknown.
        if prompt_chat is not None and prompt_id is not None:
            edited = False
            try:
                edited = await safe_edit_message(
                    ctx.bot, prompt_chat, prompt_id, summary, reply_markup=proof_btn
                )
            except Exception as exc:
                log.debug("Kick summary prompt edit failed: %s", exc)
            if not edited:
                # * A deleted prompt returns False rather than raising; send
                # * the outcome to its recorded chat instead of replying to
                # * the message that just failed the edit.
                try:
                    await send_text(
                        ctx.bot, prompt_chat, summary, reply_markup=proof_btn
                    )
                except Exception as exc:
                    log.debug("Kick summary fallback send failed: %s", exc)
        else:
            await reply_rich(msg, summary, log_label="Kick", reply_markup=proof_btn)
    except asyncio.CancelledError:
        # * Cancellation is a BaseException, so the Exception branch below
        # * would skip the repair and leave a completed kick record with no
        # * enforcement and no reconcile run. Repair it, then re-raise so
        # * shutdown cancellation still propagates.
        if ban_in_flight:
            # * The ban RPC was in flight. Its outcome is uncertain, exactly
            # * like a timeout, so treat it as landed and unban defensively.
            ban_landed = True
        if kick_action_id is not None and not kick_delivered:
            # * A cancellation after the ban landed but before the unban is
            # * the one case with no in-place repair: mark failed, then queue
            # * the durable reconcile run before the cancellation propagates.
            # * Shield the pair: a second cancellation during those writes
            # * must not lose the only durable record that the ban landed.
            async def _repair_after_cancel() -> None:
                try:
                    await db.kicks_db.mark_kick_failed(kick_action_id)
                except Exception:
                    log.exception(
                        "Kick status ctx failed during cancellation for action=%s",
                        kick_action_id,
                    )
                await _queue_unban_repair()

            repair_task = asyncio.ensure_future(_repair_after_cancel())
            while not repair_task.done():
                try:
                    await asyncio.shield(repair_task)
                except asyncio.CancelledError:
                    if repair_task.done():
                        break
            if not repair_task.cancelled():
                repair_exc = repair_task.exception()
                if repair_exc is not None:
                    # * No exc_info here: this log runs inside the outer
                    # * cancellation handler, so logging.exception would
                    # * attach the cancellation traceback instead of the
                    # * repair failure. The mark and queue steps already
                    # * log their own failures with tracebacks.
                    log.warning("Kick cancellation repair failed: %s", repair_exc)
        raise
    except Exception as exc:
        # * An unaddressable target or lost right is an expected outcome.
        # * It stays visible in the failed audit row without an Error Report.
        if is_permanent_telegram_error(exc):
            log.warning("Kick not delivered for %s in %s: %s", target_id, chat_id, exc)
        else:
            log.exception("Kick failed for %s in %s", target_id, chat_id)
        if kick_action_id is not None and not kick_delivered:
            try:
                await db.kicks_db.mark_kick_failed(kick_action_id)
            except Exception:
                log.exception("Kick status ctx failed for action=%s", kick_action_id)
            # * An exception after the ban landed can also strand the user;
            # * queue the same durable reconcile run as the cancellation path.
            await _queue_unban_repair()
        await reply_rich(
            msg,
            t(
                "kicking.error.body",
                locale,
                user=Safe(identity.display_ref(target_id, target_name, locale=locale)),
            ),
            log_label="Kick error",
        )


# ──────────────────────── Executor adapter ──────────────────────── #


async def _exec_kick(ctx: Ctx) -> None:
    """Pop kick data from the conversation scope and call execute_kick."""
    if ctx.user_data is None:
        log.warning("_exec_kick called without user_data")
        return
    scope = flow_scope(ctx)
    target_id = scope.pop("kick_target_id", 0)
    target_name = scope.pop("kick_target_name", "")
    reason_text = scope.pop("kick_reason", "")
    proof_msgs = scope.pop("kick_proof_msgs", None)
    prompt_chat = scope.pop("kick_prompt_chat", None)
    prompt_id = scope.pop("kick_prompt_id", None)
    scope.pop("kick_extra_info", None)
    await execute_kick(
        ctx,
        target_id,
        target_name,
        reason_text,
        proof_msgs=proof_msgs,
        prompt_chat=prompt_chat,
        prompt_id=prompt_id,
    )


__all__ = ["execute_kick"]

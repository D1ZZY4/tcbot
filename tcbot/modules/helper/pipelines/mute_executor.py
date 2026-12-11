# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Mute and unmute executors with the conversation-scope adapter."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from pyrogram import Client

from tcbot import cfg
from tcbot import database as db
from tcbot.modules.helper import buttons, guards, identity
from tcbot.modules.helper.context import Ctx, display_name
from tcbot.modules.helper.demote_actions import demote_before_enforcement
from tcbot.modules.helper.locale import locale_for_update
from tcbot.modules.helper.logs.moderation import mute_log, unmute_log
from tcbot.modules.helper.menus import replies
from tcbot.modules.helper.pipelines.proof_post import (
    ProofUpload,
    upload_proof_for_action,
)
from tcbot.modules.helper.rich.edit_msg import safe_edit_message, send_log
from tcbot.modules.helper.rich.reply_msg import reply_rich
from tcbot.modules.helper.rich.send_msg import send_text
from tcbot.modules.helper.scope import flow_scope
from tcbot.utils.dispatch import throw_if_cancelled
from tcbot.utils.i18n import Safe, t
from tcbot.utils.logger import get_logger
from tcbot.utils.time_and_date import fmt_duration, utc_now
from tcbot.workers.enforcement.core import deliver_queued_run
from tcbot.workers.enforcement.reporting import report_partial_failure

if TYPE_CHECKING:
    from datetime import timedelta

log = get_logger(__name__)

# ────────────────────────── Mute executor ───────────────────────── #


async def execute_mute(bot: Client, ctx: Ctx, meta: dict[str, Any]) -> None:
    """Apply a federation-wide mute across all connected groups."""
    target_id = meta.get("mute_target_id")
    admin_id = meta.get("mute_admin_id")
    if not target_id or not admin_id:
        log.warning("execute_mute called with incomplete mute state; aborting")
        return
    target_fname = meta.get("mute_target_fname") or str(target_id)
    locale = await locale_for_update(ctx)
    reason_text = meta.get("mute_reason") or ""
    duration: timedelta | None = meta.get("mute_duration")
    proof_msgs = meta.get("mute_proof_msgs")
    prompt_chat = meta.get("mute_prompt_chat")
    prompt_id = meta.get("mute_prompt_id")
    dur_str = fmt_duration(duration, locale)
    admin_fname = meta.get("mute_admin_fname", "Admin")
    chat_id = ctx.effective_chat.id if ctx.effective_chat else None
    if chat_id is None:
        log.warning("execute_mute called without effective_chat")
        return
    # * Re-check the executor against the target before anything is
    # * recorded. The entry command compared the two roles, but the proof
    # * window can stay open for a minute, and a target promoted in that
    # * window must not be actioned by a moderator who no longer outranks
    # * them. The check runs before the active-mute record so a refused
    # * mute leaves no state behind.
    refusal = await guards.enforcement_refusal(
        admin_id,
        target_id,
        min_role="moderator",
        action="Mute",
        locale=locale,
    )
    if refusal is not None:
        await safe_edit_message(
            bot,
            prompt_chat,
            prompt_id,
            refusal,
            log_level="debug",
            log_label="execute_mute rank-refusal",
            catch_all=True,
        )
        return
    # * channels.editBanned replaces the participant's complete rights. A
    # * mute sent while a ban is active would clear the ban in Telegram while
    # * the database still records it. A ban is the stronger decision; refuse
    # * the mute until the ban is lifted. The ban read and the group list are
    # * independent, so they settle together; failure precedence below
    # * matches the previous sequential order.
    ban_r, groups_r = await asyncio.gather(
        db.bans_db.get_active_ban(target_id),
        db.groups_db.active_groups(),
        return_exceptions=True,
    )
    throw_if_cancelled((ban_r, groups_r))
    if isinstance(ban_r, BaseException):
        log.error(
            "execute_mute active-ban read failed for target=%d: %s",
            target_id,
            ban_r,
            exc_info=ban_r,
        )
        await safe_edit_message(
            bot,
            prompt_chat,
            prompt_id,
            replies.err_db_retry(locale, plain=True),
            log_level="debug",
            log_label="execute_mute ban-read-fail",
            catch_all=True,
        )
        return
    if ban_r is not None:
        await safe_edit_message(
            bot,
            prompt_chat,
            prompt_id,
            t(
                "muting.note.banned",
                locale,
                user=Safe(identity.display_ref(target_id, target_fname, locale=locale)),
            ),
            log_level="debug",
            log_label="execute_mute banned-target",
            catch_all=True,
        )
        return
    if isinstance(groups_r, BaseException):
        log.error(
            "execute_mute: active_groups failed for target=%d: %s",
            target_id,
            groups_r,
            exc_info=groups_r,
        )
        await safe_edit_message(
            bot,
            prompt_chat,
            prompt_id,
            t(
                "muting.note.groups_fail",
                locale,
                user=Safe(identity.display_ref(target_id, target_fname, locale=locale)),
            ),
            log_level="debug",
            log_label="execute_mute groups-fail",
            catch_all=True,
        )
        return
    groups = groups_r
    groups = db.groups_db.with_primary_groups(groups, (cfg.main_group,))
    proof_upload: ProofUpload | None = None
    if proof_msgs:
        try:
            proof_upload = await upload_proof_for_action(
                bot, proof_msgs, target_id, admin_id, admin_fname
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            log.warning("Mute proof upload skipped for target=%d", target_id)
    # * The proof upload can outlive a demotion or a target promotion.
    # * Repeat the fresh gate immediately before the decision is written.
    refusal = await guards.enforcement_refusal(
        admin_id,
        target_id,
        min_role="moderator",
        action="Mute",
        locale=locale,
    )
    if refusal is not None:
        await safe_edit_message(
            bot,
            prompt_chat,
            prompt_id,
            refusal,
            reply_markup=None,
            log_level="debug",
            log_label="execute_mute rank-refusal after proof",
            catch_all=True,
        )
        return
    # * The demote gate must precede the decision write: record_mute queues a
    # * durable run, so a later "owner" verdict could not stop the worker.
    enforced_role = await demote_before_enforcement(
        bot,
        target_id,
        target_fname,
        trigger="mute",
        executor_id=admin_id,
        executor_fname=admin_fname,
    )
    if enforced_role == "owner":
        log.warning(
            "Mute refused: target=%d became Owner before the decision write", target_id
        )
        await safe_edit_message(
            bot,
            prompt_chat,
            prompt_id,
            t(
                "identity.refuse.mute.owner",
                locale,
                line=Safe(identity.display_ref(target_id, target_fname, locale=locale)),
            ),
            reply_markup=None,
            log_level="debug",
            log_label="Mute Owner protection",
            catch_all=True,
        )
        return
    # * Verify the demote landed before the decision is written, mirroring
    # * the ban executor: a role surviving beside a fresh mute would need a
    # * manual demote. A failed verify read keeps the documented
    # * best-effort demote semantics; a successful read that still finds a
    # * role refuses.
    try:
        live_role = await db.users_roles.get_effective_role(target_id, fresh=True)
    except asyncio.CancelledError:
        raise
    except Exception:
        log.warning(
            "Mute demote verify read failed for target=%d; proceeding best-effort",
            target_id,
        )
        live_role = None
    if live_role:
        log.warning(
            "Mute refused: target=%d still holds role %s after the demote gate",
            target_id,
            live_role,
        )
        await safe_edit_message(
            bot,
            prompt_chat,
            prompt_id,
            t(
                "identity.refuse.mute.owner",
                locale,
                line=Safe(identity.display_ref(target_id, target_fname, locale=locale)),
            )
            if live_role == "owner"
            else replies.err_db_retry(locale, plain=True),
            reply_markup=None,
            log_level="debug",
            log_label="Mute demote verify refusal",
            catch_all=True,
        )
        return
    # * The demote gate reads and writes a role and sends a log and a DM. None
    # * of those awaits was covered by the gate after the proof upload, so a
    # * moderator demoted in that window could still file a federation mute.
    # * Re-run the gate before the decision write, while it can still be stopped.
    late_refusal = await guards.enforcement_refusal(
        admin_id,
        target_id,
        min_role="moderator",
        action="Mute",
        locale=locale,
    )
    if late_refusal is not None:
        await safe_edit_message(
            bot,
            prompt_chat,
            prompt_id,
            late_refusal,
            reply_markup=None,
            log_level="debug",
            log_label="execute_mute rank-refusal after demote",
            catch_all=True,
        )
        return
    # * The active-ban read at entry predates the proof upload and the
    # * demote gate. A ban filed in that window must refuse this mute
    # * before the decision is recorded, exactly as the kick executor
    # * rechecks before its write: channels.editBanned replaces the
    # * complete restriction, so recording the mute would contradict
    # * the ban even though the worker refuses to apply it.
    try:
        active_ban = await db.bans_db.get_active_ban(target_id)
    except Exception:
        log.exception(
            "execute_mute late active-ban read failed for target=%d", target_id
        )
        await safe_edit_message(
            bot,
            prompt_chat,
            prompt_id,
            replies.err_db_retry(locale, plain=True),
            log_level="debug",
            log_label="execute_mute late ban-read-fail",
            catch_all=True,
        )
        return
    if active_ban is not None:
        await safe_edit_message(
            bot,
            prompt_chat,
            prompt_id,
            t(
                "muting.note.banned",
                locale,
                user=Safe(identity.display_ref(target_id, target_fname, locale=locale)),
            ),
            log_level="debug",
            log_label="execute_mute late banned-target",
            catch_all=True,
        )
        return

    # * The decision lands before the fan-out: no group is touched on a
    # * database failure. The decision and the live state are one record,
    # * so the mute and its history cannot disagree.
    record_r: BaseException | None = None
    run_id: int | None = None
    # * Compute the absolute deadline after the proof upload and demote gate,
    # * immediately before the write. Capturing it at executor entry let a
    # * slow upload consume most of a short mute: the worker then applied a
    # * restriction with under 30 seconds left, which Telegram treats as
    # * permanent while the stored expiry said otherwise.
    until = utc_now() + duration if duration else None
    try:
        _, run_id = await db.mutes_db.record_mute(
            target_id,
            chat_id,
            reason_text,
            admin_id,
            until=until,
            requested_duration_seconds=(
                int(duration.total_seconds()) if duration is not None else None
            ),
            enforcement_chat_ids=[int(grp.get("chat_id", 0)) for grp in groups],
            proof_items=proof_upload.documents() if proof_upload else None,
            proof_expected_count=(
                proof_upload.expected_item_count if proof_upload else 0
            ),
            destination_chat_id=cfg.proofs[0],
            destination_thread_id=cfg.proofs[1],
        )
    except asyncio.CancelledError:
        raise
    except db.mutes_db.ActiveBanPresent:
        # * A ban landed after the late read; the transaction refused the
        # * mute write, so no decision exists to clean up.
        await safe_edit_message(
            bot,
            prompt_chat,
            prompt_id,
            t(
                "muting.note.banned",
                locale,
                user=Safe(identity.display_ref(target_id, target_fname, locale=locale)),
            ),
            reply_markup=None,
            log_level="debug",
            log_label="execute_mute in-transaction banned-target",
            catch_all=True,
        )
        return
    except Exception as exc:
        record_r = exc
    if record_r is not None:
        log.error(
            "execute_mute: mute DB write failed for target=%d (%s)",
            target_id,
            record_r,
            exc_info=record_r,
        )
        await safe_edit_message(
            bot,
            prompt_chat,
            prompt_id,
            t(
                "muting.note.db_fail",
                locale,
                user=Safe(identity.display_ref(target_id, target_fname, locale=locale)),
            ),
            log_level="debug",
            log_label="execute_mute DB-fail",
            catch_all=True,
        )
        return
    # * The last protected-target check that could stop this mute ran after
    # * the demote gate and before the write. The decision and its durable run
    # * are now committed, so no later verdict can retract them without telling
    # * the moderator the action was refused while the worker delivered it.
    total = len(groups)
    failed = 0
    pending = 0
    failed_targets: list[dict[str, Any]] = []
    if run_id is not None:
        try:
            await deliver_queued_run(bot, run_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Mute delivery failed for run %s; it stays queued", run_id)
        try:
            report = await db.moderation_delivery.run_report(run_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Mute run report failed for run %s", run_id)
            report = None
        failed_targets = db.moderation_delivery_report.failed_report_targets(report)
        delivery = db.moderation_delivery_report.delivery_outcome(report, len(groups))
        total = delivery.total
        failed = delivery.failed
        pending = delivery.pending
        for group in failed_targets:
            log.warning(
                "Mute enforcement left user=%d restricted nowhere in group=%s (%d)",
                target_id,
                group.get("title", ""),
                group.get("chat_id", 0),
            )
        report_partial_failure(
            action="Mute",
            target_id=target_id,
            failed=failed,
            total=total,
            run_id=run_id,
            failed_targets=failed_targets,
        )
    else:
        # * The decision must always carry its durable run. Without one no
        # * worker owns the delivery, so report the scope as pending instead of
        # * starting a second, competing Telegram fan-out.
        log.error(
            "Mute decision for target=%d has no durable delivery run; "
            "%d group(s) stay pending",
            target_id,
            len(groups),
        )
        total = len(groups)
        pending = total
    proof_link: str | None = proof_upload.link if proof_upload else None
    proof_btn = buttons.action_proof_btn(target_id, proof_link, locale)
    transient = [(grp, RuntimeError("delivery failed")) for grp in failed_targets]
    applied_line = replies.applied_summary(
        locale,
        "muting.muted",
        total=total,
        failed=failed,
        pending=pending,
        transient=transient,
    )
    summary = replies.outcome_card(
        t("muting.summary.title", locale, plain=True),
        [
            (
                t("checking.ban_info.table.user", locale, plain=True),
                identity.display_ref(target_id, target_fname, locale=locale),
            ),
            (
                t("checking.events.duration_label", locale, plain=True),
                dur_str,
            ),
            (
                t("checking.ban_info.table.reason", locale, plain=True),
                t(
                    "common.outcome.reason",
                    locale,
                    reason=replies.display_reason(reason_text, locale),
                ),
            ),
            (t("common.outcome.result", locale, plain=True), Safe(applied_line)),
        ],
        locale,
    )
    log_text = mute_log(
        target_id,
        target_fname,
        admin_id,
        admin_fname,
        reason_text,
        dur_str,
    )
    log_send_r, edit_r = await asyncio.gather(
        send_log(
            bot,
            log_text,
            reply_markup=proof_btn,
        ),
        safe_edit_message(bot, prompt_chat, prompt_id, summary, reply_markup=proof_btn),
        return_exceptions=True,
    )
    throw_if_cancelled((log_send_r, edit_r))
    if isinstance(log_send_r, BaseException):
        log.error("Mute log send failed: %s", log_send_r, exc_info=log_send_r)
    if edit_r is False or isinstance(edit_r, BaseException):
        # * A deleted prompt returns False rather than raising; send the
        # * outcome to its recorded chat instead of replying to the message
        # * that just failed the edit.
        if prompt_chat is not None:
            try:
                await send_text(bot, prompt_chat, summary, reply_markup=proof_btn)
            except Exception as exc:
                log.debug("Mute summary fallback send failed: %s", exc)
        else:
            msg = ctx.effective_message
            if msg:
                await reply_rich(
                    msg,
                    summary,
                    log_label="Mute summary fallback",
                    reply_markup=proof_btn,
                )


# ───────────────────────── Unmute executor ──────────────────────── #


async def execute_unmute(
    ctx: Ctx,
    target_id: int,
    target_name: str,
) -> None:
    """Lift a federation mute through the durable enforcement ledger.

    The active mute is revoked and its restore run is queued in one
    transaction, so the groups that do not answer stay reachable for the
    worker even though the record is already revoked. A partial restore is
    reported with the failed group names and retried automatically.
    """
    msg = ctx.effective_message
    admin = ctx.effective_user
    if msg is None or admin is None:
        return
    locale = await locale_for_update(ctx)
    # * Re-check the executor against the target at execution time: the
    # * entry command compared the two roles, but a demotion could land
    # * before this single-tap Unmute runs.
    refusal = await guards.enforcement_refusal(
        admin.id,
        target_id,
        min_role="moderator",
        action="Unmute",
        locale=locale,
    )
    if refusal is not None:
        await reply_rich(
            msg,
            refusal,
            log_label="execute_unmute rank-refusal",
        )
        return
    # * The mute, ban, and group-list reads are independent, so they settle
    # * together; precedence below matches the previous sequential order.
    # * The group list is still fetched before revoking: if it cannot be
    # * loaded we abort with the mute record intact so a retry re-drives
    # * the full scope instead of losing the record to an empty target set.
    mute_r, ban_r, groups_r = await asyncio.gather(
        db.mutes_db.get_active_mute(target_id),
        db.bans_db.get_active_ban(target_id),
        db.groups_db.active_groups(),
        return_exceptions=True,
    )
    throw_if_cancelled((mute_r, ban_r, groups_r))
    if isinstance(mute_r, BaseException):
        log.error(
            "get_active_mute failed for target=%d: %s",
            target_id,
            mute_r,
            exc_info=mute_r,
        )
        await reply_rich(
            msg,
            replies.err_db_retry(locale, plain=True),
            log_label="execute_unmute DB-fail",
        )
        return
    active_mute = mute_r
    if active_mute is None:
        await reply_rich(
            msg,
            t(
                "muting.note.no_mute",
                locale,
                user=Safe(identity.display_ref(target_id, target_name, locale=locale)),
            ),
            log_label="execute_unmute no-mute",
        )
        return
    # * An unmute clears the participant's complete banned rights in
    # * Telegram. If a federation ban is active, lifting the mute would also
    # * lift the ban while the database still records it. The ban wins.
    if isinstance(ban_r, BaseException):
        log.error(
            "get_active_ban failed for target=%d: %s",
            target_id,
            ban_r,
            exc_info=ban_r,
        )
        await reply_rich(
            msg,
            replies.err_db_retry(locale, plain=True),
            log_label="execute_unmute ban-read-fail",
        )
        return
    if ban_r is not None:
        await reply_rich(
            msg,
            t(
                "muting.note.banned",
                locale,
                user=Safe(identity.display_ref(target_id, target_name, locale=locale)),
            ),
            log_label="execute_unmute banned-target",
        )
        return
    if isinstance(groups_r, BaseException):
        log.error(
            "active_groups failed during unmute of %d: %s",
            target_id,
            groups_r,
            exc_info=groups_r,
        )
        await reply_rich(
            msg,
            replies.err_db_retry(locale, plain=True),
            log_label="execute_unmute groups-fail",
        )
        return
    groups = groups_r
    groups = db.groups_db.with_primary_groups(groups, (cfg.main_group,))
    chat_ids = [
        int(grp.get("chat_id", 0)) for grp in groups if int(grp.get("chat_id", 0) or 0)
    ]
    # * The entry gate preceded three reads; repeat it immediately
    # * before the revoke so a demotion landing during those reads
    # * cannot still lift the mute.
    refusal = await guards.enforcement_refusal(
        admin.id,
        target_id,
        min_role="moderator",
        action="Unmute",
        locale=locale,
    )
    if refusal is not None:
        await reply_rich(
            msg,
            refusal,
            log_label="execute_unmute rank-refusal-final",
        )
        return
    try:
        revoked, run_id = await db.mutes_db.revoke_mute_and_queue_unmute(
            target_id,
            admin.id,
            chat_ids,
            expected_action_id=int(active_mute.get("id") or 0) or None,
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception(
            "revoke_mute_and_queue_unmute failed for user=%d; aborting the "
            "unmute to avoid a record without its delivery run",
            target_id,
        )
        await reply_rich(
            msg,
            replies.err_db_retry(locale, plain=True),
            log_label="execute_unmute DB-fail",
        )
        return
    if revoked == 0 or run_id is None:
        # * Another process revoked the mute between the read and the
        # * write. Reporting "no mute" is idempotent and claims no new
        # * change that this call did not make.
        await reply_rich(
            msg,
            t(
                "muting.note.no_mute",
                locale,
                user=Safe(identity.display_ref(target_id, target_name, locale=locale)),
            ),
            log_label="execute_unmute no-mute",
        )
        return
    # * The decision is committed; deliver now when this process can claim
    # * the run. A claim failure only means the scheduled worker owns it.
    try:
        await deliver_queued_run(ctx.bot, run_id)
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("Unmute delivery failed for run %s; it stays queued", run_id)
    try:
        report = await db.moderation_delivery.run_report(run_id)
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("Unmute run report failed for run %s", run_id)
        report = None
    settled = db.moderation_delivery_report.report_settled(report)
    failed_targets = db.moderation_delivery_report.failed_report_targets(report)
    delivery = db.moderation_delivery_report.delivery_outcome(report, len(groups))
    total = delivery.total
    failed = delivery.failed
    pending = delivery.pending
    transient = [(target, RuntimeError("delivery failed")) for target in failed_targets]
    applied_line = replies.applied_summary(
        locale,
        "muting.applied",
        total=total,
        failed=failed,
        pending=pending,
        transient=transient,
    )
    if report is None:
        # * The run exists and stays queued; only its report could not be
        # * read. Reporting a queued delivery is honest about that.
        note = t(
            "muting.note.unmute_queued",
            locale,
            user=Safe(identity.display_ref(target_id, target_name, locale=locale)),
            total=total,
        )
    elif total == 0:
        # * No group is connected any more, so there is nothing to
        # * restore and the run closed empty.
        note = applied_line
    elif not settled:
        note = t(
            "muting.note.unmute_queued",
            locale,
            user=Safe(identity.display_ref(target_id, target_name, locale=locale)),
            total=total,
        )
    elif failed >= total:
        note = t(
            "muting.note.unmute_failed",
            locale,
            user=Safe(identity.display_ref(target_id, target_name, locale=locale)),
            applied=Safe(applied_line),
        )
    elif failed:
        note = t(
            "muting.note.unmute_partial",
            locale,
            user=Safe(identity.display_ref(target_id, target_name, locale=locale)),
            applied=Safe(applied_line),
        )
    else:
        note = applied_line
    log_text = unmute_log(
        target_id,
        target_name,
        admin.id,
        display_name(admin),
    )
    results = await asyncio.gather(
        send_log(
            ctx.bot,
            log_text,
        ),
        reply_rich(
            msg,
            replies.outcome_card(
                t("muting.unmute.title", locale, plain=True),
                [
                    (
                        t("checking.ban_info.table.user", locale, plain=True),
                        identity.display_ref(target_id, target_name, locale=locale),
                    ),
                    (t("common.outcome.result", locale, plain=True), Safe(note)),
                ],
                locale,
            ),
        ),
        return_exceptions=True,
    )
    throw_if_cancelled(results)
    if isinstance(results[0], BaseException):
        log.error("Unmute log send failed: %s", results[0], exc_info=results[0])
    if isinstance(results[1], BaseException):
        log.debug("execute_unmute reply failed: %s", results[1])


# ──────────────────────── Executor adapter ──────────────────────── #


async def _exec_mute(ctx: Ctx) -> None:
    """Copy mute data from the conversation scope, clean up, then call execute_mute."""
    meta: dict[str, Any] = {}
    if ctx.user_data is not None:
        scope = flow_scope(ctx)
        meta = {k: v for k, v in scope.items() if k.startswith("mute_")}
        for k in list(meta):
            scope.pop(k, None)
    await execute_mute(ctx.bot, ctx, meta)


__all__ = ["execute_mute", "execute_unmute"]

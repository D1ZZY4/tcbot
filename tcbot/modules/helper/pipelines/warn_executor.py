# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Warning actor, threshold ban, management, and scope adapter."""

from __future__ import annotations

import asyncio

from pyrogram.types import Message

from tcbot import cfg
from tcbot import database as db
from tcbot.modules.helper import buttons, guards, identity
from tcbot.modules.helper.context import Ctx, chat_id_of, display_name
from tcbot.modules.helper.demote_actions import demote_before_enforcement
from tcbot.modules.helper.locale import locale_for_update
from tcbot.modules.helper.logs.moderation import (
    resetwarns_log,
    unwarn_log,
    warn_log,
)
from tcbot.modules.helper.menus import replies
from tcbot.modules.helper.pipelines.proof_post import (
    ProofUpload,
    upload_proof_for_action,
)
from tcbot.modules.helper.rich.edit_msg import send_log
from tcbot.modules.helper.rich.reply_msg import reply_rich
from tcbot.modules.helper.scope import flow_scope
from tcbot.utils.dispatch import throw_if_cancelled
from tcbot.utils.i18n import Safe, t
from tcbot.utils.logger import get_logger
from tcbot.workers.enforcement.core import deliver_queued_run
from tcbot.workers.enforcement.reporting import report_partial_failure

log = get_logger(__name__)

# ────────────────────────── Warn executor ───────────────────────── #


def _issued_card(
    locale: str,
    target_id: int,
    target_name: str,
    count: int,
    warn_limit: int,
    reason_text: str,
) -> str:
    """Render the issued-warning outcome card shared by both warn endings."""
    return replies.outcome_card(
        t("warnings.issued.title", locale, plain=True),
        [
            (
                t("checking.ban_info.table.user", locale, plain=True),
                identity.display_ref(target_id, target_name, locale=locale),
            ),
            (
                t("checking.warns.table.count", locale, plain=True),
                f"{count}/{warn_limit}",
            ),
            (
                t("checking.ban_info.table.reason", locale, plain=True),
                t(
                    "common.outcome.reason",
                    locale,
                    reason=replies.display_reason(reason_text, locale),
                ),
            ),
        ],
        locale,
    )


async def execute_warn(
    ctx: Ctx,
    target_id: int,
    target_name: str,
    reason_text: str,
    proof_msgs: list[Message] | None = None,
) -> None:
    """Issue a warning and ban the target if a warn threshold is reached."""
    msg = ctx.effective_message
    if msg is None:
        return
    chat = ctx.effective_chat
    if chat is None:
        return
    chat_id = chat_id_of(chat)
    chat_title = chat.title or str(chat_id)
    admin = ctx.effective_user
    if admin is None:
        return
    admin_id = admin.id
    admin_fname = display_name(admin)
    locale = await locale_for_update(ctx)
    warn_limit = cfg.warn_limit
    # * Re-check the executor against the target before anything is
    # * recorded or uploaded. The entry command compared the two roles,
    # * but the proof window can stay open for a minute, and a target
    # * promoted in that window must not be warned by a moderator who no
    # * longer outranks them. The check runs first so a refused warning
    # * leaves no record, no counter, no demotion, and no orphan proof.
    refusal = await guards.enforcement_refusal(
        admin_id,
        target_id,
        min_role="moderator",
        action="Warn",
        locale=locale,
    )
    if refusal is not None:
        await reply_rich(
            msg,
            refusal,
            log_label="execute_warn rank-refusal",
        )
        return
    proof_upload: ProofUpload | None = None
    if proof_msgs:
        try:
            proof_upload = await upload_proof_for_action(
                ctx.bot, proof_msgs, target_id, admin_id, admin_fname
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            log.warning("Warn proof upload skipped for target=%d", target_id)
    # * The proof upload can outlive a demotion or a target promotion.
    # * Repeat the fresh gate immediately before the warning is recorded.
    refusal = await guards.enforcement_refusal(
        admin_id,
        target_id,
        min_role="moderator",
        action="Warn",
        locale=locale,
    )
    if refusal is not None:
        await reply_rich(
            msg,
            refusal,
            log_label="execute_warn rank-refusal after proof",
        )
        return
    try:
        count = await db.warns_db.add_warn(
            target_id,
            reason_text,
            admin_id,
            chat_id,
            proof_items=proof_upload.documents() if proof_upload else None,
            proof_expected_count=(
                proof_upload.expected_item_count if proof_upload else 0
            ),
            destination_chat_id=cfg.proofs[0],
            destination_thread_id=cfg.proofs[1],
        )
    except Exception:
        log.exception(
            "add_warn DB write failed for target=%d chat=%d", target_id, chat_id
        )
        await reply_rich(
            msg,
            replies.err_db_retry(locale, plain=True),
            log_label="execute_warn DB-fail",
        )
        return
    proof_link: str | None = proof_upload.link if proof_upload else None
    warn_proof_id: int | None = proof_upload.message_id if proof_upload else None
    proof_btn = buttons.action_proof_btn(target_id, proof_link, locale)
    log_text = warn_log(
        target_id,
        target_name,
        admin_id,
        admin_fname,
        reason_text,
        count,
        warn_limit,
        chat_id,
        chat_title,
    )
    threshold_trigger: str | None = None
    fed_count: int = 0
    if count >= warn_limit:
        threshold_trigger = "per_group"
    else:
        fed_limit = cfg.fed_warn_limit
        if fed_limit > 0:
            try:
                fed_count = await db.warns_db.federation_warn_count(target_id)
            except Exception:
                log.exception("federation_warn_count failed for target=%d", target_id)
                await reply_rich(
                    msg,
                    t(
                        "warnings.fed_fail.body",
                        locale,
                        user=Safe(
                            identity.display_ref(target_id, target_name, locale=locale)
                        ),
                        count=count,
                        limit=warn_limit,
                        reason=replies.display_reason(reason_text, locale),
                    ),
                    log_label="execute_warn fed-count-fail",
                    reply_markup=proof_btn,
                )
                return
            if fed_count >= fed_limit:
                threshold_trigger = "fed_global"
    if threshold_trigger is not None:
        fed_warn_limit = cfg.fed_warn_limit
        try:
            target_role = await db.users_roles.get_effective_role(target_id, fresh=True)
        except Exception:
            log.exception(
                "Warn threshold ban role lookup failed for target=%d; aborting threshold ban",
                target_id,
            )
            await reply_rich(
                msg,
                replies.err_db_retry(locale, plain=True),
                log_label="Warn threshold lookup-fail",
            )
            return
        # * Staff are exempt from warn threshold ban; demoted first so rank never survives.
        if target_role:
            # ! CRITICAL: the rank gate above preceded the warning write and
            # ! the target role read. A moderator demoted across those awaits
            # ! must not strip a staff target's role. The threshold-ban
            # ! branch below applies the same last-moment check.
            refusal = await guards.enforcement_refusal(
                admin_id,
                target_id,
                min_role="moderator",
                action="Warn staff exemption",
                locale=locale,
            )
            if refusal is not None:
                await reply_rich(
                    msg,
                    refusal,
                    log_label="Warn staff exemption rank-refusal",
                )
                return
            # * Route through the shared gate: it re-reads the executor role
            # * immediately before the removal, so an executor demoted across
            # * the gate above cannot strip the target's role. The "warn"
            # * trigger keeps the DM wording honest: staff are exempted, not
            # * banned. Removal is verified by the live re-read below, never
            # * by the helper return alone.
            demoted_role = await demote_before_enforcement(
                ctx.bot,
                target_id,
                target_name,
                trigger="warn",
                executor_id=admin_id,
                executor_fname=admin_fname,
            )
            # * A role that is already gone is not an exemption: a concurrent
            # * demotion removed it, so the threshold ban must proceed. Only
            # * a target that still holds a role after the attempt, or one
            # * this call demonstrably demoted, is treated as exempt.
            try:
                live_role = await db.users_roles.get_effective_role(
                    target_id, fresh=True
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception(
                    "Warn exemption role re-read failed for target=%d", target_id
                )
                await reply_rich(
                    msg,
                    replies.err_db_retry(locale, plain=True),
                    log_label="Warn exemption role re-read failed",
                    reply_markup=proof_btn,
                )
                return
            if live_role in db.users_roles.STAFF_ROLES or live_role == "owner":
                await reply_rich(
                    msg,
                    t(
                        "warnings.exempt.failed",
                        locale,
                        user=Safe(
                            identity.display_ref(target_id, target_name, locale=locale)
                        ),
                        role=live_role,
                    ),
                    log_label="Warn threshold staff exemption failed",
                    reply_markup=proof_btn,
                )
                return
            if demoted_role is not None:
                await reply_rich(
                    msg,
                    t(
                        "warnings.exempt.demoted",
                        locale,
                        user=Safe(
                            identity.display_ref(target_id, target_name, locale=locale)
                        ),
                        role=demoted_role,
                    ),
                    log_label="Warn threshold staff exemption",
                    reply_markup=proof_btn,
                )
                return
            log.info(
                "Warn threshold exemption was a no-op for target=%d: the role "
                "is already gone, continuing to the threshold ban",
                target_id,
            )
        # * The exemption above read the role before the ban was recorded.
        # * A target promoted in that window would keep federation rank
        # * after the ban landed. Re-check and demote at enforcement time,
        # * exactly like the ban, kick, mute, and join paths, so a staff
        # * holder never keeps rank after the federation ban.
        # ! CRITICAL: the rank gate sits immediately before the role removal.
        # ! The check after the proof window preceded the warning write and
        # ! the role read; it cannot authorize a demote that lands after them.
        # * The group list loads before the demote: a failed fetch aborts
        # * with no ban and no role removal, instead of demoting the target
        # * for a ban that will never be filed.
        groups_result, existing_ban = await asyncio.gather(
            db.groups_db.active_groups(),
            db.bans_db.get_active_ban(target_id),
            return_exceptions=True,
        )
        throw_if_cancelled((groups_result, existing_ban))
        groups_fetch_failed = isinstance(groups_result, BaseException)
        if groups_fetch_failed:
            # * The failure came back as a gather value, not an active
            # * exception, so log the object itself instead of using
            # * log.exception, which would report "NoneType: None".
            log.error(
                "Warn threshold ban groups fetch failed for target=%d: %s; "
                "filing no ban",
                target_id,
                groups_result,
                exc_info=groups_result,
            )
            # * Abort before the ban write, like mute and unban: a threshold
            # * ban filed with a reduced scope would never reach the other
            # * connected groups. The warning itself stays recorded; the
            # * reply directs the moderator to ban manually.
            await reply_rich(
                msg,
                t(
                    "warnings.autoban.groups_fail",
                    locale,
                    user=Safe(
                        identity.display_ref(target_id, target_name, locale=locale)
                    ),
                ),
                log_label="Warn threshold groups-fail",
                reply_markup=proof_btn,
            )
            return
        if isinstance(existing_ban, BaseException):
            # * An unverifiable ban state must not degrade into "not
            # * banned": filing a duplicate decision would race the
            # * winner and report this warn as the ban's owner. Abort
            # * like the groups-fetch failure, before any demote; the
            # * warn stays recorded.
            log.error(
                "Warn threshold ban active-ban read failed for target=%d: %s; "
                "filing no ban",
                target_id,
                existing_ban,
                exc_info=existing_ban,
            )
            await reply_rich(
                msg,
                replies.err_db_retry(locale, plain=True),
                log_label="Warn threshold ban-read-fail",
                reply_markup=proof_btn,
            )
            return
        groups: list = groups_result
        refusal = await guards.enforcement_refusal(
            admin_id,
            target_id,
            min_role="moderator",
            action="Warn threshold demote",
            locale=locale,
        )
        if refusal is not None:
            await reply_rich(
                msg,
                refusal,
                log_label="Warn threshold demote rank-refusal",
            )
            return
        enforced_role = await demote_before_enforcement(
            ctx.bot,
            target_id,
            target_name,
            # * This re-check precedes a real threshold ban, not the staff
            # * exemption above. Using the "warn" wording here would tell the
            # * target they were spared a ban while being banned moments later.
            trigger="ban",
            executor_id=admin_id,
            executor_fname=admin_fname,
        )
        if enforced_role == "owner":
            # * The target was promoted to Owner after the staff exemption
            # * read. The role is protected, so the automatic ban must not
            # * proceed.
            await reply_rich(
                msg,
                t(
                    "warnings.exempt.failed",
                    locale,
                    user=Safe(
                        identity.display_ref(target_id, target_name, locale=locale)
                    ),
                    role=db.users_roles.role_label("owner"),
                ),
                log_label="Warn threshold Owner protection",
                reply_markup=proof_btn,
            )
            return
        already_banned = existing_ban is not None
        groups = db.groups_db.with_primary_groups(groups, (cfg.main_group,), chat_id)
        ban_id: str | None = None
        ban_run_id: int | None = None
        if not already_banned:
            # ! CRITICAL: the warning is already recorded, but the federation
            # ! ban is a second and more severe decision. The last executor
            # ! check preceded the warning and the threshold reads, so a
            # ! moderator demoted across those awaits must not file a ban.
            refusal = await guards.enforcement_refusal(
                admin_id,
                target_id,
                min_role="moderator",
                action="Warn threshold ban",
                locale=locale,
            )
            if refusal is not None:
                await reply_rich(
                    msg,
                    refusal,
                    log_label="Warn threshold rank-refusal before ban",
                )
                return
            # * Verify the threshold demote landed before filing, mirroring
            # * ban and mute: a surviving role beside an automated ban has
            # * no rejoin-repair path, because a banned user cannot rejoin.
            # * A failed verify read keeps best-effort semantics; a
            # * successful read that still finds a role refuses the ban.
            try:
                live_role = await db.users_roles.get_effective_role(
                    target_id, fresh=True
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning(
                    "Warn threshold demote verify read failed for target=%d; "
                    "proceeding best-effort",
                    target_id,
                )
                live_role = None
            if live_role:
                log.warning(
                    "Warn threshold ban refused: target=%d still holds role %s "
                    "after the demote gate",
                    target_id,
                    live_role,
                )
                await reply_rich(
                    msg,
                    t(
                        "warnings.exempt.failed",
                        locale,
                        user=Safe(
                            identity.display_ref(target_id, target_name, locale=locale)
                        ),
                        role=live_role,
                    ),
                    log_label="Warn threshold demote verify refusal",
                    reply_markup=proof_btn,
                )
                return
            try:
                # * The threshold ban is taken by the bot, not by a
                # * moderator, so it is an automated decision: the proof
                # * the moderator collected is optional here, and the
                # * decision stands on the warnings themselves.
                ban_doc = await db.bans_db.create_ban(
                    target_id,
                    reason_text,
                    admin_id,
                    warn_proof_id or 0,
                    0,
                    action_origin="automated",
                    origin_chat_id=chat_id,
                    proof_items=proof_upload.documents() if proof_upload else None,
                    proof_expected_count=(
                        proof_upload.expected_item_count if proof_upload else 0
                    ),
                    enforcement_chat_ids=[int(grp.get("chat_id", 0)) for grp in groups],
                )
                ban_id = ban_doc.get("ban_id", "")
                ban_run_id = ban_doc.get("enforcement_run_id")
            except Exception:
                log.exception(
                    "Failed to create federation ban record on warn limit for user %d",
                    target_id,
                )
                await reply_rich(
                    msg,
                    t(
                        "warnings.autoban.db_fail",
                        locale,
                        user=Safe(
                            identity.display_ref(target_id, target_name, locale=locale)
                        ),
                    ),
                    log_label="Warn threshold DB-fail",
                    reply_markup=proof_btn,
                )
                return
        try:
            log_msg = await send_log(
                ctx.bot,
                log_text,
                reply_markup=proof_btn,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Warn threshold log send failed")
            log_msg = None
        if ban_id and log_msg is not None:
            try:
                await db.bans_db.set_log_message_id(ban_id, log_msg.id)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Warn threshold set_log_message_id failed")
        pending = 0
        delivery_owned = ban_run_id is not None
        if ban_run_id is not None:
            try:
                await deliver_queued_run(ctx.bot, ban_run_id)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception(
                    "Warn threshold ban delivery failed for run %s; it stays queued",
                    ban_run_id,
                )
            try:
                report = await db.moderation_delivery.run_report(ban_run_id)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Warn threshold run report failed for %s", ban_run_id)
                report = None
            failed_targets = db.moderation_delivery_report.failed_report_targets(report)
            delivery = db.moderation_delivery_report.delivery_outcome(
                report, len(groups)
            )
            total_groups = delivery.total
            applied = delivery.applied
            failed_count = delivery.failed
            pending = delivery.pending
            transient = [
                (
                    group,
                    RuntimeError(
                        str(group.get("last_error_detail") or "delivery failed")
                    ),
                )
                for group in failed_targets
            ]
            report_partial_failure(
                action="Warn threshold ban",
                target_id=target_id,
                failed=failed_count,
                total=total_groups,
                run_id=ban_run_id,
                failed_targets=failed_targets,
            )
        else:
            # * A threshold ban without its durable run has no delivery owner.
            # * Do not start a second fan-out: report the scope as pending and
            # * surface the missing run as a defect.
            log.error(
                "Warn threshold ban for target=%d has no durable delivery run; "
                "%d group(s) stay pending",
                target_id,
                len(groups),
            )
            total_groups = len(groups)
            applied = 0
            failed_count = 0
            pending = total_groups
            transient = []
        # * ban_id only proves a decision row exists; it does not prove the
        # * ban landed anywhere. When every target fails permanently there is
        # * no enforcement even though the decision was recorded, so success
        # * must be derived from delivery state. A queued delivery still
        # * pending is not a failure, and an already-banned target needs no
        # * new delivery at all.
        any_ban_ok = already_banned or (delivery_owned and (applied > 0 or pending > 0))
        log.info(
            "Warn threshold ban enforced (%s): target=%d applied=%d/%d pending=%d",
            threshold_trigger,
            target_id,
            applied,
            total_groups,
            pending,
        )
        applied_line = replies.applied_summary(
            locale,
            "warnings.autoban",
            total=total_groups,
            failed=failed_count,
            pending=pending,
            transient=transient,
        )
        if threshold_trigger == "per_group":
            ban_notice = t(
                "warnings.autoban.notice_per_group",
                locale,
                user=Safe(identity.display_ref(target_id, target_name, locale=locale)),
                limit=warn_limit,
            )
            ban_fail_notice = t(
                "warnings.autoban.fail_per_group",
                locale,
                user=Safe(identity.display_ref(target_id, target_name, locale=locale)),
                limit=warn_limit,
            )
        else:
            ban_notice = t(
                "warnings.autoban.notice_fed",
                locale,
                user=Safe(identity.display_ref(target_id, target_name, locale=locale)),
                fed=fed_count,
                fedlimit=fed_warn_limit,
            )
            ban_fail_notice = t(
                "warnings.autoban.fail_fed",
                locale,
                user=Safe(identity.display_ref(target_id, target_name, locale=locale)),
                fed=fed_count,
                fedlimit=fed_warn_limit,
            )
        if already_banned:
            # * This warn filed no new ban: the target was already under
            # * an active federation ban, so the replies must not claim
            # * an automatic ban succeeded or that warns were cleared.
            await reply_rich(
                msg,
                _issued_card(
                    locale, target_id, target_name, count, warn_limit, reason_text
                ),
                reply_markup=proof_btn,
            )
            return
        if any_ban_ok:
            # * The warn slate is owned by the enforcement worker: it clears
            # * exactly the chats where this automated ban landed, and a
            # * reduced scope keeps the warnings of untouched groups.
            try:
                await reply_rich(
                    msg,
                    replies.outcome_card(
                        t("warnings.autoban.title", locale, plain=True),
                        [
                            (
                                t("checking.ban_info.table.user", locale, plain=True),
                                identity.display_ref(
                                    target_id, target_name, locale=locale
                                ),
                            ),
                            (
                                t("common.outcome.result", locale, plain=True),
                                Safe(f"{ban_notice}{applied_line}"),
                            ),
                        ],
                        locale,
                    ),
                    reply_markup=proof_btn,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.debug("Threshold ban notification reply failed: %s", exc)
        else:
            await reply_rich(
                msg,
                replies.outcome_card(
                    t("warnings.autoban.title", locale, plain=True),
                    [
                        (
                            t("checking.ban_info.table.user", locale, plain=True),
                            identity.display_ref(target_id, target_name, locale=locale),
                        ),
                        (
                            t("common.outcome.result", locale, plain=True),
                            Safe(f"{ban_fail_notice}{applied_line}"),
                        ),
                    ],
                    locale,
                ),
                log_label="Threshold ban failure notice",
                reply_markup=proof_btn,
            )
        return
    results2 = await asyncio.gather(
        send_log(
            ctx.bot,
            log_text,
            reply_markup=proof_btn,
        ),
        reply_rich(
            msg,
            _issued_card(
                locale, target_id, target_name, count, warn_limit, reason_text
            ),
            reply_markup=proof_btn,
        ),
        return_exceptions=True,
    )
    throw_if_cancelled(results2)
    if isinstance(results2[0], BaseException):
        log.error("Warn log send failed: %s", results2[0], exc_info=results2[0])


# ───────────────────────── Warn management ──────────────────────── #


async def execute_unwarn(
    ctx: Ctx,
    target_id: int,
    target_name: str,
) -> None:
    """Remove one warning from the target in the current group."""
    msg = ctx.effective_message
    if msg is None:
        return
    chat = ctx.effective_chat
    if chat is None:
        return
    chat_id = chat_id_of(chat)
    locale = await locale_for_update(ctx)
    admin = ctx.effective_user
    if admin is None:
        return
    # * Re-check the executor against the target at execution time: the
    # * entry command compared the two roles, but a demotion could land
    # * before this single-tap Unwarn runs.
    refusal = await guards.enforcement_refusal(
        admin.id,
        target_id,
        min_role="moderator",
        action="Unwarn",
        locale=locale,
    )
    if refusal is not None:
        await reply_rich(
            msg,
            refusal,
            log_label="execute_unwarn rank-refusal",
        )
        return
    try:
        count = await db.warns_db.warn_count(target_id, chat_id)
    except Exception:
        log.exception(
            "warn_count read failed for target=%d chat=%d", target_id, chat_id
        )
        await reply_rich(
            msg,
            replies.err_db_retry(locale, plain=True),
            log_label="execute_unwarn DB-fail",
        )
        return
    if count == 0:
        await reply_rich(
            msg,
            t(
                "warnings.none.body",
                locale,
                user=Safe(identity.display_ref(target_id, target_name, locale=locale)),
            ),
            log_label="execute_unwarn no-warns",
        )
        return
    chat_title = chat.title or str(chat_id)
    warn_limit = cfg.warn_limit
    admin = ctx.effective_user
    if admin is None:
        return
    # * The entry gate preceded the count reads; repeat it immediately
    # * before the removal so a demotion landing during those reads
    # * cannot still remove the warning.
    refusal = await guards.enforcement_refusal(
        admin.id,
        target_id,
        min_role="moderator",
        action="Unwarn",
        locale=locale,
    )
    if refusal is not None:
        await reply_rich(
            msg,
            refusal,
            log_label="execute_unwarn rank-refusal-final",
        )
        return
    try:
        removed = await db.warns_db.remove_last_warn(target_id, chat_id)
    except Exception:
        log.exception(
            "remove_last_warn DB write failed for target=%d chat=%d",
            target_id,
            chat_id,
        )
        await reply_rich(
            msg,
            replies.err_db_retry(locale, plain=True),
            log_label="execute_unwarn db_retry",
        )
        return
    if not removed:
        await reply_rich(
            msg,
            t(
                "warnings.none.body",
                locale,
                user=Safe(identity.display_ref(target_id, target_name, locale=locale)),
            ),
            log_label="execute_unwarn empty",
        )
        return
    try:
        new_count = await db.warns_db.warn_count(target_id, chat_id)
    except Exception:
        log.exception(
            "warn_count re-read failed for target=%d chat=%d",
            target_id,
            chat_id,
        )
        new_count = max(count - 1, 0)
    log_text = unwarn_log(
        target_id,
        target_name,
        admin.id,
        display_name(admin),
        new_count,
        warn_limit,
        chat_id,
        chat_title,
    )
    results = await asyncio.gather(
        send_log(
            ctx.bot,
            log_text,
        ),
        reply_rich(
            msg,
            replies.outcome_card(
                t("warnings.removed.title", locale, plain=True),
                [
                    (
                        t("checking.ban_info.table.user", locale, plain=True),
                        identity.display_ref(target_id, target_name, locale=locale),
                    ),
                    (
                        t("checking.warns.table.count", locale, plain=True),
                        f"{new_count}/{warn_limit}",
                    ),
                ],
                locale,
            ),
        ),
        return_exceptions=True,
    )
    throw_if_cancelled(results)
    if isinstance(results[0], BaseException):
        log.error("Unwarn log send failed: %s", results[0], exc_info=results[0])


async def execute_resetwarns(
    ctx: Ctx,
    target_id: int,
    target_name: str,
) -> None:
    """Clear all active warnings for the target in the current group."""
    msg = ctx.effective_message
    if msg is None:
        return
    admin = ctx.effective_user
    if admin is None:
        return
    chat = ctx.effective_chat
    if chat is None:
        return
    chat_id = chat_id_of(chat)
    chat_title = chat.title or str(chat_id)
    locale = await locale_for_update(ctx)
    admin = ctx.effective_user
    if admin is None:
        return
    refusal = await guards.enforcement_refusal(
        admin.id,
        target_id,
        min_role="moderator",
        action="Resetwarns",
        locale=locale,
    )
    if refusal is not None:
        await reply_rich(
            msg,
            refusal,
            log_label="execute_resetwarns rank-refusal",
        )
        return
    # * Repeat the gate immediately before the clear, mirroring unwarn: a
    # * demotion landing across the awaits above must not let the clear run.
    refusal = await guards.enforcement_refusal(
        admin.id,
        target_id,
        min_role="moderator",
        action="Resetwarns",
        locale=locale,
    )
    if refusal is not None:
        await reply_rich(
            msg,
            refusal,
            log_label="execute_resetwarns rank-refusal-final",
        )
        return
    removed = 0
    try:
        removed = await db.warns_db.clear_warns(target_id, chat_id)
    except Exception:
        log.exception("clear_warns failed for target=%d chat=%d", target_id, chat_id)
        await reply_rich(
            msg,
            replies.err_db_retry(locale, plain=True),
            log_label="execute_resetwarns DB-fail",
        )
        return
    if removed == 0:
        await reply_rich(
            msg,
            t(
                "warnings.none_clear.body",
                locale,
                user=Safe(identity.display_ref(target_id, target_name, locale=locale)),
            ),
            log_label="execute_resetwarns no-warns",
        )
        return
    log_text = resetwarns_log(
        target_id,
        target_name,
        admin.id,
        display_name(admin),
        removed,
        chat_id,
        chat_title,
    )
    results = await asyncio.gather(
        send_log(
            ctx.bot,
            log_text,
        ),
        reply_rich(
            msg,
            replies.outcome_card(
                t("warnings.cleared.title", locale, plain=True),
                [
                    (
                        t("checking.ban_info.table.user", locale, plain=True),
                        identity.display_ref(target_id, target_name, locale=locale),
                    ),
                    (
                        t("warnings.cleared.label", locale, plain=True),
                        str(removed),
                    ),
                ],
                locale,
            ),
        ),
        return_exceptions=True,
    )
    throw_if_cancelled(results)
    if isinstance(results[0], BaseException):
        # * This is a captured gather value, not an active exception; using
        # * log.exception here would attach a spurious "NoneType: None".
        log.error(
            "Reset-warns log send failed for target=%d: %s",
            target_id,
            results[0],
            exc_info=results[0],
        )


# ──────────────────────── Executor adapter ──────────────────────── #


async def _exec_warn(ctx: Ctx) -> None:
    """Pop warn data from the conversation scope and call execute_warn."""
    if ctx.user_data is None:
        log.warning("_exec_warn called without user_data")
        return
    scope = flow_scope(ctx)
    target_id = scope.pop("warn_target_id", 0)
    target_name = scope.pop("warn_target_name", "")
    reason_text = scope.pop("warn_reason", "")
    proof_msgs = scope.pop("warn_proof_msgs", None)
    scope.pop("warn_extra_info", None)
    await execute_warn(ctx, target_id, target_name, reason_text, proof_msgs=proof_msgs)


__all__ = ["execute_resetwarns", "execute_unwarn", "execute_warn"]

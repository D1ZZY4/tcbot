# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Ban record write, enforcement scope, and the ban executor."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from pyrogram import Client
from pyrogram.types import Message

from tcbot import cfg
from tcbot import database as db
from tcbot.modules.helper import buttons, extraction, guards, identity
from tcbot.modules.helper.context import bot_identity
from tcbot.modules.helper.demote_actions import demote_before_enforcement
from tcbot.modules.helper.locale import locale_for_user
from tcbot.modules.helper.logs.bans import ban_log, ban_update_log
from tcbot.modules.helper.logs.proof import proof_caption_new, proof_caption_update
from tcbot.modules.helper.menus import replies
from tcbot.modules.helper.pipelines.proof_post import upload_proof_media
from tcbot.modules.helper.rich.edit_msg import safe_edit_message, send_log
from tcbot.modules.helper.rich.formats import code
from tcbot.modules.helper.rich.link import appeal_deep_link, message_link
from tcbot.modules.helper.rich.send_msg import send_text
from tcbot.utils.dispatch import throw_if_cancelled
from tcbot.utils.errors.exceptions import is_user_unreachable
from tcbot.utils.i18n import Safe, t
from tcbot.utils.logger import get_logger
from tcbot.utils.time_and_date import to_utc, utc_now
from tcbot.utils.transport import TELEGRAM_LOOKUP_TIMEOUT
from tcbot.workers.enforcement.core import deliver_queued_run
from tcbot.workers.enforcement.reporting import report_partial_failure

if TYPE_CHECKING:
    from collections.abc import Sequence
    from datetime import datetime

    from tcbot.database.documents import BanDoc, EvidenceItemDoc

log = get_logger(__name__)

# ────────────────────────── Ban executors ───────────────────────── #


async def _log_display_name(bot: Client, target_id: int, carried: str) -> str:
    """Return a real display name for the federation log when one is unknown.

    A ban filed against a numeric ID can arrive with no cached profile, so
    ``carried`` is the ID itself. The ban log is the permanent federation
    record, so resolve the live name once here instead of printing the ID as
    the nickname. The lookup is bounded by the shared transport budget and a
    failure keeps the carried value: a display name never blocks enforcement.
    """
    if not db.users_cache.is_placeholder_name(carried):
        return carried
    try:
        async with asyncio.timeout(TELEGRAM_LOOKUP_TIMEOUT):
            live = await extraction.resolve_live_identity(bot, target_id)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.debug("Live name lookup failed for ban target %d: %s", target_id, exc)
        return carried
    if live is None or not live[0]:
        return carried
    return live[0]


async def execute_ban_record(
    bot: Client,
    meta: dict[str, Any],
    *,
    existing: BanDoc | None,
    ban_id: str,
    proof_msg_id: int | None,
    proof_link: str | None,
    prev_proof_link: str | None,
    now: datetime,
    proof_chat: int,
    proof_thread: int | None,
    proof_items: Sequence[EvidenceItemDoc] | None,
    proof_expected_count: int,
    enforcement_chat_ids: Sequence[int],
) -> tuple[int, bool, str, int | None, str]:
    """Write the ban record and post the federation log.

    The fresh-ban and re-ban paths differ only in the log template, the
    previous-proof link, and the database write. Returns
    ``(log_message_id, db_ok, canonical_ban_id, enforcement_run_id, reason)``
    where *reason* is the canonical stored reason (the race winner's when
    this insert lost).
    The record is written first so a concurrent insert race names the
    surviving record in the log, the appeal link, and the target button.
    """
    target_id: int = meta.get("ban_target_id") or 0
    target_fname: str = meta.get("ban_target_fname", str(target_id))
    admin_id: int = meta.get("ban_admin_id") or 0
    admin_fname: str = meta.get("ban_admin_fname", "Admin")
    reason: str = meta.get("ban_reason") or ""
    raw_origin = meta.get("ban_prompt_chat_id")  # negative = connected chat
    link_context = int(raw_origin) if raw_origin and int(raw_origin) < 0 else None
    bot_username = (await bot_identity(bot)).username or ""
    old_admin_id = (
        int(existing.get("actor_user_id", admin_id)) if existing else admin_id
    )
    old_admin_fname = admin_fname
    if existing is not None:
        try:
            old_admin_fname = await db.users_cache.get_first_name(old_admin_id, "Admin")
        except Exception as exc:
            log.debug("Old-admin name fallback for %d: %s", old_admin_id, exc)
            old_admin_fname = "Admin"
    written: BanDoc | None
    try:
        if existing is not None:
            old_proof_msg_id = int(existing.get("proof_message_id", 0))
            old_log_msg_id = int(existing.get("log_message_id", 0))
            new_proof_msg_id = proof_msg_id if proof_msg_id else old_proof_msg_id
            written = await db.bans_db.update_ban(
                ban_id,
                reason,
                admin_id,
                new_proof_msg_id,
                0,
                old_proof_msg_id,
                old_log_msg_id,
                destination_chat_id=proof_chat,
                proof_items=proof_items,
                proof_expected_count=proof_expected_count,
                destination_thread_id=proof_thread,
                enforcement_chat_ids=enforcement_chat_ids,
                origin_chat_id=link_context,
            )
        else:
            written = await db.bans_db.create_ban(
                target_id,
                reason,
                admin_id,
                proof_msg_id or 0,
                0,
                ban_id,
                destination_chat_id=proof_chat,
                proof_items=proof_items,
                proof_expected_count=proof_expected_count,
                destination_thread_id=proof_thread,
                enforcement_chat_ids=enforcement_chat_ids,
                origin_chat_id=link_context,
            )
    except Exception:
        log.exception("Ban record write failed for ban_id=%s", ban_id)
        return 0, False, ban_id, None, reason
    if written is None:
        # * update_ban reports a missing record as None; that is a failed
        # * write, not a success to log and summarize.
        log.error("Ban record write returned no record for ban_id=%s", ban_id)
        return 0, False, ban_id, None, reason
    # * The canonical id lives on the stored record: a concurrent ban that
    # * won the insert race owns the record now.
    canonical_ban_id = str(written.get("ban_id") or ban_id)
    enforcement_run_id = int(written.get("enforcement_run_id") or 0) or None
    if canonical_ban_id != ban_id:
        log.warning(
            "Ban %s lost the insert race to %s; logging the canonical record",
            ban_id,
            canonical_ban_id,
        )
        # * The winner's reason and proof are canonical for the log, the
        # * proof button, and the caller's summary and DM: this executor's
        # * reason and slideshows lost the insert race and own no row.
        reason = str(written.get("reason") or reason)
        winner_proof_id = int(written.get("proof_message_id") or 0)
        proof_link = (
            message_link(proof_chat, winner_proof_id, proof_thread)
            if winner_proof_id
            else None
        )
    if existing is not None:
        log_text = ban_update_log(
            target_id,
            target_fname,
            admin_id,
            admin_fname,
            old_admin_id,
            old_admin_fname,
            reason,
            canonical_ban_id,
            to_utc(existing.get("timestamp", utc_now())),
        )
    else:
        log_text = ban_log(
            target_id,
            target_fname,
            admin_id,
            admin_fname,
            reason,
            canonical_ban_id,
            now,
        )
    kb = (
        buttons.ban_log_btn(
            target_id,
            proof_link,
            appeal_deep_link(bot_username, canonical_ban_id),
            meta.get("ban_locale"),
            previous_proof_link=prev_proof_link or None,
        )
        if proof_link
        else None
    )
    try:
        log_msg = await send_log(bot, log_text, reply_markup=kb)
    except Exception:
        log.exception("Ban log send failed for ban_id=%s", canonical_ban_id)
        return 0, True, canonical_ban_id, enforcement_run_id, reason
    log_msg_id = log_msg.id
    log.info("Ban log posted: ban_id=%s msg_id=%s", canonical_ban_id, log_msg_id)
    return log_msg_id, True, canonical_ban_id, enforcement_run_id, reason


def _origin_scope_id(prompt_chat_id: int) -> int:
    """Return the group origin for enforcement, never a private-chat user id.

    ``/tcban`` may be issued from the bot PM. That chat id is positive, so it
    cannot be a group to enforce in; passing it to the group-scope helper used
    to add a phantom target that Telegram silently dropped. Zero is the
    helper's unset sentinel.
    """
    return prompt_chat_id if prompt_chat_id < 0 else 0


async def execute_ban(bot: Client, msgs: list[Message], meta: dict[str, Any]) -> None:
    """Enforce a federation ban from a collected proof batch and flow scope."""
    target_id: int = meta.get("ban_target_id") or 0
    target_fname: str = meta.get("ban_target_fname", str(target_id))
    locale: str | None = meta.get("ban_locale")
    reason: str = meta.get("ban_reason") or ""
    admin_id: int = meta.get("ban_admin_id") or 0
    admin_fname: str = meta.get("ban_admin_fname", "Admin")
    prompt_msg_id: int = meta.get("ban_prompt_msg_id", 0)
    prompt_chat_id: int = meta.get("ban_prompt_chat_id", 0)
    origin_scope_id = _origin_scope_id(prompt_chat_id)
    now = utc_now()
    proof_chat, proof_thread = cfg.proofs
    # * Re-check the executor against the target before anything is
    # * recorded or uploaded. The entry command compared the two roles,
    # * but the proof window can stay open for a minute, and a target
    # * promoted in that window must not be banned by a moderator who no
    # * longer outranks them. The check runs first so a refused ban
    # * leaves no record, no proof, and no partial fan-out behind.
    refusal = await guards.enforcement_refusal(
        admin_id,
        target_id,
        min_role="developer",
        action="Ban",
        locale=locale,
    )
    if refusal is not None:
        if prompt_msg_id and prompt_chat_id:
            await safe_edit_message(
                bot,
                prompt_chat_id,
                prompt_msg_id,
                refusal,
                log_level="debug",
                log_label="Ban rank-refusal prompt",
                catch_all=True,
            )
        return
    # * Groups prefetch concurrently with the ban write; cancelled on any failure.
    _groups_task: asyncio.Task[list] = asyncio.create_task(db.groups_db.active_groups())
    try:
        # * Target locale and active-ban read are independent; gather them so
        # * the critical ban path pays one round trip, not two.
        # * Collect both outcomes: a plain gather cancels no sibling, but it
        # * abandons the other awaitable the moment one of them raises.
        results: list[Any] = list(
            await asyncio.gather(
                locale_for_user(target_id),
                db.bans_db.get_active_ban(target_id),
                _log_display_name(bot, target_id, target_fname),
                return_exceptions=True,
            )
        )
        throw_if_cancelled(results)
        for result in results:
            if isinstance(result, BaseException):
                raise result
        target_locale, existing, resolved_fname = results
        if resolved_fname != target_fname:
            target_fname = resolved_fname
            # * execute_ban_record reads the name from the same scope dict;
            # * writing it back keeps the log, the summary, and the cached
            # * profile in agreement about who was banned.
            meta["ban_target_fname"] = target_fname
        is_update = existing is not None
        bot_username = (await bot_identity(bot)).username or ""
        ban_id = (
            str(existing.get("ban_id", "")) if is_update else db.bans_db.make_ban_id()
        )
        # * The archive caption is a permanent record: resolve both people
        # * from the mention cache so it carries name, username, and ID.
        target_person, admin_person = await asyncio.gather(
            identity.person_for(target_id, name=target_fname),
            identity.person_for(admin_id, name=admin_fname),
        )
        if is_update:
            prev_proof_msg_id = existing.get("proof_message_id")
            prev_proof_link = (
                message_link(proof_chat, prev_proof_msg_id, proof_thread)
                if prev_proof_msg_id
                else None
            )
            caption = proof_caption_update(
                target_person,
                admin_person,
                existing.get("timestamp", now),
                prev_proof_link,
            )
        else:
            prev_proof_link = None
            caption = proof_caption_new(target_person, admin_person, now)
        upload = await upload_proof_media(bot, msgs, caption)
        proof_msg_id = upload.message_id
        proof_link = upload.link
        # * Proof is required for every filed ban, including re-bans. A
        # * re-ban is a new decision with a new reason; silently carrying the
        # * previous evidence would link an old incident to a new federation
        # * ban. A total upload failure therefore aborts just like a partial
        # * gallery, and the moderator is asked to resend the proof.
        proof_incomplete = (
            upload.expected_item_count > 0
            and len(upload.items) < upload.expected_item_count
        )
        if proof_incomplete or not upload.landed:
            log.error(
                "Ban aborted for target=%d: proof upload returned %d/%d items",
                target_id,
                len(upload.items),
                upload.expected_item_count,
            )
            _proof_fail_text = t(
                "banning.proof_fail.body",
                locale,
                user=Safe(identity.display_ref(target_id, target_fname, locale=locale)),
            )
            if prompt_msg_id and prompt_chat_id:
                await safe_edit_message(
                    bot,
                    prompt_chat_id,
                    prompt_msg_id,
                    _proof_fail_text,
                    reply_markup=None,
                    log_level="debug",
                    log_label="Ban proof-fail prompt",
                    catch_all=True,
                )
            return
        try:
            groups = await _groups_task
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("active_groups failed during ban of %d", target_id)
            groups = []
            groups_fetch_failed = True
        else:
            groups_fetch_failed = False
        if groups_fetch_failed:
            # * Abort before any decision write, like mute and unban: a ban
            # * filed with a reduced scope would stay unenforced in every
            # * other connected group with no durable target to heal it.
            log.error(
                "Ban aborted for target=%d: the group list could not be loaded",
                target_id,
            )
            if prompt_msg_id and prompt_chat_id:
                await safe_edit_message(
                    bot,
                    prompt_chat_id,
                    prompt_msg_id,
                    t(
                        "banning.groups_fail.body",
                        locale,
                        user=Safe(
                            identity.display_ref(target_id, target_fname, locale=locale)
                        ),
                    ),
                    reply_markup=None,
                    log_level="debug",
                    log_label="Ban groups-fail prompt",
                    catch_all=True,
                )
            return
        # * The origin group joins the scope: a failed connected-group fetch
        # * must not leave the ban unenforced where the moderator issued it.
        # * A ban issued from the bot PM has no group origin, so it never
        # * joins and the scope stays the primary group alone.
        groups = db.groups_db.with_primary_groups(
            groups, (cfg.main_group,), origin_scope_id
        )
        # * The proof upload can outlive a demotion or a target promotion.
        # * Re-run the same fresh executor-versus-target gate immediately
        # * before the decision is written; a refused action leaves no ban
        # * record and no queued delivery.
        refusal = await guards.enforcement_refusal(
            admin_id,
            target_id,
            min_role="developer",
            action="Ban",
            locale=locale,
        )
        if refusal is not None:
            if prompt_msg_id and prompt_chat_id:
                await safe_edit_message(
                    bot,
                    prompt_chat_id,
                    prompt_msg_id,
                    refusal,
                    reply_markup=None,
                    log_level="debug",
                    log_label="Ban rank-refusal after proof",
                    catch_all=True,
                )
            return
        # * The demote gate must run before the decision write: create_ban
        # * queues a durable run, so an "owner" verdict discovered afterwards
        # * would leave that run to be delivered by the worker anyway.
        enforced_role = await demote_before_enforcement(
            bot,
            target_id,
            target_fname,
            trigger="ban",
            executor_id=admin_id,
            executor_fname=admin_fname,
        )
        if enforced_role == "owner":
            # * The target became Owner after the entry gates. The protected
            # * role cannot be demoted, so no record and no run may be queued.
            log.warning(
                "Ban refused: target=%d became Owner before the decision write",
                target_id,
            )
            if prompt_msg_id and prompt_chat_id:
                await safe_edit_message(
                    bot,
                    prompt_chat_id,
                    prompt_msg_id,
                    t(
                        "identity.refuse.ban.owner",
                        locale,
                        line=Safe(
                            identity.display_ref(target_id, target_fname, locale=locale)
                        ),
                    ),
                    reply_markup=None,
                    log_level="debug",
                    log_label="Ban Owner protection",
                    catch_all=True,
                )
            return
        # * Verify the demote landed before the decision is written. A
        # * failed demote is otherwise invisible on this path: the banned
        # * user cannot rejoin to trigger join-time repair, so a staff
        # * role surviving beside the ban would need a manual demote. A
        # * failed verify read aborts fail closed, like the worker: the
        # * late gate below only refuses a surviving role that outranks
        # * the executor, so proceeding would let a surviving lower role
        # * keep rank beside the ban.
        try:
            live_role = await db.users_roles.get_effective_role(target_id, fresh=True)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception(
                "Ban demote verify read failed for target=%d; "
                "aborting before the decision write",
                target_id,
            )
            if prompt_msg_id and prompt_chat_id:
                await safe_edit_message(
                    bot,
                    prompt_chat_id,
                    prompt_msg_id,
                    replies.err_db_retry(locale, plain=True),
                    reply_markup=None,
                    log_level="debug",
                    log_label="Ban demote verify read failure",
                    catch_all=True,
                )
            return
        if live_role:
            log.warning(
                "Ban refused: target=%d still holds role %s after the demote gate",
                target_id,
                live_role,
            )
            if prompt_msg_id and prompt_chat_id:
                await safe_edit_message(
                    bot,
                    prompt_chat_id,
                    prompt_msg_id,
                    t(
                        "identity.refuse.ban.owner",
                        locale,
                        line=Safe(
                            identity.display_ref(target_id, target_fname, locale=locale)
                        ),
                    )
                    if live_role == "owner"
                    else replies.err_db_retry(locale, plain=True),
                    reply_markup=None,
                    log_level="debug",
                    log_label="Ban demote verify refusal",
                    catch_all=True,
                )
            return
        # * The demote gate performs a role read, a role write, a log send and a
        # * DM send. None of those awaits was covered by the gate above, so a
        # * moderator demoted in that window could still file a federation ban.
        late_refusal = await guards.enforcement_refusal(
            admin_id,
            target_id,
            min_role="developer",
            action="Ban",
            locale=locale,
            # * The verify read above just read the target role fresh;
            # * reuse it instead of paying a second read back to back.
            supplied_target_role=live_role,
        )
        if late_refusal is not None:
            if prompt_msg_id and prompt_chat_id:
                await safe_edit_message(
                    bot,
                    prompt_chat_id,
                    prompt_msg_id,
                    late_refusal,
                    reply_markup=None,
                    log_level="debug",
                    log_label="Ban rank-refusal after demote",
                    catch_all=True,
                )
            return
        (
            log_msg_id,
            db_ok,
            ban_id,
            enforcement_run_id,
            reason,
        ) = await execute_ban_record(
            bot,
            meta,
            existing=existing if is_update else None,
            ban_id=ban_id,
            proof_msg_id=proof_msg_id,
            proof_link=proof_link,
            prev_proof_link=prev_proof_link if is_update else None,
            now=now,
            proof_chat=proof_chat,
            proof_thread=proof_thread,
            proof_items=upload.documents(),
            proof_expected_count=upload.expected_item_count,
            enforcement_chat_ids=[int(grp["chat_id"]) for grp in groups],
        )
    finally:
        # * Every return and failure path owns this prefetch: leaving it
        # * alive after a refusal would hold a pool slot and can surface
        # * an unretrieved exception later.
        if not _groups_task.done():
            _groups_task.cancel()
        await asyncio.gather(_groups_task, return_exceptions=True)
    if not db_ok:
        _db_fail_text = t(
            "banning.db_fail.body",
            locale,
            user=Safe(identity.display_ref(target_id, target_fname, locale=locale)),
        )
        if prompt_msg_id and prompt_chat_id:
            await safe_edit_message(
                bot,
                prompt_chat_id,
                prompt_msg_id,
                _db_fail_text,
                reply_markup=None,
                log_level="debug",
                log_label="Ban DB-fail prompt",
                catch_all=True,
            )
        else:
            log.warning(
                "Ban DB write failed for target=%d with no prompt to ctx",
                target_id,
            )
        # * The finally above already retrieved (or cancelled) the prefetch.
        # * Awaiting it again would re-raise its CancelledError as if this
        # * handler had been cancelled.
        return
    if log_msg_id:
        try:
            await db.bans_db.set_log_message_id(ban_id, log_msg_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("set_log_message_id failed for ban_id=%s", ban_id)
    applied = 0
    total = len(groups)
    failed = 0
    pending = 0
    transient: list[tuple[dict[str, Any], BaseException]] = []
    if enforcement_run_id is not None:
        try:
            await deliver_queued_run(bot, enforcement_run_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception(
                "Ban delivery failed for run %s; it stays queued", enforcement_run_id
            )
        try:
            report = await db.moderation_delivery.run_report(enforcement_run_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Ban run report failed for run %s", enforcement_run_id)
            report = None
        failed_targets = db.moderation_delivery_report.failed_report_targets(report)
        delivery = db.moderation_delivery_report.delivery_outcome(report, len(groups))
        total = delivery.total
        applied = delivery.applied
        failed = delivery.failed
        pending = delivery.pending
        transient = [
            (
                {
                    "chat_id": target.get("chat_id", 0),
                    "title": target.get("title") or "",
                },
                RuntimeError(str(target.get("last_error_detail") or "failed")),
            )
            for target in failed_targets
        ]
        for group, error in transient:
            log.warning(
                "Ban enforcement failed for user=%d in group=%s (%d): %s",
                target_id,
                group.get("title", ""),
                group.get("chat_id", 0),
                error,
            )
        # * Stored target outcomes feed the shared reporter: permanent
        # * refusals are a WARNING, unexpected ones an ERROR.
        report_partial_failure(
            action="Ban",
            target_id=target_id,
            failed=failed,
            total=total,
            run_id=enforcement_run_id,
            failed_targets=failed_targets,
        )
    else:
        # * A decision committed without its run is a programming defect: the
        # * durable delivery model is the only owner of queued enforcement.
        # * The scope stays pending so the summary does not claim a delivery
        # * that no worker was ever asked to make.
        log.error(
            "Ban decision for target=%d has no durable delivery run; "
            "%d group(s) stay pending",
            target_id,
            len(groups),
        )
        total = len(groups)
        pending = total
    log.info(
        "Ban enforced: target=%d applied=%d/%d pending=%d",
        target_id,
        applied,
        total,
        pending,
    )
    applied_line = replies.applied_summary(
        locale,
        "banning.applied",
        total=total,
        failed=failed,
        pending=pending,
        transient=transient,
    )
    # * A skipped reason is stored empty; every other moderation card renders
    # * the shared localized fallback, so the ban card and its DM must too.
    display_reason = replies.display_reason(reason, locale)
    _pm_text = t(
        "banning.pm.body",
        target_locale,
        community=cfg.community_name,
        reason=display_reason,
    )
    _pm_btn = buttons.appeal_button_btn(bot_username, ban_id, target_locale)
    # * A moderation outcome is a rich card, not a bare sentence. The reason
    # * goes through the renderer so moderator free text stays escaped; the
    # * applied line is already rendered and is passed through as a cell.
    summary = replies.outcome_card(
        t("banning.summary.title", locale, plain=True),
        [
            (
                t("checking.ban_info.table.user", locale, plain=True),
                identity.display_ref(target_id, target_fname, locale=locale),
            ),
            (
                t("checking.ban_info.table.reason", locale, plain=True),
                t("common.outcome.reason", locale, reason=display_reason),
            ),
            (
                t("checking.ban_info.table.ban_id", locale, plain=True),
                Safe(code(ban_id)),
            ),
            (t("common.outcome.result", locale, plain=True), Safe(applied_line)),
        ],
        locale,
    )
    # * The target DM asserts a ban Telegram received: send it only when
    # * a live run applied or still owes at least one target. A decision
    # * whose delivery failed everywhere (or has no run) must not tell
    # * the target they are federation-banned.
    dm_allowed = enforcement_run_id is not None and (applied > 0 or pending > 0)
    if not dm_allowed:
        log.info(
            "Ban PM skipped for target=%d: applied=%d pending=%d run=%s",
            target_id,
            applied,
            pending,
            enforcement_run_id,
        )

    async def _send_pm() -> Message | None:
        if not dm_allowed:
            return None
        return await send_text(bot, target_id, _pm_text, reply_markup=_pm_btn)

    if prompt_msg_id and prompt_chat_id:
        # * One edit owns both the content and the keyboard. A separate
        # * clear-markup call would race this edit on the same message.
        summary_btn = buttons.action_proof_btn(target_id, proof_link, locale)
        edit_result, upsert_result, pm_result = await asyncio.gather(
            safe_edit_message(
                bot,
                prompt_chat_id,
                prompt_msg_id,
                summary,
                reply_markup=summary_btn,
            ),
            db.users_cache.upsert_user(target_id, None, target_fname),
            _send_pm(),
            return_exceptions=True,
        )
        throw_if_cancelled((edit_result, upsert_result, pm_result))
        if edit_result is False or isinstance(edit_result, BaseException):
            log.debug("Ban summary prompt edit failed: %s", edit_result)
            try:
                await send_text(bot, prompt_chat_id, summary, reply_markup=summary_btn)
            except Exception as exc:
                log.debug("Ban summary fallback send failed: %s", exc)
        if isinstance(upsert_result, BaseException):
            log.error(
                "upsert_user failed for target=%d: %s",
                target_id,
                upsert_result,
                exc_info=upsert_result,
            )
    else:
        upsert_result, pm_result = await asyncio.gather(
            db.users_cache.upsert_user(target_id, None, target_fname),
            _send_pm(),
            return_exceptions=True,
        )
        throw_if_cancelled((upsert_result, pm_result))
        if isinstance(upsert_result, BaseException):
            log.error(
                "upsert_user (no-prompt path) failed for target=%d: %s",
                target_id,
                upsert_result,
                exc_info=upsert_result,
            )
    if is_user_unreachable(pm_result):
        log.info(
            "Cannot DM banned user %d: the user cannot receive bot messages",
            target_id,
        )
    elif isinstance(pm_result, BaseException):
        log.warning("Failed to send ban PM to user %d: %s", target_id, pm_result)


__all__ = ["execute_ban", "execute_ban_record"]

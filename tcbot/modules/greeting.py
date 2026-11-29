# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""New and left member event handlers, plus chat migration tracking."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import TYPE_CHECKING

from pyrogram import Client, ContinuePropagation, filters
from pyrogram.enums import ChatMemberStatus
from pyrogram.types import Chat, Message, User

from tcbot import cfg
from tcbot import database as db
from tcbot.database.types import as_int
from tcbot.modules.helper import buttons, decorators
from tcbot.modules.helper.context import Ctx, bot_identity, chat_id_of, display_name
from tcbot.modules.helper.handlers import (
    CHAT_MEMBER,
    ChatJoinRequestHandler,
    ChatMemberHandler,
    MessageHandler,
)
from tcbot.modules.helper.locale import (
    locale_for_chat,
    locale_for_update,
    locale_for_user,
)
from tcbot.modules.helper.messages import (
    appeal_deep_link,
    message_link,
    reply_rich,
    reply_rich_result,
    send_text,
)
from tcbot.modules.helper.pipelines import moderation_enforcement, telegram_actions
from tcbot.modules.helper.pipelines.demote_actions import demote_before_enforcement
from tcbot.utils.dispatch import (
    is_benign_telegram_error,
    is_permanent_telegram_error,
    throw_if_cancelled,
)
from tcbot.utils.i18n import Safe, code, t, user_ref
from tcbot.utils.logger import get_logger
from tcbot.utils.transport import TELEGRAM_ACTION_TIMEOUT

if TYPE_CHECKING:
    from tcbot.database.documents import ActiveMuteDoc, BanDoc

log = get_logger(__name__)

# * Upper bound for concurrent per-member join handling (batch invite-link
# * joins). Each member costs one harvest write plus ban/mute reads and a
# * Telegram enforcement call; unbounded gather() on a large batch would
# * spike database pool pressure (default pool max 10) and Telegram burst traffic.
# * Matches the fan_out Telegram cap; members beyond the bound wait.
_MAX_CONCURRENT_JOINS: int = 10

# * One global bound for ALL concurrent join updates (not per-ctx): the
# * ctx processor runs different conversations in parallel, so each
# * new-member callback would otherwise get its own Semaphore(10), making
# * the effective Telegram+database concurrency N*10 with no ceiling.
_join_sem = asyncio.Semaphore(_MAX_CONCURRENT_JOINS)


async def _queue_join_repair(
    decision: BanDoc | ActiveMuteDoc, chat_id: int, user_id: int
) -> None:
    """Queue a durable apply when Telegram refused enforcement on join.

    The member is already in the chat, so leaving the failure in the log alone
    would keep an active ban or mute unenforced until an operator acts. A
    database outage while queueing is logged loudly; the original Telegram
    failure remains visible in the audit trail.
    """
    action_id = as_int(decision.get("id"))
    try:
        run_id = await db.enforcement_ledger.queue_join_enforcement(
            action_id, chat_id, user_id
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception(
            "Join repair queue failed for uid=%d in chat=%d", user_id, chat_id
        )
        return
    if run_id is None:
        log.warning(
            "Join repair not queued for uid=%d: decision %d is not actionable",
            user_id,
            action_id,
        )
        return
    log.info(
        "Queued join repair run %d for uid=%d in chat=%d", run_id, user_id, chat_id
    )


async def _in_federation(chat_id: int, *, action: str) -> bool | None:
    """Return True when join events in ``chat_id`` must be enforced.

    Primary groups always qualify; other chats qualify only while their
    connected row is active, read directly so a disconnect in another
    process stops join enforcement at once instead of lingering for the
    connection cache TTL.

    ``None`` on a lookup outage means "unknown": callers still run the
    ban/mute reads, which fail closed. Skipping enforcement on an outage
    would let a federation-banned user join unchecked.
    """
    if cfg.is_primary_group(chat_id):
        return True
    try:
        return await db.groups_db.is_connected(chat_id, fresh=True)
    except Exception as exc:
        log.warning(
            "is_connected check failed for chat=%d on %s: %s", chat_id, action, exc
        )
        return None


async def _send_join_ban_notices(
    bot: Client,
    chat: Chat,
    member: User,
    ban: BanDoc,
    locale: str,
    *,
    reply_to: Message | None,
) -> None:
    """Send the group notice and target DM for a ban enforced on join.

    The group notice carries identity and links; the DM carries community,
    group and reason. A missing reference drops only its own button.
    """
    proof_id = int(ban.get("proof_message_id") or 0)
    log_id = int(ban.get("log_message_id") or 0)
    proof_chat, proof_thread = cfg.proofs
    logs_chat, logs_thread = cfg.logs
    log_url = message_link(logs_chat, log_id, logs_thread) if log_id else None
    proof_url = message_link(proof_chat, proof_id, proof_thread) if proof_id else None
    ban_id = str(ban.get("ban_id") or "")
    bot_username = (await bot_identity(bot)).username or ""
    appeal_url = (
        appeal_deep_link(bot_username, ban_id) if bot_username and ban_id else None
    )
    keyboard = buttons.join_ban_btn(log_url, proof_url, appeal_url, locale)
    group_text = t(
        "greeting.notice.banned_group",
        locale,
        user=Safe(user_ref(member.id, display_name(member), member.username)),
        uid=Safe(code(str(member.id))),
        first=display_name(member),
        last=member.last_name or "-",
        username=f"@{member.username}" if member.username else "-",
        ban=Safe(code(ban_id)) if ban_id else "-",
    )
    dm_locale = await locale_for_user(member.id)
    # * Build both sends after the last await so cancellation cannot abandon one.
    group_send = (
        reply_rich_result(reply_to, group_text, reply_markup=keyboard)
        if reply_to is not None
        else send_text(bot, chat_id_of(chat), group_text, reply_markup=keyboard)
    )
    dm_text = t(
        "greeting.notice.banned_dm",
        dm_locale,
        community=cfg.community_name,
        group=chat.title or str(chat_id_of(chat)),
        reason=ban.get("reason") or "-",
        ban=Safe(code(ban_id)) if ban_id else "-",
    )
    dm_send = send_text(
        bot,
        member.id,
        dm_text,
        reply_markup=buttons.join_ban_btn(log_url, proof_url, appeal_url, dm_locale),
    )
    group_result, dm_result = await asyncio.gather(
        group_send,
        dm_send,
        return_exceptions=True,
    )
    throw_if_cancelled((group_result, dm_result))
    if isinstance(group_result, BaseException):
        log.warning(
            "Join ban group notice failed for uid=%d in chat=%d: %s",
            member.id,
            chat_id_of(chat),
            group_result,
        )
    if isinstance(dm_result, BaseException):
        log.debug(
            "Join ban DM failed for uid=%d in chat=%d: %s",
            member.id,
            chat_id_of(chat),
            dm_result,
        )


async def _ban_state_with_retry(user_id: int) -> BanDoc | None:
    """Read the active ban once, then retry once after a brief pause.

    A single transient pool or circuit failure must not decide moderation.
    The retry is bounded so a join handler never blocks on a dead database.
    """
    try:
        return await db.bans_db.get_active_ban(user_id)
    except asyncio.CancelledError:
        raise
    except Exception:
        await asyncio.sleep(0.1)
        return await db.bans_db.get_active_ban(user_id)


async def _mute_state_with_retry(user_id: int) -> ActiveMuteDoc | None:
    """Read the active mute once, then retry once after a brief pause.

    A transient pool or circuit failure must not silently restore full
    posting rights to a muted member during a join. Mirrors the ban read so
    both join-time enforcement paths tolerate the same short outage.
    """
    try:
        return await db.mutes_db.get_active_mute(user_id)
    except asyncio.CancelledError:
        raise
    except Exception:
        await asyncio.sleep(0.1)
        return await db.mutes_db.get_active_mute(user_id)


_REPAIR_REASON: str = "Fail-closed removal: rejoin could not be delivered"


async def _protected_owner_on_failure(user_id: int, source: str) -> bool:
    """Return True only when a fresh role read proves the protected Owner.

    A failed read cannot prove the exemption, so it returns False and the
    fail-closed removal still runs. The ban or mute state was already
    unverifiable at this point; skipping removal on an unknown role would
    admit a possibly restricted member during an outage.
    """
    try:
        return await db.users_roles.get_effective_role(user_id, fresh=True) == "owner"
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.warning(
            "Owner role check failed on %s for uid=%d: %s", source, user_id, exc
        )
        return False


async def _repair_failed_removal(chat_id: int, user_id: int, source: str) -> None:
    """Record and queue the rejoin that a fail-closed removal could not finish.

    Both writes are best effort: they run while the ban store may still be
    down, and an outage here must not hide the original removal failure. Once
    the database is reachable, the queued reconcile run finishes the unban and
    the failed kick stays visible in the moderation history.
    """
    try:
        action_id = await db.kicks_db.log_repair_kick(
            user_id, chat_id, cfg.initial_owner_id, _REPAIR_REASON
        )
        await db.enforcement_ledger.queue_kick_unban_repair(
            action_id, chat_id, cfg.initial_owner_id
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception(
            "Fail-closed repair queue failed on %s for uid=%d in chat=%d",
            source,
            user_id,
            chat_id,
        )


async def _fail_closed_join(
    bot: Client, chat_id: int, user_id: int, source: str
) -> None:
    """Remove a joiner whose ban state could not be proven clean.

    A join request is declined on the same outage in ``on_join_request``. A
    member who already joined cannot be declined, so a bounded ban followed by
    an immediate unban is the equivalent: they must join again once the
    database is reachable and enforcement can be decided. No "you are banned"
    notice is sent, but a failed unban leaves the member removed, so the rejoin
    is retried once and then recorded for durable repair.
    """
    try:
        await asyncio.wait_for(
            telegram_actions.ban_member(bot, chat_id, user_id),
            timeout=TELEGRAM_ACTION_TIMEOUT,
        )
    except asyncio.CancelledError:
        raise
    except TimeoutError:
        # * A deadline cancels only the local RPC; queue the same repair as a
        # * landed ban because unbanning a non-banned user is benign.
        log.warning(
            "Fail-closed removal timed out on %s for uid=%d in chat=%d; "
            "the ban may have landed",
            source,
            user_id,
            chat_id,
        )
        await _repair_failed_removal(chat_id, user_id, source)
        return
    except Exception as exc:
        # * A definite refusal means nothing landed; a permanent rights loss
        # * still needs a durable, visible record.
        if moderation_enforcement.report_join_enforcement_failure(
            action=f"Fail-closed removal ({source})",
            user_id=user_id,
            chat_id=chat_id,
            exc=exc,
        ):
            return
        if is_permanent_telegram_error(exc):
            await _repair_failed_removal(chat_id, user_id, source)
        return

    try:
        await asyncio.wait_for(
            telegram_actions.unban_member(bot, chat_id, user_id),
            timeout=TELEGRAM_ACTION_TIMEOUT,
        )
    except asyncio.CancelledError:
        await _repair_failed_removal(chat_id, user_id, source)
        raise
    except Exception as first_exc:
        # * One bounded retry covers a transient refusal; a benign one means
        # * the member is already absent.
        try:
            await asyncio.wait_for(
                telegram_actions.unban_member(bot, chat_id, user_id),
                timeout=TELEGRAM_ACTION_TIMEOUT,
            )
        except asyncio.CancelledError:
            await _repair_failed_removal(chat_id, user_id, source)
            raise
        except Exception as second_exc:
            if is_benign_telegram_error(first_exc) and is_benign_telegram_error(
                second_exc
            ):
                log.debug(
                    "Fail-closed unban on %s for uid=%d in chat=%d was benign: %s",
                    source,
                    user_id,
                    chat_id,
                    second_exc,
                )
            elif is_permanent_telegram_error(first_exc) and is_permanent_telegram_error(
                second_exc
            ):
                log.warning(
                    "Fail-closed unban refused twice on %s for uid=%d in chat=%d: %s",
                    source,
                    user_id,
                    chat_id,
                    second_exc,
                )
                await _repair_failed_removal(chat_id, user_id, source)
            else:
                log.exception(
                    "Fail-closed unban failed twice on %s for uid=%d in chat=%d",
                    source,
                    user_id,
                    chat_id,
                )
                await _repair_failed_removal(chat_id, user_id, source)
            return
    log.error(
        "Fail-closed removal on %s for uid=%d in chat=%d: ban state unverifiable",
        source,
        user_id,
        chat_id,
    )


async def _handle_member(
    member: User,
    msg: Message,
    chat: Chat,
    bot: Client,
    locale: str,
    *,
    greet: bool = True,
) -> None:
    """Process a single new member: cache, ban-check, then enforce ban or greet.

    A banned joiner is removed in every connected group, and both the group
    and the target receive the join-ban notice. ``greet`` only controls the
    welcome message for a clean joiner, so the ban notice is never suppressed
    in a secondary group.

    ``locale`` is resolved once by the caller: batch joins share one chat, so
    resolving it per member repeats the same read N times.
    """
    if member.is_bot:
        return

    harvest_r, ban, mute = await asyncio.gather(
        db.users_cache.harvest_user_identity(
            member.id,
            member.username,
            display_name(member),
            member.last_name,
        ),
        _ban_state_with_retry(member.id),
        _mute_state_with_retry(member.id),
        return_exceptions=True,
    )
    # ! CRITICAL: a cancelled read must propagate, never degrade into a
    # ! clean greet: shutdown would otherwise welcome a banned joiner.
    throw_if_cancelled((harvest_r, ban, mute))
    # * An unverifiable ban is not a clean join: remove the member so a later
    # * join is checked against a healthy database.
    if isinstance(ban, BaseException):
        log.error(
            "get_active_ban failed on join for uid=%d: %s",
            member.id,
            ban,
            exc_info=ban,
        )
        if await _protected_owner_on_failure(member.id, "new_member"):
            log.warning(
                "Skipping fail-closed removal against protected Owner uid=%d",
                member.id,
            )
            return
        await _fail_closed_join(bot, chat_id_of(chat), member.id, "new_member")
        return
    if isinstance(mute, BaseException):
        # ! CRITICAL: an unverifiable mute is not a clean join. Without a
        # * removal the member keeps full posting rights until the mute is
        # * refiled or expires, and nothing repairs the missed restriction.
        # * Reuse the ban path's bounded removal and durable rejoin repair.
        log.error(
            "get_active_mute failed on join for uid=%d: %s",
            member.id,
            mute,
            exc_info=mute,
        )
        if await _protected_owner_on_failure(member.id, "new_member_mute"):
            log.warning(
                "Skipping fail-closed mute removal against protected Owner uid=%d",
                member.id,
            )
            return
        await _fail_closed_join(bot, chat_id_of(chat), member.id, "new_member_mute")
        return

    if ban:
        # * Best-effort demote keeps a banned user from holding a federation
        # * role; only a protected Owner verdict skips enforcement.
        enforced_role = await demote_before_enforcement(
            bot, member.id, display_name(member), trigger="ban"
        )
        if enforced_role == "owner":
            # * The helper already logged the protected-Owner refusal.
            return
        try:
            await asyncio.wait_for(
                telegram_actions.ban_member(bot, chat_id_of(chat), member.id),
                timeout=TELEGRAM_ACTION_TIMEOUT,
            )
        except asyncio.CancelledError:
            await _queue_join_repair(ban, chat_id_of(chat), member.id)
            raise
        except Exception as exc:
            if moderation_enforcement.report_join_enforcement_failure(
                action="Ban on join",
                user_id=member.id,
                chat_id=chat_id_of(chat),
                exc=exc,
            ):
                return
            await _queue_join_repair(ban, chat_id_of(chat), member.id)
            return
        await _send_join_ban_notices(
            bot,
            chat,
            member,
            ban,
            locale,
            reply_to=msg,
        )
        return

    if mute:
        enforced_role = await demote_before_enforcement(
            bot, member.id, display_name(member), trigger="mute"
        )
        if enforced_role == "owner":
            log.warning(
                "Skipping mute re-apply against the protected Owner uid=%d in chat=%d",
                member.id,
                chat_id_of(chat),
            )
        else:
            until = mute.get("until_date")
            server_now = mute.get("server_now")
            if not isinstance(server_now, datetime) or not (
                telegram_actions.mute_is_enforceable(
                    until_date=until, server_now=server_now
                )
            ):
                log.info(
                    "Skipping mute re-apply with under 30s left for uid=%d in chat=%d",
                    member.id,
                    chat_id_of(chat),
                )
            else:
                try:
                    await asyncio.wait_for(
                        telegram_actions.mute_member(
                            bot, chat_id_of(chat), member.id, until_date=until
                        ),
                        timeout=TELEGRAM_ACTION_TIMEOUT,
                    )
                    log.info(
                        "Re-applied active federation mute for uid=%d in chat=%d",
                        member.id,
                        chat_id_of(chat),
                    )
                except asyncio.CancelledError:
                    await _queue_join_repair(mute, chat_id_of(chat), member.id)
                    raise
                except Exception as exc:
                    if moderation_enforcement.report_join_enforcement_failure(
                        action="Mute re-apply on join",
                        user_id=member.id,
                        chat_id=chat_id_of(chat),
                        exc=exc,
                    ):
                        return
                    await _queue_join_repair(mute, chat_id_of(chat), member.id)
                    # * No welcome while the member still has full posting rights.
                    return

    if greet:
        await reply_rich(
            msg,
            t(
                "greeting.welcome.body",
                locale,
                user=Safe(user_ref(member.id, display_name(member), member.username)),
                community=cfg.community_name,
            ),
            log_label=f"Welcome for uid={member.id}",
        )


@decorators.log_execution
async def on_new_member(ctx: Ctx) -> None:
    """Enforce bans in every connected group; greet only in the main group.

    Non-primary chats get a fresh ``is_connected`` read so a disconnect
    elsewhere stops enforcement at once. They pass ``greet=False`` to avoid
    welcome noise while still enforcing bans.
    """
    msg = ctx.effective_message
    chat = ctx.effective_chat
    if msg is None or chat is None:
        return

    is_primary = cfg.is_primary_group(chat_id_of(chat))

    # * Only act in connected federation groups; skip all other chats.
    if await _in_federation(chat_id_of(chat), action="new_member") is False:
        return

    # * One chat, one locale: resolve once for the whole batch below.
    locale = await locale_for_chat(chat)

    # * Bounded batch joins share the module semaphore; failures stay per-member.

    async def _bounded(m: User) -> None:
        async with _join_sem:
            await _handle_member(m, msg, chat, ctx.bot, locale, greet=is_primary)

    join_results = await asyncio.gather(
        *[_bounded(m) for m in (msg.new_chat_members or ())],
        return_exceptions=True,
    )
    throw_if_cancelled(join_results)
    # * One failed member must not hide the batch failure; the helper logs
    # * its own refusals, but an earlier error only surfaces here.
    for failure in join_results:
        if isinstance(failure, BaseException) and not isinstance(
            failure, asyncio.CancelledError
        ):
            log.error(
                "Join enforcement failed in chat=%d: %s",
                chat_id_of(chat),
                failure,
                exc_info=failure,
            )


@decorators.log_execution
async def on_join_request_approved(ctx: Ctx) -> None:
    """Re-apply an active federation mute or ban when a join request is approved.

    ``on_join_request`` declines banned users at request time, but an active
    *mute* is not grounds for declining (the user is allowed in, just
    restricted), so it cannot be enforced there. Approving a join request
    does not produce a ``new_chat_members`` service message, so
    ``on_new_member`` never runs for this path either - without this handler
    a muted user could regain full posting rights simply by requesting to
    join and having an admin approve them.

    ``via_join_request`` distinguishes this from a regular invite-link/added
    join (already handled by ``on_new_member``), so no double-enforcement.
    """
    cmu = ctx.chat_member
    if cmu is None:
        return
    # ! CRITICAL: Kurigram routes both bot-subject and human-subject member
    # ! updates to one handler class. Propagate the bot's own updates so the
    # ! connect handler still owns them even if this module is registered
    # ! first; consuming them here would silently skip approved-join checks.
    subject = getattr(getattr(cmu, "new_chat_member", None), "user", None)
    if subject is not None:
        own_id = (await bot_identity(ctx.bot)).id
        if subject.id == own_id:
            raise ContinuePropagation()
    if not cmu.via_join_request:
        return
    new_member = cmu.new_chat_member
    if new_member is None or new_member.status != ChatMemberStatus.MEMBER:
        return

    user = new_member.user
    if user is None or user.is_bot:
        return

    chat = cmu.chat
    if await _in_federation(chat_id_of(chat), action="join_request_approved") is False:
        return

    # * Harvest identity in parallel; unchanged identities skip the DB write.
    harvest_r, mute, ban = await asyncio.gather(
        db.users_cache.harvest_user_identity(
            user.id, user.username, display_name(user), user.last_name or None
        ),
        _mute_state_with_retry(user.id),
        _ban_state_with_retry(user.id),
        return_exceptions=True,
    )
    # ! CRITICAL: cancellation must propagate before any enforcement
    # ! decision; coercing it into ban=None skips the ban below.
    throw_if_cancelled((harvest_r, mute, ban))
    if isinstance(ban, BaseException):
        log.error(
            "get_active_ban failed for uid=%d on join_request_approved in chat=%d: %s",
            user.id,
            chat_id_of(chat),
            ban,
            exc_info=ban,
        )
        # * An outage on the ban read must not bypass the protected-Owner rule
        # * that the request-time check already applies.
        if await _protected_owner_on_failure(user.id, "join_request_approved"):
            log.warning(
                "Skipping fail-closed removal against protected Owner uid=%d", user.id
            )
            return
        # * No later event re-checks an approved request, so silence would
        # * leave a possibly banned member in the group indefinitely.
        await _fail_closed_join(
            ctx.bot, chat_id_of(chat), user.id, "join_request_approved"
        )
        return
    if ban:
        # * A ban filed after approval or a failed decline is enforced here;
        # * re-banning an absent user is benign. Run before the mute-outage
        # * early return so a mute failure cannot disable ban enforcement.
        enforced_role = await demote_before_enforcement(
            ctx.bot, user.id, display_name(user), trigger="ban"
        )
        if enforced_role == "owner":
            return
        try:
            await asyncio.wait_for(
                telegram_actions.ban_member(ctx.bot, chat_id_of(chat), user.id),
                timeout=TELEGRAM_ACTION_TIMEOUT,
            )
        except asyncio.CancelledError:
            await _queue_join_repair(ban, chat_id_of(chat), user.id)
            raise
        except Exception as exc:
            if moderation_enforcement.report_join_enforcement_failure(
                action="Ban on join_request_approved",
                user_id=user.id,
                chat_id=chat_id_of(chat),
                exc=exc,
            ):
                return
            # * No later join event rechecks an approved request, so a failed
            # * enforcement must be queued or the member stays unchecked.
            await _queue_join_repair(ban, chat_id_of(chat), user.id)
            return
        locale = await locale_for_chat(chat)
        await _send_join_ban_notices(
            ctx.bot,
            chat,
            user,
            ban,
            locale,
            reply_to=None,
        )
        return
    if isinstance(mute, BaseException):
        # * No later event rechecks an approved request, so leaving the member
        # * in place with unverified mute state would restore full rights.
        log.error(
            "get_active_mute failed for uid=%d on join_request_approved in chat=%d: %s",
            user.id,
            chat_id_of(chat),
            mute,
            exc_info=mute,
        )
        if await _protected_owner_on_failure(user.id, "join_request_approved_mute"):
            log.warning(
                "Skipping fail-closed mute removal against protected Owner uid=%d",
                user.id,
            )
            return
        await _fail_closed_join(
            ctx.bot, chat_id_of(chat), user.id, "join_request_approved_mute"
        )
        return
    if not mute:
        return

    enforced_role = await demote_before_enforcement(
        ctx.bot, user.id, display_name(user), trigger="mute"
    )
    if enforced_role == "owner":
        log.warning(
            "Skipping mute re-apply against the protected Owner uid=%d in chat=%d",
            user.id,
            chat_id_of(chat),
        )
        return
    until = mute.get("until_date")
    server_now = mute.get("server_now")
    if not isinstance(server_now, datetime) or not (
        telegram_actions.mute_is_enforceable(until_date=until, server_now=server_now)
    ):
        log.info(
            "Skipping mute re-apply with under 30s left on approved request uid=%d",
            user.id,
        )
        return
    try:
        await asyncio.wait_for(
            telegram_actions.mute_member(
                ctx.bot, chat_id_of(chat), user.id, until_date=until
            ),
            timeout=TELEGRAM_ACTION_TIMEOUT,
        )
        log.info(
            "Re-applied active federation mute on approved join_request for uid=%d in chat=%d",
            user.id,
            chat_id_of(chat),
        )
    except asyncio.CancelledError:
        await _queue_join_repair(mute, chat_id_of(chat), user.id)
        raise
    except Exception as exc:
        if moderation_enforcement.report_join_enforcement_failure(
            action="Mute re-apply on join_request_approved",
            user_id=user.id,
            chat_id=chat_id_of(chat),
            exc=exc,
        ):
            return
        await _queue_join_repair(mute, chat_id_of(chat), user.id)


@decorators.log_execution
async def on_join_request(ctx: Ctx) -> None:
    """Decline join requests from federation-banned users in connected groups.

    When a group has join-request mode enabled (invite links require admin
    approval), Telegram delivers a ``ChatJoinRequest`` ctx instead of a
    ``new_chat_member`` status. Without this handler a banned user could
    bypass enforcement by requesting to join and waiting for an admin (or an
    auto-approve bot) to accept them.

    The handler declines the request silently when the user has an active
    federation ban. Non-banned users are left for the normal approval flow.
    Also opportunistically caches the requesting user's identity.
    """
    request = ctx.chat_join_request
    if request is None:
        return

    user = request.from_user
    if user is None or user.is_bot:
        return

    chat = request.chat
    if await _in_federation(chat_id_of(chat), action="join_request") is False:
        return

    # * A failed owner-role read fails closed: decline instead of admitting
    # * an unverified protected Owner.
    try:
        is_owner = (
            await db.users_roles.get_effective_role(user.id, fresh=True) == "owner"
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.warning(
            "Owner role check failed for uid=%d on join_request: %s", user.id, exc
        )
        # * The owner exemption is the only reason to skip the ban check, so
        # * an unverifiable role must not leave the request pending for a
        # * later approval. Decline it exactly like a failed ban lookup.
        try:
            await ctx.bot.decline_chat_join_request(chat_id_of(chat), user.id)
        except Exception as decline_exc:
            log.warning(
                "Failed to decline join request for uid=%d in chat=%d: %s",
                user.id,
                chat_id_of(chat),
                decline_exc,
            )
        return
    if is_owner:
        return

    # * Opportunistic identity harvest + ban check in parallel.
    # * harvest_user_identity skips the DB write when identity is unchanged (L1 hit).
    harvest_r, ban = await asyncio.gather(
        db.users_cache.harvest_user_identity(
            user.id, user.username, display_name(user), user.last_name or None
        ),
        _ban_state_with_retry(user.id),
        return_exceptions=True,
    )
    throw_if_cancelled((harvest_r, ban))
    if isinstance(ban, BaseException):
        log.error(
            "get_active_ban failed for uid=%d on join_request in chat=%d: %s",
            user.id,
            chat_id_of(chat),
            ban,
            exc_info=ban,
        )
        # * Fail closed on outage: decline rather than allow a possibly
        # * banned user to enter until state is proven clean.
        try:
            await ctx.bot.decline_chat_join_request(chat_id_of(chat), user.id)
        except Exception as exc:
            log.warning(
                "Failed to decline join request for uid=%d in chat=%d: %s",
                user.id,
                chat_id_of(chat),
                exc,
            )
        return

    if not ban:
        return  # not banned; let the normal approval flow proceed

    try:
        await ctx.bot.decline_chat_join_request(chat_id_of(chat), user.id)
        log.info(
            "Declined join request from federation-banned user uid=%d in chat=%d",
            user.id,
            chat_id_of(chat),
        )
    except Exception as exc:
        log.warning(
            "Failed to decline join request for uid=%d in chat=%d: %s",
            user.id,
            chat_id_of(chat),
            exc,
        )


@decorators.log_execution
async def on_left_member(ctx: Ctx) -> None:
    """Announce when a non-bot member leaves the main group."""
    msg = ctx.effective_message
    chat = ctx.effective_chat
    if msg is None or chat is None:
        return

    if not cfg.is_primary_group(chat_id_of(chat)):
        return

    member = msg.left_chat_member
    if member and not member.is_bot:
        await reply_rich(
            msg,
            t(
                "greeting.left.body",
                await locale_for_update(ctx),
                user=Safe(user_ref(member.id, display_name(member), member.username)),
            ),
            log_label="left-member",
        )


@decorators.log_execution
async def on_chat_migration(ctx: Ctx) -> None:
    """Update group records when a basic group migrates to a supergroup.

    Telegram delivers two status updates on migration:
    - ``migrate_to_chat_id`` in the old basic group (bot may no longer have
      write access at that point, so we only log it).
    - ``migrate_from_chat_id`` in the new supergroup, which carries both IDs;
      this is where we perform the DB ctx.
    """
    msg = ctx.effective_message
    if not msg:
        return

    if msg.migrate_from_chat_id:
        old_id = msg.migrate_from_chat_id
        new_id = chat_id_of(ctx.effective_chat) if ctx.effective_chat else None
        if old_id and new_id and old_id != new_id:
            if old_id == cfg.main_group:
                # ! WARNING: the config is immutable after load. Without a
                # * restart, the new id is not primary, so enforcement stops.
                log.warning(
                    "MAIN_GROUP migrated from %d to %d; set MAIN_GROUP to the "
                    "new supergroup id and restart to restore primary-group "
                    "enforcement.",
                    old_id,
                    new_id,
                )
            # * The repoint moves the whole group in one transaction: the
            # * registry, the configuration, the membership, the open
            # * request, and the decisions of the group. The decisions
            # * carry their origin chat with them, so no second write is
            # * needed for the community-scoped ones.
            migrated = await db.groups_db.migrate_group(old_id, new_id)
            if migrated:
                log.info(
                    "Federation group migrated: old_chat_id=%d new_chat_id=%d",
                    old_id,
                    new_id,
                )
            else:
                log.debug(
                    "Chat migration received but group was not in federation: "
                    "old_chat_id=%d new_chat_id=%d",
                    old_id,
                    new_id,
                )
        return

    if msg.migrate_to_chat_id:
        log.info(
            "Chat migrate_to received: chat_id=%d -> %d "
            "(will be recorded via migrate_from in the supergroup)",
            chat_id_of(ctx.effective_chat) if ctx.effective_chat else 0,
            msg.migrate_to_chat_id,
        )


# ──────────────────────────── Handlers ──────────────────────────── #

# NOTE: The bot's own chat-member updates (MY_CHAT_MEMBER) are handled
# exclusively by connect_added.connection.on_bot_added, registered in
# connect.py. That single handler covers bot-added/promoted (join prompt,
# pending completion), bot-demoted (admin-rights-lost warning to mod channel),
# and bot-removed/kicked (federation group auto-deactivation). No second
# ChatMemberHandler is registered here to avoid Kurigram group-0 shadowing.

_MIGRATE_FILTER = filters.create(
    lambda _, __, ctx: bool(
        getattr(ctx, "migrate_to_chat_id", None)
        or getattr(ctx, "migrate_from_chat_id", None)
    ),
    name="Migrate",
)

__handlers__ = [
    ChatJoinRequestHandler(on_join_request),
    ChatMemberHandler(on_join_request_approved, CHAT_MEMBER),
    MessageHandler(filters.new_chat_members, on_new_member),
    MessageHandler(filters.left_chat_member, on_left_member),
    MessageHandler(_MIGRATE_FILTER, on_chat_migration),
]

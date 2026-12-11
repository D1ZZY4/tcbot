# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Enforcement replay performed when a group joins the federation."""

from __future__ import annotations

import asyncio
import secrets
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from pyrogram import Client
from pyrogram.enums import ChatMembersFilter

from tcbot import database as db
from tcbot import telegram_actions
from tcbot.modules.helper.demote_actions import demote_before_enforcement
from tcbot.modules.helper.logs.groups import group_connected_log
from tcbot.modules.helper.pipelines.connect_common import (
    harvest_admin_identities,
    harvest_tasks,
)
from tcbot.modules.helper.rich.edit_msg import send_log
from tcbot.utils.dispatch import (
    count_transient_errors,
    fan_out,
    gather_bounded,
    is_benign_telegram_error,
    is_circuit_skip,
    throw_if_cancelled,
    with_telegram_deadline,
)
from tcbot.utils.logger import get_logger
from tcbot.utils.time_and_date import monotonic, utc_now
from tcbot.utils.transport import TELEGRAM_LOOKUP_TIMEOUT

if TYPE_CHECKING:
    from tcbot.database.documents import ActiveMuteDoc

log = get_logger(__name__)


async def _chat_admins(bot: Client, chat_id: int) -> list:
    """Collect the chat's administrators from Kurigram's async generator."""
    return [
        member
        async for member in bot.get_chat_members(
            chat_id, filter=ChatMembersFilter.ADMINISTRATORS
        )
    ]


_REPLAY_CAP: int = 500
# * Telegram admits 20 requests a minute per group, so a long ban or mute
# * list cannot be enforced in one pass. The replay runs until this budget
# * is spent; the unapplied remainder is queued as durable enforcement work.
_REPLAY_BUDGET_S: float = 20.0
# * Enforcement actions issued per round. The deadline is checked between
# * rounds, so the round size bounds how long the budget can be overrun.
_REPLAY_ROUND: int = 8
# * The queue write is the only durability boundary for the unapplied
# * remainder. A transient failure is worth a short retry; exhausting it
# * must surface the failure instead of leaving an active group silently
# * missing federation decisions.
_REPLAY_QUEUE_ATTEMPTS: int = 3
_REPLAY_QUEUE_BACKOFF: float = 0.2
# * The durable write is one run per decision, so it is committed in bounded
# * chunks instead of thousands of statements inside one 20-second call.
_REPLAY_QUEUE_CHUNK: int = 100
# * Concurrent connects each spawn one admin harvest; cap the in-flight
# * count like the member-cache and identity-refresh spawns do, so a burst
# * of connects cannot turn into unbounded background Telegram work.
_HARVEST_MAX_CONCURRENT: int = 20


async def _protected_user_ids(user_ids: list[int]) -> set[int]:
    """Return the users who hold the protected Owner role at replay time.

    A stored decision can outlive the role its target held when it was filed.
    Replaying it into a new group must not ban or mute a now-protected Owner.
    A failed role read refuses the connect, matching the decision-read guard.
    """
    ids = {uid for uid in user_ids if uid > 0}
    if not ids:
        return set()
    # * Every id compares against the same single Owner value. Reading it
    # * once replaces one serialized fresh fetch per user (the cache
    # * single-flight lock made those fetches run one after another).
    try:
        owner_id = await db.users_roles.get_owner_id(fresh=True)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        raise RuntimeError(
            "cannot verify protected role during connect replay"
        ) from exc
    if owner_id is None or owner_id not in ids:
        return set()
    return {owner_id}


async def _replay_allowed(bot: Client, user_id: int, trigger: str) -> bool:
    """Strip a staff role before replay; only a proven Owner is skipped.

    The demote gate is best effort on lookup failures, matching the other
    enforcement paths. A protected Owner verdict is binding: a target promoted
    after the decision was filed must not be banned with federation rank.
    """
    try:
        role = await demote_before_enforcement(
            bot, user_id, str(user_id), trigger=trigger
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("Replay demote gate failed for user=%d", user_id)
        return True
    if role == "owner":
        log.warning("Connect replay skips protected Owner uid=%d", user_id)
        return False
    return True


class ConnectionReplayMixin:
    """Replay active moderation decisions into a newly connected group."""

    @staticmethod
    async def _replay_bans(
        bot: Client, chat_id: int, ban_uids: list[int], deadline: float
    ) -> tuple[int, list[int]]:
        """Fan out every active federation ban into the new group."""
        pending = list(ban_uids)
        applied = 0
        failed: list[int] = []
        while pending and monotonic() < deadline:
            chunk = pending[:_REPLAY_ROUND]
            allowed = await gather_bounded(
                [_replay_allowed(bot, uid, "ban") for uid in chunk]
            )
            throw_if_cancelled(allowed)
            eligible = [
                uid for uid, ok in zip(chunk, allowed, strict=True) if ok is True
            ]
            results = await fan_out(
                [
                    with_telegram_deadline(
                        telegram_actions.ban_member, bot, chat_id, uid
                    )
                    for uid in eligible
                ]
            )
            # * A circuit skip never reached Telegram. It is queued for repair
            # * below, so it must not inflate the operator's applied count.
            skipped = sum(
                is_circuit_skip(result)
                for result in results
                if isinstance(result, BaseException)
            )
            applied += len(results) - count_transient_errors(results) - skipped
            failed.extend(
                uid
                for uid, result in zip(eligible, results, strict=True)
                if isinstance(result, BaseException)
                and not is_benign_telegram_error(result)
            )
            pending = pending[len(chunk) :]
        return applied, pending + failed

    @staticmethod
    async def _replay_mutes(
        bot: Client,
        chat_id: int,
        mute_docs: list[ActiveMuteDoc],
        deadline: float,
        started_at: float | None = None,
    ) -> tuple[int, list[ActiveMuteDoc]]:
        """Fan out every active federation mute into the new group."""
        pending = list(mute_docs)
        applied = 0
        failed: list[ActiveMuteDoc] = []
        # * The caller anchors elapsed time at the decision read, so the
        # * ban replay and activation work between read and mute apply are
        # * counted against each mute's remaining lifetime.
        if started_at is None:
            started_at = monotonic()
        while pending and monotonic() < deadline:
            chunk = pending[:_REPLAY_ROUND]
            # * The server clock was captured with the decision read; advance
            # * it by the monotonic time this replay has already burned so a
            # * mute near the floor is judged at apply time, not read time.
            # * Without the server clock the floor cannot be proven either;
            # * a nearly expired mute would become permanent. Let it expire
            # * on its own instead of imposing a false ban.
            elapsed = monotonic() - started_at
            candidates: list[ActiveMuteDoc] = []
            for doc in chunk:
                until = doc.get("until_date")
                server_now = doc.get("server_now")
                if not isinstance(server_now, datetime) or (
                    isinstance(until, datetime)
                    and not telegram_actions.mute_is_enforceable(
                        until_date=until,
                        server_now=server_now + timedelta(seconds=elapsed),
                    )
                ):
                    continue
                candidates.append(doc)
            allowed = await gather_bounded(
                [
                    _replay_allowed(bot, int(doc.get("user_id", 0)), "mute")
                    for doc in candidates
                ]
            )
            throw_if_cancelled(allowed)
            eligible = [
                doc for doc, ok in zip(candidates, allowed, strict=True) if ok is True
            ]
            results = await fan_out(
                [
                    with_telegram_deadline(
                        telegram_actions.mute_member,
                        bot,
                        chat_id,
                        int(doc.get("user_id", 0)),
                        until_date=doc.get("until_date"),
                    )
                    for doc in eligible
                ]
            )
            # * A circuit skip never reached Telegram. It is queued for repair
            # * below, so it must not inflate the operator's applied count.
            skipped = sum(
                is_circuit_skip(result)
                for result in results
                if isinstance(result, BaseException)
            )
            applied += len(results) - count_transient_errors(results) - skipped
            failed.extend(
                doc
                for doc, result in zip(eligible, results, strict=True)
                if isinstance(result, BaseException)
                and not is_benign_telegram_error(result)
            )
            pending = pending[len(chunk) :]
        return applied, pending + failed

    async def complete_join(
        self,
        chat_id: int,
        chat_title: str,
        owner_id: int,
        owner_fname: str,
        bot: Client,
    ) -> bool:
        """Connect the group and replay active bans and mutes. Returns blind flag."""
        # * Anchor for the mute-lifetime advance: the decision read below
        # * captures the server clock, so elapsed time counts from here.
        read_at = monotonic()
        chat_result, ban_uids, mute_docs, admins_result = await asyncio.gather(
            asyncio.wait_for(bot.get_chat(chat_id), timeout=TELEGRAM_LOOKUP_TIMEOUT),
            db.bans_db.active_ban_user_ids(),
            db.mutes_db.active_mute_docs(),
            asyncio.wait_for(
                _chat_admins(bot, chat_id), timeout=TELEGRAM_LOOKUP_TIMEOUT
            ),
            return_exceptions=True,
        )
        throw_if_cancelled((chat_result, ban_uids, mute_docs, admins_result))
        # ! CRITICAL: never activate a group while the decision store is
        # ! unreadable. An empty list here means "unknown", not "no bans", and
        # ! activating would leave already-present members unrestricted with no
        # ! durable run to repair them. All callers surface this failure.
        if isinstance(ban_uids, BaseException):
            raise RuntimeError(
                f"cannot read federation decisions for chat {chat_id}"
            ) from ban_uids
        if isinstance(mute_docs, BaseException):
            raise RuntimeError(
                f"cannot read federation decisions for chat {chat_id}"
            ) from mute_docs
        # * Chat title and admin harvest are enrichment only: their failures
        # * must stay visible without blocking enforcement replay.
        if isinstance(chat_result, BaseException):
            log.warning(
                "Connect replay chat lookup failed for chat %d: %s",
                chat_id,
                chat_result,
                exc_info=chat_result,
            )
        if isinstance(admins_result, BaseException):
            log.warning(
                "Connect replay admins collection failed for chat %d; "
                "identity harvest skipped: %s",
                chat_id,
                admins_result,
                exc_info=admins_result,
            )
        # * Snapshot taken before activation: anything filed afterwards must be
        # * detected by the post-activation re-read below, because a decision
        # * committed before ``add_group`` did not see this group in its own
        # * fan-out and is absent from this replay.
        snapshot_user_ids = set(ban_uids) | {
            int(doc.get("user_id", 0)) for doc in mute_docs
        }
        protected = await _protected_user_ids(
            list(ban_uids) + [int(doc.get("user_id", 0)) for doc in mute_docs]
        )
        if protected:
            log.warning(
                "Connect replay skips %d protected Owner decision(s) for chat %d",
                len(protected),
                chat_id,
            )
            ban_uids = [uid for uid in ban_uids if uid not in protected]
            mute_docs = [
                doc for doc in mute_docs if int(doc.get("user_id", 0)) not in protected
            ]
        # ! CRITICAL: channels.EditBanned replaces the complete restriction
        # ! object. Replaying a mute for a user who also holds an active ban
        # ! would replace the ban with mute-only rights, so the user would stay
        # ! in the group. The ban is the stronger decision; the mute is not
        # ! replayed while the ban holds it.
        banned_user_ids = set(ban_uids)
        dual_decisions = [
            doc for doc in mute_docs if int(doc.get("user_id", 0)) in banned_user_ids
        ]
        if dual_decisions:
            log.info(
                "Connect replay skips %d mute(s) covered by an active ban for chat %d",
                len(dual_decisions),
                chat_id,
            )
            mute_docs = [
                doc
                for doc in mute_docs
                if int(doc.get("user_id", 0)) not in banned_user_ids
            ]
        add_group_r = await db.groups_db.add_group(chat_id, chat_title, owner_id)
        if isinstance(add_group_r, BaseException):
            raise RuntimeError(f"add_group failed for chat {chat_id}") from add_group_r
        try:
            await db.groups_db.remove_pending(chat_id)
        except Exception:
            log.exception("remove_pending failed for chat %d after connect", chat_id)
        # * Close the activation race: re-read the decision set now that the
        # * group is active and queue the delta as durable work. A read failure
        # * is reported, not hidden: the window stays possible but visible.
        delta_user_ids: list[int] = []
        delta_read_failed = False
        delta_results = await asyncio.gather(
            db.bans_db.active_ban_user_ids(),
            db.mutes_db.active_mute_docs(),
            return_exceptions=True,
        )
        if any(isinstance(result, asyncio.CancelledError) for result in delta_results):
            raise asyncio.CancelledError
        ban_r, mute_r = delta_results
        if isinstance(ban_r, BaseException) or isinstance(mute_r, BaseException):
            delta_read_failed = True
            failure = ban_r if isinstance(ban_r, BaseException) else mute_r
            log.error(
                "Connect replay delta read failed for chat %d; a decision "
                "filed during activation may be missing: %s",
                chat_id,
                failure,
                exc_info=failure,
            )
        else:
            post_ids = set(ban_r) | {int(doc.get("user_id", 0)) for doc in mute_r}
            delta_user_ids = sorted(post_ids - snapshot_user_ids)
        chat_username: str | None = (
            getattr(chat_result, "username", None)
            if not isinstance(chat_result, BaseException)
            else None
        )
        admins_list = (
            list(admins_result) if not isinstance(admins_result, BaseException) else []
        )
        # * A failed delta read leaves the activation window unverified, so
        # * the owner must see the blind warning, not a clean success.
        replay_blind = delta_read_failed
        queued = 0
        # * One token per connect invocation: every retry of its queue write
        # * reuses the same idempotency key, while a later reconnect gets a new
        # * repair run instead of colliding with an already terminal one.
        replay_token = f"{utc_now().strftime('%Y%m%dT%H%M%S%f')}-{secrets.token_hex(4)}"
        deadline = monotonic() + _REPLAY_BUDGET_S
        pending_ban_uids: list[int] = []
        pending_mute_docs: list[ActiveMuteDoc] = []
        if len(ban_uids) > _REPLAY_CAP:
            log.warning(
                "Connect replay truncated to %d/%d bans for chat %d",
                _REPLAY_CAP,
                len(ban_uids),
                chat_id,
            )
            pending_ban_uids = ban_uids[_REPLAY_CAP:]
            ban_uids = ban_uids[:_REPLAY_CAP]
            replay_blind = True
        if len(mute_docs) > _REPLAY_CAP:
            log.warning(
                "Connect replay truncated to %d/%d mutes for chat %d",
                _REPLAY_CAP,
                len(mute_docs),
                chat_id,
            )
            pending_mute_docs = mute_docs[_REPLAY_CAP:]
            mute_docs = mute_docs[:_REPLAY_CAP]
            replay_blind = True
        if not isinstance(admins_result, BaseException) and admins_result:
            if harvest_tasks.pending >= _HARVEST_MAX_CONCURRENT:
                log.warning(
                    "Admin harvest skipped for chat %d: %d already in flight.",
                    chat_id,
                    harvest_tasks.pending,
                )
            else:
                harvest_tasks.spawn(harvest_admin_identities(chat_id, admins_list))
        applied_bans, unapplied_bans = await self._replay_bans(
            bot, chat_id, ban_uids, deadline
        )
        applied_mutes, unapplied_mutes = await self._replay_mutes(
            bot, chat_id, mute_docs, deadline, started_at=read_at
        )
        pending_ban_uids.extend(unapplied_bans)
        pending_mute_docs.extend(unapplied_mutes)
        pending_user_ids = list(
            dict.fromkeys(
                pending_ban_uids
                + [int(doc.get("user_id", 0)) for doc in pending_mute_docs]
                + delta_user_ids
            )
        )
        if pending_user_ids:
            queued = 0
            # * One durable run per decision, so a large federation history
            # * cannot put thousands of statements in one interactive
            # * transaction. Chunks are idempotent under the same replay token.
            for start in range(0, len(pending_user_ids), _REPLAY_QUEUE_CHUNK):
                chunk = pending_user_ids[start : start + _REPLAY_QUEUE_CHUNK]
                for attempt in range(_REPLAY_QUEUE_ATTEMPTS):
                    try:
                        # * System replay records no requester: the connecting
                        # * owner is not the decision filer, and the delivery
                        # * rank gate would permanently cancel staff targets
                        # * for a chat owner holding no federation role. The
                        # * idempotency key carries chat and invocation token.
                        queued += await db.moderation_delivery.queue_connect_replay(
                            chat_id,
                            chunk,
                            None,
                            replay_token=replay_token,
                        )
                        break
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        if attempt == _REPLAY_QUEUE_ATTEMPTS - 1:
                            # ! CRITICAL: the group is already active, so a lost
                            # queue write leaves active decisions unenforced with
                            # no durable record. Surface the failure and undo the
                            # activation so a retry replays from the start.
                            log.exception(
                                "Connect replay queue failed for chat %d after %d "
                                "attempt(s); chunk %d-%d of %d pending user(s): %s",
                                chat_id,
                                attempt + 1,
                                start,
                                start + len(chunk),
                                len(pending_user_ids),
                                chunk,
                            )
                            try:
                                await db.groups_db.deactivate_group(chat_id)
                            except asyncio.CancelledError:
                                raise
                            except Exception:
                                log.exception(
                                    "Rollback of failed connection for chat %d failed",
                                    chat_id,
                                )
                            raise RuntimeError(
                                f"connect replay queue failed for chat {chat_id} "
                                f"with {len(pending_user_ids)} pending user(s)"
                            ) from exc
                        await asyncio.sleep(_REPLAY_QUEUE_BACKOFF * (attempt + 1))
            if queued:
                log.warning(
                    "Connect replay for chat %d left %d decision(s); "
                    "queued %d enforcement run(s) to finish them.",
                    chat_id,
                    len(pending_user_ids),
                    queued,
                )
            replay_blind = True
        if pending_ban_uids or pending_mute_docs:
            log.warning(
                "Connect replay for chat %d left %d ban(s) and %d mute(s) unapplied.",
                chat_id,
                len(pending_ban_uids),
                len(pending_mute_docs),
            )
            replay_blind = True
        try:
            await send_log(
                bot,
                group_connected_log(
                    chat_id, chat_title, owner_id, owner_fname, chat_username
                ),
            )
        except Exception:
            log.exception("Group connect log failed")
        log.info(
            "Group %d ('%s') connected. %d bans and %d mutes applied.",
            chat_id,
            chat_title,
            applied_bans,
            applied_mutes,
        )
        if replay_blind:
            # * The remainder is durable work, and the group owner already sees
            # * connected_blind_message. An ERROR here produced a report with
            # * no exception ("Unknown / needs a code fix") for an expected
            # * operational state; keep that level for a failed queue write.
            log.warning(
                "Group %d connected with an incomplete enforcement replay: "
                "%d ban(s) and %d mute(s) left, %d repair run(s) queued.",
                chat_id,
                len(pending_ban_uids),
                len(pending_mute_docs),
                queued,
            )
        return replay_blind

# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Centralised demotion logic: manual via /tcdemote and demote before ban/kick."""

from __future__ import annotations

import asyncio
from enum import Enum

from pyrogram import Client

from tcbot import cfg
from tcbot import database as db
from tcbot.modules.helper.extraction import sync_user_identity
from tcbot.modules.helper.guards import outranks
from tcbot.modules.helper.locale import locale_for_user
from tcbot.modules.helper.logs.roles import demoted
from tcbot.modules.helper.rich.edit_msg import send_log
from tcbot.modules.helper.rich.send_msg import send_text
from tcbot.modules.helper.rich.style import bold
from tcbot.utils.dispatch import is_benign_telegram_error, throw_if_cancelled
from tcbot.utils.errors.exceptions import is_forbidden
from tcbot.utils.i18n import Safe, t
from tcbot.utils.logger import get_logger
from tcbot.utils.transport import TELEGRAM_LOOKUP_TIMEOUT

log = get_logger(__name__)


class UnbanGate(Enum):
    """Outcome of the demote-before-unban gate.

    ``PROCEED`` lets the unban run. The blocking states keep a staff holder
    from keeping rank after the ban lifts.
    """

    PROCEED = "proceed"
    DEMOTE_FAILED = "demote_failed"
    ROLE_SURVIVED = "role_survived"

    @property
    def may_proceed(self) -> bool:
        """True when the caller may continue with the unban."""
        return self is UnbanGate.PROCEED


# ────────────────────────── Demote class ────────────────────────── #


class Demote:
    """All federation-demotion logic.

    * ``execute(trigger=None)`` runs the manual /tcdemote path.
    * ``execute(trigger="ban")`` / ``"kick"`` / ``"mute"`` runs the
      demote-before-enforcement path used by the ban, kick, and mute flows
      before the actual action.
    * ``execute(trigger="warn")`` runs the warn-threshold exemption, which
      demotes a staff holder instead of banning them.
    * ``execute(trigger="unban")`` / ``"appeal"`` runs the fail-closed
      pre-unban gate and names the decision that lifted the ban.

    The two enforcement gates around it differ on purpose:
    :func:`demote_before_enforcement` proceeds after a failure, and
    :func:`demote_before_unban` blocks.
    """

    @staticmethod
    async def remove_role(target_id: int, *, expected_role: str | None = None) -> bool:
        """Revoke the active role assignment of the target.

        ``expected_role`` binds the write to the role that was authorized, so
        a promotion landing between the rank check and this write cannot be
        undone by an executor who was only allowed to remove a lower tier.
        True when an assignment was revoked.
        """
        return await db.users_roles.remove_role(target_id, expected_role=expected_role)

    @classmethod
    async def execute(
        cls,
        bot: Client,
        target_id: int,
        target_fname: str,
        target_role: str,
        executor_id: int,
        executor_fname: str,
        *,
        trigger: str | None = None,
    ) -> bool:
        """Remove the role, post a federation log, and DM the target.

        Returns True when a role row was actually removed. A role that was
        already gone returns False without raising: the caller decides
        whether that is a no-op (the manual demote reports it) or a
        split-brain it must re-check (the unban gate does).

        ``trigger`` selects the DM wording only. The enforcement path is
        best effort by design: the moderation record already exists when
        it runs, so a failure must never block the action. The unban path
        enforces the fail-closed rule itself in :func:`demote_before_unban`.
        """
        removed = await cls.remove_role(target_id, expected_role=target_role)
        if not removed:
            # * No row in the expected collection: normally already-gone
            # * (safe to proceed), but loud so a stale-cache wrong-collection
            # * case leaves a trace instead of silent role retention.
            log.warning(
                "Demote found no %s row for target=%d; proceeding",
                target_role,
                target_id,
            )
            return False

        log_text = demoted(
            target_id,
            target_fname,
            target_role,
            executor_id,
            executor_fname,
        )

        role_label = db.users_roles.role_label(target_role)
        target_locale = await locale_for_user(target_id)
        if trigger is None:
            user_msg = t(
                "demote.dm.manual",
                target_locale,
                role=Safe(bold(role_label)),
                community=cfg.community_name,
                name=executor_fname,
            )
        elif trigger == "warn":
            # * The warn threshold demotes a staff holder instead of
            # * banning them, so the wording must not claim a ban that
            # * never happened.
            user_msg = t(
                "demote.dm.warn",
                target_locale,
                role=Safe(bold(role_label)),
                community=cfg.community_name,
            )
        elif trigger == "unban":
            user_msg = t(
                "demote.dm.unban",
                target_locale,
                role=Safe(bold(role_label)),
                community=cfg.community_name,
                name=executor_fname,
            )
        elif trigger == "appeal":
            user_msg = t(
                "demote.dm.appeal",
                target_locale,
                role=Safe(bold(role_label)),
                community=cfg.community_name,
                name=executor_fname,
            )
        else:
            verb_key = trigger if trigger in {"ban", "kick", "mute"} else "kick"
            verb = t(f"demote.dm.verb.{verb_key}", target_locale, plain=True)
            user_msg = t(
                "demote.dm.auto",
                target_locale,
                role=Safe(bold(role_label)),
                community=cfg.community_name,
                verb=verb,
            )

        log_result, dm_result = await asyncio.gather(
            send_log(
                bot,
                log_text,
            ),
            send_text(bot, target_id, user_msg),
            return_exceptions=True,
        )
        throw_if_cancelled((log_result, dm_result))
        if isinstance(log_result, BaseException):
            # * Error-level so a silent audit gap ships to LOG_ERRORS; the
            # * role itself was already removed, so this never blocks the caller.
            log.error(
                "Demote log send failed for target=%d: %s",
                target_id,
                log_result,
                exc_info=log_result,
            )
        if isinstance(dm_result, BaseException):
            if is_forbidden(dm_result) or is_benign_telegram_error(dm_result):
                # * Expected when the target never started the bot, blocked
                # * it, or deleted the account ("Chat not found"): info-level
                # * only, mirroring the ban executor PM handling. Error-level here
                # * would ship a no-action-needed report to LOG_ERRORS.
                log.info(
                    "Cannot DM demoted user %d "
                    "(never started the bot or blocked it): %s",
                    target_id,
                    dm_result,
                )
            else:
                log.warning(
                    "Demote DM send failed for target=%d: %s", target_id, dm_result
                )
        return True


# ───────────────────────── Shared demote gates ──────────────────────── #


async def _demote_display_name(bot: Client, target_id: int, carried: str) -> str:
    """Return the target's real display name for the demote log.

    Deferred paths (the enforcement worker and connect replay) carry only the
    numeric ID, and a role holder is always known to Telegram, so one bounded
    live resolution here keeps the permanent demotion log from naming the
    account by its number. A failure keeps the carried value and never blocks
    the demote.
    """
    if not db.users_cache.is_placeholder_name(carried):
        return carried
    try:
        async with asyncio.timeout(TELEGRAM_LOOKUP_TIMEOUT):
            fname, _username, _last_name = await sync_user_identity(bot, target_id)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.debug("Demote display-name lookup failed for %d: %s", target_id, exc)
        return carried
    if not fname or db.users_cache.is_placeholder_name(fname):
        return carried
    return fname


async def demote_before_enforcement(
    bot: Client,
    target_id: int,
    target_fname: str,
    *,
    trigger: str,
    executor_id: int = 0,
    executor_fname: str = "",
) -> str | None:
    """Best-effort demote of a role-holding target before enforcement.

    Returns the demoted role, or None when the target held no role or the
    demote failed. Never raises: the moderation record already exists and
    enforcement is the side effect, so a lookup or demote failure is logged
    loudly and the target is treated as non-staff.

    Single owner for the ban, kick, mute, and join-enforcement pre-fanout
    demote, so the rule cannot drift between the four copies that used to
    carry it. ``executor_id`` stays 0 for join enforcement, where no
    moderator triggered the action.
    """
    # * A moderator can be demoted or promoted in the window between the
    # * caller's fresh rank check and this read. The helper may only remove a
    # * role the acting executor still outranks; otherwise it leaves the role
    # * untouched and the caller's post-demote gate refuses the enforcement.
    # * System paths (join enforcement, the delivery worker, connect replay)
    # * pass executor_id=0 and keep the Owner-only protection. When an
    # * executor is present, its read is independent of the target read, so
    # * both settle together instead of costing two serial round trips.
    executor_role: str | None = None
    if executor_id > 0:
        target_r, executor_r = await asyncio.gather(
            db.users_roles.get_effective_role(target_id, fresh=True),
            db.users_roles.get_effective_role(executor_id, fresh=True),
            return_exceptions=True,
        )
        throw_if_cancelled((target_r, executor_r))
        if isinstance(target_r, BaseException):
            log.error(
                "Pre-%s role lookup failed for target %d; proceeding anyway",
                trigger,
                target_id,
                exc_info=target_r,
            )
            return None
        target_role = target_r
        if isinstance(executor_r, BaseException):
            log.error(
                "Pre-%s executor role lookup failed for %d; refusing the demote",
                trigger,
                executor_id,
                exc_info=executor_r,
            )
            # * Returning the target role below still needs the no-role and
            # * owner short-circuits first, so keep the failure for there.
            executor_role = None
            executor_lookup_failed = True
        else:
            executor_role = executor_r
            executor_lookup_failed = False
    else:
        executor_lookup_failed = False
        try:
            target_role = await db.users_roles.get_effective_role(target_id, fresh=True)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception(
                "Pre-%s role lookup failed for target %d; proceeding anyway",
                trigger,
                target_id,
            )
            return None
    if not target_role:
        return None
    if target_role == "owner":
        # * The owner row is not removable by a demote. Return the protected
        # * role so the caller can refuse the enforcement instead of logging
        # * a demotion that never happened.
        log.warning(
            "Pre-%s found the target %d is the Owner; the role is protected",
            trigger,
            target_id,
        )
        return target_role
    if executor_id > 0:
        if executor_lookup_failed:
            return target_role
        if not outranks(executor_role, target_role):
            log.warning(
                "Pre-%s refused: executor=%d no longer outranks target=%d role=%s",
                trigger,
                executor_id,
                target_id,
                target_role,
            )
            return target_role
    try:
        removed = await Demote.execute(
            bot,
            target_id,
            await _demote_display_name(bot, target_id, target_fname),
            target_role,
            executor_id,
            executor_fname,
            trigger=trigger,
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception(
            "Demote before %s fan-out failed for target %d (role=%s); proceeding anyway",
            trigger,
            target_id,
            target_role,
        )
        return None
    if not removed:
        # * The role changed during the proof window, so the conditional
        # * demote cleared no row. Re-read the live role and return it: a
        # * target that became Owner must still be refused, and a different
        # * staff role must not be logged as removed.
        try:
            live_role = await db.users_roles.get_effective_role(target_id, fresh=True)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception(
                "Live role re-read failed after no-op demote for target=%d", target_id
            )
            return target_role
        if live_role == "owner":
            log.warning(
                "Pre-%s found the target %d is the Owner; the role is protected",
                trigger,
                target_id,
            )
            return "owner"
        if live_role in db.users_roles.STAFF_ROLES:
            # * A promotion landed between the conditional revoke and this
            # * re-read. Retry once against the live role; a single no-op
            # * must not leave a known staff holder with rank after a ban.
            # * The retry removes a higher role than the one authorized, so
            # * the executor must still outrank the live role; otherwise the
            # * role stays and the caller's post-demote gate refuses.
            if executor_id > 0:
                try:
                    executor_live = await db.users_roles.get_effective_role(
                        executor_id, fresh=True
                    )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception(
                        "Pre-%s executor re-read failed for %d; refusing the retry demote",
                        trigger,
                        executor_id,
                    )
                    return live_role
                if not outranks(executor_live, live_role):
                    log.warning(
                        "Pre-%s refused retry: executor=%d no longer outranks target=%d role=%s",
                        trigger,
                        executor_id,
                        target_id,
                        live_role,
                    )
                    return live_role
            try:
                removed_again = await Demote.execute(
                    bot,
                    target_id,
                    await _demote_display_name(bot, target_id, target_fname),
                    live_role,
                    executor_id,
                    executor_fname,
                    trigger=trigger,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception(
                    "Retry demote before %s failed for target=%d role=%s",
                    trigger,
                    target_id,
                    live_role,
                )
            else:
                if removed_again:
                    log.info(
                        "Demoted target %d (role=%s) on retry before %s",
                        target_id,
                        live_role,
                        trigger,
                    )
                    return live_role
            log.error(
                "Role %s survived the demote retry for target=%d before %s",
                live_role,
                target_id,
                trigger,
            )
        log.warning(
            "Demote before %s was a no-op for target %d (role now %s); proceeding",
            trigger,
            target_id,
            live_role,
        )
        return live_role
    log.info(
        "Demoted target %d (role=%s) before %s fan-out; "
        "proof-collection TOCTOU window closed",
        target_id,
        target_role,
        trigger,
    )
    return target_role


async def demote_before_unban(
    bot: Client,
    target_id: int,
    target_fname: str,
    target_role: str,
    executor_id: int,
    executor_fname: str,
    *,
    trigger: str = "unban",
) -> UnbanGate:
    """Remove a federation role before an unban; fail closed on failure.

    Returns :attr:`UnbanGate.PROCEED` when the caller may unban. Unlike
    :func:`demote_before_enforcement` this gate fails closed: a demote that
    raises, or a demote that cleared no row while the role still resolves,
    blocks the unban so a staff holder never keeps rank after the ban
    lifts. Single owner for the /tcunban and appeal-approve paths;
    ``trigger`` selects the DM wording ("unban" or "appeal").
    """
    try:
        removed = await Demote.execute(
            bot,
            target_id,
            await _demote_display_name(bot, target_id, target_fname),
            target_role,
            executor_id,
            executor_fname,
            trigger=trigger,
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception(
            "Demote before unban failed for target=%d role=%s",
            target_id,
            target_role,
        )
        return UnbanGate.DEMOTE_FAILED
    if removed:
        return UnbanGate.PROCEED
    # * No row was cleared: normally the role is already gone, so the unban
    # * may proceed. A split-brain where the role still resolves must not.
    try:
        live_role = await db.users_roles.get_effective_role(target_id, fresh=True)
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception(
            "Live role re-read failed after no-op demote for target=%d", target_id
        )
        live_role = target_role
    if live_role in db.users_roles.STAFF_ROLES or live_role == "owner":
        log.warning(
            "Unban blocked: demote was a no-op but target=%d still holds role=%s",
            target_id,
            live_role,
        )
        return UnbanGate.ROLE_SURVIVED
    return UnbanGate.PROCEED

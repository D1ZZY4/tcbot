# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Authorization gates: may the executor act, and on whom."""

from __future__ import annotations

import asyncio
from enum import Enum
from typing import TYPE_CHECKING

from pyrogram import Client
from pyrogram.types import CallbackQuery, Message, User

from tcbot import cfg
from tcbot import database as db
from tcbot.modules.helper import identity
from tcbot.modules.helper.context import Ctx
from tcbot.modules.helper.locale import effective_locale, locale_for_update
from tcbot.modules.helper.menus import replies
from tcbot.modules.helper.rich.edit_msg import answer_ack, answer_alert, cb_error_edit
from tcbot.modules.helper.rich.reply_msg import reply_rich
from tcbot.utils.dispatch import throw_if_cancelled
from tcbot.utils.i18n import t
from tcbot.utils.logger import get_logger
from tcbot.utils.text import esc

if TYPE_CHECKING:
    from typing import Any

    from tcbot.database.documents import BanDoc
    from tcbot.database.users_roles import RoleName

log = get_logger(__name__)

# * Rank of an unknown tier name. The tier argument is a Literal, so a typo
# * is a type error the checker reports; at runtime an unknown name must
# * still fail closed, and the highest rank only ever refuses an action.
_UNKNOWN_TIER_RANK: int = 99

# * Distinguishes "no target role was supplied" from a supplied ``None``
# * (a fresh read that found no role), so hint parameters can reuse a
# * caller's same-invocation read without a second fresh query.
_ROLE_NOT_SUPPLIED: Any = object()


def required_rank(min_role: RoleName) -> int:
    """Return the rank of the tier an executor must hold.

    An unknown tier name resolves to the highest rank, so a mistake can
    only refuse an action, never grant one.
    """
    return db.users_roles.ROLE_RANK.get(min_role, _UNKNOWN_TIER_RANK)


def outranks(executor_role: str | None, target_role: str | None) -> bool:
    """Return True when the executor outranks the target.

    Single owner of the outrank comparison. Equal rank is refused, so a
    peer can never act on a peer. A target without a federation role
    passes: there is no rank to outrank.
    """
    if not target_role:
        return True
    return db.users_roles.role_rank(executor_role) > db.users_roles.role_rank(
        target_role
    )


class EnforcementVerdict(Enum):
    """Outcome of the enforcement-time executor-versus-target check."""

    ALLOWED = "allowed"
    OUTRANKED = "outranked"
    RANK_INSUFFICIENT = "rank_insufficient"
    BANNED_EXECUTOR = "banned_executor"
    LOOKUP_FAILED = "lookup_failed"


class StaffAccess(Enum):
    """Outcome of a staff-tier access check."""

    ALLOWED = "allowed"
    DENIED = "denied"
    LOOKUP_FAILED = "lookup_failed"


async def staff_access(user_id: int | None, *, min_role: RoleName) -> StaffAccess:
    """Check whether *user_id* may act at the *min_role* tier.

    The owner id always passes: the owner row and the owner role can
    diverge briefly around a transfer, and the operator must keep
    access. A lookup failure fails closed and is reported apart from a
    refusal, so the caller can ask for a retry instead of denying the
    action. Cancellation always propagates.
    """
    if user_id is None:
        return StaffAccess.DENIED
    try:
        owner_r, role_r, ban_r = await asyncio.gather(
            db.users_roles.is_owner(user_id, fresh=True),
            db.users_roles.get_effective_role(user_id, fresh=True),
            db.bans_db.get_active_ban(user_id),
            return_exceptions=True,
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.warning("staff access check failed for %d: %s", user_id, exc)
        return StaffAccess.LOOKUP_FAILED
    throw_if_cancelled((owner_r, role_r, ban_r))
    owner_failed = isinstance(owner_r, BaseException)
    role_failed = isinstance(role_r, BaseException)
    ban_failed = isinstance(ban_r, BaseException)
    if owner_failed and role_failed and ban_failed:
        log.warning(
            "staff access check failed for %d: owner=%s role=%s ban=%s",
            user_id,
            owner_r,
            role_r,
            ban_r,
        )
        return StaffAccess.LOOKUP_FAILED
    # * The owner id is enough on its own. A failed role read must not lock
    # * the operator out; the owner row and the owner role can diverge around
    # * a transfer anyway. The Owner also cannot be the subject of an
    # * active federation ban through any protected path, so the ban read
    # * only gates role holders below the Owner.
    if owner_r is True:
        return StaffAccess.ALLOWED
    if role_failed:
        log.warning("staff access role lookup failed for %d: %s", user_id, role_r)
        return StaffAccess.LOOKUP_FAILED
    # * A role holder under an active federation ban keeps the role row
    # * (demote-before-enforcement is best-effort), so rank alone must not
    # * grant staff surfaces. Fail closed on an unreadable ban read.
    if ban_failed:
        log.warning("staff access ban lookup failed for %d: %s", user_id, ban_r)
        return StaffAccess.LOOKUP_FAILED
    if ban_r is not None:
        log.warning("staff access refused for banned role holder %d", user_id)
        return StaffAccess.DENIED
    if required_rank(min_role) > db.users_roles.role_rank(role_r):
        # * An unreadable owner row is not a rank denial: the role read may be
        # * correct while the owner store is down, so ask for a retry instead
        # * of telling a legitimate operator they lack access.
        if owner_failed:
            log.warning("staff access owner lookup failed for %d: %s", user_id, owner_r)
            return StaffAccess.LOOKUP_FAILED
        return StaffAccess.DENIED
    return StaffAccess.ALLOWED


async def enforcement_verdict(
    executor_id: int,
    target_id: int,
    *,
    min_role: RoleName = "moderator",
    supplied_target_role: str | Any | None = _ROLE_NOT_SUPPLIED,
) -> tuple[EnforcementVerdict, str | None]:
    """Re-check the executor against the target at enforcement time.

    The entry command compares the two roles, but an enforcement can land
    a minute later, after the proof window. A target promoted in that
    window would otherwise be actioned by a moderator who no longer
    outranks them, and the rule that refused the action at entry would be
    silently bypassed. The enforcement path therefore re-reads both roles
    fresh and applies the same rule as :func:`resolve_and_check`.

    The check fails closed: a role lookup that fails refuses the
    enforcement, exactly like the entry check does. Cancellation is not a
    lookup failure and propagates, so a shutdown never reads as a refusal.

    ``min_role`` is the lowest rank the executor must still hold. The
    tier and the outrank rule are checked here rather than in the caller,
    so a flow that forgets its own tier check cannot enforce with a
    demoted moderator.

    Returns the verdict and, when the target outranks the executor, the
    target's role label for the refusal message.

    ``supplied_target_role`` reuses a fresh target-role read the caller
    already paid for in this invocation (no intervening send); ``None``
    is a supplied "no role" result, distinct from not supplying one.
    """
    try:
        if supplied_target_role is _ROLE_NOT_SUPPLIED:
            executor_role, target_role, executor_ban = await asyncio.gather(
                db.users_roles.get_effective_role(executor_id, fresh=True),
                db.users_roles.get_effective_role(target_id, fresh=True),
                db.bans_db.get_active_ban(executor_id),
                return_exceptions=True,
            )
        else:
            target_role = supplied_target_role
            executor_role, executor_ban = await asyncio.gather(
                db.users_roles.get_effective_role(executor_id, fresh=True),
                db.bans_db.get_active_ban(executor_id),
                return_exceptions=True,
            )
    except asyncio.CancelledError:
        raise
    # * A cancelled read is a shutdown, not a verdict: the cancellation is
    # * re-raised so the executor stops instead of reporting a refusal.
    throw_if_cancelled((executor_role, target_role, executor_ban))
    if (
        isinstance(executor_role, BaseException)
        or isinstance(target_role, BaseException)
        or isinstance(executor_ban, BaseException)
    ):
        log.warning(
            "enforcement verdict: role or ban lookup failed (executor=%d target=%d)",
            executor_id,
            target_id,
        )
        return EnforcementVerdict.LOOKUP_FAILED, None
    # * A banned executor keeps any role the best-effort demote failed to
    # * strip, and needs no landed group ban to moderate from DM. Refuse
    # * before the rank rule so the refusal names the actual cause.
    if executor_ban is not None:
        return EnforcementVerdict.BANNED_EXECUTOR, None
    if required_rank(min_role) > db.users_roles.role_rank(executor_role):
        return EnforcementVerdict.RANK_INSUFFICIENT, None
    if not outranks(executor_role, target_role):
        return EnforcementVerdict.OUTRANKED, db.users_roles.role_label(target_role)
    return EnforcementVerdict.ALLOWED, None


def enforcement_refusal_text(
    verdict: EnforcementVerdict, target_label: str | None, locale: str | None
) -> str:
    """Render the refusal line for a refused enforcement verdict.

    Single owner for the verdict-to-prose mapping so the ban, kick, mute,
    and warn executors cannot drift apart on which verdict produces which
    notice.
    """
    if verdict is EnforcementVerdict.OUTRANKED:
        # * Plain mode leaves placeholders unescaped, yet the notice still
        # * enters rich HTML. A legacy stored role can contain markup.
        return replies.refuse_outranked(esc(target_label or ""), locale, plain=True)
    if verdict is EnforcementVerdict.RANK_INSUFFICIENT:
        return replies.refuse_rank_insufficient(locale, plain=True)
    if verdict is EnforcementVerdict.BANNED_EXECUTOR:
        return replies.refuse_banned_executor(locale, plain=True)
    return replies.refuse_role_lookup(locale, plain=True)


async def enforcement_refusal(
    executor_id: int,
    target_id: int,
    *,
    min_role: RoleName,
    action: str,
    locale: str | None,
    supplied_target_role: str | Any | None = _ROLE_NOT_SUPPLIED,
) -> str | None:
    """Return the refusal notice when the executor may not act, else None.

    Single owner for the enforcement-time gate: the verdict, the refusal
    log line, and the notice text. Every executor calls this instead of
    re-implementing the check, so the four moderation paths cannot drift
    apart on the rule or on the wording. The caller owns only the
    transport that delivers the notice.
    """
    verdict, target_label = await enforcement_verdict(
        executor_id,
        target_id,
        min_role=min_role,
        supplied_target_role=supplied_target_role,
    )
    if verdict is EnforcementVerdict.ALLOWED:
        return None
    log.warning(
        "%s refused for target=%d: executor=%d (%s)",
        action,
        target_id,
        executor_id,
        verdict.value,
    )
    return enforcement_refusal_text(verdict, target_label, locale)


async def resolve_and_check(
    msg: Message,
    executor_id: int,
    target_id: int,
    *,
    min_role: RoleName,
    executor_role: str | None = None,
    supplied_target_role: str | Any | None = _ROLE_NOT_SUPPLIED,
) -> tuple[str | None, str | None]:
    """Validate executor permission and target eligibility for moderation actions.

    Replies on the message itself when the executor lacks rank or the target
    outranks the executor, then returns ``(None, None)``.

    Current roles are read fresh. A demotion or a transfer in another process
    must never be hidden behind the cache TTL, and the check must not
    depend on a decorator having run first. ``executor_role`` supplies a role
    the caller already read fresh (see ``classify_and_check``); ``None``
    reads the executor role here as before. ``supplied_target_role``
    likewise reuses a fresh target read from the same invocation (``None``
    there is a supplied no-role result); the default sentinel reads the
    target role here.

    On success, returns ``(executor_role, target_role)``.

    The executor's own active ban is checked here as well, so the helper
    is safe to rely on without a tier decorator having run first: a
    banned holder whose role row survived a failed demote keeps no
    moderation authority through this gate either. A failed ban read
    fails closed with the same retry notice as a failed role read.
    """
    # * Moderation replies render in the group locale like every other
    # * command reply; resolution never raises (falls back to default).
    # * The locale read is independent of the role reads and joins their
    # * gather instead of costing a serial round trip first.
    chat = msg.chat
    executor_ban_r: BanDoc | BaseException | None
    if executor_role is None and supplied_target_role is _ROLE_NOT_SUPPLIED:
        locale_r, executor_role_r, target_role_r, executor_ban_r = await asyncio.gather(
            effective_locale(
                getattr(chat, "type", None), executor_id, getattr(chat, "id", 0)
            ),
            db.users_roles.get_effective_role(executor_id, fresh=True),
            db.users_roles.get_effective_role(target_id, fresh=True),
            db.bans_db.get_active_ban(executor_id),
            return_exceptions=True,
        )
        throw_if_cancelled((locale_r, executor_role_r, target_role_r, executor_ban_r))
        if isinstance(locale_r, BaseException):
            raise locale_r
        locale = locale_r
        if isinstance(executor_role_r, BaseException):
            log.warning(
                "resolve_and_check executor role lookup failed for %d: %s",
                executor_id,
                executor_role_r,
            )
        if isinstance(target_role_r, BaseException):
            log.warning(
                "resolve_and_check target role lookup failed for %d: %s",
                target_id,
                target_role_r,
            )
        if isinstance(executor_ban_r, BaseException):
            log.warning(
                "resolve_and_check executor ban lookup failed for %d: %s",
                executor_id,
                executor_ban_r,
            )
        if (
            isinstance(executor_role_r, BaseException)
            or isinstance(target_role_r, BaseException)
            or isinstance(executor_ban_r, BaseException)
        ):
            await reply_rich(
                msg,
                replies.refuse_role_lookup(locale, plain=True),
                log_label="resolve_and_check role-lookup",
            )
            return None, None
        executor_role = executor_role_r
        target_role = target_role_r
    elif executor_role is None:
        locale_r, executor_role_r, executor_ban_r = await asyncio.gather(
            effective_locale(
                getattr(chat, "type", None), executor_id, getattr(chat, "id", 0)
            ),
            db.users_roles.get_effective_role(executor_id, fresh=True),
            db.bans_db.get_active_ban(executor_id),
            return_exceptions=True,
        )
        throw_if_cancelled((locale_r, executor_role_r, executor_ban_r))
        if isinstance(locale_r, BaseException):
            raise locale_r
        locale = locale_r
        if isinstance(executor_role_r, BaseException):
            log.warning(
                "resolve_and_check executor role lookup failed for %d: %s",
                executor_id,
                executor_role_r,
            )
        if isinstance(executor_ban_r, BaseException):
            log.warning(
                "resolve_and_check executor ban lookup failed for %d: %s",
                executor_id,
                executor_ban_r,
            )
        if isinstance(executor_role_r, BaseException) or isinstance(
            executor_ban_r, BaseException
        ):
            await reply_rich(
                msg,
                replies.refuse_role_lookup(locale, plain=True),
                log_label="resolve_and_check role-lookup",
            )
            return None, None
        executor_role = executor_role_r
        target_role = supplied_target_role
    elif supplied_target_role is _ROLE_NOT_SUPPLIED:
        locale_r, target_role_r, executor_ban_r = await asyncio.gather(
            effective_locale(
                getattr(chat, "type", None), executor_id, getattr(chat, "id", 0)
            ),
            db.users_roles.get_effective_role(target_id, fresh=True),
            db.bans_db.get_active_ban(executor_id),
            return_exceptions=True,
        )
        throw_if_cancelled((locale_r, target_role_r, executor_ban_r))
        if isinstance(locale_r, BaseException):
            raise locale_r
        locale = locale_r
        if isinstance(target_role_r, BaseException) or isinstance(
            executor_ban_r, BaseException
        ):
            log.warning(
                "resolve_and_check target role lookup failed for %d: %s",
                target_id,
                target_role_r,
            )
            await reply_rich(
                msg,
                replies.refuse_role_lookup(locale, plain=True),
                log_label="resolve_and_check role-lookup",
            )
            return None, None
        target_role = target_role_r
    else:
        locale_r, executor_ban_r = await asyncio.gather(
            effective_locale(
                getattr(chat, "type", None), executor_id, getattr(chat, "id", 0)
            ),
            db.bans_db.get_active_ban(executor_id),
            return_exceptions=True,
        )
        throw_if_cancelled((locale_r, executor_ban_r))
        if isinstance(locale_r, BaseException):
            raise locale_r
        locale = locale_r
        if isinstance(executor_ban_r, BaseException):
            log.warning(
                "resolve_and_check executor ban lookup failed for %d: %s",
                executor_id,
                executor_ban_r,
            )
            await reply_rich(
                msg,
                replies.refuse_role_lookup(locale, plain=True),
                log_label="resolve_and_check role-lookup",
            )
            return None, None
        target_role = supplied_target_role
    if executor_ban_r is not None:
        await reply_rich(
            msg,
            replies.refuse_banned_executor(locale, plain=True),
            log_label="resolve_and_check banned-executor",
        )
        return None, None
    if required_rank(min_role) > db.users_roles.role_rank(executor_role):
        await reply_rich(
            msg,
            replies.refuse_rank_insufficient(locale, plain=True),
            log_label="resolve_and_check rank-insufficient",
        )
        return None, None

    if not outranks(executor_role, target_role):
        label = esc(db.users_roles.role_label(target_role))
        await reply_rich(
            msg,
            replies.refuse_outranked(label, locale, plain=True),
            log_label="resolve_and_check outrank",
        )
        return None, None

    return executor_role, target_role


async def classify_and_check(
    bot: Client,
    admin_id: int,
    target_id: int,
    target_name: str | None,
    msg: Message,
    *,
    action: str,
    min_role: RoleName,
    target_is_bot: bool | None = None,
) -> tuple[identity.Identity, str | None] | None:
    """Classify the target and validate executor rank, fail closed.

    Returns ``(ident, target_role)`` on success, or ``None`` after replying on
    the message when a lookup failed or the executor is not allowed to act.
    Cancellation always propagates. The executor role is read once and
    shared with the resolve step, so one command costs one executor read.
    """
    ident, executor_role_r = await asyncio.gather(
        identity.classify(
            bot, admin_id, target_id, target_name, target_is_bot=target_is_bot
        ),
        db.users_roles.get_effective_role(admin_id, fresh=True),
        return_exceptions=True,
    )
    throw_if_cancelled((ident, executor_role_r))
    if isinstance(ident, BaseException) or isinstance(executor_role_r, BaseException):
        # * Fail closed with a retry reply (was silent): a classify
        # * failure must not leave the moderator staring at a dead command.
        if isinstance(ident, BaseException):
            # * gather captured these as values, so re-attach the stored
            # * traceback instead of calling log.exception with no active one.
            log.error(
                "identity.classify failed in %s: %s", action, ident, exc_info=ident
            )
        if isinstance(executor_role_r, BaseException):
            log.error(
                "executor role lookup failed in %s: %s",
                action,
                executor_role_r,
                exc_info=executor_role_r,
            )
        chat = msg.chat
        locale = await effective_locale(
            getattr(chat, "type", None), admin_id, getattr(chat, "id", 0)
        )
        await reply_rich(
            msg,
            replies.err_role_verify(locale, plain=True),
            log_label=f"classify_and_check {action} failed",
        )
        return None
    executor_role, target_role = await resolve_and_check(
        msg,
        admin_id,
        target_id,
        min_role=min_role,
        executor_role=executor_role_r,
        # * classify just read the target role fresh in this invocation;
        # * threading it through saves resolve_and_check a second read.
        supplied_target_role=ident.role,
    )
    # * resolve_and_check replies on rejection and returns (None, None).
    if executor_role is None:
        return None
    return ident, target_role


async def recheck_executor_rank(
    msg: Message,
    executor_id: int,
    *,
    min_role: RoleName,
) -> bool:
    """Re-verify the executor still meets ``min_role`` at enforcement time.

    Conversation Done/Skip/Continue taps can land long after the entry
    command passed its decorator: a moderator demoted mid-window must not
    enforce. Returns True when the tap may proceed, False after replying
    on ``msg`` when the rank lapsed or the lookup failed (fail closed).
    Cancellation always propagates.
    """
    chat = msg.chat
    # * Locale, role, and own-ban reads are independent; gather them.
    locale_r, role_r, ban_r = await asyncio.gather(
        effective_locale(
            getattr(chat, "type", None), executor_id, getattr(chat, "id", 0)
        ),
        db.users_roles.get_effective_role(executor_id, fresh=True),
        db.bans_db.get_active_ban(executor_id),
        return_exceptions=True,
    )
    throw_if_cancelled((locale_r, role_r, ban_r))
    if isinstance(locale_r, BaseException):
        raise locale_r
    locale = locale_r
    if isinstance(role_r, BaseException) or isinstance(ban_r, BaseException):
        log.warning(
            "recheck executor lookup failed for %d: role=%s ban=%s",
            executor_id,
            role_r,
            ban_r,
        )
        await reply_rich(
            msg,
            replies.refuse_role_lookup(locale, plain=True),
            log_label="recheck role-lookup",
        )
        return False
    if ban_r is not None:
        await reply_rich(
            msg,
            replies.refuse_banned_executor(locale, plain=True),
            log_label="recheck banned-executor",
        )
        return False
    role = role_r
    if required_rank(min_role) > db.users_roles.role_rank(role):
        await reply_rich(
            msg,
            replies.refuse_rank_insufficient(locale, plain=True),
            log_label="recheck rank-insufficient",
        )
        return False
    return True


async def require_federation_origin(
    msg: Message,
    *,
    chat_id: int | None,
    chat_type: object | None,
    locale: str | None,
    allow_private: bool = True,
    log_label: str = "federation origin",
) -> bool:
    """Return True when the origin chat may host federation moderation.

    Private is allowed only when ``allow_private`` is set (federation-wide
    ban/unban/sync entries). Every group-like origin must be a connected
    group, a primary group, or a deployment-owned destination: a disconnected
    ordinary group must not drive federation-wide enforcement or, for warns,
    record audit rows under a non-federation chat id that later aggregate into
    a federation threshold ban. Log, proof, appeal, and main-channel groups are
    special origins and stay usable even though they are never connected.
    Fail closed: a connection-state outage replies with the database retry
    notice and blocks the action. Cancellation always propagates.
    """
    if chat_id is None:
        return False
    # * Kurigram exposes chat types as enums; compare their string values.
    normalized_type = getattr(chat_type, "value", chat_type) or ""
    chat_type = normalized_type if isinstance(normalized_type, str) else ""
    if chat_type == "private":
        if allow_private:
            return True
        await reply_rich(
            msg,
            replies.err_group_only(locale, plain=True),
            log_label=log_label,
        )
        return False
    if cfg.is_primary_group(chat_id):
        return True
    # * A configured destination may itself be a group. It belongs to the
    # * deployment, not to the federation, but staff there still need every
    # * command to work without a connection row.
    if chat_type in ("group", "supergroup", "forum") and cfg.is_infrastructure_chat(
        chat_id
    ):
        return True
    try:
        connected = await db.groups_db.is_connected(chat_id, fresh=True)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.warning("is_connected check failed for chat=%d: %s", chat_id, exc)
        await reply_rich(
            msg,
            replies.err_db_retry(locale, plain=True),
            log_label=log_label,
        )
        return False
    if not connected:
        await reply_rich(
            msg,
            replies.err_group_not_found(locale, plain=True),
            log_label=log_label,
        )
        return False
    return True


async def check_callback_staff(
    admin_id: int, q: CallbackQuery, ctx: Ctx, *, min_role: RoleName = "admin"
) -> str | None:
    """Re-check the staff rank alongside the callback acknowledgement.

    Answers the spinner immediately regardless of DB latency. Returns the
    staff role, or ``None`` after editing the perm-expired notice.
    Cancellation from either branch propagates instead of rendering.

    ``min_role`` names the lowest rank that passes. The rank table is the
    single source of truth for the comparison, so a tier that joins it
    takes part in the gate instead of slipping past a hardcoded name.
    """
    role_r, answer_r, ban_r = await asyncio.gather(
        db.users_roles.get_effective_role(admin_id, fresh=True),
        answer_ack(q),
        db.bans_db.get_active_ban(admin_id),
        return_exceptions=True,
    )
    throw_if_cancelled((role_r, answer_r, ban_r))
    if isinstance(answer_r, BaseException):
        log.debug("callback answer failed: %s", answer_r)
    if (
        isinstance(role_r, BaseException)
        or isinstance(ban_r, BaseException)
        or ban_r is not None
        or required_rank(min_role) > db.users_roles.role_rank(role_r)
    ):
        await cb_error_edit(
            q,
            replies.err_perm_expired(await locale_for_update(ctx), plain=True),
            log_label="callback perm-expired",
        )
        return None
    return role_r


async def check_callback_executor(
    ctx: Ctx,
    q: CallbackQuery,
    admin: User | None,
    *,
    min_role: RoleName = "admin",
) -> str | None:
    """Refuse the anonymous-admin placeholder, then re-check the staff rank.

    The placeholder appears as the sender when a real admin posts through
    "send message as group", so the true identity is unknown. Every
    federation command refuses it, and the callback paths refuse it here
    too instead of relying on the placeholder holding no role.
    """
    if identity.is_anon_admin(admin):
        # * These two branches bypass check_callback_staff, which answers the
        # * query in parallel. Without an explicit answer the client spinner
        # * keeps running while the refusal card is edited.
        await answer_ack(q)
        await cb_error_edit(
            q,
            replies.refuse_anon_admin(await locale_for_update(ctx), plain=True),
            log_label="callback anon-admin",
        )
        return None
    if admin is None:
        await answer_ack(q)
        await cb_error_edit(
            q,
            replies.err_perm_expired(await locale_for_update(ctx), plain=True),
            log_label="callback perm-expired",
        )
        return None
    return await check_callback_staff(admin.id, q, ctx, min_role=min_role)


async def prompt_owner_mismatch(q: Any, ctx: Ctx, *, min_parts: int, key: str) -> bool:
    """Answer an alert and return True when the tapper is not the prompt owner.

    Callbacks carry ``{...}:{executor}``; only the recorded executor may
    act on the prompt. ``min_parts`` is the segment count of the bound
    shape minus the executor segment, and ``key`` selects the cancel or
    action alert copy. The prompt stays live on mismatch so the opener
    can still finish it.

    A legacy payload without an executor segment names no owner, so the
    check cannot prove who opened it. No current builder emits that shape
    any more, so the tap is refused with an explanatory alert instead of
    acting on an ancient prompt with the tapper's own authority.
    """
    data = getattr(q, "data", "") or ""
    parts = str(data).split(":")
    if len(parts) <= min_parts:
        # ! CRITICAL: a legacy payload carries no opener proof. Refusing
        # * it is safe because no current builder emits it; the opener
        # * re-runs the command to get a bound prompt.
        try:
            await answer_alert(
                q,
                t(
                    "admins.error.legacy_prompt_expired",
                    await locale_for_update(ctx),
                    plain=True,
                ),
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.debug("Legacy prompt answer failed: %s", exc)
        return True
    try:
        owner_id = int(parts[-1])
    except ValueError:
        # * Fail closed: a payload whose owner segment is not a user id
        # * cannot prove who opened the prompt, so the tapper is not
        # * treated as the owner. The tap still needs an answer or the
        # * client spinner keeps running after the caller returns.
        await answer_ack(q)
        return True
    tapper = ctx.effective_user
    # ! CRITICAL: no proven identity cannot be the prompt owner. Treating a
    # * missing tapper as the owner would let an unattributed tap through.
    if tapper is None:
        await answer_ack(q)
        return True
    if tapper.id == owner_id:
        return False
    try:
        await answer_alert(q, t(key, await locale_for_update(ctx), plain=True))
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.debug("Prompt owner answer failed: %s", exc)
    return True


async def cancel_owner_mismatch(q: Any, ctx: Ctx) -> bool:
    """Return True when the tapper may not cancel this prompt.

    Cancel callbacks carry ``{target}:{executor}`` (3 parts); legacy
    two-part taps without the executor segment are refused as expired.
    """
    return await prompt_owner_mismatch(
        q, ctx, min_parts=2, key="admins.error.not_prompt_owner"
    )


async def action_owner_mismatch(q: Any, ctx: Ctx, *, min_parts: int) -> bool:
    """Return True when the tapper may not act on this prompt.

    Action callbacks carry the opener as the last segment; legacy taps
    without it are refused as expired.
    """
    return await prompt_owner_mismatch(
        q, ctx, min_parts=min_parts, key="admins.error.not_prompt_actor"
    )


def can_demote_admin(executor_role: str | None, target_role: str | None) -> bool:
    """Return True when the executor may demote a target holding ``target_role``.

    The rule is the same one the outrank check applies: the executor must
    outrank the target. On top of that, demoting an Admin needs the
    Owner, because an Admin is the tier a demotion would strip.

    Current comparisons run through the shared rank table, so a tier that
    joins it takes part in the rule instead of slipping past a hardcoded
    name. The Owner stays a named tier, because the Admin rule is about
    that one role and not about a rank number.

    A target without a removable role passes: the caller decides whether
    there is anything to demote. The Owner is never demotable, not even
    by the Owner: the equal-rank rule and the protected-target rule both
    forbid it, and a demote would revoke the owner assignment itself.
    """
    if target_role == "owner":
        return False
    if target_role is None:
        return True
    if db.users_roles.role_rank(target_role) < db.users_roles.role_rank("admin"):
        # * A target below the Admin tier follows the ordinary outrank
        # * rule, which this helper owns.
        return outranks(executor_role, target_role)
    return executor_role == "owner"


def can_demote_staff(executor_role: str | None, target_role: str | None) -> bool:
    """Return True when the executor may remove ``target_role`` at mutation time.

    ``check_callback_executor`` enforces the Admin floor at callback entry. A
    confirmation can span several awaits, so the same combined gate is applied
    again immediately before the role removal: a demotion landing in that
    window must not still strip the target with a stale rank.
    """
    return (
        executor_role is not None
        and required_rank("admin") <= db.users_roles.role_rank(executor_role)
        and can_demote_admin(executor_role, target_role)
    )


async def banned_target_refusal(
    target_id: int,
    locale: str | None,
    *,
    log_label: str,
) -> str | None:
    """Return a refusal line when the target holds an active ban.

    A banned user must not gain federation rank. The ban is enforced per
    group by Telegram, not by the bot's own role resolution, so a banned
    holder of a staff role keeps moderating from every chat where the ban
    did not land (including DMs). The same refusal applies to every path
    that grants rank.

    Fails closed: a failed ban lookup refuses the action instead of
    granting rank on an unknown state. Cancellation always propagates.
    """
    try:
        target_ban = await db.bans_db.get_active_ban(target_id)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.warning("%s ban lookup failed for %d: %s", log_label, target_id, exc)
        return replies.err_db_retry(locale, plain=True)
    if target_ban is not None:
        return t("admins.error.banned_target", locale, plain=True)
    return None

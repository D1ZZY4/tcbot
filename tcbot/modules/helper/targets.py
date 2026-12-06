# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Target resolution: who a moderation command acts on, and how it is found."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING

from pyrogram import Client
from pyrogram.types import Message, User

from tcbot import cfg
from tcbot import database as db
from tcbot.modules.helper import extraction, guards, identity
from tcbot.modules.helper.context import Ctx, chat_id_of
from tcbot.modules.helper.locale import locale_for_update
from tcbot.modules.helper.menus import replies
from tcbot.modules.helper.rich.reply_msg import reply_rich
from tcbot.modules.helper.scope import retire_moderation_flows
from tcbot.utils.dispatch import throw_if_cancelled
from tcbot.utils.i18n import t
from tcbot.utils.logger import get_logger
from tcbot.utils.prefixes import parse_cmd_args

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from tcbot.database.users_roles import RoleName
    from tcbot.modules.helper.identity import Identity

    # * Signature of the executor a single-action command delegates to.
    StaffAction = Callable[[Ctx, int, str], Awaitable[None]]

log = get_logger(__name__)


@dataclass(frozen=True)
class ModTarget:
    """Resolved moderation target shared by the ban/kick/mute/warn entries.

    ``args`` are the raw command tokens and ``has_explicit_target`` tells
    the reason parser whether the first token was consumed as the target.
    """

    msg: Message
    admin: User
    locale: str
    target_id: int
    target_name: str | None
    has_explicit_target: bool
    args: list[str]
    ident: identity.Identity


@dataclass(frozen=True)
class StaffTarget:
    """Resolved target of a single-action moderation command.

    The commands that act once and finish (unwarn, resetwarns, unmute)
    share the same entry sequence and need nothing more than the target
    and the identity that was classified for it.
    """

    target_id: int
    target_name: str
    ident: identity.Identity
    locale: str


# * One owner for the executor-plus-target fetch so a future fix cannot
# * land in one command and miss the other. The executor role is read fresh
# * so a demotion in another process is never hidden by the role-cache TTL;
# * the target resolution still runs in the same gather.
async def resolve_executor_target(
    ctx: Ctx,
    msg: Message,
    admin_id: int,
    args: list[str],
    bot: Client | None,
    *,
    action: str,
    locale: str | None = None,
) -> tuple[str, int, str | None] | None:
    """Fetch executor role and target in parallel, fail closed.

    Returns ``(executor_role, target_id, target_fname)`` or ``None`` when
    the caller must return (retry reply already sent, or a genuinely
    role-less executor denied silently like the decorator would).
    The executor role is read fresh, because a demotion in another process
    must not stay hidden behind the role-cache TTL while the command is
    still running. Callers pass their already-resolved locale so the two
    DB reads behind locale resolution do not run twice per command.
    """
    if locale is None:
        locale = await locale_for_update(ctx)
    _exec_r, _target_r = await asyncio.gather(
        db.users_roles.get_effective_role(admin_id, fresh=True),
        extraction.extract_target(ctx, args, bot),
        return_exceptions=True,
    )
    throw_if_cancelled((_exec_r, _target_r))
    if isinstance(_exec_r, BaseException):
        # * Fail closed on transient outage instead of going silently dead.
        # * A genuinely role-less caller gets None below; the decorator
        # * denies them properly on retry.
        log.warning("cmd_%s executor role lookup failed: %s", action, _exec_r)
        await reply_rich(
            msg,
            t("admins.error.role_lookup_failed", locale, plain=True),
            log_label=f"cmd_{action} lookup-fail",
        )
        return None
    executor_role = _exec_r
    if executor_role is None:
        return None
    if isinstance(_target_r, BaseException):
        log.error(
            "extract_target failed during %s: %s", action, _target_r, exc_info=_target_r
        )
        await reply_rich(
            msg,
            replies.err_cannot_resolve(locale, plain=True),
            log_label=f"cmd_{action} no-target",
        )
        return None
    target_id, target_fname = _target_r
    if not target_id:
        await reply_rich(
            msg,
            replies.err_cannot_resolve(locale, plain=True),
            log_label=f"cmd_{action} no-target-id",
        )
        return None
    return executor_role, target_id, target_fname


async def refuse_unverified_explicit_token(
    msg: Message,
    token: str,
    target_id: int,
    *,
    locale: str | None,
    action: str,
) -> bool:
    """Reply and return True when a shaped target token failed to verify.

    Resolution falls back to the replied-to user when a typed ID or
    ``@username`` does not verify. For grant-style commands that fallback
    would silently act on the quoted user instead of the named one, so
    the caller refuses instead of proceeding.
    """
    reply_id = extraction.reply_uid(msg)
    if reply_id is None or reply_id != target_id:
        return False
    reply_user = getattr(getattr(msg, "reply_to_message", None), "from_user", None)
    if extraction.restates_reply_target(
        token, target_id, getattr(reply_user, "username", None)
    ):
        return False
    await reply_rich(
        msg,
        replies.err_cannot_resolve(locale, plain=True),
        log_label=f"cmd_{action} unverified-target",
    )
    return True


async def classify_and_load_role(
    bot: Client,
    admin_id: int,
    target_id: int,
    target_fname: str | None,
    msg: Message,
    *,
    action: str,
    locale: str | None = None,
) -> tuple[Identity, str | None] | None:
    """Classify the target and load its live role in parallel, fail closed.

    Returns ``(ident, current_role)`` or ``None`` when the caller must
    return (retry reply already sent). Cancellation always propagates.
    """
    ident_r, role_r = await asyncio.gather(
        identity.classify(bot, admin_id, target_id, target_fname),
        db.users_roles.get_effective_role(target_id, fresh=True),
        return_exceptions=True,
    )
    throw_if_cancelled((ident_r, role_r))
    if isinstance(ident_r, BaseException):
        log.error(
            "identity.classify failed during %s for target=%d: %s",
            action,
            target_id,
            ident_r,
            exc_info=ident_r,
        )
        await reply_rich(
            msg,
            t("admins.error.classify_failed", locale, plain=True),
            log_label=f"cmd_{action} classify-failed",
        )
        return None
    if isinstance(role_r, BaseException):
        log.error(
            "target role lookup failed during %s for target=%d: %s",
            action,
            target_id,
            role_r,
            exc_info=role_r,
        )
        await reply_rich(
            msg,
            t("admins.error.role_lookup_failed", locale, plain=True),
            log_label=f"cmd_{action} role-lookup-failed",
        )
        return None
    return ident_r, role_r


async def require_moderation_supergroup(
    msg: Message, locale: str | None, *, log_prefix: str
) -> bool:
    """Return False after replying when the origin is a basic group.

    Telegram applies a basic group's restriction list to every member and
    its ban method only removes the member, so a per-user federation ban or
    mute cannot be enforced there. Refusing before resolution keeps the
    decision table free of actions that can never land.
    """
    chat_type = getattr(getattr(msg, "chat", None), "type", None)
    if getattr(chat_type, "value", chat_type) != "group":
        return True
    await reply_rich(
        msg,
        replies.err_supergroup_only(locale, plain=True),
        log_label=f"{log_prefix} supergroup-required",
    )
    return False


async def resolve_staff_target(
    ctx: Ctx,
    *,
    action: str,
    min_role: RoleName,
    log_prefix: str,
    bot_check: bool = True,
) -> StaffTarget | None:
    """Run the shared entry sequence for single-action moderation commands.

    Checks the federation origin, resolves the target, classifies it, and
    refuses the protected identities. Replies on the message and returns
    ``None`` on any failure, so the caller only performs its own action.

    ``bot_check`` verifies the target is not a proven bot before the
    classification, so a bot is refused rather than acted on. Cancellation
    always propagates.
    """
    msg = ctx.effective_message
    admin = ctx.effective_user
    if msg is None or admin is None or msg.chat is None:
        return None
    locale = await locale_for_update(ctx)
    if not await require_moderation_supergroup(msg, locale, log_prefix=log_prefix):
        return None
    if not await guards.require_federation_origin(
        msg,
        chat_id=chat_id_of(msg.chat),
        chat_type=msg.chat.type,
        locale=locale,
        allow_private=False,
        log_label=f"{log_prefix} origin",
    ):
        return None
    args = parse_cmd_args(msg.text)
    target_id, target_name = await extraction.extract_target(ctx, args, ctx.bot)
    if not target_id:
        await reply_rich(
            msg,
            replies.err_cannot_resolve(locale, plain=True),
            log_label=f"{log_prefix} no-target",
        )
        return None
    # * Single-action commands execute once with no confirmation prompt,
    # * so a typed token that did not verify must refuse instead of
    # * silently acting on the replied-to user.
    if extraction.first_arg_looks_like_target(
        args
    ) and await refuse_unverified_explicit_token(
        msg, args[0], target_id, locale=locale, action=action
    ):
        return None
    classified = await guards.classify_and_check(
        ctx.bot,
        admin.id,
        target_id,
        target_name,
        msg,
        action=action,
        min_role=min_role,
        target_is_bot=(
            await identity.is_proven_bot(ctx, target_id, ctx.bot) if bot_check else None
        ),
    )
    if classified is None:
        return None
    ident, _target_role = classified
    refusal = identity.refuse_message(action, ident, locale)
    if refusal is not None:
        await reply_rich(msg, refusal, log_label=f"{log_prefix} refusal")
        return None
    return StaffTarget(
        target_id=target_id,
        target_name=target_name or t("common.action.unknown_user", locale, plain=True),
        ident=ident,
        locale=locale,
    )


async def resolve_mod_target(
    ctx: Ctx,
    *,
    action: str,
    min_role: RoleName,
    allow_private: bool,
    log_prefix: str,
    bot_check: bool = False,
) -> ModTarget | None:
    """Run the shared entry sequence for reason/proof moderation commands.

    Resolves the locale, checks the federation origin, extracts the target,
    and runs the identity plus rank checks, replying and returning ``None``
    on any failure. The caller keeps only duty-specific parsing (reason,
    duration) and conversation setup. Cancellation always propagates.
    """
    msg = ctx.effective_message
    admin = ctx.effective_user
    if msg is None or admin is None or msg.chat is None or ctx.user_data is None:
        return None
    locale = await locale_for_update(ctx)
    if not await require_moderation_supergroup(msg, locale, log_prefix=log_prefix):
        return None
    if not await guards.require_federation_origin(
        msg,
        chat_id=chat_id_of(msg.chat),
        chat_type=msg.chat.type,
        locale=locale,
        allow_private=allow_private,
        log_label=f"{log_prefix} origin",
    ):
        return None
    args = parse_cmd_args(msg.text)
    # * Resolution plus consumption in one call: a verified explicit
    # * ID/@username overrides the reply target, and the consumed flag
    # * tells the reason parser to drop args[0] as the target token.
    (target_id, target_name), has_explicit_target = await extraction.extract_mod_target(
        ctx, args, ctx.bot
    )
    if not target_id:
        await reply_rich(
            msg,
            replies.err_cannot_resolve(locale, plain=True),
            log_label=f"{log_prefix} no-target",
        )
        return None
    # * A typed target token beside a reply that did not verify must refuse
    # * instead of silently acting on the replied-to user, matching the
    # * single-action commands. A token that merely restates the reply
    # * target passes through refuse_unverified_explicit_token.
    if extraction.first_arg_looks_like_target(
        args
    ) and await refuse_unverified_explicit_token(
        msg, args[0], target_id, locale=locale, action=action
    ):
        return None
    # * Warn needs a verified bot check before classifying so a proven bot
    # * target is refused instead of warned; other actions classify bots
    # * from the identity cache alone.
    target_is_bot = (
        await identity.is_proven_bot(ctx, target_id, ctx.bot) if bot_check else None
    )
    classified = await guards.classify_and_check(
        ctx.bot,
        admin.id,
        target_id,
        target_name,
        msg,
        action=action,
        min_role=min_role,
        target_is_bot=target_is_bot,
    )
    if classified is None:
        return None
    ident, _target_role = classified
    refusal = identity.refuse_message(action, ident, locale)
    if refusal is not None:
        await reply_rich(msg, refusal, log_label=f"{log_prefix} refusal")
        return None
    return ModTarget(
        msg=msg,
        admin=admin,
        locale=locale,
        target_id=target_id,
        target_name=target_name,
        has_explicit_target=has_explicit_target,
        args=args,
        ident=ident,
    )


async def run_staff_action(
    ctx: Ctx,
    *,
    action: str,
    min_role: RoleName,
    log_prefix: str,
    execute: StaffAction,
) -> None:
    """Run one single-action moderation command.

    The commands that act once and finish (unmute, unwarn, resetwarns)
    share the same entry sequence: resolve the target, run the identity
    and rank checks, emit the staff-action notice, and delegate to the
    action. This helper owns that sequence so the three commands cannot
    drift apart in the checks they run or in the notice they emit.
    """
    msg = ctx.effective_message
    if msg is None:
        return
    # * Single-action commands must retire a pending multi-step action.
    # * Otherwise its Done/Skip/Cancel buttons stay live and can execute an
    # * abandoned decision after the moderator switched tasks.
    if not await retire_moderation_flows(ctx):
        await reply_rich(
            msg,
            t("banning.state.reentry", await locale_for_update(ctx), plain=True),
            log_label=f"{log_prefix} re-entry",
        )
        return
    resolved = await resolve_staff_target(
        ctx,
        action=action,
        min_role=min_role,
        log_prefix=log_prefix,
    )
    if resolved is None:
        return
    notice = identity.staff_notice(
        action, resolved.ident, cfg.community_name, resolved.locale
    )
    if notice is not None:
        await reply_rich(msg, notice, log_label=f"{log_prefix} notice")
    await execute(ctx, resolved.target_id, resolved.target_name)

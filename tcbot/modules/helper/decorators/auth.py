# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Federated-tier authorization decorators."""

from __future__ import annotations

import asyncio
import functools
from typing import TYPE_CHECKING, Any

from tcbot.modules.helper.context import Ctx
from tcbot.utils.logger import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable

from tcbot import database as db
from tcbot.modules.helper.guards import required_rank
from tcbot.modules.helper.identity import is_anon_admin
from tcbot.modules.helper.locale import locale_for_update
from tcbot.modules.helper.menus import replies
from tcbot.modules.helper.rich.reply_msg import reply_rich
from tcbot.utils.dispatch import throw_if_cancelled

if TYPE_CHECKING:
    from tcbot.database.users_roles import RoleName

log = get_logger(__name__)


# * User-facing refusal prose lives in common.toml [refuse] (replies.py
# * owners); each auth tier below names its replies function so refusals
# * render in the viewer's locale instead of hardcoded English.
_REFUSAL_BY_LABEL: dict[str, Any] = {
    "owner_only": replies.refuse_owner_only,
    "staff_only": replies.refuse_staff_only,
    "mod_only": replies.refuse_mod_only,
    "basic_mod_only": replies.refuse_basic_mod_only,
}


def _auth_only(*, label: str, refusal: str, min_role: RoleName | None) -> Callable:
    """Build one of the four federated-tier authorization decorators.

    ``min_role`` names the lowest ``users_roles`` rank that passes; when it is
    ``None`` means only the Owner id is authorized. ``refusal`` names the
    tier key in ``_REFUSAL_BY_LABEL`` rendered in the viewer's locale.
    """
    # * Resolve the threshold once, fail closed: an unknown tier maps to the
    # * highest rank, so a typo can only refuse a call, never authorize one.
    # * The value is unused for the Owner tier, which compares the id instead.
    threshold: int = 99 if min_role is None else required_rank(min_role)

    def _decorator(func: Callable) -> Callable:
        @functools.wraps(func)
        async def _wrapper(ctx: Ctx) -> None:
            """Allow the call only when the invoking user passes the tier check."""
            if is_anon_admin(ctx.effective_user):
                if ctx.effective_message:
                    await reply_rich(
                        ctx.effective_message,
                        replies.refuse_anon_admin(
                            await locale_for_update(ctx), plain=True
                        ),
                        log_label=f"{label} anon-admin",
                    )
                return None
            uid = ctx.effective_user.id if ctx.effective_user else None
            locale: str
            if uid:

                async def _authorized() -> str:
                    if min_role is None:
                        # * Fresh read: a transfer in another process must
                        # * not stay hidden for the 300 s owner TTL.
                        authorized = (
                            await db.users_roles.get_owner_id(fresh=True)
                        ) == uid
                        if authorized:
                            # * The owner tier resolves the role from the
                            # * database, so it refreshes the effective-role
                            # * cache too. Without it the rank comparison in
                            # * the same request would read the role the
                            # * previous Owner still had, and an ownership
                            # * transfer would refuse its own target.
                            db.users_roles.cache_effective_role(uid, "owner")
                        return "ok" if authorized else "denied"
                    # * Fresh reads: a demotion in another process must not
                    # * stay hidden for the 60 s role TTL, and a role holder
                    # * under an active federation ban must not keep
                    # * moderating on rank alone (the demote that should
                    # * have stripped the role is best-effort). The role and
                    # * own-ban reads are independent; gather them.
                    role_r, ban_r = await asyncio.gather(
                        db.users_roles.get_effective_role(uid, fresh=True),
                        db.bans_db.get_active_ban(uid),
                        return_exceptions=True,
                    )
                    throw_if_cancelled((role_r, ban_r))
                    if isinstance(role_r, BaseException):
                        raise role_r
                    if isinstance(ban_r, BaseException):
                        raise ban_r
                    if db.users_roles.role_rank(role_r) < threshold:
                        return "denied"
                    return "banned" if ban_r is not None else "ok"

                # * Locale and the fresh role read are independent; gather
                # * them so every authorized command pays one round trip.
                # * A failed role read fails closed with a retry reply;
                # * cancellation still propagates.
                locale_r, auth_r = await asyncio.gather(
                    locale_for_update(ctx), _authorized(), return_exceptions=True
                )
                throw_if_cancelled((locale_r, auth_r))
                if isinstance(locale_r, BaseException):
                    raise locale_r
                locale = locale_r
                if isinstance(auth_r, BaseException):
                    log.warning("%s role lookup failed for %s: %s", label, uid, auth_r)
                    if ctx.effective_message:
                        await reply_rich(
                            ctx.effective_message,
                            replies.refuse_role_lookup(locale, plain=True),
                            log_label=f"{label} lookup-fail",
                        )
                    return None
                if auth_r == "ok":
                    return await func(ctx)
                if auth_r == "banned" and ctx.effective_message:
                    await reply_rich(
                        ctx.effective_message,
                        replies.refuse_banned_executor(locale, plain=True),
                        log_label=f"{label} banned-executor",
                    )
                    return None
            else:
                locale = await locale_for_update(ctx)
            if ctx.effective_message:
                await reply_rich(
                    ctx.effective_message,
                    _REFUSAL_BY_LABEL[refusal](locale, plain=True),
                    log_label=f"{label} refusal",
                )
            return None

        return _wrapper

    return _decorator


owner_only = _auth_only(label="owner_only", refusal="owner_only", min_role=None)
staff_only = _auth_only(label="staff_only", refusal="staff_only", min_role="admin")
mod_only = _auth_only(label="mod_only", refusal="mod_only", min_role="developer")
basic_mod_only = _auth_only(
    label="basic_mod_only",
    refusal="basic_mod_only",
    min_role="moderator",
)

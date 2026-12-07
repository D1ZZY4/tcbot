# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Ownership invariants: the transfer lock and the in-transaction Owner check.

:func:`lock_owner_transfer` serializes an ownership change with any decision
that grants the governing tier, and :func:`owner_holds` re-reads the Owner
assignment inside that lock, so a role grant cannot outlive the ownership it
was authorized under. :func:`assert_successor_eligible` repeats the successor
disqualifiers inside the transfer transaction for the same reason.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import func, or_, select, text

from tcbot import cfg
from tcbot.database.base import (
    moderation_actions,
    role_assignments,
    telegram_user_erasures,
    telegram_users,
)
from tcbot.database.connection_options import advisory_scope

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

# * Advisory lock name for the owner transfer. The scope adds the deployment
# * schema at use time, so two instances sharing one PostgreSQL database but
# * using different project schemas cannot serialize each other's transfers.
_OWNER_TRANSFER_LOCK_NAME: str = "tcbot:owner_transfer"


async def lock_owner_transfer(sess: AsyncSession) -> None:
    """Take the ownership-transfer advisory lock in the caller's transaction.

    A decision that grants the governing tier and an ownership transfer
    serialize on the same lock, so the Owner check cannot go stale between
    the decision and its write.
    """
    await sess.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
        {"scope": advisory_scope(cfg.db_schema, _OWNER_TRANSFER_LOCK_NAME)},
    )


async def owner_holds(sess: AsyncSession, user_id: int) -> bool:
    """Return True when *user_id* holds the active Owner assignment.

    Reads inside the caller's transaction, so under
    :func:`lock_owner_transfer` a concurrent transfer is either already
    visible or serialized after this decision.
    """
    row = await sess.scalar(
        select(role_assignments.c.user_id)
        .where(
            role_assignments.c.user_id == user_id,
            role_assignments.c.role_key == "owner",
            role_assignments.c.status == "active",
            or_(
                role_assignments.c.expires_at.is_(None),
                role_assignments.c.expires_at > func.now(),
            ),
        )
        .limit(1)
    )
    return row is not None


async def assert_successor_eligible(sess: AsyncSession, user_id: int) -> None:
    """Raise ``ValueError`` when *user_id* cannot become the federation Owner.

    A successor must not hold an in-force community ban or mute, must not be
    erased, and must not have an erasure request pending or processing.
    """
    blocked = await sess.scalar(
        select(moderation_actions.c.id)
        .where(
            moderation_actions.c.target_user_id == user_id,
            moderation_actions.c.action_type.in_(("ban", "mute")),
            moderation_actions.c.scope_type == "community",
            moderation_actions.c.status == "active",
            or_(
                moderation_actions.c.expires_at.is_(None),
                moderation_actions.c.expires_at > func.now(),
            ),
        )
        .limit(1)
    )
    if blocked is not None:
        raise ValueError(
            "an actively banned or muted target cannot become federation owner"
        )
    erased_at = await sess.scalar(
        select(telegram_users.c.erased_at).where(telegram_users.c.user_id == user_id)
    )
    open_erasure = await sess.scalar(
        select(telegram_user_erasures.c.user_id)
        .where(
            telegram_user_erasures.c.user_id == user_id,
            telegram_user_erasures.c.status.in_(("pending", "processing")),
        )
        .limit(1)
    )
    if erased_at is not None or open_erasure is not None:
        raise ValueError(
            "an erased or erasure-pending target cannot become federation owner"
        )


__all__ = ["assert_successor_eligible", "lock_owner_transfer", "owner_holds"]

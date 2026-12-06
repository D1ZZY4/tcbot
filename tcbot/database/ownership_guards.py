# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Successor eligibility checks for ownership transfer.

The transfer command checks these states before opening its prompt, but each
check is a separate database transaction and a ban, mute, or erasure can land
afterwards. :func:`assert_successor_eligible` repeats them inside the transfer
transaction, under the owner lock, with the same predicates the enforcement and
erasure paths use, so a disqualified account never becomes the sole Owner.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import func, or_, select

from tcbot.database.base import (
    moderation_actions,
    telegram_user_erasures,
    telegram_users,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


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


__all__ = ["assert_successor_eligible"]

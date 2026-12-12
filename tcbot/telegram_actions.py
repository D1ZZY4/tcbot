# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Canonical member-restriction primitives for federation enforcement."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, cast

from pyrogram import Client, raw
from pyrogram.errors import PeerIdInvalid
from pyrogram.types import ChatPermissions

from tcbot.utils.errors.exceptions import UnresolvableTarget
from tcbot.utils.logger import get_logger
from tcbot.utils.time_and_date import to_utc
from tcbot.utils.transport import TELEGRAM_LOOKUP_TIMEOUT

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from datetime import datetime

log = get_logger(__name__)

# * Kurigram's wrappers resolve a full target peer before sending EditBanned.
# * A numeric id the bot has never met raises a local PeerIdInvalid with no
# * `raw` response. A zero access hash is only a lookup hint for bots, not a
# * usable final peer for EditBanned: production showed Telegram answering
# * 400 PEER_ID_INVALID in every group when that mode was used. There is no
# * local shortcut. An unresolvable target is therefore one terminal outcome
# * decided by a single preflight, never N per-group failures.
_UNMUTE_PERMISSIONS = ChatPermissions(
    can_send_messages=True,
    can_send_audios=True,
    can_send_documents=True,
    can_send_photos=True,
    can_send_videos=True,
    can_send_video_notes=True,
    can_send_voice_notes=True,
    can_send_polls=True,
    can_send_other_messages=True,
    can_add_web_page_previews=True,
    # * Kurigram maps an omitted can_edit_tag to edit_rank=True, so an unmute
    # * without it would leave the member unable to edit their own tag.
    can_edit_tag=True,
    can_change_info=True,
    can_invite_users=True,
    can_pin_messages=True,
    can_manage_topics=True,
)

_MUTE_PERMISSIONS = ChatPermissions(can_send_messages=False)

# * Telegram treats a restriction shorter than 30 seconds as forever. A
# * delivery can still wait in the queue and in the transport, so keep a
# * safety margin above the server's cliff instead of checking at exactly 30.
_MUTE_MIN_REMAINING: float = 35.0

# * Kurigram's message-cache fallback can return a from-message peer even for
# * a bot session. Telegram documents those min constructors as bot-disabled for
# * lookups, and a min peer is not a reliably addressable final participant.
_BOT_UNUSABLE_PEERS = (
    raw.types.InputPeerUserFromMessage,  # type: ignore[reportPrivateImportUsage]
    raw.types.InputPeerChannelFromMessage,  # type: ignore[reportPrivateImportUsage]
)


def mute_is_enforceable(*, until_date: datetime | None, server_now: datetime) -> bool:
    """Return False when a timed mute is too close to Telegram's 30s cliff.

    The caller supplies the clock from the same statement that proved the
    mute active, so the 35-second safety floor agrees with the worker and the
    views even when the host clock is skewed.
    """
    if until_date is None:
        return True
    remaining = (to_utc(until_date) - to_utc(server_now)).total_seconds()
    return remaining >= _MUTE_MIN_REMAINING


def _is_local_peer_miss(exc: PeerIdInvalid) -> bool:
    """Distinguish Kurigram's local resolution miss from a Telegram refusal."""
    return getattr(exc, "raw", None) is None


def _unresolvable(user_id: int, exc: PeerIdInvalid) -> UnresolvableTarget:
    """Build the single terminal outcome for a target Telegram cannot address."""
    return UnresolvableTarget(
        f"Telegram cannot resolve target user {user_id} to an addressable peer: {exc}"
    )


async def _evict_stale_peer(bot: Client, user_id: int) -> bool:
    """Evict one stored peer when the client storage supports it.

    Returns True when an eviction ran, so the caller may resolve exactly
    once more. A storage without the project eviction hook (test doubles,
    other Kurigram backends) simply declines: the caller propagates its
    original verdict unchanged.
    """
    evict = cast(
        "Callable[[int], Awaitable[None]] | None",
        getattr(getattr(bot, "storage", None), "evict_peer", None),
    )
    if evict is None:
        return False
    try:
        async with asyncio.timeout(TELEGRAM_LOOKUP_TIMEOUT):
            await evict(user_id)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.debug("Stale peer eviction failed for %d: %s", user_id, exc)
        return False
    return True


async def resolve_target(bot: Client, user_id: int) -> object:
    """Resolve a numeric target once before a federation-wide delivery.

    The returned peer is only used to prove the target is addressable; the
    wrappers resolve it again from the cached storage. A local miss means no
    group can receive the action, so callers must stop before fan-out.

    A server refusal (or a stored zero hash) usually means the cached
    access hash went stale: Kurigram only refetches on a storage miss, so
    the stored peer is evicted once and resolved exactly once more before
    the verdict becomes terminal. Local misses and min peers never evict:
    storage already missed for those, and eviction cannot change them.
    """
    evicted = False
    while True:
        try:
            # * A cold peer falls through to a Telegram lookup. Without an
            # * application deadline the preflight can stall for the client's
            # * whole write timeout and hold the enforcement path with it.
            async with asyncio.timeout(TELEGRAM_LOOKUP_TIMEOUT):
                peer = await bot.resolve_peer(user_id)
        except TimeoutError as exc:
            raise TimeoutError(
                f"Timed out resolving target user {user_id} to an addressable peer"
            ) from exc
        except PeerIdInvalid as exc:
            if _is_local_peer_miss(exc):
                raise _unresolvable(user_id, exc) from exc
            if not evicted and await _evict_stale_peer(bot, user_id):
                evicted = True
                continue
            raise
        if isinstance(peer, _BOT_UNUSABLE_PEERS):
            raise UnresolvableTarget(
                f"[400 PEER_ID_INVALID] Telegram cannot address target user {user_id} "
                "with a bot session: only a from-message min peer is available"
            )
        if (
            isinstance(
                peer,
                (
                    raw.types.InputPeerUser,  # type: ignore[reportPrivateImportUsage]
                    raw.types.InputPeerChannel,  # type: ignore[reportPrivateImportUsage]
                ),
            )
            and int(getattr(peer, "access_hash", 0) or 0) == 0
        ):
            # * A zero access hash is a bot lookup hint, not a usable final peer.
            # * Production answered PEER_ID_INVALID for editBanned when one was
            # * sent; a legacy stored row must stop before the fan-out. Evict
            # * it once first: a refetch may return the real peer.
            if not evicted and await _evict_stale_peer(bot, user_id):
                evicted = True
                continue
            raise UnresolvableTarget(
                f"[400 PEER_ID_INVALID] Telegram cannot address target user {user_id} "
                "with a zero access hash"
            )
        return peer


async def ban_member(bot: Client, chat_id: int, user_id: int) -> None:
    """Ban a user by numeric id; an unresolvable target is terminal."""
    try:
        await bot.ban_chat_member(chat_id, user_id)
    except PeerIdInvalid as exc:
        if not _is_local_peer_miss(exc):
            raise
        raise _unresolvable(user_id, exc) from exc


async def unban_member(bot: Client, chat_id: int, user_id: int) -> None:
    """Lift a ban by numeric id; an unresolvable target is terminal."""
    try:
        await bot.unban_chat_member(chat_id, user_id)
    except PeerIdInvalid as exc:
        if not _is_local_peer_miss(exc):
            raise
        raise _unresolvable(user_id, exc) from exc


async def mute_member(
    bot: Client,
    chat_id: int,
    user_id: int,
    *,
    until_date: datetime | None = None,
) -> None:
    """Restrict a member by numeric id; an unresolvable target is terminal."""
    try:
        await bot.restrict_chat_member(
            chat_id, user_id, permissions=_MUTE_PERMISSIONS, until_date=until_date
        )
    except PeerIdInvalid as exc:
        if not _is_local_peer_miss(exc):
            raise
        raise _unresolvable(user_id, exc) from exc


async def unmute_member(bot: Client, chat_id: int, user_id: int) -> None:
    """Restore every permission by numeric id, with the same terminal miss."""
    try:
        await bot.restrict_chat_member(
            chat_id, user_id, permissions=_UNMUTE_PERMISSIONS
        )
    except PeerIdInvalid as exc:
        if not _is_local_peer_miss(exc):
            raise
        raise _unresolvable(user_id, exc) from exc


__all__ = [
    "ban_member",
    "mute_is_enforceable",
    "mute_member",
    "resolve_target",
    "unban_member",
    "unmute_member",
]

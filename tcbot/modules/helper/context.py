# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Kurigram-native update context and per-conversation state.

Kurigram delivers a bare ``Client`` and an update object to each handler. The
application needs a small, stable surface for the acting user, chat, message,
callback query and the multi-step flow state. ``Ctx`` owns that surface and
backs its state with a bounded, TTL-limited store keyed by (chat, user), so
simultaneous moderators and separate groups never share a conversation.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from tcbot.utils.logger import get_logger

if TYPE_CHECKING:
    from pyrogram import Client
    from pyrogram.types import (
        CallbackQuery,
        Chat,
        ChatJoinRequest,
        ChatMemberUpdated,
        Message,
        User,
    )

log = get_logger(__name__)


async def bot_identity(client: Client) -> Any:
    """Return the bot's own User, fetching it once from Telegram.

    Kurigram's ``Client`` is not a User: profile fields live on the parsed
    ``client.me`` returned by ``get_me()``. Doubles that expose the fields
    directly are returned as-is so tests need no Telegram round trip.
    """
    me = getattr(client, "me", None)
    if me is not None:
        return me
    if hasattr(client, "first_name") or hasattr(client, "username"):
        return client
    if not callable(getattr(client, "get_me", None)):
        return SimpleNamespace(id=0, first_name="", username=None)
    me = await client.get_me()
    with contextlib.suppress(Exception):
        client.me = me
    return me


_STATE_TTL_S: float = 3600.0
_MAX_STATES: int = 10_000


@dataclass
class _Slot:
    state: dict[str, Any] = field(default_factory=dict)
    touched: float = field(default_factory=time.monotonic)


def chat_id_of(chat: object) -> int:
    """Return a non-optional chat id for state keys and Telegram calls."""
    return int(getattr(chat, "id", 0) or 0)


def display_name(user: object) -> str:
    """Return a user's full display name, falling back to a stable identifier.

    First and last name combine here, so every caller that records a person
    gets the complete name instead of silently dropping the surname.
    """
    parts = [
        str(part)
        for part in (
            getattr(user, "first_name", None),
            getattr(user, "last_name", None),
        )
        if part
    ]
    if parts:
        return " ".join(parts)
    username = getattr(user, "username", None)
    if username:
        return str(username)
    return str(getattr(user, "id", 0) or 0)


_StateKey = tuple[int, int]
# * Insertion order is touch order: every access moves its key to the end, so
# * the oldest slot is always the first item and eviction never sorts.
_states: OrderedDict[_StateKey, _Slot] = OrderedDict()
_states_lock = asyncio.Lock()
# * The TTL sweep is amortised: the front of the order is the oldest slot, so
# * a scan is only needed once every batch of updates, not on every update.
_SWEEP_INTERVAL: int = 256
_sweep_countdown: int = _SWEEP_INTERVAL


def _evict(now: float) -> None:
    """Drop expired slots and trim the store back to its bound.

    The ordered map is sorted by touch time, so expired entries are a prefix:
    stop at the first live slot. Trimming removes the oldest entries one by
    one, which is O(evicted) instead of a full sort of the store.
    """
    while _states:
        slot = next(iter(_states.values()))
        if now - slot.touched <= _STATE_TTL_S:
            break
        _states.popitem(last=False)
    for _ in range(max(0, len(_states) - _MAX_STATES)):
        _states.popitem(last=False)


async def state_for(chat_id: int, user_id: int) -> dict[str, Any]:
    """Return the mutable state dict for one (chat, user) conversation."""
    global _sweep_countdown
    async with _states_lock:
        now = time.monotonic()
        _sweep_countdown -= 1
        key = chat_id, user_id
        # * Sweep before the lookup: evicting first means the slot found
        # * below always still exists in the map, so move_to_end can never
        # * raise KeyError for the very slot this access asked for.
        if _sweep_countdown <= 0:
            _evict(now)
            _sweep_countdown = _SWEEP_INTERVAL
        slot = _states.get(key)
        if slot is None:
            slot = _states[key] = _Slot()
            # * The bound applies to every insert, not only to a sweep: the
            # * oldest slot is the first item, so the trim is O(1).
            if len(_states) > _MAX_STATES:
                _states.popitem(last=False)
        else:
            _states.move_to_end(key)
        slot.touched = now
        return slot.state


async def clear_state(chat_id: int, user_id: int) -> None:
    """Drop the state of one conversation, e.g. after cancel or completion."""
    async with _states_lock:
        _states.pop((chat_id, user_id), None)


@dataclass
class Ctx:
    """One Kurigram update plus its application-level state.

    ``bot`` is an alias of ``client``. The ``effective_*`` and
    ``callback_query`` names are the stable application surface used across
    the handlers; they are implemented here directly on top of Kurigram types
    and carry no framework dependency.
    """

    client: Client
    message: Message | None = None
    callback_query: CallbackQuery | None = None
    chat_member: ChatMemberUpdated | None = None
    chat_join_request: ChatJoinRequest | None = None
    update_id: int = 0
    args: tuple[str, ...] = ()
    user_data: dict[str, Any] = field(default_factory=dict)
    chat_data: dict[str, Any] = field(default_factory=dict)
    bot_data: dict[str, Any] = field(default_factory=dict)

    @property
    def bot(self) -> Client:
        """Return the Kurigram client that owns this update."""
        return self.client

    @property
    def effective_user(self) -> User | None:
        """Return the acting user, regardless of update kind."""
        if self.callback_query is not None:
            return self.callback_query.from_user
        if self.chat_member is not None:
            return self.chat_member.from_user
        if self.chat_join_request is not None:
            return self.chat_join_request.from_user
        if self.message is not None:
            return self.message.from_user
        return None

    @property
    def effective_chat(self) -> Chat | None:
        """Return the chat the update belongs to."""
        if self.chat_member is not None:
            return self.chat_member.chat
        if self.chat_join_request is not None:
            return self.chat_join_request.chat
        if self.callback_query is not None and self.callback_query.message is not None:
            return self.callback_query.message.chat
        if self.message is not None:
            return self.message.chat
        return None

    @property
    def effective_message(self) -> Message | None:
        """Return the message to act on, including a callback's host message."""
        if self.message is not None:
            return self.message
        if self.callback_query is not None:
            return self.callback_query.message
        return None

    @property
    def chat_id(self) -> int:
        """Return the acting chat id as a non-optional integer."""
        return chat_id_of(self.effective_chat)

    @property
    def actor_id(self) -> int:
        """Return the acting user's id as a non-optional integer."""
        return int(getattr(self.effective_user, "id", 0) or 0)

    @property
    def actor_fname(self) -> str:
        """Return the acting user's display name."""
        return display_name(self.effective_user)

    async def bot_identity(self) -> Any:
        """Return the bot's parsed identity for display names and links."""
        return await bot_identity(self.client)


async def build_ctx(
    client: Client,
    *,
    message: Message | None = None,
    callback_query: CallbackQuery | None = None,
    chat_member: ChatMemberUpdated | None = None,
    chat_join_request: ChatJoinRequest | None = None,
    update_id: int = 0,
    args: tuple[str, ...] = (),
) -> Ctx:
    """Build a context and attach the persistent state of this conversation."""
    chat = None
    user = None
    if chat_member is not None:
        chat, user = chat_member.chat, chat_member.from_user
    elif chat_join_request is not None:
        chat, user = chat_join_request.chat, chat_join_request.from_user
    elif callback_query is not None:
        user = callback_query.from_user
        if callback_query.message is not None:
            chat = callback_query.message.chat
    elif message is not None:
        chat, user = message.chat, message.from_user
    chat_id = chat_id_of(chat)
    user_id = int(getattr(user, "id", 0) or 0)
    return Ctx(
        client=client,
        message=message,
        callback_query=callback_query,
        chat_member=chat_member,
        chat_join_request=chat_join_request,
        update_id=update_id,
        args=args,
        user_data=await state_for(chat_id, user_id),
        chat_data=await state_for(chat_id, 0),
    )


__all__ = [
    "Ctx",
    "bot_identity",
    "build_ctx",
    "chat_id_of",
    "clear_state",
    "display_name",
    "state_for",
]

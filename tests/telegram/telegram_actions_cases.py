# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Canonical enforcement primitives decide an unresolvable target exactly once."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pyrogram import raw
from pyrogram.errors import PeerIdInvalid
from pyrogram.raw.types import RpcError

from tcbot import telegram_actions
from tcbot.utils.errors.exceptions import UnresolvableTarget


class _FakeStorage:
    """Records peer evictions the preflight asks the storage to perform."""

    def __init__(self) -> None:
        self.evicted: list[int] = []

    async def evict_peer(self, peer_id: int) -> None:
        self.evicted.append(peer_id)


class _FakeBot:
    def __init__(
        self, peer: Any, *, miss: bool = True, scripted: list[Any] | None = None
    ) -> None:
        self.peer = peer
        self.miss = miss
        self.scripted = list(scripted or [])
        self.storage: Any = None
        self.queries: list[Any] = []
        self.banned: list[tuple[int, int]] = []
        self.unbans: list[tuple[int, int]] = []
        self.restricted: list[tuple[int, int, Any, Any]] = []

    async def resolve_peer(self, chat_id: int) -> Any:
        if self.scripted:
            outcome = self.scripted.pop(0)
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome
        if self.miss:
            raise PeerIdInvalid()
        return self.peer

    async def invoke(self, query: Any) -> Any:
        self.queries.append(query)
        return None

    async def ban_chat_member(self, chat_id: int, user_id: int) -> None:
        if self.miss:
            raise PeerIdInvalid()
        self.banned.append((chat_id, user_id))

    async def unban_chat_member(self, chat_id: int, user_id: int) -> None:
        if self.miss:
            raise PeerIdInvalid()
        self.unbans.append((chat_id, user_id))

    async def restrict_chat_member(
        self,
        chat_id: int,
        user_id: int,
        *,
        permissions: Any = None,
        until_date: Any = None,
    ) -> None:
        if self.miss:
            raise PeerIdInvalid()
        self.restricted.append((chat_id, user_id, permissions, until_date))


def _calls(operation: str, bot: _FakeBot) -> Any:
    calls = {
        "ban": lambda: telegram_actions.ban_member(bot, -100, 9),
        "unban": lambda: telegram_actions.unban_member(bot, -100, 9),
        "mute": lambda: telegram_actions.mute_member(bot, -100, 9),
        "unmute": lambda: telegram_actions.unmute_member(bot, -100, 9),
    }
    return calls[operation]()


@pytest.mark.parametrize("operation", ["ban", "unban", "mute", "unmute"])
def test_a_local_peer_miss_is_one_terminal_outcome(operation: str) -> None:
    """No zero-hash route exists: an unmet id cannot be enforced anywhere."""
    bot = _FakeBot(None)

    with pytest.raises(UnresolvableTarget):
        asyncio.run(_calls(operation, bot))  # type: ignore[arg-type]

    assert bot.queries == []
    assert bot.banned == []
    assert bot.unbans == []
    assert bot.restricted == []


def test_a_resolved_target_keeps_the_kurigram_wrapper() -> None:
    """The high-level method stays the primary path when it succeeds."""
    bot = _FakeBot(None, miss=False)

    asyncio.run(telegram_actions.ban_member(bot, -123456, 9))  # type: ignore[arg-type]

    assert bot.queries == []
    assert bot.banned == [(-123456, 9)]


@pytest.mark.parametrize("operation", ["ban", "unban", "mute", "unmute"])
def test_a_server_peer_refusal_propagates_unchanged(operation: str) -> None:
    """A real Telegram refusal is not converted into a local terminal result."""
    bot = _FakeBot(None, miss=False)

    async def _raise(*_args: Any, **_kwargs: Any) -> None:
        raise PeerIdInvalid(
            raw_error=RpcError(error_code=400, error_message="PEER_ID_INVALID")
        )

    methods = {
        "ban": "ban_chat_member",
        "unban": "unban_chat_member",
        "mute": "restrict_chat_member",
        "unmute": "restrict_chat_member",
    }
    setattr(bot, methods[operation], _raise)

    with pytest.raises(PeerIdInvalid) as caught:
        asyncio.run(_calls(operation, bot))  # type: ignore[arg-type]
    assert caught.value.raw is not None
    assert bot.queries == []


def test_preflight_proves_the_target_is_addressable_once() -> None:
    """A federation run resolves a target before touching any group."""
    bot = _FakeBot(None, miss=False)
    assert asyncio.run(telegram_actions.resolve_target(bot, 9)) is None  # type: ignore[arg-type]

    with pytest.raises(UnresolvableTarget):
        asyncio.run(telegram_actions.resolve_target(_FakeBot(None), 9))  # type: ignore[arg-type]


def test_preflight_rejects_a_from_message_min_peer() -> None:
    """A bot cannot reliably ban a target addressed only through a message."""
    peer = raw.types.InputPeerUserFromMessage(
        peer=raw.types.InputPeerChannel(channel_id=1, access_hash=2),
        msg_id=7,
        user_id=9,
    )
    bot = _FakeBot(peer, miss=False)

    with pytest.raises(UnresolvableTarget):
        asyncio.run(telegram_actions.resolve_target(bot, 9))  # type: ignore[arg-type]

    assert bot.queries == []


def test_preflight_rejects_a_zero_access_hash_peer() -> None:
    """A lookup hint is not a usable final participant."""
    peer = raw.types.InputPeerUser(user_id=9, access_hash=0)
    bot = _FakeBot(peer, miss=False)

    with pytest.raises(UnresolvableTarget, match="zero access hash"):
        asyncio.run(telegram_actions.resolve_target(bot, 9))  # type: ignore[arg-type]

    assert bot.queries == []


def _server_refusal() -> PeerIdInvalid:
    return PeerIdInvalid(
        raw_error=RpcError(error_code=400, error_message="PEER_ID_INVALID")
    )


def test_preflight_evicts_a_stale_peer_once_and_resolves_again() -> None:
    """A server refusal evicts the cached peer and resolves exactly once more."""
    fresh = raw.types.InputPeerUser(user_id=9, access_hash=123)
    bot = _FakeBot(None, miss=False, scripted=[_server_refusal(), fresh])
    storage = _FakeStorage()
    bot.storage = storage

    result = asyncio.run(telegram_actions.resolve_target(bot, 9))  # type: ignore[arg-type]

    assert result is fresh
    assert storage.evicted == [9]


def test_preflight_second_server_refusal_stays_terminal() -> None:
    """Eviction happens once: a fresh hash refused again propagates unchanged."""
    bot = _FakeBot(None, miss=False, scripted=[_server_refusal(), _server_refusal()])
    storage = _FakeStorage()
    bot.storage = storage

    with pytest.raises(PeerIdInvalid) as caught:
        asyncio.run(telegram_actions.resolve_target(bot, 9))  # type: ignore[arg-type]

    assert caught.value.raw is not None
    assert storage.evicted == [9]


def test_preflight_without_storage_propagates_the_refusal() -> None:
    """A client without the eviction hook keeps the old propagation contract."""
    fresh = raw.types.InputPeerUser(user_id=9, access_hash=123)
    bot = _FakeBot(None, miss=False, scripted=[_server_refusal(), fresh])

    with pytest.raises(PeerIdInvalid):
        asyncio.run(telegram_actions.resolve_target(bot, 9))  # type: ignore[arg-type]


def test_preflight_zero_hash_evicts_once_and_resolves_again() -> None:
    """A stored zero hash is evicted before the terminal zero-hash verdict."""
    fresh = raw.types.InputPeerUser(user_id=9, access_hash=123)
    zero = raw.types.InputPeerUser(user_id=9, access_hash=0)
    bot = _FakeBot(None, miss=False, scripted=[zero, fresh])
    storage = _FakeStorage()
    bot.storage = storage

    result = asyncio.run(telegram_actions.resolve_target(bot, 9))  # type: ignore[arg-type]

    assert result is fresh
    assert storage.evicted == [9]


def test_preflight_zero_hash_twice_stays_terminal() -> None:
    """A second zero hash after eviction is the terminal outcome."""
    bot = _FakeBot(
        None,
        miss=False,
        scripted=[
            raw.types.InputPeerUser(user_id=9, access_hash=0),
            raw.types.InputPeerUser(user_id=9, access_hash=0),
        ],
    )
    storage = _FakeStorage()
    bot.storage = storage

    with pytest.raises(UnresolvableTarget, match="zero access hash"):
        asyncio.run(telegram_actions.resolve_target(bot, 9))  # type: ignore[arg-type]

    assert storage.evicted == [9]


def test_preflight_local_miss_never_evicts() -> None:
    """A local miss has no stored peer to blame, so nothing is evicted."""
    bot = _FakeBot(None, miss=False, scripted=[PeerIdInvalid()])
    storage = _FakeStorage()
    bot.storage = storage

    with pytest.raises(UnresolvableTarget):
        asyncio.run(telegram_actions.resolve_target(bot, 9))  # type: ignore[arg-type]

    assert storage.evicted == []


def test_unmute_restores_tag_editing_in_the_installed_layer() -> None:
    """Every right restored by the helper must clear the matching ban flag.

    Kurigram 2.2.28 turns an omitted ``can_edit_tag`` into
    ``ChatBannedRights(edit_rank=True)``, so a restored member would still be
    unable to edit their own tag even though the helper promises all rights.
    """

    class _Recorder(_FakeBot):
        pass

    bot = _Recorder(None, miss=False)
    asyncio.run(telegram_actions.unmute_member(bot, -100, 9))  # type: ignore[arg-type]
    rights = bot.restricted[0][2].write()

    assert rights.edit_rank is False
    assert rights.send_messages is False
    assert rights.invite_users is False


def test_a_nearly_expired_mute_is_not_enforceable() -> None:
    """Telegram reads a sub-30-second restriction as permanent."""
    now = datetime.now(UTC)
    assert (
        telegram_actions.mute_is_enforceable(
            until_date=now + timedelta(days=1), server_now=now
        )
        is True
    )
    assert (
        telegram_actions.mute_is_enforceable(
            until_date=now + timedelta(seconds=10), server_now=now
        )
        is False
    )
    # * The 35-second safety margin also rejects a value the server would
    # * still turn into a permanent restriction after queue latency.
    assert (
        telegram_actions.mute_is_enforceable(
            until_date=now + timedelta(seconds=30), server_now=now
        )
        is False
    )
    assert (
        telegram_actions.mute_is_enforceable(
            until_date=now - timedelta(seconds=1), server_now=now
        )
        is False
    )
    assert telegram_actions.mute_is_enforceable(until_date=None, server_now=now) is True

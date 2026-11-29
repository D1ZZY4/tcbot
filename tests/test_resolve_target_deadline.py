# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""The shared peer preflight has the same lookup budget as every other lookup."""

from __future__ import annotations

import asyncio

import pytest
from pyrogram.errors import PeerIdInvalid

from tcbot.modules.helper.pipelines import telegram_actions
from tcbot.modules.helper.pipelines.errors.exceptions import UnresolvableTarget


class _Bot:
    """Minimal bot double that only resolves peers."""

    def __init__(
        self, peer: object | None = None, exc: Exception | None = None
    ) -> None:
        self._peer = peer
        self._exc = exc

    async def resolve_peer(self, user_id: int) -> object:
        if self._exc is not None:
            raise self._exc
        await asyncio.sleep(5)
        return self._peer


async def test_resolve_target_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(telegram_actions, "TELEGRAM_LOOKUP_TIMEOUT", 0.01)
    with pytest.raises(TimeoutError, match="Timed out resolving target user 42"):
        await telegram_actions.resolve_target(_Bot(peer=object()), 42)


async def test_local_peer_miss_remains_a_terminal_outcome() -> None:
    error = PeerIdInvalid("no peer")
    with pytest.raises(UnresolvableTarget):
        await telegram_actions.resolve_target(_Bot(exc=error), 42)

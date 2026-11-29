# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Shared per-call Telegram deadline used by federation fan-out callers."""

from __future__ import annotations

import asyncio

import pytest

from tcbot.utils import dispatch


async def _ok() -> str:
    return "ok"


async def _stall() -> None:
    await asyncio.sleep(5)


async def test_deadline_passes_through_a_fast_result() -> None:
    assert await dispatch.with_telegram_deadline(_ok) == "ok"


async def test_deadline_turns_a_stalled_call_into_a_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stalled RPC must produce the classified transport timeout."""
    monkeypatch.setattr(dispatch, "TELEGRAM_ACTION_TIMEOUT", 0.01)
    with pytest.raises(TimeoutError):
        await dispatch.with_telegram_deadline(_stall)

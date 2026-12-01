# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Probe ownership at the durable worker entry points."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from tcbot.modules.helper.pipelines import moderation_enforcement as enforcement
from tcbot.notification_worker import _process_task
from tcbot.utils import circuit_breaker as _cb


def test_an_empty_enforcement_claim_keeps_another_callers_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A CLOSED admission reserves no HALF_OPEN probe to settle."""

    async def _action(run_id: int) -> dict[str, Any]:
        return {
            "operation": "apply",
            "action_status": "active",
            "action_type": "ban",
            "target_user_id": 42,
            "has_claimable_target": False,
        }

    async def _claim(run_id: int, limit: int) -> list[object]:
        # * Another caller takes the sole recovery probe during this await.
        _cb.telegram._state = _cb.CircuitState.HALF_OPEN
        assert _cb.telegram.try_acquire() is True
        return []

    async def _complete_empty(run_id: int) -> None:
        return None

    async def _deliverable(run_id: int) -> bool:
        return True

    async def _not_owner(user_id: int, *, fresh: bool) -> bool:
        return False

    async def _resolved(*_args: Any, **_kwargs: Any) -> None:
        return None

    ledger = enforcement.db.enforcement_ledger
    monkeypatch.setattr(ledger, "load_run_action", _action)
    monkeypatch.setattr(ledger, "claim_targets", _claim)
    monkeypatch.setattr(ledger, "complete_empty_run", _complete_empty)
    monkeypatch.setattr(ledger, "has_deliverable_target", _deliverable)
    monkeypatch.setattr(enforcement.db.users_roles, "is_owner", _not_owner)
    monkeypatch.setattr(enforcement.telegram_actions, "resolve_target", _resolved)

    _cb.telegram.reset()
    try:
        asyncio.run(enforcement._process_run(None, {"id": 7}))
        assert _cb.telegram._half_open_probe_in_flight is True
    finally:
        _cb.telegram.reset()


def test_a_mid_run_recovery_probe_is_left_for_the_next_tick(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run that starts CLOSED never acquires a probe it cannot settle.

    Recovery can arrive between two chunks. The run stops at that boundary
    and the next tick owns the probe and its release, so a cancellation in
    this run cannot leave the breaker wedged in HALF_OPEN.
    """

    async def _action(run_id: int) -> dict[str, Any]:
        return {
            "operation": "apply",
            "action_status": "active",
            "action_type": "ban",
            "target_user_id": 42,
            "has_claimable_target": False,
        }

    claims: list[int] = []

    async def _claim(run_id: int, limit: int) -> list[dict[str, Any]]:
        claims.append(limit)
        if len(claims) == 1:
            # * The recovery window elapses while the first chunk is running.
            _cb.telegram._state = _cb.CircuitState.HALF_OPEN
            return [
                {"id": i, "chat_id": 5 + i, "attempt_count": 0} for i in range(limit)
            ]
        return []

    async def _not_owner(user_id: int, *, fresh: bool) -> bool:
        return False

    async def _resolved(*_args: Any, **_kwargs: Any) -> None:
        return None

    async def _ban(*_args: Any, **_kwargs: Any) -> None:
        return None

    async def _complete(*_args: Any, **_kwargs: Any) -> None:
        return None

    ledger = enforcement.db.enforcement_ledger
    monkeypatch.setattr(ledger, "load_run_action", _action)
    monkeypatch.setattr(ledger, "claim_targets", _claim)
    monkeypatch.setattr(ledger, "complete_target", _complete)
    monkeypatch.setattr(enforcement.db.users_roles, "is_owner", _not_owner)
    monkeypatch.setattr(enforcement.telegram_actions, "resolve_target", _resolved)
    monkeypatch.setattr(enforcement.telegram_actions, "ban_member", _ban)

    _cb.telegram.reset()
    try:
        asyncio.run(enforcement._process_run(None, {"id": 7}))
        assert len(claims) == 1
        assert _cb.telegram._half_open_probe_in_flight is False
        assert _cb.telegram.peek_state() is _cb.CircuitState.HALF_OPEN
    finally:
        _cb.telegram.reset()


def test_a_cancelled_card_edit_keeps_another_callers_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancellation of a CLOSED-admitted edit says nothing about recovery."""

    async def _action(task_id: int) -> dict[str, Any]:
        return {"status": "expired"}

    async def _locale(chat_id: int) -> str:
        return "en-US"

    async def _community_locale() -> str:
        return "en-US"

    started = asyncio.Event()

    async def _edit(*args: Any, **kwargs: Any) -> None:
        started.set()
        _cb.telegram._state = _cb.CircuitState.HALF_OPEN
        assert _cb.telegram.try_acquire() is True
        await asyncio.sleep(5)

    async def _release_claim(**kwargs: Any) -> None:
        return None

    monkeypatch.setattr(enforcement.db.notifications_db, "load_task_action", _action)
    monkeypatch.setattr(enforcement.db.groups_db, "get_group_locale", _locale)
    monkeypatch.setattr(
        enforcement.db.settings_db, "get_community_locale", _community_locale
    )
    monkeypatch.setattr("tcbot.notification_worker.edit_rich", _edit)
    monkeypatch.setattr(
        enforcement.db.notifications_db, "release_claim", _release_claim
    )

    task = {
        "id": 1,
        "action_id": 2,
        "chat_id": -3,
        "message_id": 4,
        "attempts": 1,
        "next_retry_at": None,
    }

    async def _main() -> None:
        task_handle = asyncio.create_task(_process_task(None, task))
        await started.wait()
        task_handle.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task_handle

    _cb.telegram.reset()
    try:
        asyncio.run(_main())
        assert _cb.telegram._half_open_probe_in_flight is True
    finally:
        _cb.telegram.reset()

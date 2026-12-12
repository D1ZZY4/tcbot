# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Probe ownership at the durable worker entry points."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pyrogram.errors import AuthKeyDuplicated, SessionRevoked

from tcbot.utils import circuit_breaker as _cb
from tcbot.workers import review_cards
from tcbot.workers.enforcement import core as enforcement
from tcbot.workers.enforcement import releases, reporting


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

    ledger = enforcement.db.moderation_delivery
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

    ledger = enforcement.db.moderation_delivery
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


def test_a_resolve_timeout_defers_the_run_without_cancelling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A transient peer-lookup timeout returns the run for the next tick.

    Production run 696 timed out resolving its target and shipped an ERROR
    report per tick. The worker now defers: no cancellation and no raise,
    so the caller's finally returns the claimed run to the queue.
    """

    async def _action(run_id: int) -> dict[str, Any]:
        return {
            "operation": "apply",
            "action_status": "active",
            "action_type": "ban",
            "target_user_id": 42,
            "has_claimable_target": False,
        }

    async def _timed_out(*_args: Any, **_kwargs: Any) -> None:
        raise TimeoutError("Timed out resolving target user 42 to an addressable peer")

    cancelled: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    async def _cancel(*args: Any, **kwargs: Any) -> None:
        cancelled.append((args, kwargs))

    ledger = enforcement.db.moderation_delivery
    monkeypatch.setattr(ledger, "load_run_action", _action)
    monkeypatch.setattr(ledger, "cancel_run", _cancel)
    monkeypatch.setattr(enforcement.telegram_actions, "resolve_target", _timed_out)

    asyncio.run(enforcement._process_run(None, {"id": 696}))

    assert cancelled == []


def test_a_timed_mute_is_rechecked_before_the_second_chunk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An all-failure first chunk must not let chunk two cross the mute cliff.

    Chunk one times out everywhere (nothing lands, so the historical
    post-chunk re-read is skipped), then the deadline falls inside the
    35-second enforceability floor. The pre-claim recheck must cancel
    before a second claim consumes an attempt or sends a mute Telegram
    would treat as permanent.
    """
    base = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
    expires_at = base + timedelta(seconds=120)
    loads = {"count": 0}

    async def _action(run_id: int) -> dict[str, Any]:
        loads["count"] += 1
        server_now = base if loads["count"] <= 2 else expires_at - timedelta(seconds=10)
        return {
            "operation": "apply",
            "action_status": "active",
            "action_type": "mute",
            "target_user_id": 42,
            "expires_at": expires_at,
            "server_now": server_now,
            "has_claimable_target": False,
        }

    claims: list[int] = []

    async def _claim(run_id: int, limit: int) -> list[dict[str, Any]]:
        claims.append(limit)
        return [
            {"id": i + 1, "chat_id": 100 + i, "attempt_count": 0} for i in range(limit)
        ]

    cancelled: list[tuple[int, dict[str, Any]]] = []

    async def _cancel(run_id: int, **kwargs: Any) -> None:
        cancelled.append((run_id, kwargs))

    async def _complete_target(*_args: Any, **_kwargs: Any) -> bool:
        return True

    async def _report(run_id: int) -> None:
        _ = run_id
        return

    async def _resolved(*_args: Any, **_kwargs: Any) -> None:
        return None

    async def _not_owner(user_id: int, *, fresh: bool) -> bool:
        _ = (user_id, fresh)
        return False

    async def _mute_timeout(*_args: Any, **_kwargs: Any) -> None:
        raise TimeoutError("stall")

    async def _fan(coros: Any, **_kwargs: Any) -> list[Any]:
        return list(await asyncio.gather(*coros, return_exceptions=True))

    ledger = enforcement.db.moderation_delivery
    monkeypatch.setattr(ledger, "load_run_action", _action)
    monkeypatch.setattr(ledger, "claim_targets", _claim)
    monkeypatch.setattr(ledger, "cancel_run", _cancel)
    monkeypatch.setattr(ledger, "complete_target", _complete_target)
    monkeypatch.setattr(ledger, "run_report", _report)
    monkeypatch.setattr(enforcement.db.users_roles, "is_owner", _not_owner)
    monkeypatch.setattr(enforcement.telegram_actions, "resolve_target", _resolved)
    monkeypatch.setattr(enforcement.telegram_actions, "mute_member", _mute_timeout)
    monkeypatch.setattr(enforcement, "fan_out", _fan)

    _cb.telegram.reset()
    try:
        asyncio.run(enforcement._process_run(None, {"id": 696}))
    finally:
        _cb.telegram.reset()

    assert len(claims) == 1
    assert len(cancelled) == 1
    assert "too little time left" in str(cancelled[0][1].get("error_detail") or "")


def test_an_auth_dead_result_parks_and_never_settles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Auth death raises out of settlement so the claim survives for refund."""
    parked: list[BaseException] = []

    async def _park(exc: BaseException) -> bool:
        parked.append(exc)
        return True

    async def _complete(*_args: Any, **_kwargs: Any) -> bool:
        raise AssertionError("auth death must not settle a target")

    monkeypatch.setattr(reporting.db.mtproto, "note_auth_failure", _park)
    monkeypatch.setattr(reporting.moderation_delivery, "complete_target", _complete)

    with pytest.raises(AuthKeyDuplicated):
        asyncio.run(
            reporting._record_target(
                {"id": 1, "attempt_count": 1}, AuthKeyDuplicated("x")
            )
        )

    assert len(parked) == 1


def test_an_auth_dead_release_refunds_instead_of_burning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A parked session hands claim increments back through the refund path."""
    refunded: list[list[tuple[int, int]]] = []
    deferred: list[list[int]] = []

    async def _refund(pairs: Any) -> int:
        refunded.append(list(pairs))
        return len(pairs)

    async def _burn(*_args: Any, **_kwargs: Any) -> int:
        raise AssertionError("auth-dead release must refund, not burn")

    async def _defer(run_ids: Any) -> int:
        deferred.append(list(run_ids))
        return len(run_ids)

    monkeypatch.setattr(releases.db.mtproto, "is_auth_dead", lambda: True)
    monkeypatch.setattr(releases.moderation_delivery, "refund_claimed_targets", _refund)
    monkeypatch.setattr(releases.moderation_delivery, "release_claimed_targets", _burn)
    monkeypatch.setattr(releases.moderation_delivery, "defer_runs", _defer)

    asyncio.run(releases._release_and_defer([(7, 11, 2)], [7]))

    assert refunded == [[(11, 2)]]
    assert deferred == [[7]]


def test_an_auth_dead_preflight_parks_and_defers_without_claiming(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Session death at preflight cancels nothing and claims nothing."""

    async def _action(run_id: int) -> dict[str, Any]:
        return {
            "operation": "apply",
            "action_status": "active",
            "action_type": "ban",
            "target_user_id": 42,
            "has_claimable_target": False,
        }

    async def _revoked(*_args: Any, **_kwargs: Any) -> None:
        raise SessionRevoked("x")

    parked: list[BaseException] = []

    async def _park(exc: BaseException) -> bool:
        parked.append(exc)
        return True

    cancelled: list[Any] = []

    async def _cancel(*args: Any, **kwargs: Any) -> None:
        cancelled.append((args, kwargs))

    async def _claim(*args: Any, **kwargs: Any) -> list[Any]:
        raise AssertionError("auth death at preflight must not claim targets")

    ledger = enforcement.db.moderation_delivery
    monkeypatch.setattr(ledger, "load_run_action", _action)
    monkeypatch.setattr(ledger, "cancel_run", _cancel)
    monkeypatch.setattr(ledger, "claim_targets", _claim)
    monkeypatch.setattr(enforcement.telegram_actions, "resolve_target", _revoked)
    monkeypatch.setattr(enforcement.db.mtproto, "note_auth_failure", _park)

    asyncio.run(enforcement._process_run(None, {"id": 696}))

    assert len(parked) == 1
    assert cancelled == []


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

    monkeypatch.setattr(review_cards.db.notifications_db, "load_task_action", _action)
    monkeypatch.setattr(review_cards.db.groups_db, "get_group_locale", _locale)
    monkeypatch.setattr(
        review_cards.db.settings_db, "get_community_locale", _community_locale
    )
    monkeypatch.setattr("tcbot.workers.review_cards.edit_rich", _edit)
    monkeypatch.setattr(
        review_cards.db.notifications_db, "release_claim", _release_claim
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
        task_handle = asyncio.create_task(review_cards._process_task(None, task))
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

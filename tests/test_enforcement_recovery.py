# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Cancelled enforcement workers return only the claims they still own."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from tcbot.database import moderation_delivery
from tcbot.utils.circuit_breaker import CircuitState
from tcbot.workers.enforcement import core as enforcement
from tests.postgres_support import compile_sql


def test_release_claim_is_target_scoped_and_attempt_fenced() -> None:
    """A stranded claim is released only for the attempt that still owns it."""
    sql = compile_sql(moderation_delivery._RELEASE_CLAIMED)
    assert "t.status = 'in_progress'" in sql
    assert "t.attempt_count = claimed.attempt_count" in sql
    assert "unnest(" in sql
    assert "status = 'failed'" in sql
    assert "t.attempt_count < :max_attempts THEN now()" in sql
    assert "'worker_cancelled'" in sql


def test_release_claim_skips_empty_claims(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[object] = []

    async def _no_call(*args: Any) -> Any:
        calls.append(args)
        return 0

    monkeypatch.setattr(moderation_delivery, "run_transaction", _no_call)
    assert asyncio.run(moderation_delivery.release_claimed_targets([])) == 0
    assert calls == []


def test_run_once_releases_its_claims_on_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    released: list[list[tuple[int, int]]] = []
    deferred: list[list[int]] = []

    async def _requeue() -> None:
        return None

    async def _claim_runs(_limit: int) -> list[dict[str, object]]:
        return [{"id": 7}]

    async def _process(*_args: Any, **kwargs: Any) -> None:
        # * The run claimed one target before the cancellation arrived.
        claims = kwargs["in_flight"]
        claims[3] = (7, 3, 1)
        raise asyncio.CancelledError

    async def _release(claims: Any) -> int:
        released.append(list(claims))
        return len(claims)

    async def _defer(run_ids: Any) -> int:
        deferred.append(list(run_ids))
        return len(run_ids)

    monkeypatch.setattr(moderation_delivery, "requeue_stale_runs", _requeue)
    monkeypatch.setattr(moderation_delivery, "claim_runs", _claim_runs)
    monkeypatch.setattr(moderation_delivery, "defer_runs", _defer)
    monkeypatch.setattr(moderation_delivery, "release_claimed_targets", _release)
    monkeypatch.setattr(enforcement, "_process_run", _process)
    monkeypatch.setattr(
        enforcement,
        "_cb",
        SimpleNamespace(telegram=SimpleNamespace(state=CircuitState.CLOSED)),
    )

    bot = SimpleNamespace()
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(enforcement.run_once(bot))  # type: ignore[arg-type]
    assert released == [[(3, 1)]]
    assert deferred == [[7]]

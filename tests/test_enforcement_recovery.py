# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Cancelled enforcement workers must return their claims to the queue."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from tcbot.database import enforcement_ledger, enforcement_recovery
from tcbot.modules.helper.pipelines import moderation_enforcement
from tcbot.utils.circuit_breaker import CircuitState
from tests.postgres_support import compile_sql


def test_release_claim_uses_a_legal_target_transition() -> None:
    """A stranded in_progress target becomes failed with a due retry."""
    sql = compile_sql(enforcement_recovery._RELEASE_CLAIMED)
    assert "t.status = 'in_progress'" in sql
    assert "status = 'failed'" in sql
    assert "t.attempt_count < :max_attempts THEN now()" in sql
    assert "'worker_cancelled'" in sql


def test_release_claim_skips_empty_run_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[object] = []

    async def _no_call(*args: Any) -> Any:
        calls.append(args)
        return 0

    monkeypatch.setattr(enforcement_recovery, "run_transaction", _no_call)
    assert asyncio.run(enforcement_recovery.release_claimed_targets([0, -1])) == 0
    assert calls == []


def test_run_once_releases_claims_on_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    released: list[list[int]] = []
    deferred: list[list[int]] = []

    async def _requeue() -> None:
        return None

    async def _claim_runs(_limit: int) -> list[dict[str, object]]:
        return [{"id": 7}]

    async def _process(*_args: Any, **_kwargs: Any) -> None:
        raise asyncio.CancelledError

    async def _release(run_ids: list[int]) -> int:
        released.append(list(run_ids))
        return 1

    async def _defer(run_ids: list[int]) -> int:
        deferred.append(list(run_ids))
        return 1

    monkeypatch.setattr(enforcement_ledger, "requeue_stale_runs", _requeue)
    monkeypatch.setattr(enforcement_ledger, "claim_runs", _claim_runs)
    monkeypatch.setattr(enforcement_ledger, "defer_runs", _defer)
    # * The worker owns a direct import, so patch that reference, not the
    # * owning module's attribute.
    monkeypatch.setattr(moderation_enforcement, "release_claimed_targets", _release)
    monkeypatch.setattr(moderation_enforcement, "_process_run", _process)
    monkeypatch.setattr(
        moderation_enforcement,
        "_cb",
        SimpleNamespace(telegram=SimpleNamespace(state=CircuitState.CLOSED)),
    )

    bot = SimpleNamespace()
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(moderation_enforcement.run_once(bot))  # type: ignore[arg-type]
    assert released == [[7]]
    assert deferred == [[7]]

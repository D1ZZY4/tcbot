# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Enforcement targets must exclude inactive chats other than the primary group."""

from __future__ import annotations

import asyncio
import dataclasses
from typing import Any

import pytest

from tcbot import cfg
from tcbot.database import moderation_delivery
from tcbot.database.moderation_delivery_sql import _TARGET_CLAIM
from tests.postgres_support import compile_sql


def test_queue_run_filters_inactive_non_primary_targets(
    monkeypatch: Any,
) -> None:
    """A stale callback origin in a disconnected chat must not be queued."""
    executed: list[tuple[str, dict[str, Any]]] = []

    class _Result:
        def first(self) -> tuple[int]:
            return (5,)

    class _Session:
        async def execute(self, stmt: Any, params: dict[str, Any] | None = None) -> Any:
            executed.append((str(stmt), params or {}))
            return _Result()

        async def scalar(self, stmt: Any, params: dict[str, Any] | None = None) -> int:
            return 5

    monkeypatch.setattr(
        moderation_delivery, "cfg", dataclasses.replace(cfg, main_group=-100)
    )

    asyncio.run(
        moderation_delivery.queue_run(
            _Session(),  # type: ignore[arg-type]
            action_id=1,
            operation="apply",
            idempotency_key="scope-test",
            requested_by_user_id=None,
            chat_ids=[-100, -200, 0],
        )
    )

    target_sql, target_params = executed[-1]
    assert "cc.is_active OR cc.chat_id = :primary_chat_id" in target_sql
    assert target_params["primary_chat_id"] == -100
    assert target_params["chat_ids"] == [-100, -200]


def test_pending_claim_requires_a_connected_chat() -> None:
    """A group that left after queueing must not receive a pending target."""
    sql = compile_sql(_TARGET_CLAIM)
    pending = sql.index("status = 'pending'")
    assert sql.index("cc.is_active") < pending
    assert sql.count("cc.is_active") >= 2


def test_queue_run_refuses_a_terminal_cancelled_run() -> None:
    """A cancelled run cannot own new durable work."""

    class _Empty:
        def first(self) -> None:
            return None

    class _Existing:
        def mappings(self) -> _Existing:
            return self

        def first(self) -> dict[str, object]:
            return {"id": 5, "status": "cancelled"}

    class _Session:
        def __init__(self) -> None:
            self.calls = 0

        async def execute(
            self, _stmt: Any, _params: dict[str, Any] | None = None
        ) -> Any:
            self.calls += 1
            return _Empty() if self.calls == 1 else _Existing()

    with pytest.raises(RuntimeError, match="already cancelled"):
        asyncio.run(
            moderation_delivery.queue_run(
                _Session(),  # type: ignore[arg-type]
                action_id=1,
                operation="apply",
                idempotency_key="terminal-test",
                requested_by_user_id=None,
                chat_ids=(-100,),
            )
        )

# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""The background database lane bounds harvest work without starving handlers.

Lane holders are synchronized on events, never sleeps: the test fills the
lane, proves a background call drops while an interactive db_call still
completes, then releases everything.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from tcbot import cfg
from tcbot.database import engine as engine_mod
from tcbot.database import users_cache
from tcbot.modules.helper.extraction import refresh as refresh_mod


def _lane_size() -> int:
    return max(1, (cfg.db_pool_size + cfg.db_max_overflow) // 5)


async def _immediate() -> int:
    return 1


@pytest.mark.asyncio
async def test_a_free_lane_runs_the_operation() -> None:
    acquired, value = await engine_mod.try_db_call(_immediate)
    assert acquired is True
    assert value == 1


@pytest.mark.asyncio
async def test_a_saturated_lane_drops_background_but_not_interactive() -> None:
    lane = engine_mod._background_lane()
    for _ in range(_lane_size()):
        await lane.acquire()
    try:
        acquired, value = await asyncio.wait_for(
            engine_mod.try_db_call(_immediate, lane_timeout_s=0.05), timeout=2
        )
        assert acquired is False
        assert value is None
        # * Interactive work never takes the lane and completes at once.
        assert await engine_mod.db_call(_immediate) == 1
    finally:
        for _ in range(_lane_size()):
            lane.release()


@pytest.mark.asyncio
async def test_lane_holders_never_exceed_the_lane_size() -> None:
    release = asyncio.Event()
    state = {"active": 0, "peak": 0}

    async def _hold() -> int:
        state["active"] += 1
        state["peak"] = max(state["peak"], state["active"])
        try:
            await release.wait()
        finally:
            state["active"] -= 1
        return 1

    async def _run_all() -> list[tuple[bool, int | None]]:
        return await asyncio.gather(
            *(engine_mod.try_db_call(_hold, lane_timeout_s=5.0) for _ in range(20))
        )

    task = asyncio.create_task(_run_all())
    try:
        for _ in range(1000):
            if state["active"] >= _lane_size():
                break
            await asyncio.sleep(0)
        assert state["active"] == _lane_size()
        release.set()
        results = await asyncio.wait_for(task, timeout=5)
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)

    assert state["peak"] == _lane_size()
    assert results == [(True, 1)] * 20


@pytest.mark.asyncio
async def test_a_nested_call_skips_the_lane() -> None:
    """Inside a db_call operation the lane is bypassed, never queued on."""
    lane = engine_mod._background_lane()
    for _ in range(_lane_size()):
        await lane.acquire()

    async def _inside() -> tuple[bool, int | None]:
        return await engine_mod.try_db_call(_immediate, lane_timeout_s=0.01)

    try:
        inside = await asyncio.wait_for(engine_mod.db_call(_inside), timeout=2)
    finally:
        for _ in range(_lane_size()):
            lane.release()
    assert inside == (True, 1)


@pytest.mark.asyncio
async def test_a_dropped_background_read_skips_the_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Lane saturation drops the whole background refresh quietly."""

    async def _drop(*args: Any, **kwargs: Any) -> tuple[bool, None]:
        _ = (args, kwargs)
        return False, None

    async def _boom(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a dropped lane must not reach the database")

    monkeypatch.setattr(refresh_mod, "try_db_call", _drop)
    monkeypatch.setattr(users_cache, "get_user", _boom)

    result = await refresh_mod.sync_user_identity(
        SimpleNamespace(),  # type: ignore[arg-type]
        42,
        background=True,
    )
    assert result == ("", None, None)


@pytest.mark.asyncio
async def test_a_dropped_harvest_write_is_reported_as_skipped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A saturated lane drops the harvest write without touching the DB."""

    async def _drop(*args: Any, **kwargs: Any) -> tuple[bool, None]:
        _ = (args, kwargs)
        return False, None

    async def _boom(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a dropped lane must not reach the database")

    monkeypatch.setattr(users_cache, "try_db_call", _drop)
    monkeypatch.setattr(users_cache, "upsert_user", _boom)

    written = await users_cache.harvest_user_identity(
        987654, "someone", "Someone", background=True
    )
    assert written is False

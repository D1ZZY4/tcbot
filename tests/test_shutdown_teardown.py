# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Shutdown must close every client even when one step reports cancellation."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from tcbot import __main__ as main_mod
from tcbot.database import mtproto as mtproto_mod
from tcbot.database import redis_client
from tcbot.database import scheduler as sched_mod
from tcbot.modules.helper.extraction import refresh as identity_refresh
from tcbot.modules.helper.pipelines import connect_common
from tcbot.modules.helper.pipelines.errors import report as error_reporter


def _stub_shutdown_steps(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replace every drain with a no-op, leaving the final teardown under test."""

    async def _noop(*args: Any, **kwargs: Any) -> None:
        _ = (args, kwargs)
        return

    no_drain = SimpleNamespace(drain=_noop)
    monkeypatch.setattr(main_mod, "shutdown_dispatcher", _noop)
    monkeypatch.setattr(sched_mod, "stop", _noop)
    monkeypatch.setattr(main_mod, "_asyncio_report_tasks", no_drain)
    monkeypatch.setattr(identity_refresh, "identity_refresh_tasks", no_drain)
    monkeypatch.setattr(connect_common, "harvest_tasks", no_drain)
    monkeypatch.setattr(main_mod, "drain_proof_sessions", _noop)
    monkeypatch.setattr(main_mod, "drain_enforcement_releases", _noop)
    monkeypatch.setattr(main_mod, "drain_review_card_releases", _noop)
    monkeypatch.setattr(error_reporter, "drain_pending", _noop)
    monkeypatch.setattr(main_mod, "_member_cache_tasks", no_drain)
    monkeypatch.setattr(main_mod, "_startup_tasks", no_drain)
    monkeypatch.setattr(main_mod, "drain_redis_mutations", _noop)


def test_database_closes_after_a_cancelled_shutdown_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancelled step propagates only after the database connection is closed."""
    _stub_shutdown_steps(monkeypatch)
    closed: list[bool] = []

    async def _cancelled_close() -> Any:
        raise asyncio.CancelledError()

    async def _close_database() -> None:
        closed.append(True)

    monkeypatch.setattr(redis_client, "close", _cancelled_close)
    monkeypatch.setattr(mtproto_mod, "stop", _cancelled_close)
    monkeypatch.setattr(main_mod, "close_database", _close_database)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(main_mod._shutdown_subsystems())

    assert closed == [True]


def test_clients_close_when_an_early_drain_is_cancelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A second cancellation during a drain must not skip client disposal."""
    _stub_shutdown_steps(monkeypatch)
    closed: list[str] = []

    async def _cancelled_drain() -> None:
        raise asyncio.CancelledError()

    async def _close(name: str) -> None:
        closed.append(name)

    async def _close_redis() -> None:
        await _close("redis")

    async def _close_mtproto() -> None:
        await _close("mtproto")

    async def _close_database() -> None:
        await _close("database")

    monkeypatch.setattr(main_mod, "shutdown_dispatcher", _cancelled_drain)
    monkeypatch.setattr(redis_client, "close", _close_redis)
    monkeypatch.setattr(mtproto_mod, "stop", _close_mtproto)
    monkeypatch.setattr(main_mod, "close_database", _close_database)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(main_mod._shutdown_subsystems())

    assert closed == ["mtproto", "redis", "database"]


def test_database_closes_when_disposal_task_is_cancelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A second cancellation during client disposal must still close the DB."""
    _stub_shutdown_steps(monkeypatch)
    closed: list[bool] = []
    disposal_started = asyncio.Event()

    async def _slow_close() -> None:
        disposal_started.set()
        await asyncio.sleep(10)

    async def _close_database() -> None:
        closed.append(True)

    monkeypatch.setattr(redis_client, "close", _slow_close)
    monkeypatch.setattr(mtproto_mod, "stop", _slow_close)
    monkeypatch.setattr(main_mod, "close_database", _close_database)

    async def _run() -> None:
        task = asyncio.create_task(main_mod._shutdown_subsystems())
        await disposal_started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(_run())

    assert closed == [True]


def test_remaining_drains_run_after_an_early_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancellation must not abandon the rest of the teardown sequence."""
    _stub_shutdown_steps(monkeypatch)
    reached: list[str] = []

    async def _track(name: str) -> None:
        reached.append(name)

    async def _stop() -> None:
        await _track("mtproto")

    async def _cancelled_dispatcher() -> None:
        await _track("dispatcher")
        raise asyncio.CancelledError()

    async def _proof() -> None:
        await _track("proof")

    async def _reports() -> None:
        await _track("reports")

    async def _close_redis() -> None:
        await _track("redis")

    async def _close_database() -> None:
        await _track("database")

    monkeypatch.setattr(mtproto_mod, "stop", _stop)
    monkeypatch.setattr(main_mod, "shutdown_dispatcher", _cancelled_dispatcher)
    monkeypatch.setattr(main_mod, "drain_proof_sessions", _proof)
    monkeypatch.setattr(error_reporter, "drain_pending", _reports)
    monkeypatch.setattr(redis_client, "close", _close_redis)
    monkeypatch.setattr(main_mod, "close_database", _close_database)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(main_mod._shutdown_subsystems())

    # * Proof flushes and report deliveries need the connected client, so
    # * they drain before the MTProto client is stopped.
    assert reached == [
        "proof",
        "reports",
        "mtproto",
        "dispatcher",
        "redis",
        "database",
    ]


def test_claim_release_drains_run_before_the_database_closes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Detached worker claim releases drain while the database is still open."""
    _stub_shutdown_steps(monkeypatch)
    reached: list[str] = []

    async def _track(name: str) -> None:
        reached.append(name)

    async def _enforcement_releases() -> None:
        await _track("enforcement-releases")

    async def _review_releases() -> None:
        await _track("review-releases")

    async def _close_database() -> None:
        await _track("database")

    monkeypatch.setattr(main_mod, "drain_enforcement_releases", _enforcement_releases)
    monkeypatch.setattr(main_mod, "drain_review_card_releases", _review_releases)
    monkeypatch.setattr(main_mod, "close_database", _close_database)

    asyncio.run(main_mod._shutdown_subsystems())

    assert reached == ["enforcement-releases", "review-releases", "database"]

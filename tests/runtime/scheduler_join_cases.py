# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Scheduler shutdown joins in-flight jobs instead of abandoning them.

The library asyncio executor cancels job futures on shutdown but never
joins them, and its shutdown ignores the wait flag. These tests pin the
tcbot tracking executor and the bounded join that run a cancelled job's
cleanup to completion before shutdown returns.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from apscheduler.executors.asyncio import AsyncIOExecutor
from apscheduler.jobstores.memory import MemoryJobStore
from apscheduler.schedulers.asyncio import AsyncIOScheduler

scheduler_mod = importlib.import_module("tcbot.database.scheduler")


def _scheduler(executor: scheduler_mod._TrackingExecutor) -> AsyncIOScheduler:
    return AsyncIOScheduler(
        executors={"default": executor},
        jobstores={"default": MemoryJobStore()},
        timezone=UTC,
    )


async def _start_blocked_job(
    scheduler: AsyncIOScheduler,
    func: Any,
) -> asyncio.Event:
    started = asyncio.Event()
    scheduler.add_job(
        func,
        args=(started,),
        id="blocked",
        trigger="date",
        run_date=datetime.now(UTC) + timedelta(milliseconds=50),
        max_instances=1,
    )
    scheduler.start()
    await asyncio.wait_for(started.wait(), timeout=2)
    return started


@pytest.mark.asyncio
async def test_the_tracking_executor_mirrors_inflight_futures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A submitted job lands in inflight and leaves it when done."""
    executor = scheduler_mod._TrackingExecutor()
    scheduler = _scheduler(executor)
    blocker = asyncio.Event()

    async def _blocked(started: asyncio.Event) -> None:
        started.set()
        await blocker.wait()

    try:
        await _start_blocked_job(scheduler, _blocked)
        assert len(executor.inflight) == 1
        blocker.set()
        for _ in range(50):
            if not executor.inflight:
                break
            await asyncio.sleep(0)
        assert executor.inflight == set()
    finally:
        with contextlib.suppress(Exception):
            scheduler.shutdown(wait=False)


@pytest.mark.asyncio
async def test_the_join_waits_for_a_cancelled_jobs_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelled job finally blocks finish before the join returns."""
    executor = scheduler_mod._TrackingExecutor()
    scheduler = _scheduler(executor)
    blocker = asyncio.Event()
    cleaned = asyncio.Event()

    async def _blocked(started: asyncio.Event) -> None:
        started.set()
        try:
            await blocker.wait()
        finally:
            cleaned.set()

    monkeypatch.setattr(scheduler_mod, "_job_executor", executor)
    try:
        await _start_blocked_job(scheduler, _blocked)
        scheduler.shutdown(wait=False)
        await asyncio.wait_for(
            scheduler_mod._join_inflight_jobs(first_timeout=1.0, grace_timeout=0.5),
            timeout=3,
        )
        assert cleaned.is_set()
        assert executor.inflight == set()
    finally:
        with contextlib.suppress(Exception):
            scheduler.shutdown(wait=False)


@pytest.mark.asyncio
async def test_the_join_is_bounded_when_a_job_suppresses_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A job swallowing both cancels survives, but the join still returns."""
    executor = scheduler_mod._TrackingExecutor()
    scheduler = _scheduler(executor)
    blocker = asyncio.Event()

    async def _stubborn(started: asyncio.Event) -> None:
        started.set()
        for _ in range(2):
            with contextlib.suppress(asyncio.CancelledError):
                await blocker.wait()
        await blocker.wait()

    monkeypatch.setattr(scheduler_mod, "_job_executor", executor)
    try:
        await _start_blocked_job(scheduler, _stubborn)
        future = next(iter(executor.inflight))
        scheduler.shutdown(wait=False)
        await asyncio.wait_for(
            scheduler_mod._join_inflight_jobs(first_timeout=0.2, grace_timeout=0.2),
            timeout=2,
        )
        assert not future.done()
        future.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await future
    finally:
        blocker.set()
        with contextlib.suppress(Exception):
            scheduler.shutdown(wait=False)


@pytest.mark.asyncio
async def test_the_join_returns_promptly_with_no_jobs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The common path adds no latency when nothing is in flight."""
    monkeypatch.setattr(scheduler_mod, "_job_executor", None)
    await asyncio.wait_for(scheduler_mod._join_inflight_jobs(), timeout=1)


def test_the_tracking_surface_matches_the_pinned_library() -> None:
    """The diff tracking relies on the executor pending-futures surface.

    The pin is APScheduler 3.11.3; if an upgrade changes the submission
    surface this fails loudly instead of silently losing job tracking.
    """
    executor = scheduler_mod._TrackingExecutor()
    assert isinstance(executor, AsyncIOExecutor)
    assert "_do_submit_job" in scheduler_mod._TrackingExecutor.__dict__
    assert callable(AsyncIOExecutor._do_submit_job)

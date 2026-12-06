# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Lifecycle owner for fire-and-forget background tasks."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from tcbot.utils.logger import get_logger
from tcbot.utils.time_and_date import monotonic

if TYPE_CHECKING:
    from collections.abc import Coroutine
    from typing import Any

log = get_logger(__name__)

# * Default drain budget. Long enough for a slow Telegram call to finish,
# * short enough to keep the shutdown bounded.
DEFAULT_DRAIN_TIMEOUT_S: float = 5.0


class TaskTracker:
    """Owns a set of fire-and-forget tasks and drains them at shutdown.

    Single owner for the "schedule background work and collect it at
    shutdown" pattern. A tracker keeps a strong reference to every task it
    schedules so the garbage collector cannot drop a running coroutine, and
    it releases them in one place instead of every owner exposing its own
    drain helper.
    """

    __slots__ = ("_label", "_tasks")

    def __init__(self, label: str) -> None:
        """Create a tracker whose drain is reported under *label*."""
        self._label = label
        self._tasks: set[asyncio.Task[None]] = set()

    @property
    def label(self) -> str:
        """The label used in the drain log lines."""
        return self._label

    @property
    def pending(self) -> int:
        """How many tracked tasks have not finished yet."""
        return sum(1 for task in self._tasks if not task.done())

    def spawn(self, coro: Coroutine[Any, Any, None]) -> bool:
        """Schedule *coro* and track it until it finishes.

        Returns ``False`` when no event loop is running. The coroutine is
        closed in that case so it never leaks as a never-awaited object.
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            coro.close()
            log.debug("%s task skipped: no running event loop.", self._label)
            return False
        task = loop.create_task(coro, name=f"tcbot.tracked.{self._label}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        task.add_done_callback(self._log_failure)
        return True

    def _log_failure(self, task: asyncio.Task[None]) -> None:
        """Retrieve a failed task's exception so asyncio stays quiet.

        An unretrieved task exception is reported by asyncio as "Task
        exception was never retrieved" through the root logger, which would
        re-enter the reporting loop that produced it.
        """
        if task.cancelled():
            return
        exc = task.exception()
        if exc is None:
            return
        log.warning("%s task failed: %s", self._label, exc, exc_info=exc)

    async def drain(
        self, *, timeout: float = DEFAULT_DRAIN_TIMEOUT_S, cancel: bool = True
    ) -> None:
        """Await the tracked tasks; cancel leftovers only when asked.

        Waits up to *timeout* seconds for the in-flight work. Best-effort
        trackers pass ``cancel=True`` so no task outlives loop teardown.
        Deliveries that must not be dropped pass ``cancel=False`` and are
        left running, matching the cross-thread shutdown path.
        """
        # * Both phases re-snapshot until their budget ends, so work spawned
        # * while draining is drained too instead of slipping past a single
        # * snapshot. asyncio.wait() leaves pending tasks running on timeout;
        # * wait_for() would cancel them and then wait indefinitely for that
        # * cancellation, which a task suppressing one CancelledError can
        # * stretch forever. Shield both waits so a second cancellation
        # * during shutdown cannot skip the cancel-pending branch.
        cancelled: asyncio.CancelledError | None = None

        async def _wait_phase(budget_deadline: float) -> list[asyncio.Task[None]]:
            nonlocal cancelled
            while True:
                live = [task for task in list(self._tasks) if not task.done()]
                if not live:
                    return live
                remaining = budget_deadline - monotonic()
                if remaining <= 0:
                    return live
                try:
                    await asyncio.shield(asyncio.wait(live, timeout=remaining))
                except asyncio.CancelledError as exc:
                    if cancelled is None:
                        cancelled = exc

        pending = await _wait_phase(monotonic() + timeout)
        if not pending:
            if cancelled is not None:
                raise cancelled
            return
        if not cancel:
            log.debug(
                "%s: %d task(s) still running after %.1fs; leaving them.",
                self._label,
                len(pending),
                timeout,
            )
            if cancelled is not None:
                raise cancelled
            return
        log.debug(
            "%s: %d task(s) still running after %.1fs; cancelling.",
            self._label,
            len(pending),
            timeout,
        )
        for task in pending:
            task.cancel()
        pending = await _wait_phase(monotonic() + timeout)
        if pending:
            # * A task suppressing cancellation outlives every bounded join.
            # * Surface it at warning level: loop teardown will cancel it,
            # * and the label names the owner that must answer for it.
            log.warning(
                "%s: %d task(s) survived cancellation; leaving them.",
                self._label,
                len(pending),
            )
        if cancelled is not None:
            raise cancelled

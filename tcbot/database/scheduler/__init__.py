# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Persistent moderation scheduler: APScheduler lifecycle.

The job functions live in :mod:`tcbot.database.scheduler.jobs`; the job
store construction and its pre-load purge live in
:mod:`tcbot.database.scheduler.jobstore`; the persisted schedule catalog
and its reconciliation live in :mod:`tcbot.database.scheduler.catalog`.
This module owns only the scheduler lifecycle: the background task, its
readiness and fatal signals, and start/stop.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import functools
from typing import TYPE_CHECKING, Any

from apscheduler.executors.asyncio import AsyncIOExecutor
from apscheduler.jobstores.sqlalchemy import SQLAlchemyJobStore
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from tcbot.database.scheduler.catalog import (
    _SCHEDULER_TIMEZONE,
    _reconcile_schedules,
)
from tcbot.database.scheduler.jobstore import _JOBSTORE_ALIAS, _build_job_store
from tcbot.utils.logger import get_logger

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    AsyncJob = Callable[[], Awaitable[None]]

log = get_logger(__name__)

# * Dotted import paths persisted in the job store must resolve to the current
# * callable owner. A row that still names a retired module is purged before
# * the scheduler starts, so it can never be loaded or leave a stale schedule.
_scheduler: AsyncIOScheduler | None = None
_job_executor: _TrackingExecutor | None = None
_sched_task: asyncio.Task[None] | None = None
_sched_ready: asyncio.Event | None = None
_sched_stop: asyncio.Event | None = None
_sched_error: BaseException | None = None
_sched_fatal: asyncio.Event | None = None
_sched_fatal_reason: str = ""
_sched_stopping: bool = False

# * Maximum seconds to wait for the scheduler background task to exit cleanly
# * before declaring it stuck. Ten seconds is the bot's shutdown grace window.
_STOP_TIMEOUT_S: float = 10.0

# * Bounded join for in-flight jobs at shutdown. The library executor cancels
# * job futures on shutdown but never joins them (its shutdown is synchronous
# * and ignores the wait flag), so tcbot joins through its own tracking
# * executor below. Both phases together stay inside _STOP_TIMEOUT_S: the
# * first window lets cancelled jobs run their cleanup, the second covers
# * survivors that suppressed one cancellation.
_JOB_JOIN_TIMEOUT_S: float = 5.0
_JOB_JOIN_GRACE_S: float = 2.0

# * Maximum seconds to wait for the scheduler to become ready. The job store
# * reaches PostgreSQL over the network, so a slow or cold pooler (a remote
# * Supabase instance answers a checkout in roughly half a second) must not
# * turn an otherwise healthy boot into a crash loop. The work itself is
# * bounded by the job-store pool timeouts, so this is a safety net rather
# * than the normal path.
_STARTUP_TIMEOUT_S: float = 30.0

# * Dedicated worker for the blocking job-store calls. The event loop's
# * default executor is shared with other blocking work, and a speed test
# * holds one of its threads for the whole measurement, so the scheduler
# * must not queue behind it.
_scheduler_executor: concurrent.futures.ThreadPoolExecutor | None = None


def _scheduler_pool() -> concurrent.futures.ThreadPoolExecutor:
    """Return the dedicated scheduler worker, creating it on first use."""
    global _scheduler_executor
    if _scheduler_executor is None:
        _scheduler_executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="tcbot-scheduler"
        )
    return _scheduler_executor


def _release_scheduler_executor() -> None:
    """Release the dedicated worker exactly once on any lifecycle exit."""
    global _scheduler_executor
    executor, _scheduler_executor = _scheduler_executor, None
    if executor is not None:
        executor.shutdown(wait=False)


class _TrackingExecutor(AsyncIOExecutor):
    """AsyncIO executor that remembers every in-flight job future.

    The library executor tracks submitted futures in ``_pending_futures``
    only to cancel them on shutdown; nothing ever joins them, so a job
    that ignores or outlives its cancellation used to survive into event
    loop teardown, after the database engine was already disposed. This
    subclass mirrors that set into ``inflight`` without changing submit
    or event semantics: the difference before and after the library
    submit is exactly the future this submission created.

    A synchronous job runs in a thread through ``run_in_executor``; once
    running it cannot be cancelled, so the join can only bound the wait
    for it, never force it to stop. Every catalog job is a coroutine
    function today.
    """

    def __init__(self) -> None:
        super().__init__()
        self.inflight: set[asyncio.Future[Any]] = set()

    def _do_submit_job(self, job: Any, run_times: Any) -> None:
        before = set(self._pending_futures)
        super()._do_submit_job(job, run_times)
        for future in self._pending_futures - before:
            self.inflight.add(future)
            future.add_done_callback(self.inflight.discard)


async def _join_inflight_jobs(
    *,
    first_timeout: float = _JOB_JOIN_TIMEOUT_S,
    grace_timeout: float = _JOB_JOIN_GRACE_S,
) -> None:
    """Wait for running jobs to unwind after the executor cancelled them.

    Two shielded phases against remaining budgets, mirroring the claim
    release drain: wait, cancel survivors, wait again, then warn. A
    cancellation arriving during the join is remembered and re-raised
    after cleanup, so job ``finally`` blocks (which spawn the shielded
    claim releases the main shutdown drains afterwards) always run.
    """
    executor = _job_executor
    if executor is None or not executor.inflight:
        return
    loop = asyncio.get_running_loop()
    cancelled: asyncio.CancelledError | None = None

    async def _wait_until(bound: float) -> None:
        nonlocal cancelled
        while executor.inflight:
            live = [future for future in list(executor.inflight) if not future.done()]
            if not live:
                return
            remaining = bound - loop.time()
            if remaining <= 0:
                return
            try:
                await asyncio.shield(asyncio.wait(live, timeout=remaining))
            except asyncio.CancelledError as exc:
                if cancelled is None:
                    cancelled = exc

    await _wait_until(loop.time() + first_timeout)
    if executor.inflight:
        for future in list(executor.inflight):
            future.cancel()
        await _wait_until(loop.time() + grace_timeout)
        if executor.inflight:
            log.warning(
                "Scheduler jobs survived cancellation at shutdown; "
                "leaving %d job(s) to loop teardown.",
                len(executor.inflight),
            )
    if cancelled is not None:
        raise cancelled


async def _scheduler_background(
    database_url: str,
    *,
    database_jobs_in_pg_cron: bool,
    enforcement_job: AsyncJob | None,
    notification_job: AsyncJob | None,
) -> None:
    """Long-running background task that owns the AsyncIOScheduler lifecycle.

    Starts the scheduler, reconciles the persisted schedules, then waits for
    the stop event before shutting the scheduler down.
    """
    global _scheduler, _job_executor, _sched_error
    # * The job store builds its own synchronous engine, so it needs the
    # * same TLS trust as the main client: without the certifi bundle an
    # * Atlas handshake fails with CERTIFICATE_VERIFY_FAILED on sandboxes
    # * whose system CA store is stale.
    # * The constructor also performs the blocking DNS lookup, so it runs
    # * on a worker thread instead of stalling the event loop.
    loop = asyncio.get_running_loop()
    scheduler: AsyncIOScheduler | None = None
    store: SQLAlchemyJobStore | None = None
    started = False
    adopted = False

    def _dispose_orphan_store(
        future: concurrent.futures.Future[SQLAlchemyJobStore],
    ) -> None:
        """Close a store that finishes after its awaiting task was cancelled."""
        if adopted or future.cancelled():
            return
        try:
            built = future.result()
        except BaseException:
            return
        with contextlib.suppress(Exception):
            built.shutdown()

    try:
        # * Attach the guard to the concurrent future: the asyncio wrapper is
        # * cancelled with the awaiting task and never observes the result.
        build_task = _scheduler_pool().submit(_build_job_store, database_url)
        build_task.add_done_callback(_dispose_orphan_store)
        store = await asyncio.wrap_future(build_task)
        adopted = True
        # * The loop is bound explicitly so the scheduler can be started from
        # * a worker thread: APScheduler would otherwise call
        # * get_running_loop() there and fail.
        if store is None:
            raise RuntimeError("The scheduler job store was not built.")
        _job_executor = _TrackingExecutor()
        scheduler = AsyncIOScheduler(
            event_loop=asyncio.get_running_loop(),
            executors={"default": _job_executor},
            jobstores={_JOBSTORE_ALIAS: store},
            timezone=_SCHEDULER_TIMEZONE,
        )
        _scheduler = scheduler
        # * The scheduler starts on the event loop: it arms its own timer
        # * with loop.call_later, which is not thread-safe. Starting it on
        # * a worker thread would mutate the loop's timer heap while the
        # * loop is popping from it. The job table was already created on
        # * the worker thread, so start() touches no database. It starts
        # * paused: persisted jobs that are already due must not fire
        # * before reconciliation has removed the stale ones.
        scheduler.start(paused=True)
        started = True
        # * The job store performs blocking database calls (table creation,
        # * job insert/update/lookup) and every one of them would otherwise
        # * stall the event loop for the whole server-selection timeout while
        # * the database is unreachable, freezing every handler with it.
        await loop.run_in_executor(
            _scheduler_pool(),
            functools.partial(
                _reconcile_schedules,
                scheduler,
                store,
                database_jobs_in_pg_cron=database_jobs_in_pg_cron,
                enforcement_job=enforcement_job,
                notification_job=notification_job,
            ),
        )
        if _sched_ready is None:
            raise RuntimeError(
                "_sched_ready event not initialised before _scheduler_background ran"
            )
        if _sched_stop is None:
            raise RuntimeError(
                "_sched_stop event not initialised before _scheduler_background ran"
            )
        scheduler.resume()
        # Signal readiness only after the recurring schedules are registered
        # and the scheduler has accepted background execution.
        _sched_ready.set()
        await _sched_stop.wait()
        scheduler.shutdown(wait=False)
        started = False
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.exception("APScheduler background task crashed.")
        # * Module-level global: a local assignment here would leave the
        # * startup check reading a stale None and the bot would boot with a
        # * dead scheduler and a "ready" log line.
        _sched_error = exc
        was_ready = _sched_ready is not None and _sched_ready.is_set()
        if _sched_ready is not None and not was_ready:
            _sched_ready.set()  # unblock start() so it doesn't hang forever
        elif was_ready and not _sched_stopping:
            # * A crash after readiness must stop the process: polling on
            # * with a dead scheduler silently drops every scheduled sweep.
            _signal_fatal(f"APScheduler background task crashed: {exc!r}")
    finally:
        # * A crash or cancellation past start() must still release the
        # * scheduler and its synchronous engine; otherwise the process
        # * leaks both while reporting itself stopped.
        if started and scheduler is not None:
            with contextlib.suppress(Exception):
                scheduler.shutdown(wait=False)
        # * Join the jobs the shutdown above cancelled before the job
        # * store (and, at process shutdown, the database pool behind it)
        # * closes: a job abandoned mid-cleanup would write against a
        # * closing engine. The join is shielded, so a caller cancellation
        # * still lets every ``finally`` run before it propagates.
        await _join_inflight_jobs()
        if store is not None:
            # * APScheduler defers its own job-store shutdown to a loop
            # * callback. Dispose the engine here so a fast loop teardown
            # * cannot leave the store's pool alive.
            with contextlib.suppress(Exception):
                store.shutdown()
        _scheduler = None
        log.info("APScheduler background task exited.")


# ──────────────────────────── Lifecycle ──────────────────────────── #


def _signal_fatal(reason: str) -> None:
    """Record a post-readiness scheduler death for the polling supervisor."""
    global _sched_fatal, _sched_fatal_reason
    _sched_fatal_reason = reason
    if _sched_fatal is None:
        _sched_fatal = asyncio.Event()
    _sched_fatal.set()


async def wait_for_fatal() -> str:
    """Wait until the scheduler dies after becoming ready; return the reason.

    The polling lifecycle races this against the Kurigram idle task so a
    dead scheduler exits the process non-zero instead of leaving commands
    running while every scheduled sweep silently stops.
    """
    global _sched_fatal
    if _sched_fatal is None:
        _sched_fatal = asyncio.Event()
    await _sched_fatal.wait()
    return _sched_fatal_reason


def _scheduler_task_done(task: asyncio.Task[None]) -> None:
    """Release a retained scheduler task reference and observe its outcome."""
    global _sched_task
    if _sched_task is task:
        _sched_task = None
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        log.error("APScheduler background task failed: %s", exc, exc_info=exc)
        # * An exception escaping the background loop past readiness is the
        # * same fatal transition the crash handler signals.
        if _sched_ready is not None and _sched_ready.is_set() and not _sched_stopping:
            _signal_fatal(f"APScheduler background task failed: {exc!r}")


def _reset_scheduler_globals() -> None:
    """Clear the lifecycle state and release the dedicated executor.

    This is synchronous on purpose: no cancellation can interrupt it partway
    through, so a second cancellation during shutdown cannot leave a stale
    task reference or a live worker thread for the next ``start()``.
    """
    global _sched_task, _sched_ready, _sched_stop, _sched_error
    global _sched_fatal, _sched_fatal_reason, _sched_stopping, _job_executor
    _job_executor = None
    # * A task that ignored cancellation still owns a live scheduler: keep
    # * the reference so start() refuses a second one instead of orphaning
    # * the first. The done callback releases it when it finally exits.
    if _sched_task is None or _sched_task.done():
        _sched_task = None
    _sched_ready = None
    _sched_stop = None
    _sched_error = None
    _sched_fatal = None
    _sched_fatal_reason = ""
    _sched_stopping = False
    _release_scheduler_executor()


async def _unwind_scheduler_task(task: asyncio.Task[Any] | None) -> None:
    """Cancel a scheduler task and collect its outcome despite a new cancel.

    The unwind is shielded: a second cancellation of the caller must not
    abandon the join and skip the global reset that follows it.
    """
    if task is None or task.done():
        return
    task.cancel()
    try:
        await asyncio.shield(
            asyncio.wait_for(
                asyncio.gather(task, return_exceptions=True),
                timeout=2.0,
            )
        )
    except TimeoutError:
        log.warning("APScheduler task ignored cancellation during unwind.")
    except asyncio.CancelledError:
        log.debug("Cancellation arrived during APScheduler unwind.")


async def start(
    database_url: str,
    *,
    database_jobs_in_pg_cron: bool = False,
    enforcement_job: AsyncJob | None = None,
    notification_job: AsyncJob | None = None,
) -> None:
    """Initialise and start the APScheduler background scheduler.

    Spawns a dedicated asyncio task that calls ``scheduler.start()`` inside
    the running event loop. Uses ``SQLAlchemyJobStore`` so all schedules and
    job state survive bot restarts. ``database_jobs_in_pg_cron`` removes the
    pure-database expiry schedule when pg_cron already owns it.

    Blocks until the scheduler is ready to accept schedule operations.

    Args:
        database_url: PostgreSQL connection string (same as ``DATABASE_URL``).
        database_jobs_in_pg_cron: Remove the pure-database expiry schedule
            when pg_cron already owns it.
        enforcement_job: The application's enforcement worker entry point.
            The storage layer never imports it, so the dependency points
            from the runtime into the scheduler.
        notification_job: The application's review-card retry worker.

    """
    global _sched_ready, _sched_stop, _sched_error, _sched_task
    global _sched_fatal, _sched_fatal_reason, _sched_stopping
    # * A live task means start() already ran: a second start would orphan
    # * the first scheduler and duplicate every job. Refuse loudly.
    if _sched_task is not None and not _sched_task.done():
        raise RuntimeError("APScheduler already started.")
    _sched_ready = asyncio.Event()
    _sched_stop = asyncio.Event()
    _sched_error = None
    _sched_fatal = asyncio.Event()
    _sched_fatal_reason = ""
    _sched_stopping = False
    _sched_task = asyncio.create_task(
        _scheduler_background(
            database_url,
            database_jobs_in_pg_cron=database_jobs_in_pg_cron,
            enforcement_job=enforcement_job,
            notification_job=notification_job,
        ),
        name="tcbot.scheduler",
    )
    _sched_task.add_done_callback(_scheduler_task_done)
    try:
        await asyncio.wait_for(_sched_ready.wait(), timeout=_STARTUP_TIMEOUT_S)
    except asyncio.CancelledError:
        # * Shutdown raced startup: unwind and clear the globals so the next
        # * start() sees clean state instead of a half-started scheduler.
        await _unwind_scheduler_task(_sched_task)
        _reset_scheduler_globals()
        raise
    except TimeoutError:
        # * The background task did not signal readiness within the grace
        # * window. A construction or reconcile failure now reports itself
        # * immediately through ``_sched_error``, so this branch covers a
        # * hung jobstore handshake. Cancel it and unwind bounded so a task
        # * ignoring cancellation cannot hang start beyond the outer bound.
        _sched_error = TimeoutError(
            f"APScheduler did not become ready within {_STARTUP_TIMEOUT_S:.0f}s."
        )
        await _unwind_scheduler_task(_sched_task)
    if _sched_error is not None:
        startup_error = _sched_error
        await _unwind_scheduler_task(_sched_task)
        _reset_scheduler_globals()
        raise RuntimeError("APScheduler failed to start.") from startup_error
    log.info("APScheduler ready (SQLAlchemyJobStore).")


async def stop() -> None:
    """Stop the scheduler and release all resources.

    Sets the stop event so the background task can exit cleanly.
    Safe to call even if :func:`start` was never called.
    """
    global _sched_task, _sched_stop, _sched_stopping
    _sched_stopping = True
    if _sched_stop is not None:
        _sched_stop.set()
    if _sched_task is not None:
        try:
            await asyncio.wait_for(_sched_task, timeout=_STOP_TIMEOUT_S)
        except asyncio.CancelledError:
            # * A second cancellation must not abandon the unwind and leave
            # * a live task for the next start().
            await _unwind_scheduler_task(_sched_task)
            _reset_scheduler_globals()
            raise
        except TimeoutError:
            log.warning(
                "APScheduler background task did not stop within %.0fs.",
                _STOP_TIMEOUT_S,
            )
            # * A stuck task left running would own a second live scheduler
            # * next start(): cancel it so shutdown never orphans execution.
            # * wait_for already gave up awaiting; cancel only signals.
            await _unwind_scheduler_task(_sched_task)
        except Exception as exc:
            log.warning("APScheduler background task failed during stop: %s", exc)
    _reset_scheduler_globals()
    log.info("APScheduler stopped.")


def is_ready() -> bool:
    """Return True only after scheduler startup has completed successfully."""
    return (
        _scheduler is not None
        and _sched_ready is not None
        and _sched_ready.is_set()
        and _sched_error is None
    )


__all__ = [
    "is_ready",
    "start",
    "stop",
    "wait_for_fatal",
]

# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Persisted schedule catalog and reconciliation for the moderation scheduler.

Owns the stable schedule ids, the cadence each job runs on, and the
startup reconciliation that aligns persisted rows with the current
catalog without resetting unchanged fire times. The lifecycle lives in
the package initializer; the store construction lives in
:mod:`tcbot.database.scheduler.jobstore`.
"""

from __future__ import annotations

import time
from datetime import UTC
from typing import TYPE_CHECKING, Any

from apscheduler.job import Job
from apscheduler.jobstores.base import JobLookupError
from apscheduler.jobstores.sqlalchemy import SQLAlchemyJobStore
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger

from tcbot.database.scheduler import jobs
from tcbot.database.scheduler.jobstore import _JOBSTORE_ALIAS
from tcbot.utils.logger import get_logger

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from datetime import tzinfo

    AsyncJob = Callable[[], Awaitable[None]]

log = get_logger(__name__)

# ──────────────────────────────── Schedules ──────────────────────────────── #

# ──────────────── Recurring job schedule IDs ──────────────────── #
# * Stable IDs prevent duplicate schedules across restarts.
# * (replace_existing=True updates the trigger without creating duplicates)

_EXPIRY_SCHEDULE_ID: str = "tcbot.expiry_daily"
_PROMOTION_EXPIRY_SCHEDULE_ID: str = "tcbot.promotion_expiry_hourly"
_ENFORCEMENT_WORKER_SCHEDULE_ID: str = "tcbot.enforcement_worker"
_NOTIFICATION_WORKER_SCHEDULE_ID: str = "tcbot.notification_worker"
_ERASURE_SCHEDULE_ID: str = "tcbot.erasure_every_10m"
_DELETION_SWEEP_SCHEDULE_ID: str = "tcbot.deletion_sweep"
_RETENTION_SCHEDULE_ID: str = "tcbot.retention_daily"
# * ID of the retired warn-expiry job. It patched the warnings that had no
# * deadline, which the community schema forbids. The schedule is removed
# * on every startup so it cannot fire; the id stays here so the removal
# * keeps working on a job store written by an older version.
_LEGACY_WARN_EXPIRY_SCHEDULE_ID: str = "tcbot.warn_expiry_daily"
# * ID of the live stale-record cleanup job.
_CLEANUP_SCHEDULE_ID: str = "tcbot.stale_cleanup_daily"
# * ID of the retired weekly membership-cache cleanup job. The schedule is
# * removed on every startup so it cannot fire; the id stays here so the
# * removal keeps working on a job store written by an older version.
_LEGACY_CLEANUP_SCHEDULE_ID: str = "tcbot.db_cleanup_weekly"
# * ID of the retired enforcement-sweep job. The sweep it drove was
# * removed with the /tcsync command, so the schedule is removed on every
# * startup as well.
_LEGACY_SYNC_SCHEDULE_ID: str = "tcbot.enforcement_sync"

# * The schedules run on UTC. APScheduler defaults to the host's local zone,
# * which is both unpicklable when the zone came from a file stream (the
# * job store pickles the trigger, so the bot would refuse to boot)
# * and host-dependent, so the daily expiry would fire at a different local
# * midnight on every machine.
_SCHEDULER_TIMEZONE: tzinfo = UTC

# * A job-store removal can fail transiently while a pooled connection is
# * being replaced. Retry a few times on the dedicated worker thread so a
# * retired schedule cannot keep firing after a healthy boot reports ready.
_REMOVAL_RETRIES: int = 3
_REMOVAL_RETRY_DELAY_S: float = 0.2


def _schedule_matches(
    job: Job,
    func: Callable[..., Any],
    trigger: IntervalTrigger,
    args: tuple[Any, ...],
    misfire_grace_time: int,
) -> bool:
    """Return True when the stored job already runs the desired schedule.

    Only the interval, the timezone, and the arguments are compared: an
    ``IntervalTrigger`` derives its ``start_date`` from the current clock, so
    two triggers built a second apart are never equal even when they describe
    the same cadence. The timezone is part of the comparison so a job
    persisted against the host-local zone is replaced once the schedules run
    on UTC. The callable is compared as well: a stored job that points at an
    older implementation at the same cadence must be replaced, or a code fix
    would never run. The recovery settings are compared too: a persisted grace
    window from an older build would otherwise survive every upgrade and drop
    a run that the current code intends to survive an outage.
    """
    stored_trigger = job.trigger
    if not isinstance(stored_trigger, IntervalTrigger):
        return False
    if stored_trigger.timezone != trigger.timezone:
        return False
    stored_func = getattr(job, "func", None)
    if stored_func is not func and stored_func != func:
        return False
    # * A grace window or coalescing change is a code change, not a schedule
    # * change. Rewrite the stored job so the current recovery semantics win.
    if job.misfire_grace_time != misfire_grace_time or job.coalesce is not True:
        return False
    if job.max_instances != 1:
        return False
    return stored_trigger.interval == trigger.interval and tuple(job.args) == args


def _stored_jobs(store: SQLAlchemyJobStore) -> dict[str, Job] | None:
    """Return every persisted job once, keyed by id.

    The schedule reconciliation used to issue one ``lookup_job`` and one
    ``remove_job`` per known schedule. Every job-store call checks a
    connection out of a remote pool, and a pooled PostgreSQL checkout costs
    a round trip of its own, so ten separate calls pushed a healthy boot
    past the readiness window. One bulk read replaces them, and a fresh read
    after registration sweeps unknown ids; ``None`` means the read failed and
    the caller falls back to replacing every schedule.
    """
    try:
        return {job.id: job for job in store.get_all_jobs()}
    except Exception as exc:
        log.warning("Stored schedule read failed (%s).", exc)
        return None


def _ensure_job(
    scheduler: AsyncIOScheduler,
    *,
    job_id: str,
    func: Callable[..., Any],
    trigger: IntervalTrigger,
    args: tuple[Any, ...],
    misfire_grace_time: int,
    stored: dict[str, Job] | None,
) -> None:
    """Register a recurring job without resetting an unchanged schedule.

    ``add_job(replace_existing=True)`` always rewrites ``next_run_time`` from
    the current clock. Re-adding the job at every boot would therefore reset
    the daily cadence on each restart, and a bot that restarts more often
    than the interval would never let the job fire. The stored job is left
    untouched when its interval and arguments still match, so the persisted
    fire time, the misfire grace window, and the coalescing behaviour survive
    a restart.
    """
    existing = stored.get(job_id) if stored is not None else None
    if existing is not None:
        try:
            matches = _schedule_matches(
                existing, func, trigger, args, misfire_grace_time
            )
        except Exception as exc:
            # * A stored job from an older schema version can carry a
            # * shape this code cannot compare. Replacing it is safe, so
            # * the schedule is rewritten instead of failing the boot.
            log.warning(
                "Stored schedule %s could not be compared (%s); replacing it.",
                job_id,
                exc,
            )
            matches = False
        if matches:
            log.info("Schedule %s kept (next run %s).", job_id, existing.next_run_time)
            return
    scheduler.add_job(
        func,
        trigger=trigger,
        id=job_id,
        args=list(args),
        jobstore=_JOBSTORE_ALIAS,
        replace_existing=True,
        # * A restart straddling the daily fire must still run expiry:
        # * the default 1s misfire window would silently drop that day's
        # * run (same defect class as the scheduled-unban fix, which uses
        # * 3600s). One coalesced late run per missed day is the correct
        # * daily semantics; 24h covers extended outages.
        misfire_grace_time=misfire_grace_time,
        coalesce=True,
        # * One instance per job, stated explicitly: overlap protection must
        # * not depend on the library default or on a row written by an
        # * older build.
        max_instances=1,
    )


def _remove_job(
    scheduler: AsyncIOScheduler,
    job_id: str,
    label: str,
    *,
    stored: dict[str, Job] | None,
) -> bool:
    """Remove a persisted job from the job store.

    The store is addressed directly: ``scheduler.remove_job`` only reaches
    the stores while the scheduler is running, so a removal issued before
    ``start()`` would silently do nothing and leave a stale schedule firing.
    A job the bulk read already proved absent skips the delete entirely.

    Returns False only when every retry failed, so the caller can refuse
    to boot ready while a stale schedule may still fire.
    """
    if stored is not None and job_id not in stored:
        log.debug("%s schedule not present, nothing to remove.", label)
        return True
    for attempt in range(_REMOVAL_RETRIES):
        try:
            scheduler.remove_job(job_id, jobstore=_JOBSTORE_ALIAS)
            log.info("Removed %s schedule.", label)
            return True
        except JobLookupError:
            log.debug("%s schedule not present, nothing to remove.", label)
            return True
        except Exception as exc:
            if attempt + 1 < _REMOVAL_RETRIES:
                time.sleep(_REMOVAL_RETRY_DELAY_S)
                continue
            log.warning(
                "%s schedule removal failed: a stale schedule may keep firing: %s",
                label,
                exc,
            )
    return False


def _reconcile_schedules(
    scheduler: AsyncIOScheduler,
    store: SQLAlchemyJobStore,
    *,
    database_jobs_in_pg_cron: bool,
    enforcement_job: AsyncJob | None = None,
    notification_job: AsyncJob | None = None,
) -> None:
    """Align the persisted schedules with the current configuration.

    The stored schedules are read once. Each entry is compared in memory,
    and a job that already runs the desired cadence costs no database
    round trip at all.
    """
    stored = _stored_jobs(store)
    # * The expiry sweep always runs somewhere. pg_cron owns it when the
    # * extension is active, so APScheduler must not run a second copy.
    if database_jobs_in_pg_cron:
        _remove_job(
            scheduler,
            _EXPIRY_SCHEDULE_ID,
            "Expiry sweep (pg_cron)",
            stored=stored,
        )
    else:
        # * The sweep is a bounded batch job (250-row transactions under
        # * an advisory lock), so it can safely run at the same cadence
        # * class as pg_cron's five minutes instead of leaving timed
        # * restrictions in force for up to a day past their deadline.
        _ensure_job(
            scheduler,
            job_id=_EXPIRY_SCHEDULE_ID,
            func=jobs.expire_due_decisions,
            trigger=IntervalTrigger(minutes=15, timezone=_SCHEDULER_TIMEZONE),
            args=(),
            misfire_grace_time=900,
            stored=stored,
        )
        log.info("Scheduled expiry sweep: every 15 minutes.")

    # * The retired warn-expiry job patched the warnings that had no
    # * deadline. The community schema treats the expiry of a decision as
    # * a fact of it, so the schedule is removed instead of replaced.
    _remove_job(
        scheduler,
        _LEGACY_WARN_EXPIRY_SCHEDULE_ID,
        "Warn expiry",
        stored=stored,
    )

    # * PostgreSQL has no TTL index, so the daily cleanup job replaces the
    # * one the MongoDB TTL index used to provide.
    _ensure_job(
        scheduler,
        job_id=_CLEANUP_SCHEDULE_ID,
        func=jobs.expire_stale_records,
        trigger=IntervalTrigger(hours=24, timezone=_SCHEDULER_TIMEZONE),
        args=(),
        misfire_grace_time=86400,
        stored=stored,
    )
    log.info("Scheduled stale record cleanup: every 24h.")

    # * The registry owns the retention contract of every table. Without a
    # * caller the telemetry policies stayed unapplied and those tables grew
    # * without bound. The sweep records itself in ``scheduled_job_runs``.
    _ensure_job(
        scheduler,
        job_id=_RETENTION_SCHEDULE_ID,
        func=jobs.sweep_retention,
        trigger=IntervalTrigger(hours=24, timezone=_SCHEDULER_TIMEZONE),
        args=(),
        misfire_grace_time=86400,
        stored=stored,
    )
    log.info("Scheduled retention sweep: every 24h.")

    # * A promotion request that nobody decides must release its target
    # * for a fresh request. The sweep is idempotent and lazy reads cover
    # * the gap while the scheduler is down.
    _ensure_job(
        scheduler,
        job_id=_PROMOTION_EXPIRY_SCHEDULE_ID,
        func=jobs.expire_promotion_requests,
        trigger=IntervalTrigger(hours=1, timezone=_SCHEDULER_TIMEZONE),
        args=(),
        misfire_grace_time=3600,
        stored=stored,
    )
    log.info("Scheduled promotion request expiry: every hour.")

    # * The registry registers ``user.erasure`` as a ten-minute
    # * application job. The daily cleanup also drains the queue, but an
    # * operator-queued deletion must not wait for the maintenance window.
    _ensure_job(
        scheduler,
        job_id=_ERASURE_SCHEDULE_ID,
        func=jobs.process_erasure_queue,
        trigger=IntervalTrigger(minutes=10, timezone=_SCHEDULER_TIMEZONE),
        args=(),
        misfire_grace_time=600,
        stored=stored,
    )
    log.info("Scheduled erasure queue: every 10 minutes.")

    # * Stored identities are kept permanently, so a deleted Telegram
    # * account is only cleaned up when something re-checks it. The sweep
    # * checks one bounded batch per run against Telegram and queues the
    # * existing erasure flow for the deleted ones.
    _ensure_job(
        scheduler,
        job_id=_DELETION_SWEEP_SCHEDULE_ID,
        func=jobs.recheck_deleted_accounts,
        trigger=IntervalTrigger(hours=6, timezone=_SCHEDULER_TIMEZONE),
        args=(),
        misfire_grace_time=21600,
        stored=stored,
    )
    log.info("Scheduled deleted-account recheck: every 6h.")

    # * The expiry sweep only queues the per-group revokes. The application
    # * passes the worker entry points in, so the storage layer never imports
    # * the Telegram delivery modules. The callables still have stable module
    # * paths, so APScheduler persists and reloads them by reference.
    if enforcement_job is not None:
        _ensure_job(
            scheduler,
            job_id=_ENFORCEMENT_WORKER_SCHEDULE_ID,
            func=enforcement_job,
            trigger=IntervalTrigger(minutes=5, timezone=_SCHEDULER_TIMEZONE),
            args=(),
            misfire_grace_time=300,
            stored=stored,
        )
        log.info("Scheduled enforcement worker: every 5 minutes.")
    else:
        # * No callable supplied: a job persisted by an earlier boot must not
        # * keep firing by its stored reference after the owner opted out.
        _remove_job(
            scheduler,
            _ENFORCEMENT_WORKER_SCHEDULE_ID,
            "Enforcement worker",
            stored=stored,
        )

    # * A review-card edit that failed in the handler is retried here, so
    # * a settled appeal cannot leave a live-looking card behind.
    if notification_job is not None:
        _ensure_job(
            scheduler,
            job_id=_NOTIFICATION_WORKER_SCHEDULE_ID,
            func=notification_job,
            trigger=IntervalTrigger(minutes=5, timezone=_SCHEDULER_TIMEZONE),
            args=(),
            misfire_grace_time=300,
            stored=stored,
        )
        log.info("Scheduled notification worker: every 5 minutes.")
    else:
        _remove_job(
            scheduler,
            _NOTIFICATION_WORKER_SCHEDULE_ID,
            "Notification worker",
            stored=stored,
        )

    # * The retired weekly cleanup job must not fire: it pointed at a
    # * membership sweep the daily job replaced.
    _remove_job(
        scheduler,
        _LEGACY_CLEANUP_SCHEDULE_ID,
        "Legacy DB cleanup",
        stored=stored,
    )

    # * The retired enforcement-sweep job must not fire either: the sweep
    # * it drove no longer exists.
    _remove_job(
        scheduler,
        _LEGACY_SYNC_SCHEDULE_ID,
        "Enforcement sync",
        stored=stored,
    )

    # * A stored row outside the catalogue is not reconciled by the branches
    # * above. The pre-load purge removes retired callables, but a resolvable
    # * name added by another deployment could still sit outside this
    # * catalogue. Take one fresh bulk read after registration and remove every
    # * id that is no longer wanted; this also retries a known-but-unwanted
    # * removal that failed above.
    wanted = {
        _PROMOTION_EXPIRY_SCHEDULE_ID,
        _ERASURE_SCHEDULE_ID,
        _DELETION_SWEEP_SCHEDULE_ID,
        _RETENTION_SCHEDULE_ID,
        _CLEANUP_SCHEDULE_ID,
    }
    if not database_jobs_in_pg_cron:
        wanted.add(_EXPIRY_SCHEDULE_ID)
    if enforcement_job is not None:
        wanted.add(_ENFORCEMENT_WORKER_SCHEDULE_ID)
    if notification_job is not None:
        wanted.add(_NOTIFICATION_WORKER_SCHEDULE_ID)
    fresh = _stored_jobs(store)
    if fresh is None:
        # * The second read failed. The first snapshot is a few seconds old
        # * but still the best evidence of persisted stale ids; skipping the
        # * sweep here would leave an obsolete job firing forever. Removal
        # * tolerates ids that have already gone.
        fresh = stored
    if fresh is not None:
        failed = [
            stale_id
            for stale_id in fresh.keys() - wanted
            if not _remove_job(
                scheduler, stale_id, f"Stale schedule {stale_id}", stored=fresh
            )
        ]
        if failed:
            # * Booting ready while a stale schedule may still fire breaks
            # * the reconciliation contract, so startup fails loudly here
            # * and the background task surfaces it through _sched_error.
            raise RuntimeError(
                "Stale schedule removal failed for "
                f"{sorted(failed)}; refusing to start with a schedule "
                "that may keep firing."
            )

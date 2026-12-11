# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Optional pg_cron ownership of the pure-database maintenance jobs.

pg_cron runs inside PostgreSQL, so the expiry and role-assignment sweeps
keep running when no bot process is alive, and the scheduler-drift audit
runs where it can read ``cron.job``. The feature is opt-in because the
extension is not available on every hosted PostgreSQL plan. When it is
disabled or unavailable the caller keeps the APScheduler schedules.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from sqlalchemy import text

from tcbot import cfg
from tcbot.database.engine import db_call, fetch_value, run
from tcbot.utils.logger import get_logger

if TYPE_CHECKING:
    from collections.abc import Sequence

log = get_logger(__name__)

# * Registry keys stay bare (``scheduled_jobs.job_key``); the pg_cron job
# * name is the same key prefixed with the configured schema, because
# * ``cron.job`` is database-global and two project schemas on one server
# * must not unschedule each other's jobs. The drift report joins on the
# * prefixed name for exactly that reason.
_MODERATION_EXPIRE_JOB: str = "moderation.expire"
_ROLE_EXPIRE_JOB: str = "role.expire"
_ENFORCEMENT_RECONCILE_JOB: str = "enforcement.reconcile"
_SCHEDULER_DRIFT_JOB: str = "scheduler.drift"
_LEGACY_JOB_NAMES: tuple[str, ...] = (
    _MODERATION_EXPIRE_JOB,
    _ROLE_EXPIRE_JOB,
    _ENFORCEMENT_RECONCILE_JOB,
    _SCHEDULER_DRIFT_JOB,
)

# * The CRON expressions come from the registry seed.
_MODERATION_EXPIRE_SCHEDULE: str = "*/5 * * * *"
_ROLE_EXPIRE_SCHEDULE: str = "*/10 * * * *"
_ENFORCEMENT_RECONCILE_SCHEDULE: str = "*/5 * * * *"
_SCHEDULER_DRIFT_SCHEDULE: str = "*/15 * * * *"


def _qualified(function_name: str) -> str:
    """Return the schema-qualified name of one SQL function."""
    return f'"{cfg.db_schema}".{function_name}'


def _job_name(base_name: str) -> str:
    """Return the schema-scoped pg_cron job name for one registry key."""
    return f"{cfg.db_schema}:{base_name}"


def _jobs() -> tuple[tuple[str, str, str], ...]:
    """Return the (job name, schedule, command) tuples pg_cron owns."""
    return (
        (
            _job_name(_MODERATION_EXPIRE_JOB),
            _MODERATION_EXPIRE_SCHEDULE,
            f"SELECT {_qualified('run_scheduled_job')}('{_MODERATION_EXPIRE_JOB}');",
        ),
        (
            _job_name(_ROLE_EXPIRE_JOB),
            _ROLE_EXPIRE_SCHEDULE,
            f"SELECT {_qualified('run_scheduled_job')}('{_ROLE_EXPIRE_JOB}');",
        ),
        (
            _job_name(_ENFORCEMENT_RECONCILE_JOB),
            _ENFORCEMENT_RECONCILE_SCHEDULE,
            f"SELECT {_qualified('run_scheduled_job')}('{_ENFORCEMENT_RECONCILE_JOB}');",
        ),
        (
            _job_name(_SCHEDULER_DRIFT_JOB),
            _SCHEDULER_DRIFT_SCHEDULE,
            f"SELECT {_qualified('run_scheduled_job')}('scheduler.drift');",
        ),
    )


async def _extension_available() -> bool | None:
    """Return True/False for pg_cron presence, or None when the check failed.

    ``None`` is deliberately distinct from False: a failed check (database
    unreachable, circuit open) must not be reported as "extension absent",
    and the caller still sweeps because an earlier boot may have registered
    jobs this boot can no longer verify.
    """
    try:
        value = await db_call(
            lambda: fetch_value(
                text(
                    "SELECT EXISTS ("
                    "SELECT 1 FROM pg_extension WHERE extname = 'pg_cron'"
                    ")"
                )
            )
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.warning("pg_cron extension check failed: %s", exc)
        return None
    return bool(value)


async def _remove_job(name: str) -> bool:
    """Remove one pg_cron job; return False when the removal did not land.

    A missing job is not an error (``cron.unschedule`` answers false), but
    an exception means the entry may still be registered and firing.
    """
    try:
        await db_call(
            lambda: run(text("SELECT cron.unschedule(:name)").bindparams(name=name))
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.debug("pg_cron job %s was not removed: %s", name, exc)
        return False
    return True


async def _remove_known_jobs() -> bool:
    """Remove the jobs this module owns; False when any removal failed.

    This is the single-owner sweep, so it must run even when the extension
    check fails: that is precisely the case where a previous boot may have
    left registrations behind. Callers that fall back to APScheduler must
    treat a False result as an unverified single-owner hand-off.
    """
    removed = True
    # * Schema-scoped names first, then the legacy bare names an earlier
    # * boot registered before names carried the schema prefix.
    names = [name for name, _schedule, _command in _jobs()]
    names.extend(_LEGACY_JOB_NAMES)
    for name in names:
        if not await _remove_job(name):
            removed = False
    return removed


async def _schedule_job(name: str, schedule: str, command: str) -> bool:
    """Replace one pg_cron job; return False when the registration failed."""
    await _remove_job(name)
    try:
        await db_call(
            lambda: run(
                text("SELECT cron.schedule(:name, :schedule, :command)").bindparams(
                    name=name, schedule=schedule, command=command
                )
            )
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("pg_cron job %s could not be scheduled", name)
        return False
    return True


async def sync_schedules() -> bool:
    """Register the database maintenance jobs when pg_cron owns them.

    Returns True only when the extension is present and every job was
    registered. On a partial failure every job this module owns is removed,
    including entries left by an earlier boot, so a failed hand-off cannot
    leave pg_cron and APScheduler running the same sweep concurrently.
    """
    if not cfg.pg_cron_enabled:
        # * Honour a toggle-off: remove jobs a previous deployment created.
        # * Without the extension no registration can exist, so the sweep
        # * would only manufacture a false incomplete warning on every boot.
        available = await _extension_available()
        if available is not False and not await _remove_known_jobs():
            log.warning(
                "pg_cron toggle-off sweep incomplete; an earlier pg_cron "
                "registration may still fire until its schedule is removed."
            )
        return False
    available = await _extension_available()
    if available is False:
        # * Known absent: no registration can exist, so no sweep is needed.
        log.warning(
            "PG_CRON_ENABLED is set but the database has no pg_cron "
            "extension; keeping the APScheduler schedules."
        )
        return False
    if available is None:
        log.error(
            "pg_cron extension check failed; sweeping known jobs to preserve "
            "the single-owner hand-off after an earlier registering boot."
        )
        if not await _remove_known_jobs():
            log.error(
                "pg_cron single-owner sweep incomplete: a registration from "
                "an earlier boot may still fire alongside APScheduler."
            )
        return False

    scheduled: list[str] = []
    for name, schedule, command in _jobs():
        if not await _schedule_job(name, schedule, command):
            # * The failing slot removed its old entry before trying. Sweep
            # * all known names so an entry created by an earlier boot cannot
            # * survive a hand-off that fell back to APScheduler.
            if not await _remove_known_jobs():
                log.error(
                    "pg_cron single-owner sweep incomplete: a registration "
                    "from an earlier boot may still fire alongside APScheduler."
                )
            return False
        scheduled.append(name)
    log.info(
        "pg_cron owns %d database maintenance job(s): %s",
        len(scheduled),
        ", ".join(scheduled),
    )
    return True


__all__: Sequence[str] = ("sync_schedules",)

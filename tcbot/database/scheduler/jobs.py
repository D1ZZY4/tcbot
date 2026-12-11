# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Scheduled maintenance jobs: expiry, erasure, retention, and cleanup."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from sqlalchemy import text

from tcbot import cfg
from tcbot.database.cache import (
    effective_role_cache,
    user_locale_cache,
    user_mention_cache,
)
from tcbot.database.connection_options import advisory_scope
from tcbot.database.engine import run_transaction
from tcbot.database.identity_sweep import (
    recheck_deleted_accounts as _recheck_deleted_accounts,
)
from tcbot.database.queues_db import expire_stale_requests
from tcbot.utils.logger import get_logger
from tcbot.utils.time_and_date import monotonic, utc_now

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

log = get_logger(__name__)

# ────────────────────────────── Jobs ────────────────────────────── #

# * Ceiling for one expiry transaction: a hung database must fail the run
# * loudly instead of wedging the scheduler worker forever.
_EXPIRE_OP_TIMEOUT_S: float = 60.0
# * Rows expired per batch transaction. Each batch commits independently,
# * so a backlog makes resumable progress instead of rolling back whole.
_EXPIRE_BATCH_SIZE: int = 250
# * The registry entry allows 300 s for the retention sweep. The sweep walks
# * every enabled policy, so the budget has to reach the transaction.
_RETENTION_OP_TIMEOUT_S: float = 300.0
# * The registry entry allows 120 s for one erasure batch. The batch is 25
# * account deletions, and each one anonymizes rows across the community
# * tables, so the budget matches the registered contract.
_ERASURE_OP_TIMEOUT_S: float = 120.0
# * The registry entry allows 300 s for the deletion sweep (seed.sql
# * user.deletion_sweep). One run rechecks up to 100 stored accounts over
# * MTProto and commits one erasure request per deleted account, so the
# * 120 s erasure-batch budget is too small: a slow but healthy batch was
# * timed out deterministically and retried unchanged six hours later.
_DELETION_SWEEP_TIMEOUT_S: float = 300.0
# * The daily cleanup runs the erasure sweep as well, so its combined run
# * has to allow the erasure budget even though the expiry one is shorter.
_DAILY_CLEANUP_TIMEOUT_S: float = max(_EXPIRE_OP_TIMEOUT_S, _ERASURE_OP_TIMEOUT_S)


async def expire_due_decisions() -> None:
    """Expire the decisions and the role assignments that ran out.

    A decision carries its own expiry, so the sweep only has to move the
    records whose deadline passed: the ban and the mute decisions go to
    ``expired`` and a revoke enforcement run is queued for every group the
    community still manages, and the role assignments go to ``expired``
    with an audit event behind them. A warning that runs out stops
    counting towards the threshold on its own: the counter reads the
    expiry at query time, so the history stays readable and the sweep
    never has to rewrite it.

    Work runs in bounded batches that commit independently: a backlog
    makes resumable progress instead of one all-or-nothing transaction,
    and role caches are invalidated after each batch commit so a failed
    later batch cannot republish what earlier batches expired.

    Called daily by APScheduler.
    """
    started = monotonic()
    batches = 0
    expired_actions = 0
    revoke_runs = 0
    expired_roles = 0
    try:
        while True:
            summary = await run_transaction(
                lambda sess: _expire_batch(sess, _EXPIRE_BATCH_SIZE)
            )
            if summary.get("skipped"):
                log.info("Expiry sweep skipped: another instance owns the lock.")
                return
            batches += 1
            decisions = summary.get("decisions")
            decisions = decisions if isinstance(decisions, dict) else {}
            roles = summary.get("role_assignments")
            roles = roles if isinstance(roles, dict) else {}
            expired_now = int(decisions.get("expired_actions") or 0)
            queued_now = int(decisions.get("revoke_runs_created") or 0)
            roles_now = int(roles.get("expired_role_assignments") or 0)
            expired_actions += expired_now
            revoke_runs += queued_now
            expired_roles += roles_now
            # * Invalidate after this batch committed: the role rows are
            # * already expired in the database, and a cache fill racing
            # * the transaction must not publish the old role again.
            _invalidate_expired_roles(summary.get("expired_role_user_ids", []))
            if (
                expired_now < _EXPIRE_BATCH_SIZE
                and queued_now < _EXPIRE_BATCH_SIZE
                and roles_now < _EXPIRE_BATCH_SIZE
            ):
                break
            if monotonic() - started >= _EXPIRE_OP_TIMEOUT_S:
                log.warning(
                    "Expiry sweep deferred remaining work after %d batch(es) "
                    "and %.0fs; committed batches stand and the next run "
                    "continues.",
                    batches,
                    monotonic() - started,
                )
                break
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        # * Committed batches stand; only the failed batch rolled back.
        # * Surface the failure with the committed count so the partial
        # * state is never read as a completed sweep.
        log.exception(
            "Expiry sweep failed after %d committed batch(es); "
            "committed work stands, see errors above.",
            batches,
        )
        raise RuntimeError(
            "Expiry sweep incomplete after committed batches; see errors above."
        ) from exc
    log.info(
        "Expiry sweep: expired_actions=%d revoke_runs_created=%d "
        "expired_role_assignments=%d batches=%d.",
        expired_actions,
        revoke_runs,
        expired_roles,
        batches,
    )


async def _expire_batch(sess: AsyncSession, batch_size: int) -> dict[str, Any]:
    """Expire one bounded batch inside a single transaction.

    A transaction-level advisory lock serialises each batch across every
    live bot instance, so two schedulers cannot expire the same records
    and queue duplicate revokes. The lock releases at batch commit, which
    is safe because candidate selection is status-guarded and the batch
    updates use ``FOR UPDATE SKIP LOCKED``.
    """
    locked = await sess.scalar(
        text("SELECT pg_try_advisory_xact_lock(hashtextextended(:scope, 0))"),
        {"scope": advisory_scope(cfg.db_schema, "tcbot:expiry")},
    )
    if not locked:
        return {"skipped": True, "expired_role_user_ids": []}
    decisions = await sess.execute(
        text(
            "SELECT expire_due_moderation_actions_and_queue_revokes_batch(:batch_size)"
        ),
        {"batch_size": batch_size},
    )
    # * Read the affected users inside the same transaction, before the
    # * batch function flips the rows to expired. The lock makes this
    # * snapshot exclusive across instances, so the caller can invalidate
    # * exactly those roles once the commit lands.
    due_roles = await sess.execute(
        text(
            "SELECT user_id FROM role_assignments "
            "WHERE status = 'active' AND expires_at IS NOT NULL "
            "AND expires_at <= now() "
            "ORDER BY expires_at, id LIMIT :batch_size"
        ),
        {"batch_size": batch_size},
    )
    expired_role_user_ids = [int(row[0]) for row in due_roles]
    roles = await sess.execute(
        text("SELECT expire_due_role_assignments_and_audit_batch(:batch_size)"),
        {"batch_size": batch_size},
    )
    return {
        "decisions": _summary_of(decisions),
        "role_assignments": _summary_of(roles),
        "expired_role_user_ids": expired_role_user_ids,
    }


def _summary_of(result: Any) -> dict[str, Any]:
    """Return the JSON summary a database expiry function reports."""
    payload = result.scalar()
    if isinstance(payload, dict):
        return payload
    return {"count": int(payload or 0)}


def _invalidate_expired_roles(user_ids: list[int]) -> None:
    """Drop the cached role of every user whose timed role just expired.

    Non-fresh readers would otherwise keep serving the old role for the
    cache TTL. Authorization paths read fresh, but profile and staff panels
    use the cache, so they must see the expiry immediately.
    """
    for user_id in user_ids:
        effective_role_cache.invalidate(user_id)


async def expire_stale_records() -> None:
    """Process the erasure queue and leave other retention to its policy.

    Table retention, including the membership cache, is owned by the
    operator-tunable ``retention_policies`` rows and the
    ``retention.sweep`` job. A second hardcoded membership delete here
    made that policy ineffective. The erasure queue still runs in this
    daily job so an account the user deleted on Telegram is anonymized
    even when another scheduled job was down.
    """
    try:
        async with asyncio.timeout(_DAILY_CLEANUP_TIMEOUT_S):
            erasures_res = await _run_erasure_sweep()
    except TimeoutError:
        log.exception(
            "Stale record cleanup timed out after %ds; no cleanup completed.",
            _DAILY_CLEANUP_TIMEOUT_S,
        )
        raise RuntimeError(
            "Stale record cleanup timed out: nothing expired; see errors above."
        ) from None
    erased, erased_ids = _erasure_result(erasures_res)
    # * Invalidate after the commit so an erased name is not served from
    # * either cache layer for the rest of its TTL. A failed sweep raises
    # * out of the timeout block above and never reaches this point.
    _invalidate_erased(erased_ids)
    log.info(
        "Stale record cleanup: processed %d erasures.",
        erased,
    )


async def recheck_deleted_accounts() -> None:
    """Re-check stored accounts and queue erasures for deleted ones.

    Defined here so the persisted APScheduler reference points at the
    scheduler's stable job module; the bounded batch logic is owned by
    ``identity_sweep``. The run carries the deletion-sweep registry budget
    so a stalled lookup or write fails the job instead of holding the
    scheduler worker.
    """
    try:
        async with asyncio.timeout(_DELETION_SWEEP_TIMEOUT_S):
            await _recheck_deleted_accounts()
    except TimeoutError:
        log.exception(
            "Deleted-account recheck timed out after %ds.",
            _DELETION_SWEEP_TIMEOUT_S,
        )
        raise RuntimeError("Deleted-account recheck timed out.") from None


async def process_erasure_queue() -> None:
    """Process the queued Telegram account erasures and drop their caches.

    The registry registers ``user.erasure`` as a ten-minute application
    job. The daily cleanup drains the queue as well, so a request is never
    lost, but a queued deletion must not wait a day for the maintenance
    window. The cached profile and role of every processed account are
    invalidated only after the transaction commits, so a concurrent read
    cannot restore the erased name.
    """
    try:
        async with asyncio.timeout(_ERASURE_OP_TIMEOUT_S):
            erased, erased_ids = await _run_erasure_sweep()
    except asyncio.CancelledError:
        raise
    except TimeoutError:
        log.exception(
            "Erasure sweep timed out after %ds.",
            _ERASURE_OP_TIMEOUT_S,
        )
        raise RuntimeError("Erasure sweep timed out.") from None
    except Exception:
        log.exception("Erasure sweep failed.")
        raise
    _invalidate_erased(erased_ids)
    if erased:
        log.info("Erasure sweep processed %d request(s).", erased)


def _erasure_result(result: object) -> tuple[int, list[int]]:
    """Return the erasure batch outcome of a gathered sweep step."""
    if not isinstance(result, tuple) or len(result) != 2:
        return 0, []
    erased, erased_ids = result
    if not isinstance(erased, int) or not isinstance(erased_ids, list):
        return 0, []
    return erased, [int(user_id) for user_id in erased_ids]


def _invalidate_erased(user_ids: list[int]) -> None:
    """Drop the cached profile and role of every erased account."""
    for user_id in user_ids:
        user_mention_cache.invalidate(user_id)
        effective_role_cache.invalidate(user_id)
        user_locale_cache.invalidate(user_id)


async def _sweep_erasures(sess: AsyncSession) -> tuple[int, list[int]]:
    """Process the erasure queue under a cross-instance lock.

    Returns the number of processed requests and the user ids the batch
    covered. The caller invalidates those ids only after the transaction
    commits, so a concurrent cache fill cannot restore an erased name.
    """
    locked = await sess.scalar(
        text("SELECT pg_try_advisory_xact_lock(hashtextextended(:scope, 0))"),
        {"scope": advisory_scope(cfg.db_schema, "tcbot:cleanup:erasures")},
    )
    if not locked:
        return 0, []
    started_at = await sess.scalar(text("SELECT now()"))
    pending = await sess.execute(
        text(
            "SELECT user_id FROM telegram_user_erasures "
            "WHERE status = 'pending' "
            # * The sweep processes the oldest requests first, so the same
            # * order keeps the cache invalidation aligned with the batch
            # * the database function is about to process.
            "ORDER BY requested_at, id "
            "LIMIT 25"
        )
    )
    erased_ids = [int(row[0]) for row in pending]
    result = await sess.execute(text("SELECT sweep_pending_user_erasures(25)"))
    erased_count = int(result.scalar() or 0)
    # * A request inserted between the pre-read and the function call can
    # * still be erased by the batch. Read back every account completed in
    # * this transaction so its caches are invalidated too; invalidating an
    # * extra id is harmless, while missing one serves the old profile for
    # * the whole cache TTL.
    if started_at is not None:
        completed = await sess.execute(
            text(
                "SELECT user_id FROM telegram_user_erasures "
                "WHERE status = 'completed' AND processed_at >= :started_at"
            ),
            {"started_at": started_at},
        )
        erased_ids.extend(int(row[0]) for row in completed)
    return erased_count, sorted(set(erased_ids))


async def _run_erasure_sweep() -> tuple[int, list[int]]:
    """Drain one erasure batch in its own transaction.

    The default transaction bound is 20 s, but the registry allows 120 s
    for a batch that anonymizes rows across the community tables, so the
    caller's run-level budget is the one that applies.
    """
    return await run_transaction(_sweep_erasures, timeout=None)


async def expire_promotion_requests() -> None:
    """Mark pending promotion requests past their TTL as expired.

    The update is idempotent, so a second instance running the same tick
    only sees the rows the first one already moved. The stale request is
    also expired lazily when a new request is enqueued and when a list is
    read, but the schedule keeps the history tidy while nobody looks.
    """
    try:
        expired = await expire_stale_requests()
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("Promotion request expiry sweep failed.")
        raise
    if expired:
        log.info("Promotion request expiry sweep closed %d request(s).", expired)


async def sweep_retention() -> None:
    """Apply the retention policies of the schema through the job registry.

    The policies remove runtime telemetry past its window and prune the
    expired MTProto session state. The registry claim keeps the sweep from
    running twice when another owner (pg_cron or another instance) fires at
    the same time, and the run lands in ``scheduled_job_runs`` so a failed
    sweep is visible instead of silently leaving the tables to grow.
    """
    try:
        async with asyncio.timeout(_RETENTION_OP_TIMEOUT_S):
            # * The registry entry allows a 300 s sweep. The default
            # * transaction bound is 20 s, so the run-level budget is the
            # * one that applies to a large telemetry backlog.
            # * The run key is day-scoped: two instances that fire a few
            # * minutes apart still produce one sweep for the day.
            run_key = f"retention.sweep:{utc_now().strftime('%Y%m%d')}"
            report = await run_transaction(
                lambda sess: sess.scalar(
                    text("SELECT run_scheduled_job('retention.sweep', :run_key)"),
                    {"run_key": run_key},
                ),
                timeout=None,
            )
    except asyncio.CancelledError:
        raise
    except TimeoutError:
        log.exception(
            "Retention sweep timed out after %ds.",
            _RETENTION_OP_TIMEOUT_S,
        )
        raise RuntimeError("Retention sweep timed out.") from None
    except Exception:
        log.exception("Retention sweep failed.")
        raise
    if isinstance(report, dict) and report.get("status") == "failed":
        # * The database function commits the failed run before it returns,
        # * so the failure is visible in scheduled_job_runs even though this
        # * caller still reports the tick as failed.
        raise RuntimeError(
            f"Retention sweep failed: {report.get('error') or 'unknown error'}"
        )
    if isinstance(report, dict) and report.get("skipped"):
        # * The day-scoped key already exists: a successful sweep minutes
        # * ago, a failed run that cannot retry until the next UTC day, or
        # * a disabled registry job. Report the skip instead of logging
        # * zero removals as if a sweep had run.
        log.info("Retention sweep skipped: today's run is already recorded.")
        return
    removed = 0
    if isinstance(report, dict):
        value = report.get("affected")
        if isinstance(value, int):
            removed = value
    log.info("Retention sweep removed %d row(s).", removed)

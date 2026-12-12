# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Moderation enforcement worker: deliver queued runs to Telegram.

The database records a decision and queues one run per managed group. This
worker applies or lifts the decision for each target, records the per-group
outcome, and retries a transient failure. Executors import the immediate
delivery entry point from here; the scheduler imports the tick entry point.
The work is idempotent: a ban, mute, unban, or restore can be delivered more
than once without harm.

The claim loop in this module must stay together: its correctness depends
on shared mutable state (in-flight claims, probe token, chunk results)
flowing through claim, fan-out, settlement, post-chunk re-read, and
warn-clear in one frame, with the caller's ``finally`` releasing exactly
the claims this frame still owns.
"""

from __future__ import annotations

import asyncio
from datetime import datetime

from pyrogram import Client

from tcbot import database as db
from tcbot import telegram_actions
from tcbot.database import moderation_delivery, moderation_delivery_report
from tcbot.database.types import as_int
from tcbot.modules.helper.demote_actions import demote_before_enforcement
from tcbot.modules.helper.guards import outranks
from tcbot.utils import circuit_breaker as _cb
from tcbot.utils.circuit_breaker import CircuitState
from tcbot.utils.dispatch import (
    fan_out,
    gather_bounded,
    is_benign_telegram_error,
    is_permanent_telegram_error,
    throw_if_cancelled,
)
from tcbot.utils.errors.exceptions import UnresolvableTarget, is_global_auth_death
from tcbot.utils.logger import get_logger
from tcbot.utils.transport import TELEGRAM_ACTION_TIMEOUT
from tcbot.workers.enforcement.gates import (
    _clear_landed_warns,
    _corrective_lift_queued,
    _delivery_expiry_refusal,
    _delivery_refusal,
    _queue_corrective_reapply,
    _queue_stale_apply_revoke,
)
from tcbot.workers.enforcement.releases import Claim, _start_claim_release
from tcbot.workers.enforcement.reporting import _record_target

# * Logger name kept at the pre-split path so log filters and test capture
# * keyed on the worker module keep matching after the package split.
log = get_logger("tcbot.workers.enforcement")

_BOT: Client | None = None
_MAX_RUNS_PER_TICK: int = 10
_MAX_TARGETS_PER_RUN: int = 100
# * Upper bound on one delivery chunk; the breaker headroom tightens it further.
_DELIVERY_CHUNK: int = 10


def configure(bot: Client) -> None:
    """Attach the live bot the scheduled job must use."""
    global _BOT
    _BOT = bot


async def run() -> None:
    """APScheduler entry point: drain the queue once."""
    if _BOT is None:
        log.debug("Enforcement worker skipped: no bot is attached.")
        return
    try:
        await run_once(_BOT)
    except asyncio.CancelledError:
        raise
    except Exception:
        # * Re-raise after logging, like the review-card worker: a tick
        # * that swallowed its failure would record a successful scheduler
        # * run while the queue stalled. Per-run failures are already
        # * isolated inside run_once, so only tick-level failures land here.
        log.exception("Enforcement worker tick failed.")
        raise


async def run_once(bot: Client) -> None:
    """Claim and process the queued enforcement runs.

    A run that fails is logged and left for the stale-run requeue; the
    remaining claimed runs still execute, so one bad decision cannot
    starve every other expiry in the same tick.
    """
    await moderation_delivery.requeue_stale_runs()
    await _sweep_terminal_warn_clears()
    # * Claiming a target consumes one of its three attempts even when the
    # * Telegram circuit is open and the call is skipped before it leaves the
    # * process. Leave the work queued while the circuit is OPEN so an outage
    # * cannot exhaust the retry budget without a single delivery attempt.
    # * Reading ``state`` (not ``peek_state``) lets an elapsed recovery window
    # * move the breaker to HALF_OPEN and admit its single probe.
    state = _cb.telegram.state
    if state is CircuitState.OPEN:
        log.warning(
            "Enforcement worker paused: Telegram circuit is OPEN; "
            "queued runs stay available for the next tick."
        )
        return
    # * HALF_OPEN admits one probe. Claiming a full batch would make fan_out
    # * skip every other slot and record each skip as a failed attempt that
    # * never reached Telegram, exhausting the retry budget across the whole
    # * federation during recovery. Deliver the probe; the other targets stay
    # * queued for the next tick once the probe closes the circuit.
    probe_only = state is CircuitState.HALF_OPEN
    probe_token = 0
    # * Reserve before claiming: an immediate delivery and the scheduled tick
    # * can interleave at the database awaits. Without this reservation both
    # * would claim a target, and the loser would record a skipped slot as a
    # * failed attempt even though no Telegram call was made.
    if probe_only:
        admitted, probe_token = _cb.telegram.try_acquire_owned()
        if not admitted:
            log.debug("Enforcement worker deferred: the recovery probe is in use.")
            return
    claimed_ids: list[int] = []
    in_flight: dict[int, Claim] = {}
    try:
        runs = await moderation_delivery.claim_runs(
            1 if probe_only else _MAX_RUNS_PER_TICK
        )
        claimed_ids = [as_int(run.get("id")) for run in runs]
        for run in runs:
            try:
                await _process_run(
                    bot,
                    run,
                    max_targets=1 if probe_only else _MAX_TARGETS_PER_RUN,
                    probe_token=probe_token,
                    in_flight=in_flight,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception(
                    "Enforcement run %s failed; continuing with the next run.",
                    run.get("id"),
                )
    finally:
        if probe_token:
            # * Idempotent when a delivery already settled the probe; releases
            # * it when the run was cancelled or never reached Telegram. The
            # * token keeps a late release from clearing a successor's probe.
            _cb.telegram.release_probe(probe_token=probe_token)
        if claimed_ids:
            # * Cancellation after a target claim used to leave it in_progress
            # * until the stale sweep, delaying a federation ban by half an
            # * hour. Release the claims this worker still owns, then defer the
            # * runs that have no in-flight target left.
            claims = list(in_flight.values())
            try:
                await asyncio.shield(_start_claim_release(claims, claimed_ids))
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Could not return claimed enforcement runs to the queue")


async def deliver_queued_run(bot: Client, run_id: int) -> bool:
    """Deliver one queued run now; return False when another worker owns it.

    The caller has already committed the decision and its run, so failing
    to claim it is not a problem: the scheduled worker delivers it, and the
    run stays recoverable if this process dies before the claim.

    An OPEN Telegram circuit skips the claim entirely. A slot skipped by
    the breaker never reaches Telegram, and recording it as a failed attempt
    would exhaust the target's retry budget without a delivery. The run
    stays queued for the scheduled worker, which pauses while the circuit
    is open.
    """
    state = _cb.telegram.state
    if state is CircuitState.OPEN:
        log.warning(
            "Enforcement run %s delivered later: Telegram circuit is OPEN.",
            run_id,
        )
        return False
    probe_reserved = state is CircuitState.HALF_OPEN
    probe_token = 0
    # * The scheduled tick can hold the recovery probe at the same moment.
    # * Leaving the run queued is safe; claiming its target and recording a
    # * skipped slot as a failed attempt is not.
    if probe_reserved:
        admitted, probe_token = _cb.telegram.try_acquire_owned()
        if not admitted:
            log.debug(
                "Enforcement run %s delivered later: the recovery probe is in use.",
                run_id,
            )
            return False
    claimed_id: int | None = None
    in_flight: dict[int, Claim] = {}
    try:
        run = await moderation_delivery.claim_run(run_id)
        if run is None:
            return False
        claimed_id = as_int(run.get("id"))
        await _process_run(
            bot,
            run,
            max_targets=1 if probe_reserved else _MAX_TARGETS_PER_RUN,
            probe_token=probe_token,
            in_flight=in_flight,
        )
        return True
    finally:
        if probe_token:
            _cb.telegram.release_probe(probe_token=probe_token)
        if claimed_id is not None:
            # * The same release covers an OPEN-circuit stop before the first
            # * claim and a cancellation after targets were claimed.
            try:
                await asyncio.shield(
                    _start_claim_release(list(in_flight.values()), [claimed_id])
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Could not return an immediate run to the queue")


async def _process_run(
    bot: Client,
    run: dict[str, object],
    *,
    max_targets: int = _MAX_TARGETS_PER_RUN,
    probe_token: int = 0,
    in_flight: dict[int, Claim] | None = None,
) -> None:
    """Process one claimed run, up to *max_targets* targets at a time."""
    if in_flight is None:
        in_flight = {}
    probe_reserved = probe_token != 0
    run_id = as_int(run.get("id"))
    if run_id <= 0:
        return
    action = await moderation_delivery.load_run_action(run_id)
    if action is None:
        await moderation_delivery.cancel_run(
            run_id, error_detail="the action of the run no longer exists"
        )
        return
    operation = str(action.get("operation") or "")
    action_status = str(action.get("action_status") or "")
    action_type = str(action.get("action_type") or "")
    refusal = _delivery_refusal(action, operation)
    if refusal is not None:
        reason, expected = refusal
        # * An earlier chunk may already have restricted some chats. Queue
        # * their durable lift before cancelling, and defer instead when
        # * the lift cannot be queued: cancelling would strand them.
        if not await _corrective_lift_queued(run_id, action, operation):
            log.error(
                "Enforcement run=%d deferred: corrective revoke for "
                "already-restricted chats could not be queued",
                run_id,
            )
            return
        await moderation_delivery.cancel_run(
            run_id, error_detail=reason, expected=expected
        )
        return
    expiry_refusal = _delivery_expiry_refusal(action, operation, action_type)
    if expiry_refusal is not None:
        reason, expected = expiry_refusal
        if not await _corrective_lift_queued(run_id, action, operation):
            log.error(
                "Enforcement run=%d deferred: corrective revoke for "
                "already-restricted chats could not be queued",
                run_id,
            )
            return
        await moderation_delivery.cancel_run(
            run_id, error_detail=reason, expected=expected
        )
        return
    expires_at = action.get("expires_at")
    expiry = expires_at if isinstance(expires_at, datetime) else None
    target_user_id = as_int(action.get("target_user_id"))
    if target_user_id <= 0:
        await moderation_delivery.cancel_run(
            run_id, error_detail="the action carries no target"
        )
        return
    # ! CRITICAL: resolve the target once before fan-out. A numeric id with no
    # ! addressable peer fails identically in every group; without this guard
    # ! one unresolvable target produced 18 identical RPC pairs, false applied
    # ! counts and spurious warn clearing. Kurigram's resolver already tries a
    # ! zero-hash lookup and the message cache, so a miss here is terminal.
    try:
        if db.mtproto.is_auth_dead():
            # * Parked session: defer without probing a dead key or
            # * claiming targets. The caller's finally returns the run.
            log.warning("Enforcement run=%d deferred: MTProto session parked", run_id)
            return
        await telegram_actions.resolve_target(bot, target_user_id)
    except asyncio.CancelledError:
        raise
    except TimeoutError:
        # * A cold peer lookup can exceed the 3s budget transiently (remote
        # * database or network stall). Defer, never cancel: the caller's
        # * finally returns the claimed run to the queue for the next tick,
        # * while raising here ships an ERROR report on every tick.
        log.warning(
            "Enforcement run=%d deferred: target resolution timed out",
            run_id,
        )
        return
    except UnresolvableTarget as exc:
        log.warning("Enforcement run=%d cancelled: %s", run_id, exc)
        await moderation_delivery.cancel_run(
            run_id, error_detail=str(exc), expected=True
        )
        return
    except Exception as exc:
        if is_global_auth_death(exc):
            # * Park once and defer: no target was claimed, so no attempt is
            # * consumed; the caller's finally returns the run to the queue
            # * for the restart that re-logs in.
            parked = await db.mtproto.note_auth_failure(exc)
            if parked:
                log.exception(
                    "Enforcement run=%d deferred: MTProto auth session "
                    "invalidated (parked)",
                    run_id,
                )
            return
        # * A server peer refusal is permanent too. Without this branch it
        # * reached the broad tick handler, became an ERROR incident and left
        # * the run queued for another attempt every tick with no target.
        if is_permanent_telegram_error(exc):
            log.warning("Enforcement run=%d cancelled: %s", run_id, exc)
            await moderation_delivery.cancel_run(
                run_id, error_detail=str(exc), expected=True
            )
            return
        raise
    if operation == "apply":
        # * A stored run can be delivered long after the decision was filed:
        # * by the scheduled tick, /tcrepair, or connect replay. The direct
        # * paths check the protected role before writing; the worker has to
        # * check it before claiming a target, or a target promoted to Owner
        # * in the meantime is still banned or muted federation-wide.
        # * Revoke and kick-reconcile lift restrictions, so they must proceed
        # * even for a protected target.
        try:
            protected = await db.users_roles.is_owner(target_user_id, fresh=True)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception(
                "Owner check failed for enforcement run=%d target=%d",
                run_id,
                target_user_id,
            )
            # * The role store can recover. The caller's finally returns the
            # * claimed run to the queue, so a transient read failure must not
            # * cancel the active decision's only durable delivery.
            return
        if protected:
            log.warning(
                "Enforcement run=%d cancelled: target=%d holds the protected Owner role",
                run_id,
                target_user_id,
            )
            await moderation_delivery.cancel_run(
                run_id,
                error_detail="the target holds the protected Owner role",
                expected=True,
            )
            return
        filed_by = as_int(action.get("requested_by_user_id"))
        # * System-produced runs carry no human filer to outrank: automated
        # * threshold bans, connect replay (whose recorded requester is the
        # * connecting chat owner, not the decision actor), and any run whose
        # * requester differs from the decision actor. Deferring those would
        # * deadlock against the demote gate below, which is what resolves a
        # * promoted target, so they skip the rank comparison entirely while
        # * owner protection and the demote gate still run.
        run_key = str(action.get("run_idempotency_key") or "")
        actor_id = as_int(action.get("actor_user_id"))
        system_run = (
            str(action.get("action_origin") or "") in ("automated", "system")
            or ":connect-replay:" in run_key
            or (filed_by > 0 and actor_id > 0 and filed_by != actor_id)
        )
        if filed_by > 0 and not system_run:
            # * Independent fresh reads, so they settle together before the
            # * outrank decision; a failed read defers instead of delivering.
            executor_r, target_r = await asyncio.gather(
                db.users_roles.get_effective_role(filed_by, fresh=True),
                db.users_roles.get_effective_role(target_user_id, fresh=True),
                return_exceptions=True,
            )
            throw_if_cancelled((executor_r, target_r))
            if isinstance(executor_r, BaseException) or isinstance(
                target_r, BaseException
            ):
                failed = (
                    executor_r if isinstance(executor_r, BaseException) else target_r
                )
                log.error(
                    "Filing-executor rank check failed for run=%d; deferring: %s",
                    run_id,
                    failed,
                    exc_info=failed,
                )
                return
            if not outranks(executor_r, target_r):
                log.warning(
                    "Enforcement run=%d cancelled: filing executor=%d no longer "
                    "outranks target=%d role=%s",
                    run_id,
                    filed_by,
                    target_user_id,
                    target_r,
                )
                await moderation_delivery.cancel_run(
                    run_id,
                    error_detail=(
                        "the filing executor no longer outranks the target role"
                    ),
                    expected=True,
                )
                return
        if (
            action_type in ("ban", "mute")
            and action.get("has_claimable_target") is not False
        ):
            # ! CRITICAL: A deferred run can be delivered minutes or days after
            # ! the decision was filed. The direct executors strip a staff
            # ! target's role before enforcing; the worker must do the same or
            # ! a later promotion leaves the target with federation rank while
            # ! banned or muted everywhere. The gate is best effort by design,
            # ! but the protected-role verdict it returns is binding. A run
            # ! with no deliverable target must not strip a role at all.
            demoted_role = await demote_before_enforcement(
                bot,
                target_user_id,
                str(target_user_id),
                trigger=action_type,
            )
            if demoted_role == "owner":
                await moderation_delivery.cancel_run(
                    run_id,
                    error_detail="the target holds the protected Owner role",
                    expected=True,
                )
                return
            # * A landed demote leaves no live role. A surviving staff role
            # * means the removal did not land, so deferring keeps federation
            # * rank beside an active decision instead of delivering past it.
            try:
                live_role = await db.users_roles.get_effective_role(
                    target_user_id, fresh=True
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception(
                    "Live role re-read failed for enforcement run=%d; deferring",
                    run_id,
                )
                return
            if live_role in db.users_roles.STAFF_ROLES:
                log.warning(
                    "Enforcement run=%d deferred: target=%d still holds role=%s "
                    "after the demote",
                    run_id,
                    target_user_id,
                    live_role,
                )
                return
    # * A warn-threshold ban is deferred to this worker. The handler cannot
    # * clear warnings for chats that have not landed yet, so every chunk of
    # * this run clears its own landed chats. Manual bans never touch warns.
    warn_clear_user = 0
    if (
        operation == "apply"
        and action_status == "active"
        and action_type == "ban"
        and str(action.get("action_origin") or "") == "automated"
    ):
        warn_clear_user = target_user_id
        # * A crash after a chunk settled but before its warn clear ran is
        # * replayed from the durable landed targets, so clearing warns stays
        # * idempotent across restarts instead of depending on memory.
        try:
            prior_report = await moderation_delivery.run_report(run_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception(
                "Prior warn-clear replay read failed for run=%d; continuing",
                run_id,
            )
            prior_report = None
        prior_landed = moderation_delivery_report.landed_report_chat_ids(prior_report)
        if prior_landed:
            await _clear_landed_warns(warn_clear_user, prior_landed)

    # * The demote gate above can wait on Telegram sends; a timed decision may
    # * have expired or been superseded in that window. Re-read once before
    # * claiming so the first chunk never delivers a stale restriction.
    fresh_action = await moderation_delivery.load_run_action(run_id)
    if fresh_action is None:
        if await _corrective_lift_queued(run_id, action, operation):
            await moderation_delivery.cancel_run(
                run_id, error_detail="the action disappeared before delivery"
            )
        return
    fresh_refusal = _delivery_refusal(
        fresh_action, operation
    ) or _delivery_expiry_refusal(fresh_action, operation, action_type)
    if fresh_refusal is not None:
        reason, expected = fresh_refusal
        if not await _corrective_lift_queued(run_id, action, operation):
            log.error(
                "Enforcement run=%d deferred: corrective revoke could not be "
                "queued before a stale first chunk",
                run_id,
            )
            return
        await moderation_delivery.cancel_run(
            run_id, error_detail=reason, expected=expected
        )
        return
    # * Refresh the delivery deadline from the fresh read: the demote gate
    # * above can wait on Telegram sends, and _deliver must not send the
    # * stale expiry captured before it (timed-mute cliff).
    fresh_expires_at = fresh_action.get("expires_at")
    expiry = fresh_expires_at if isinstance(fresh_expires_at, datetime) else None

    # * Claim in small chunks capped by the breaker's remaining failure
    # * headroom. A claim consumes one of the target's three attempts before
    # * the call starts, so claiming more than the circuit can admit would
    # * let a mid-batch OPEN leave later slots skipped without a delivery and
    # * exhaust their budget across a few outages.
    results: list[object] = []
    processed = 0
    update_failed = False
    while processed < max_targets:
        state = _cb.telegram.state
        if state is CircuitState.OPEN:
            break
        if state is CircuitState.HALF_OPEN:
            # * A probe acquired here would be delegated to a fan-out slot that
            # * cancellation can settle before recording an outcome. The caller
            # * that reserved a probe owns its release; without one, leave the
            # * recovery probe to the next tick so cancellation cannot wedge the
            # * circuit with an in-flight probe nobody owns.
            if not probe_reserved:
                break
            chunk_size = 1
        else:
            chunk_size = min(
                _DELIVERY_CHUNK,
                max_targets - processed,
                _cb.telegram.admission_headroom,
            )
            if chunk_size <= 0:
                break
        # * Per-chunk pre-claim recheck for applies: a chunk that landed
        # * nothing skips the post-chunk re-read below, so without this the
        # * next chunk could claim and deliver a timed mute already inside
        # * Telegram's sub-30s forever window. Recheck before admission is
        # * reserved and before claim_targets consumes an attempt, and
        # * refresh the delivery expiry from the fresh read.
        if operation == "apply" and processed > 0:
            current = await moderation_delivery.load_run_action(run_id)
            if current is None:
                if await _corrective_lift_queued(run_id, action, operation):
                    await moderation_delivery.cancel_run(
                        run_id,
                        error_detail="the action disappeared before delivery",
                    )
                else:
                    log.error(
                        "Enforcement run=%d deferred: corrective revoke could "
                        "not be queued before a stale chunk",
                        run_id,
                    )
                break
            chunk_refusal = _delivery_refusal(
                current, operation
            ) or _delivery_expiry_refusal(current, operation, action_type)
            if chunk_refusal is not None:
                reason, expected = chunk_refusal
                if not await _corrective_lift_queued(run_id, action, operation):
                    log.error(
                        "Enforcement run=%d deferred: corrective revoke could "
                        "not be queued before a stale chunk",
                        run_id,
                    )
                    break
                await moderation_delivery.cancel_run(
                    run_id, error_detail=reason, expected=expected
                )
                break
            chunk_expires_at = current.get("expires_at")
            expiry = (
                chunk_expires_at if isinstance(chunk_expires_at, datetime) else None
            )
        # * Reserve admission before the claim. Claiming charges one of the
        # * target's three attempts, so a circuit that opens during the claim
        # * await must not leave those slots skipped with no Telegram call.
        admitted = probe_reserved
        # ! CRITICAL: this loop only admits CLOSED calls. A HALF_OPEN probe is
        # * reserved and released by the caller, never by the delivery loop.
        if not admitted:
            for _ in range(chunk_size):
                if not _cb.telegram.try_acquire():
                    break
            else:
                admitted = True
        if not admitted:
            break
        # * An empty claim settles the reservation through the caller's
        # * defer path; it never reaches a fan-out slot that could settle it.
        targets = await moderation_delivery.claim_targets(run_id, chunk_size)
        if not targets:
            if not results:
                # * A repair with no claimable target is not a successful
                # * unban: the chat may be disconnected, so the record stays
                # * failed and visible.
                if await moderation_delivery.has_deliverable_target(run_id):
                    # * Another worker owns the claimable work; the caller's
                    # * finally defers this run back to the queue.
                    pass
                else:
                    (
                        total_rows,
                        retryable_rows,
                    ) = await moderation_delivery.run_target_disposition(run_id)
                    if total_rows == 0:
                        await moderation_delivery.complete_empty_run(run_id)
                    elif retryable_rows > 0:
                        # ! CRITICAL: defer, do not cancel. Retryable targets
                        # * exist but cannot reach Telegram now (disconnected
                        # * chats or a future retry deadline). Cancelling
                        # * would clear their deadlines, and reconnect replay
                        # * only re-queues applies, so a lost revoke would
                        # * never be re-driven after the chat returns.
                        log.debug(
                            "Enforcement run=%d deferred: %d retryable "
                            "target(s) undeliverable this tick",
                            run_id,
                            retryable_rows,
                        )
                    else:
                        # * Every target is terminal; nothing can be delivered
                        # * by waiting. Close once with an explicit reason.
                        await moderation_delivery.cancel_run(
                            run_id,
                            error_detail=(
                                "no target of the run is deliverable: every "
                                "remaining chat is disconnected or not due for retry"
                            ),
                            expected=True,
                        )
            break
        for target in targets:
            target_id = as_int(target.get("id"))
            if target_id > 0:
                in_flight[target_id] = (
                    run_id,
                    target_id,
                    as_int(target.get("attempt_count")),
                )
        coros = [
            _deliver(
                bot,
                action_type,
                as_int(target.get("chat_id")),
                target_user_id,
                operation,
                expiry,
            )
            for target in targets
        ]
        # * Admission was reserved before the claim, so no slot may reject
        # * itself after its attempt was already charged. A recovery probe is
        # * delegated by its caller, which alone releases it when no slot
        # * settles the outcome.
        chunk_results = await fan_out(
            coros,
            probe_reserved=probe_reserved,
            probe_token=probe_token,
            admission_reserved=admitted,
        )
        throw_if_cancelled(chunk_results)
        updates = [
            _record_target(target, result)
            for target, result in zip(targets, chunk_results, strict=True)
        ]
        settled = await gather_bounded(updates)
        auth_abort = False
        for target, result in zip(targets, settled, strict=True):
            if isinstance(result, BaseException):
                if is_global_auth_death(result):
                    # * Parked already in _record_target; keep this claim in
                    # * flight so the caller's release refunds its attempt
                    # * instead of burning it, and stop here.
                    auth_abort = True
                    continue
                update_failed = True
                log.error("Enforcement target ctx failed: %s", result, exc_info=result)
                continue
            # * A settled or ownership-lost target no longer needs a release.
            in_flight.pop(as_int(target.get("id")), None)
        results.extend(chunk_results)
        processed += len(targets)
        if auth_abort:
            break
        landed = [
            as_int(target.get("chat_id"))
            for target, result in zip(targets, chunk_results, strict=True)
            if result is None or is_benign_telegram_error(result)
        ]
        # ! CRITICAL: a revoke can commit while this chunk is in flight. Re-read
        # ! the action after the chunk; a stale apply must stop here, and every
        # ! chat it already restricted needs a durable lift. The next chunk is
        # ! never delivered on a decision that is no longer in force.
        if operation == "apply" and landed:
            current = await moderation_delivery.load_run_action(run_id)
            if current is None:
                log.error(
                    "Enforcement run=%d lost its action after restricting %d chat(s)",
                    run_id,
                    len(landed),
                )
                # * Best effort: the lift needs the action row for its
                # * foreign key, so a vanished action cannot be queued.
                # * The attempt stays visible in the log either way.
                await _queue_stale_apply_revoke(
                    run_id, as_int(action.get("action_id")), landed
                )
                await moderation_delivery.cancel_run(
                    run_id,
                    error_detail="the action disappeared after a delivery chunk",
                )
                break
            changed = _delivery_refusal(current, operation) or _delivery_expiry_refusal(
                current, operation, action_type
            )
            if changed is not None:
                reason, expected = changed
                log.warning(
                    "Enforcement run=%d stopped after %d chat(s): %s",
                    run_id,
                    len(landed),
                    reason,
                )
                queued = await _queue_stale_apply_revoke(
                    run_id, as_int(action.get("action_id")), landed
                )
                if not queued:
                    # * The chunk already restricted these chats. Cancelling
                    # * now would strand them with no durable lift, so defer
                    # * the run: the caller's finally returns it to the queue
                    # * and the next tick queues the lift before cancelling.
                    log.error(
                        "Enforcement run=%d deferred: corrective revoke for "
                        "%d restricted chat(s) could not be queued",
                        run_id,
                        len(landed),
                    )
                    break
                await moderation_delivery.cancel_run(
                    run_id, error_detail=reason, expected=expected
                )
                break
        # * A revoke or reconcile chunk must not keep lifting restrictions
        # * after a superseding decision lands: the next chunk would clear
        # * rights a newer ban or mute just set. Re-read after every chunk,
        # * landed or not: this side has no corrective counterpart for an
        # * all-failure chunk, so gating the re-read on landed let the next
        # * chunk lift a restriction the superseding decision had already
        # * settled. Stop before it, and queue a durable re-apply for the
        # * chats this chunk already lifted before cancelling.
        if operation in ("revoke", "reconcile"):
            current = await moderation_delivery.load_run_action(run_id)
            if current is None:
                log.error(
                    "Enforcement run=%d lost its action after lifting %d chat(s)",
                    run_id,
                    len(landed),
                )
                await moderation_delivery.cancel_run(
                    run_id,
                    error_detail="the action disappeared after a delivery chunk",
                )
                break
            changed = _delivery_refusal(current, operation)
            if changed is not None:
                reason, expected = changed
                log.warning(
                    "Enforcement run=%d stopped after %d chat(s): %s",
                    run_id,
                    len(landed),
                    reason,
                )
                if not await _queue_corrective_reapply(
                    run_id, current, operation, action_type, landed
                ):
                    # * The chunk already lifted these chats. Cancelling
                    # * now would leave them unrestored with no durable
                    # * re-apply, so defer: the caller's finally returns
                    # * the run to the queue for the next tick.
                    log.error(
                        "Enforcement run=%d deferred: corrective re-apply for "
                        "%d lifted chat(s) could not be queued",
                        run_id,
                        len(landed),
                    )
                    break
                await moderation_delivery.cancel_run(
                    run_id, error_detail=reason, expected=expected
                )
                break
        if warn_clear_user:
            await _clear_landed_warns(warn_clear_user, landed)
        # * A short claim means no more targets of this run are available
        # * right now, so there is nothing left to deliver in later chunks.
        if len(targets) < chunk_size:
            break

    if operation == "reconcile" and not update_failed:
        remaining = [
            result
            for result in results
            if isinstance(result, BaseException)
            and not is_benign_telegram_error(result)
        ]
        # * Empty results mean no unban was delivered (the circuit opened or
        # * no target was claimable). Closing the kick then hides a live ban.
        if results and not remaining:
            await _close_repaired_kick(as_int(action.get("action_id")))


async def _deliver(
    bot: Client,
    action_type: str,
    chat_id: int,
    user_id: int,
    operation: str,
    expires_at: datetime | None = None,
) -> None:
    """Apply or lift one decision in one chat."""
    if chat_id == 0:
        return
    async with asyncio.timeout(TELEGRAM_ACTION_TIMEOUT):
        if operation == "apply":
            if action_type == "ban":
                await telegram_actions.ban_member(bot, chat_id, user_id)
            else:
                await telegram_actions.mute_member(
                    bot, chat_id, user_id, until_date=expires_at
                )
            return
        if action_type in ("ban", "kick"):
            await telegram_actions.unban_member(bot, chat_id, user_id)
        else:
            await telegram_actions.unmute_member(bot, chat_id, user_id)


async def _sweep_terminal_warn_clears() -> None:
    """Replay warn clears a crash or a failed clear lost at terminal settlement.

    The refresh trigger terminalizes the run in the same commit as the
    final settlement, before the per-chunk clear runs. A death or clear
    failure in that window used to lose the clear permanently because no
    path re-claims a terminal run. The candidate selection is
    self-terminating: cleared warns no longer match it.
    """
    try:
        candidates = await moderation_delivery.terminal_warn_clear_candidates()
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("Terminal warn-clear sweep selection failed")
        return
    for user_id, chat_ids in candidates.items():
        await _clear_landed_warns(user_id, chat_ids)


async def _close_repaired_kick(action_id: int) -> None:
    """Mark a repaired kick completed once its unban has landed."""
    if action_id <= 0:
        return
    try:
        await db.kicks_db.mark_kick_completed(action_id)
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("Kick status restore failed for action=%s", action_id)


__all__ = [
    "configure",
    "deliver_queued_run",
    "run",
    "run_once",
]

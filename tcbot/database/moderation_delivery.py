# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Durable moderation delivery: queue, claim, settle, recover, and repair.

This module owns the moderation run, target, and attempt tables. Delivery
orchestration lives in :mod:`tcbot.workers.enforcement.core`; the raw statements
live in :mod:`tcbot.database.moderation_delivery_sql`.
"""

from __future__ import annotations

import asyncio
import secrets
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Literal

from tcbot import cfg
from tcbot.database.engine import (
    db_call,
    fetch_all,
    fetch_one,
    fetch_value,
    run_transaction,
)
from tcbot.database.moderation_delivery_sql import (
    _ATTEMPT_INSERT,
    _CANCEL_RUN,
    _CANCEL_TARGETS_END,
    _CANCEL_TARGETS_LOCK,
    _CANCEL_TARGETS_START,
    _CLAIM_ONE_RUN,
    _CLEAR_CANCELLED_RETRIES,
    _COMPLETE_EMPTY_RUN,
    _CONNECT_REPLAY_ACTIONS,
    _CORRECTIVE_LATEST,
    _CORRECTIVE_VERSION,
    _DEFER_RUNS,
    _HAS_DELIVERABLE_TARGET,
    _JOIN_ACTION_LOCK,
    _JOIN_REPAIR_LATEST,
    _JOIN_REPAIR_VERSION,
    _KICK_ACTION_EXISTS,
    _QUEUE_RUN,
    _QUEUE_TARGETS,
    _REDRIVE_FAILED_COUNTS,
    _REDRIVE_RUN,
    _REDRIVE_RUN_LOCK,
    _REDRIVE_TARGETS,
    _REFUND_CLAIMED,
    _RELEASE_CLAIMED,
    _REQUEUE_RUNS,
    _RUN_ACTION,
    _RUN_BY_KEY,
    _RUN_CLAIM,
    _RUN_REPORT,
    _RUN_TARGET_DISPOSITION,
    _STALE_RECOVERY,
    _TARGET_CLAIM,
    _TARGET_LOCK,
    _TARGET_REPORT,
    _TARGET_UPDATE,
    _TERMINAL_WARN_CLEARS,
    _UNSETTLED_RUNS,
)
from tcbot.utils.logger import get_logger
from tcbot.utils.time_and_date import utc_now

# * One delivery budget so stale recovery cannot add an extra attempt. The
# * SQL recovery function declares the same default; a contract test keeps
# * the two values from drifting.
MAX_ATTEMPTS: int = 3

# * The worker and pg_cron share one stale window. A claim older than this
# * belongs to a dead worker; a younger one still belongs to its claimant.
STALE_AFTER: timedelta = timedelta(minutes=30)

# * A kick's dormant reconcile run is queued in the same transaction as the
# * kick row, before the executor delivers its inline ban+unban pair and
# * cancels that run. Claiming it during that window would unban a user
# * who is not banned yet, close the kick as repaired, and then leave the
# * executor's later ban stranded behind a terminal run. Pending reconcile
# * targets therefore stay unclaimable until the run is this old; the
# * executor normally cancels within seconds, and a crashed executor
# * leaves a run that becomes claimable once the grace passes. Due retries
# * of an already-attempted reconcile are not gated.
KICK_RECONCILE_GRACE: timedelta = timedelta(minutes=2)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.ext.asyncio import AsyncSession

log = get_logger(__name__)

RepairState = Literal[
    "queued",
    "permanent_only",
    "no_failed_target",
    "in_progress",
    "cancelled",
    "missing",
]

CancelOutcome = Literal["cancelled", "in_progress", "terminal", "missing"]


@dataclass(frozen=True)
class RepairResult:
    """The outcome of one operator re-drive request."""

    state: RepairState
    targets: int = 0


# ───────────────────────────── Claims ───────────────────────────── #


async def claim_runs(limit: int = 10) -> list[dict[str, object]]:
    """Claim queued enforcement runs for one worker."""

    async def _work(sess: AsyncSession) -> list[dict[str, object]]:
        result = await sess.execute(
            _RUN_CLAIM,
            {
                "limit": limit,
                "reconcile_grace_seconds": int(KICK_RECONCILE_GRACE.total_seconds()),
            },
        )
        return [dict(row) for row in result.mappings()]

    return await run_transaction(_work)


async def claim_run(run_id: int) -> dict[str, object] | None:
    """Claim one specific queued run for immediate delivery."""

    async def _work(sess: AsyncSession) -> dict[str, object] | None:
        result = await sess.execute(_CLAIM_ONE_RUN, {"run_id": run_id})
        row = result.mappings().first()
        return dict(row) if row is not None else None

    return await run_transaction(_work)


async def claim_targets(run_id: int, limit: int = 100) -> list[dict[str, object]]:
    """Claim the pending targets of one run."""

    async def _work(sess: AsyncSession) -> list[dict[str, object]]:
        result = await sess.execute(
            _TARGET_CLAIM,
            {
                "run_id": run_id,
                "limit": limit,
                "primary_chat_id": cfg.main_group,
                "reconcile_grace_seconds": int(KICK_RECONCILE_GRACE.total_seconds()),
            },
        )
        return [dict(row) for row in result.mappings()]

    return await run_transaction(_work)


# ───────────────────────────── Queueing ─────────────────────────── #


async def queue_run(
    sess: AsyncSession,
    *,
    action_id: int,
    operation: str,
    idempotency_key: str,
    requested_by_user_id: int | None,
    chat_ids: Sequence[int],
) -> int:
    """Queue one enforcement run and its targets inside the caller's transaction."""
    result = await sess.execute(
        _QUEUE_RUN,
        {
            "action_id": action_id,
            "operation": operation,
            "idempotency_key": idempotency_key,
            "requested_by_user_id": requested_by_user_id,
        },
    )
    row = result.first()
    run_id = int(row[0]) if row is not None else None
    if run_id is None:
        existing = (
            (await sess.execute(_RUN_BY_KEY, {"idempotency_key": idempotency_key}))
            .mappings()
            .first()
        )
        if existing is None:
            raise RuntimeError(
                f"the enforcement run {idempotency_key!r} was not written"
            )
        if str(existing["status"]) == "cancelled":
            # * A cancelled run is terminal in the schema. Returning it would
            # * tell a repair caller that durable work was queued while no
            # * worker can ever claim it; a fresh versioned key is required.
            raise RuntimeError(
                f"the enforcement run {idempotency_key!r} is already cancelled"
            )
        if (
            int(existing["action_id"]) != action_id
            or str(existing["operation"]) != operation
        ):
            # * A reused key must name the same action and operation, or the
            # * caller would attach its targets to someone else's run.
            raise RuntimeError(
                f"the enforcement run {idempotency_key!r} belongs to another "
                "action or operation"
            )
        run_id = int(existing["id"])
    targets = [chat_id for chat_id in dict.fromkeys(chat_ids) if chat_id]
    if targets:
        await sess.execute(
            _QUEUE_TARGETS,
            {
                "run_id": int(run_id),
                "chat_ids": targets,
                "primary_chat_id": cfg.main_group,
            },
        )
    return int(run_id)


async def run_id_by_idempotency_key(idempotency_key: str) -> int | None:
    """Return the run queued under *idempotency_key*, or None when absent.

    The insert-race loser of a ban needs the winner's run id so its
    summary and delivery report describe the canonical delivery instead
    of a phantom pending scope.
    """

    async def _work(sess: AsyncSession) -> int | None:
        row = (
            (await sess.execute(_RUN_BY_KEY, {"idempotency_key": idempotency_key}))
            .mappings()
            .first()
        )
        return int(row["id"]) if row is not None else None

    return await run_transaction(_work)


async def queue_join_enforcement(
    action_id: int,
    chat_id: int,
    requested_by_user_id: int | None = None,
) -> int | None:
    """Queue a durable apply for a decision that could not be replayed on join.

    Each repair episode gets its own idempotency version: a second join while
    the first repair is still queued or running returns that run, while a
    join after the previous repair became terminal creates a new one. Without
    the episode suffix a terminal key would turn every later join into a
    no-op and leave the member unrestricted.
    """
    if action_id <= 0 or chat_id == 0:
        return None

    prefix = f"moderation:{action_id}:join-apply:{chat_id}:"

    async def _work(sess: AsyncSession) -> int | None:
        status = await sess.scalar(_JOIN_ACTION_LOCK, {"action_id": action_id})
        if status != "active":
            return None
        latest = (
            (
                await sess.execute(
                    _JOIN_REPAIR_LATEST,
                    {"action_id": action_id, "prefix": f"{prefix}%"},
                )
            )
            .mappings()
            .first()
        )
        if latest is not None and str(latest["status"]) in ("queued", "running"):
            # * A run created while the chat was inactive has no target row.
            # * Re-running the idempotent queue inserts the target for this
            # * join instead of returning an empty run the worker will cancel.
            return await queue_run(
                sess,
                action_id=action_id,
                operation="apply",
                idempotency_key=str(latest["idempotency_key"]),
                requested_by_user_id=requested_by_user_id,
                chat_ids=(chat_id,),
            )
        previous = int(
            await sess.scalar(
                _JOIN_REPAIR_VERSION,
                {"action_id": action_id, "prefix": f"{prefix}%"},
            )
            or 0
        )
        return await queue_run(
            sess,
            action_id=action_id,
            operation="apply",
            idempotency_key=f"{prefix}v{previous + 1}",
            requested_by_user_id=requested_by_user_id,
            chat_ids=(chat_id,),
        )

    return await run_transaction(_work)


async def queue_kick_unban_repair(
    action_id: int, chat_id: int, requested_by_user_id: int | None
) -> int | None:
    """Queue a durable unban for a kick whose second step failed.

    The kick decision is marked ``failed`` because the rejoin did not land.
    The reconcile run is the repair task: the worker unbans the one chat,
    keeps retrying until Telegram accepts it, and moves the record back to
    ``completed`` only when the repair succeeds.
    """
    if action_id <= 0 or chat_id == 0:
        return None

    async def _work(sess: AsyncSession) -> int | None:
        exists = await sess.scalar(
            _KICK_ACTION_EXISTS, {"action_id": action_id, "chat_id": chat_id}
        )
        if exists is None:
            return None
        return await queue_run(
            sess,
            action_id=action_id,
            operation="reconcile",
            idempotency_key=f"moderation:{action_id}:kick-unban:v1",
            requested_by_user_id=requested_by_user_id,
            chat_ids=(chat_id,),
        )

    return await run_transaction(_work)


async def queue_connect_replay(
    chat_id: int,
    user_ids: Sequence[int],
    requested_by_user_id: int | None,
    *,
    replay_token: str | None = None,
) -> int:
    """Queue one apply run per active ban or mute for a newly connected group.

    The connect replay is bounded by a time budget and a list cap, so a
    large federation can leave part of the list unenforced. The remainder
    becomes durable work here instead of disappearing with the connect
    handler: the worker retries each decision against the one new chat.
    Returns the number of queued decisions.
    """
    targets = [user_id for user_id in dict.fromkeys(user_ids) if user_id > 0]
    if chat_id == 0 or not targets:
        return 0

    async def _work(sess: AsyncSession) -> int:
        rows = (
            (await sess.execute(_CONNECT_REPLAY_ACTIONS, {"user_ids": targets}))
            .mappings()
            .all()
        )
        # * One token per invocation deduplicates retries; reconnect gets fresh
        # * work. The default carries microsecond and random parts so two
        # * invocations inside one second never collide into one episode.
        event = replay_token or (
            f"{utc_now().strftime('%Y%m%dT%H%M%S%f')}-{secrets.token_hex(4)}"
        )
        queued = 0
        for row in rows:
            action_id = int(row["id"])
            action_type = str(row["action_type"])
            await queue_run(
                sess,
                action_id=action_id,
                operation="apply",
                idempotency_key=(
                    f"moderation:{action_id}:connect-replay:"
                    f"{chat_id}:{event}:{action_type}:v1"
                ),
                requested_by_user_id=requested_by_user_id,
                chat_ids=(chat_id,),
            )
            queued += 1
        return queued

    return await run_transaction(_work)


# ───────────────────────────── Settlement ───────────────────────── #


async def _queue_corrective_run(
    sess: AsyncSession,
    *,
    action_id: int,
    operation: str,
    prefix: str,
    targets: Sequence[int],
) -> int:
    """Queue one corrective run, minting a fresh version past a terminal one.

    The latest run under *prefix* is reused while it is queued or running,
    so repeated calls extend the corrective run for new chats. A terminal
    latest (including ``cancelled``, which :func:`queue_run` refuses to
    reuse) mints the next version instead of wedging every later call on
    the same fixed key. Serialized per action by the action row lock, in
    the same pattern as join repair.
    """
    await sess.execute(_JOIN_ACTION_LOCK, {"action_id": action_id})
    params = {
        "action_id": action_id,
        "operation": operation,
        "prefix": f"{prefix}%",
    }
    latest = (await sess.execute(_CORRECTIVE_LATEST, params)).mappings().first()
    if latest is not None and str(latest["status"]) in ("queued", "running"):
        key = str(latest["idempotency_key"])
    else:
        version = int(await sess.scalar(_CORRECTIVE_VERSION, params) or 0)
        key = f"{prefix}v{version + 1}"
    return await queue_run(
        sess,
        action_id=action_id,
        operation=operation,
        idempotency_key=key,
        requested_by_user_id=None,
        chat_ids=targets,
    )


async def queue_stale_apply_revoke(
    action_id: int, chat_ids: Sequence[int], *, token: str
) -> int | None:
    """Queue a durable lift for chats a superseded apply already restricted.

    An apply and a revoke are separate runs, so a revoke that commits while an
    apply chunk is in flight can be overtaken by that chunk. The worker
    re-reads the action after each chunk and calls this with the chats the
    stale chunk reached. *token* is the apply run id, so repeated calls for one
    run extend the same corrective run instead of creating several.
    """
    targets = [chat_id for chat_id in dict.fromkeys(chat_ids) if chat_id]
    if action_id <= 0 or not targets:
        return None

    async def _work(sess: AsyncSession) -> int:
        return await _queue_corrective_run(
            sess,
            action_id=action_id,
            operation="revoke",
            prefix=f"moderation:{action_id}:revoke:stale-apply:{token}:",
            targets=targets,
        )

    return await run_transaction(_work)


async def queue_corrective_apply(
    action_id: int, chat_ids: Sequence[int], *, token: str
) -> int | None:
    """Queue a durable re-apply for chats a superseded lift already cleared.

    Mirror of :func:`queue_stale_apply_revoke` for the opposite race: a
    revoke chunk that landed before the worker noticed the superseding
    decision lifted restrictions the newer decision had set. *token* is
    the superseded revoke run id, so repeated calls for one run extend
    the same corrective run instead of creating several.
    """
    targets = [chat_id for chat_id in dict.fromkeys(chat_ids) if chat_id]
    if action_id <= 0 or not targets:
        return None

    async def _work(sess: AsyncSession) -> int:
        return await _queue_corrective_run(
            sess,
            action_id=action_id,
            operation="apply",
            prefix=f"moderation:{action_id}:apply:corrective:{token}:",
            targets=targets,
        )

    return await run_transaction(_work)


async def complete_target(
    target_id: int,
    *,
    expected_attempt: int,
    status: str,
    outcome: str,
    error_kind: str | None = None,
    error_code: str | None = None,
    error_detail: str | None = None,
    retry_after: timedelta | None = None,
) -> bool:
    """Record one target outcome, its attempt row, and any retry deadline.

    ``expected_attempt`` is the attempt count observed at claim time. The
    target row is locked and the update is fenced by it, so a worker whose
    lease was replaced cannot settle a newer delivery attempt. ``False`` means
    the claim was lost; the caller must not treat the target as delivered.
    """
    if status not in ("succeeded", "skipped", "failed"):
        raise ValueError(f"Refusing unknown enforcement target status {status!r}")
    if outcome not in ("succeeded", "skipped", "failed"):
        raise ValueError(f"Refusing unknown enforcement outcome {outcome!r}")
    # * Claim, report and requeue compare with now(); compute the deadline on
    # * the server so host skew cannot move a retry.
    retry_after_seconds = (
        retry_after.total_seconds() if retry_after is not None else None
    )

    async def _work(sess: AsyncSession) -> bool:
        current = (
            (await sess.execute(_TARGET_LOCK, {"target_id": target_id}))
            .mappings()
            .first()
        )
        if (
            current is None
            or str(current["status"]) != "in_progress"
            or int(current["attempt_count"]) != expected_attempt
        ):
            log.warning(
                "Enforcement target %s lost its claim (status %s, attempt %s, "
                "expected %s); the outcome is not recorded.",
                target_id,
                current.get("status") if current is not None else None,
                current.get("attempt_count") if current is not None else None,
                expected_attempt,
            )
            return False
        await sess.execute(
            _ATTEMPT_INSERT,
            {
                "target_id": target_id,
                "attempt_number": expected_attempt,
                "outcome": outcome,
                "error_kind": error_kind,
                "error_code": error_code,
                "error_detail": error_detail,
            },
        )
        result = await sess.execute(
            _TARGET_UPDATE,
            {
                "target_id": target_id,
                "expected_attempt": expected_attempt,
                "status": status,
                "error_kind": error_kind,
                "error_code": error_code,
                "error_detail": error_detail,
                "retry_after_seconds": retry_after_seconds,
            },
        )
        if int(getattr(result, "rowcount", 0) or 0) != 1:
            raise RuntimeError(
                f"enforcement target {target_id} changed while its claim was locked"
            )
        return True

    return await run_transaction(_work)


async def complete_empty_run(run_id: int) -> None:
    """Close a run that has no target to enforce."""

    async def _work(sess: AsyncSession) -> None:
        await sess.execute(_COMPLETE_EMPTY_RUN, {"run_id": run_id})

    await run_transaction(_work)


async def has_deliverable_target(run_id: int) -> bool:
    """Return True when any target of the run can still reach Telegram.

    Pending targets, targets owned by a live worker, and due retries in a
    connected chat are deliverable. A run with target rows but none of those
    used to be claimed and deferred forever, consuming a claim slot and one
    preflight lookup per tick.
    """
    statement = _HAS_DELIVERABLE_TARGET.bindparams(
        run_id=run_id, primary_chat_id=cfg.main_group
    )
    value = await db_call(lambda: fetch_value(statement))
    return bool(value)


async def run_target_disposition(run_id: int) -> tuple[int, int]:
    """Return (total target rows, retryable target rows) for one run.

    Retryable rows keep a future delivery path (pending, or failed with a
    retry deadline) regardless of whether their chats are connected right
    now. The empty-claim branch uses this to defer such runs instead of
    cancelling them, which would clear their deadlines, and because
    reconnect replay only re-queues applies, a cancelled revoke would
    never be re-driven.
    """
    statement = _RUN_TARGET_DISPOSITION.bindparams(run_id=run_id)
    row = await db_call(lambda: fetch_one(statement))
    if row is None:
        return 0, 0
    return int(row["total_rows"] or 0), int(row["retryable_rows"] or 0)


async def defer_runs(run_ids: Sequence[int]) -> int:
    """Return claimed runs with no in-flight target to the queue.

    A tick that stops because the Telegram circuit opened must not leave the
    runs it already claimed in ``running`` until the stale window expires.
    Runs that own an in-flight target are deliberately excluded: their worker
    or the stale recovery pass owns them.
    """
    ids = [int(run_id) for run_id in run_ids if int(run_id) > 0]
    if not ids:
        return 0

    async def _work(sess: AsyncSession) -> int:
        result = await sess.execute(_DEFER_RUNS, {"run_ids": ids})
        return len(result.mappings().all())

    return await run_transaction(_work)


async def release_claimed_targets(
    claims: Sequence[tuple[int, int]],
) -> int:
    """Terminalise unexecuted target claims so their runs can requeue.

    Each claim is ``(target_id, attempt_count)`` as observed at claim time.
    The attempt fence keeps a delayed release from touching a newer claim of
    the same target, and the target scope keeps it from touching another
    worker's delivery in the same run.
    """
    pairs = [(int(target_id), int(attempt)) for target_id, attempt in claims]
    pairs = [(target_id, attempt) for target_id, attempt in pairs if target_id > 0]
    if not pairs:
        return 0
    target_ids = [target_id for target_id, _attempt in pairs]
    attempts = [attempt for _target_id, attempt in pairs]

    async def _work(sess: AsyncSession) -> int:
        result = await sess.execute(
            _RELEASE_CLAIMED,
            {
                "target_ids": target_ids,
                "attempts": attempts,
                "max_attempts": MAX_ATTEMPTS,
            },
        )
        return int(getattr(result, "rowcount", 0) or 0)

    return await run_transaction(_work)


async def refund_claimed_targets(
    claims: Sequence[tuple[int, int]],
) -> int:
    """Hand claim increments back for deliveries a dead session never attempted.

    Each claim is ``(target_id, attempt_count)`` as observed at claim time.
    The fence mirrors :func:`release_claimed_targets`, plus the absence of
    an attempt row for the claimed number: a settled outcome already owns
    its attempt and is never rewound. Refunded targets land ``failed`` with
    an immediate retry deadline and their decremented count, so the next
    claim re-increments to the same attempt number with no attempt row yet.
    """
    pairs = [(int(target_id), int(attempt)) for target_id, attempt in claims]
    pairs = [(target_id, attempt) for target_id, attempt in pairs if target_id > 0]
    if not pairs:
        return 0
    target_ids = [target_id for target_id, _attempt in pairs]
    attempts = [attempt for _target_id, attempt in pairs]

    async def _work(sess: AsyncSession) -> int:
        result = await sess.execute(
            _REFUND_CLAIMED,
            {
                "target_ids": target_ids,
                "attempts": attempts,
            },
        )
        return int(getattr(result, "rowcount", 0) or 0)

    return await run_transaction(_work)


async def cancel_run(
    run_id: int, *, error_detail: str, expected: bool = False
) -> CancelOutcome:
    """Cancel a run whose action is no longer expirable.

    The run's targets are locked first. If any target is in progress, another
    worker owns that delivery and the run keeps its status; its pending targets
    are left untouched. Otherwise the pending targets are terminalised and the
    run is cancelled. The requested reason is recorded even when a trigger
    already moved the run to a terminal status.
    """

    async def _work(sess: AsyncSession) -> CancelOutcome:
        # * Lock every target first: a worker that claims one after this read
        # * must wait until this transaction decides whether it owns the run.
        targets = (
            (await sess.execute(_CANCEL_TARGETS_LOCK, {"run_id": run_id}))
            .mappings()
            .all()
        )
        if any(str(target["status"]) == "in_progress" for target in targets):
            # * Another worker owns an in-flight delivery. Annotate the run but
            # * leave its status and every target untouched.
            status = await sess.scalar(
                _CANCEL_RUN, {"run_id": run_id, "error_detail": error_detail}
            )
            if status is None:
                return "missing"
            return "in_progress" if status in ("queued", "running") else "terminal"
        started = list(
            (await sess.execute(_CANCEL_TARGETS_START, {"run_id": run_id})).scalars()
        )
        if started:
            kind = "expected_cancel" if expected else "cancelled"
            await sess.execute(
                _CANCEL_TARGETS_END,
                {
                    "target_ids": started,
                    "error_detail": error_detail,
                    "error_kind": kind,
                },
            )
        # * Clear the retry deadlines before the run turns terminal. A target
        # * update fires refresh_moderation_enforcement_run, so this must run
        # * before _CANCEL_RUN; after it, the trigger would replace the
        # * cancelled status with failed or partial.
        await sess.execute(_CLEAR_CANCELLED_RETRIES, {"run_id": run_id})
        status = await sess.scalar(
            _CANCEL_RUN, {"run_id": run_id, "error_detail": error_detail}
        )
        if status is None:
            return "missing"
        if status == "cancelled":
            return "cancelled"
        if status in ("queued", "running"):
            return "in_progress"
        return "terminal"

    # * Cancellation locks targets before the run (through the refresh
    # * trigger), while redrive locks the run first. The inverse orders can
    # * deadlock; PostgreSQL aborts one transaction instead of hanging, and
    # * cancellation is idempotent, so a bounded retry on deadlock or
    # * serialization failure is safe. Other errors are not retried.
    attempt = 0
    while True:
        try:
            return await run_transaction(_work)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            attempt += 1
            orig = getattr(exc, "orig", None)
            sqlstate = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
            if attempt >= 3 or sqlstate not in ("40P01", "40001"):
                raise
            await asyncio.sleep(0.05 * attempt)


# ─────────────────────── Recovery and requeueing ────────────────── #


async def requeue_stale_runs(stale_after: timedelta = STALE_AFTER) -> None:
    """Return abandoned runs and in-flight targets to the queue.

    The stale-target transition is owned by the SQL recovery function shared
    with pg_cron; this transaction then reopens a run whose retry is due or
    whose worker vanished.
    """

    async def _work(sess: AsyncSession) -> None:
        params = {
            "stale_seconds": int(stale_after.total_seconds()),
            "max_attempts": MAX_ATTEMPTS,
            "primary_chat_id": cfg.main_group,
        }
        await sess.execute(_STALE_RECOVERY, params)
        await sess.execute(_REQUEUE_RUNS, params)

    await run_transaction(_work)


async def load_run_action(run_id: int) -> dict[str, object] | None:
    """Return the action of a claimed run, with its conflicting decisions.

    ``newer_active`` is true when a later decision of the same type and
    target is in force; a revoke run must not lift a restriction that a
    newer decision reinstated after this run was queued. ``active_ban`` is
    true when any ban on the target is in force; a kick repair must not
    unban a target that a federation ban now holds. ``has_claimable_target``
    reports whether any target of the run can actually be delivered, so a
    queued demote is not applied when every group has disconnected.
    """

    async def _work(sess: AsyncSession) -> dict[str, object] | None:
        result = await sess.execute(
            _RUN_ACTION, {"run_id": run_id, "primary_chat_id": cfg.main_group}
        )
        row = result.mappings().first()
        return dict(row) if row is not None else None

    return await run_transaction(_work)


# ───────────────────────────── Reporting ────────────────────────── #


async def run_report(run_id: int) -> dict[str, object] | None:
    """Return one run with its per-group targets for an operator summary."""

    async def _work(sess: AsyncSession) -> dict[str, object] | None:
        run_row = (
            (await sess.execute(_RUN_REPORT, {"run_id": run_id})).mappings().first()
        )
        if run_row is None:
            return None
        target_rows = (
            (await sess.execute(_TARGET_REPORT, {"run_id": run_id})).mappings().all()
        )
        report = dict(run_row)
        report["targets"] = [dict(row) for row in target_rows]
        return report

    return await run_transaction(_work)


async def list_unsettled_runs(limit: int = 10) -> list[dict[str, object]]:
    """Return the runs an operator may still have to repair.

    A run is unsettled while it is queued, running, partial, or failed.
    The rows carry the counters of the run plus the number of failed
    targets and the number of those whose retry budget is exhausted, so
    the operator view can separate "the worker will retry this" from
    "nothing will move until a person re-drives it".

    The limit is clamped: the command renders the rows in one message, and
    an unbounded read would let a backlog grow the reply without bound.
    """

    async def _work(sess: AsyncSession) -> list[dict[str, object]]:
        rows = (
            (await sess.execute(_UNSETTLED_RUNS, {"limit": max(1, min(limit, 50))}))
            .mappings()
            .all()
        )
        return [dict(row) for row in rows]

    return await run_transaction(_work)


async def terminal_warn_clear_candidates(
    limit: int = 50,
) -> dict[int, list[int]]:
    """Return landed chats of terminal automated bans that still hold live warns.

    A process that dies after the final chunk settlement commits but
    before its warn clear ran leaves the run terminal, so no worker ever
    replays the clear. This sweep selection is self-terminating: once the
    warns are cleared, the candidate disappears. Grouped by target user
    in first-seen order.
    """
    statement = _TERMINAL_WARN_CLEARS.bindparams(limit=limit)
    rows = await db_call(lambda: fetch_all(statement))
    grouped: dict[int, list[int]] = {}
    for row in rows:
        grouped.setdefault(int(row["target_user_id"]), []).append(int(row["chat_id"]))
    return grouped


async def redrive_run(
    run_id: int,
    *,
    chat_id: int | None = None,
    include_permanent: bool = False,
) -> RepairResult:
    """Bring retryable failed targets of one run forward for another attempt.

    A permanent refusal cannot recover until the bot's access is restored, so
    bulk re-drive leaves it terminal. An explicit single-group re-drive is the
    deliberate override after the operator has fixed that condition.
    """

    async def _work(sess: AsyncSession) -> RepairResult:
        status = await sess.scalar(_REDRIVE_RUN_LOCK, {"run_id": run_id})
        if status is None:
            return RepairResult("missing")
        if status == "cancelled":
            return RepairResult("cancelled")
        if status in ("queued", "running"):
            return RepairResult("in_progress")
        params = {
            "run_id": run_id,
            "chat_id": chat_id,
            "include_permanent": include_permanent,
        }
        rows = (await sess.execute(_REDRIVE_TARGETS, params)).mappings().all()
        if not rows:
            counts = (
                (await sess.execute(_REDRIVE_FAILED_COUNTS, params)).mappings().first()
            )
            permanent = int(dict(counts or {}).get("permanent") or 0)
            if permanent:
                return RepairResult("permanent_only", permanent)
            return RepairResult("no_failed_target")
        await sess.execute(_REDRIVE_RUN, {"run_id": run_id})
        return RepairResult("queued", len(rows))

    # * Redrive locks the run before its targets, while claim and settle
    # * lock targets before the run (through the refresh trigger). The
    # * inverse orders can deadlock an operator re-drive against a live
    # * delivery; the operation is idempotent, so a bounded retry on
    # * deadlock or serialization failure is safe, exactly like cancel.
    attempt = 0
    while True:
        try:
            return await run_transaction(_work)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            attempt += 1
            orig = getattr(exc, "orig", None)
            sqlstate = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
            if attempt >= 3 or sqlstate not in ("40P01", "40001"):
                raise
            await asyncio.sleep(0.05 * attempt)


__all__ = [
    "MAX_ATTEMPTS",
    "STALE_AFTER",
    "CancelOutcome",
    "RepairResult",
    "RepairState",
    "cancel_run",
    "claim_run",
    "claim_runs",
    "claim_targets",
    "complete_empty_run",
    "complete_target",
    "defer_runs",
    "has_deliverable_target",
    "list_unsettled_runs",
    "load_run_action",
    "queue_connect_replay",
    "queue_corrective_apply",
    "queue_join_enforcement",
    "queue_kick_unban_repair",
    "queue_run",
    "queue_stale_apply_revoke",
    "redrive_run",
    "refund_claimed_targets",
    "release_claimed_targets",
    "requeue_stale_runs",
    "run_id_by_idempotency_key",
    "run_report",
    "run_target_disposition",
    "terminal_warn_clear_candidates",
]

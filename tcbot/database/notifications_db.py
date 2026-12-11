# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Durable review-card edits whose direct Telegram update failed."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, text
from sqlalchemy.dialects.postgresql import insert as pg_insert

from tcbot.database.base import moderation_notification_tasks
from tcbot.database.engine import db_call, fetch_one, run_transaction
from tcbot.utils.logger import get_logger
from tcbot.utils.time_and_date import utc_now

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

log = get_logger(__name__)

_CLAIM_DUE = text(
    """
    WITH picked AS (
        SELECT id
          FROM moderation_notification_tasks
         WHERE state = 'pending'
           AND attempts < :max_attempts
           AND (next_retry_at IS NULL OR next_retry_at <= now())
         ORDER BY id
         FOR UPDATE SKIP LOCKED
         LIMIT :limit
    )
    UPDATE moderation_notification_tasks AS t
       SET attempts = t.attempts + 1,
           next_retry_at = now() + make_interval(secs => :retry_seconds),
           updated_at = now()
      FROM picked
     WHERE t.id = picked.id
    RETURNING t.id, t.action_id, t.chat_id, t.message_id, t.attempts,
              t.next_retry_at
    """
)

# * A task refused by the circuit breaker reached no Telegram call. The
# * claim already charged one attempt, so hand it back instead of letting a
# * few outages terminalize a decided card that was never edited.
_RELEASE_CLAIM = text(
    """
    UPDATE moderation_notification_tasks
       SET attempts = GREATEST(attempts - 1, 0),
           next_retry_at = now(),
           updated_at = now()
     WHERE id = :task_id
       AND state = 'pending'
       AND attempts = :expected_attempts
       AND message_id = :expected_message_id
        AND next_retry_at = :expected_next_retry_at
    """
)

_TASK_ACTION = text(
    """
    SELECT a.external_ref,
           a.target_user_id,
           a.status,
           a.metadata->>'review_message_id' AS review_message_id,
           EXISTS (
               SELECT 1
                 FROM moderation_appeals AS ap
                WHERE ap.action_id = a.id
                  AND ap.status = 'pending'
           ) AS has_pending_appeal
      FROM moderation_notification_tasks AS t
      JOIN moderation_actions AS a ON a.id = t.action_id
     WHERE t.id = :task_id
    """
)


async def queue_review_card_edit(
    sess: AsyncSession, action_id: int, chat_id: int, message_id: int
) -> None:
    """Queue one review-card edit inside the caller's transaction."""
    if action_id <= 0 or chat_id == 0 or message_id <= 0:
        return
    await sess.execute(
        pg_insert(moderation_notification_tasks)
        .values(
            action_id=action_id,
            chat_id=chat_id,
            message_id=message_id,
            kind="review_card",
            state="pending",
            attempts=0,
            next_retry_at=None,
            last_error=None,
        )
        .on_conflict_do_update(
            constraint="uq_moderation_notification_action_kind",
            set_={
                "chat_id": chat_id,
                "message_id": message_id,
                "state": "pending",
                "attempts": 0,
                "next_retry_at": None,
                "last_error": None,
                "updated_at": utc_now(),
            },
        )
    )


async def enqueue_review_card_edit(
    action_id: int, chat_id: int, message_id: int
) -> None:
    """Queue a card edit in its own transaction; failures are logged."""
    if action_id <= 0 or chat_id == 0 or message_id <= 0:
        return
    try:
        await run_transaction(
            lambda sess: queue_review_card_edit(sess, action_id, chat_id, message_id)
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception(
            "Review-card outbox write failed for action=%d message=%d",
            action_id,
            message_id,
        )


async def claim_due_tasks(
    limit: int = 10, *, retry_after: timedelta, max_attempts: int = 5
) -> list[dict[str, object]]:
    """Claim due card edits and reserve their next retry window.

    Rows whose attempt budget is already spent are terminalized in the
    same transaction instead of being claimed again: a process that
    died after its claim committed must not keep re-editing the card
    past the ceiling on every later tick.
    """
    exhausted: list[dict[str, object]] = []

    async def _work(sess: AsyncSession) -> list[dict[str, object]]:
        result = await sess.execute(
            text(
                """
                UPDATE moderation_notification_tasks
                   SET state = 'failed',
                       last_error = 'attempt budget exhausted',
                       updated_at = now()
                 WHERE state = 'pending'
                   AND attempts >= :max_attempts
                RETURNING id, action_id, chat_id, message_id
                """
            ),
            {"max_attempts": max_attempts},
        )
        exhausted.extend(dict(row) for row in result.mappings())
        result = await sess.execute(
            _CLAIM_DUE,
            {
                "limit": limit,
                "max_attempts": max_attempts,
                "retry_seconds": max(1, int(retry_after.total_seconds())),
            },
        )
        return [dict(row) for row in result.mappings()]

    claimed = await run_transaction(_work)
    # * Log only after the transaction commits, so a rolled-back
    # * terminalization never reports a failure that did not land.
    for row in exhausted:
        log.error(
            "Review-card edit exhausted its attempt budget for action=%s "
            "chat=%s message=%s (task %s)",
            row.get("action_id"),
            row.get("chat_id"),
            row.get("message_id"),
            row.get("id"),
        )
    return claimed


async def release_claim(
    task_id: int,
    *,
    expected_attempts: int,
    expected_message_id: int,
    expected_next_retry_at: Any,
) -> None:
    """Return an unexecuted claim to the due queue with its budget intact.

    The worker claims a card before checking whether the Telegram circuit can
    admit an edit. When admission is refused, no delivery happened, so the
    attempt charged by the claim must be restored rather than accumulate
    toward the terminal-failure ceiling. The expected values keep a newer
    claimant from being rewound by this release: a re-queue clears the claim's
    reserved deadline, so a delayed release from the previous claim no longer
    matches the row.
    """

    async def _work(sess: AsyncSession) -> None:
        await sess.execute(
            _RELEASE_CLAIM,
            {
                "task_id": task_id,
                "expected_attempts": expected_attempts,
                "expected_message_id": expected_message_id,
                "expected_next_retry_at": expected_next_retry_at,
            },
        )

    await run_transaction(_work)


async def load_task_action(task_id: int) -> dict[str, object] | None:
    """Return the decision a card-edit task belongs to.

    One statement has statement-level snapshot consistency, so the
    autocommit read path applies: it keeps the gate, circuit, and timeout
    accounting of ``db_call`` without paying for a write transaction and
    its commit.
    """
    statement = _TASK_ACTION.bindparams(task_id=task_id)
    row = await db_call(lambda: fetch_one(statement))
    return dict(row) if row is not None else None


async def complete_task(
    task_id: int,
    *,
    state: str,
    error: str | None = None,
    retry_after: timedelta | None = None,
    expected_attempts: int | None = None,
    expected_message_id: int | None = None,
    expected_next_retry_at: Any = None,
) -> None:
    """Mark one card-edit task terminal or schedule its next retry.

    A worker passes the attempt count, card message id, and reserved
    retry deadline it observed at claim time. The update applies only
    while all three still match the pending row, so a re-queued task
    cannot be completed by the previous worker even when the attempt
    counter wrapped back to the same value.
    """
    if state not in ("pending", "sent", "failed", "skipped"):
        raise ValueError(f"Refusing unknown notification state {state!r}")
    # * The claim reserves the retry window with the PostgreSQL clock. Use the
    # * same clock here: a host clock lead would make a retry due before the
    # * deadline the claim recorded, and a lag would delay a decided card.
    values: dict[str, Any] = {
        "state": state,
        "last_error": error,
        "updated_at": func.now(),
        "next_retry_at": None,
    }
    if retry_after is not None:
        seconds = max(1, int(retry_after.total_seconds()))
        values["next_retry_at"] = func.now() + timedelta(seconds=seconds)
    stmt = moderation_notification_tasks.update().where(
        moderation_notification_tasks.c.id == task_id
    )
    if expected_attempts is not None:
        stmt = stmt.where(
            moderation_notification_tasks.c.state == "pending",
            moderation_notification_tasks.c.attempts == expected_attempts,
        )
    if expected_message_id is not None:
        stmt = stmt.where(
            moderation_notification_tasks.c.message_id == expected_message_id
        )
    if expected_next_retry_at is not None:
        stmt = stmt.where(
            moderation_notification_tasks.c.next_retry_at == expected_next_retry_at
        )
    await run_transaction(lambda sess: sess.execute(stmt.values(**values)))

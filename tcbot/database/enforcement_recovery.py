# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Return claimed enforcement targets to the queue after a worker stops."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import text

from tcbot.database.enforcement_ledger import MAX_ATTEMPTS
from tcbot.database.engine import run_transaction

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.ext.asyncio import AsyncSession

# * A cancellation before settlement must not wait for the stale sweep. The
# * target state machine only accepts in_progress -> terminal, so a stranded
# * target becomes a failed attempt with a due retry, or terminal when its
# * budget is spent. The claim already charged the attempt, so it is not
# * incremented here.
_RELEASE_CLAIMED = text(
    """
    UPDATE moderation_enforcement_targets AS t
       SET status = 'failed',
           next_retry_at = CASE
               WHEN t.attempt_count < :max_attempts THEN now()
               ELSE NULL
           END,
           last_error_kind = CASE
               WHEN t.attempt_count < :max_attempts THEN 'worker_cancelled'
               ELSE 'attempts_exhausted'
           END,
           last_error_detail = CASE
               WHEN t.attempt_count < :max_attempts
                   THEN 'Worker stopped before the delivery outcome was recorded'
               ELSE 'Worker stopped after the target exhausted its attempt budget'
           END,
           updated_at = now()
     WHERE t.run_id = ANY(:run_ids)
       AND t.status = 'in_progress'
    """
)


async def release_claimed_targets(run_ids: Sequence[int]) -> int:
    """Terminalise in-progress targets of *run_ids* so their run can requeue."""
    ids = [int(run_id) for run_id in run_ids if int(run_id) > 0]
    if not ids:
        return 0

    async def _work(sess: AsyncSession) -> int:
        result = await sess.execute(
            _RELEASE_CLAIMED, {"run_ids": ids, "max_attempts": MAX_ATTEMPTS}
        )
        return int(getattr(result, "rowcount", 0) or 0)

    return await run_transaction(_work)


__all__ = ["release_claimed_targets"]

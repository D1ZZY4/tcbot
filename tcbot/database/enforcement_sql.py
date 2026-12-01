# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""SQL statements that settle or defer enforcement runs.

Keeping these statements beside the ledger would push that module past the
file budget. They are plain text constants with no imports from the rest of
the application, so they can live in a dependency leaf.
"""

from __future__ import annotations

from sqlalchemy import text

_COMPLETE_EMPTY_RUN = text(
    """
    UPDATE moderation_enforcement_runs
       SET status = 'completed', finished_at = now(), updated_at = now()
     WHERE id = :run_id
       AND NOT EXISTS (
           SELECT 1 FROM moderation_enforcement_targets WHERE run_id = :run_id
       )
    """
)

# * A target that can still reach Telegram: pending or due for retry, in an
# * active connected chat (or the configured primary group). A run with rows
# * but none of these would be claimed and deferred forever.
_HAS_DELIVERABLE_TARGET = text(
    """
    SELECT EXISTS (
        SELECT 1
          FROM moderation_enforcement_targets AS t
         WHERE t.run_id = :run_id
           AND (
                t.status = 'pending'
                OR (
                    t.status = 'failed'
                    AND t.next_retry_at IS NOT NULL
                    AND t.next_retry_at <= now()
                )
           )
           AND EXISTS (
                SELECT 1
                  FROM connected_chats AS cc
                 WHERE cc.chat_id = t.chat_id
                   AND (cc.is_active OR cc.chat_id = :primary_chat_id)
           )
    ) AS deliverable
    """
)

_CANCEL_RUN = text(
    """
    UPDATE moderation_enforcement_runs
       SET status = 'cancelled',
           finished_at = now(),
           updated_at = now(),
           metadata = metadata || jsonb_build_object(
               'cancel_reason', CAST(:error_detail AS text)
           )
     WHERE id = :run_id AND status IN ('queued', 'running', 'failed', 'partial')
    """
)

# * Cancellation terminalises targets via pending -> in_progress -> terminal
# * before the run is cancelled; a cancelled run is a terminal guard.
_CANCEL_TARGETS_START = text(
    """
    UPDATE moderation_enforcement_targets
       SET status = 'in_progress', updated_at = now()
     WHERE run_id = :run_id AND status = 'pending'
    """
)

_CANCEL_TARGETS_END = text(
    """
    UPDATE moderation_enforcement_targets
       SET status = 'failed',
           last_error_kind = :error_kind,
           last_error_detail = :error_detail,
           next_retry_at = NULL,
           completed_at = now(),
           updated_at = now()
     WHERE run_id = :run_id AND status = 'in_progress'
    """
)

# * Claimed runs with no in_progress target return to the queue immediately.
_DEFER_RUNS = text(
    """
    UPDATE moderation_enforcement_runs AS r
       SET status = 'queued',
           finished_at = NULL,
           updated_at = now()
      WHERE r.id = ANY(:run_ids)
        AND r.status = 'running'
        AND NOT EXISTS (
            SELECT 1
              FROM moderation_enforcement_targets AS t
             WHERE t.run_id = r.id
               AND t.status = 'in_progress'
        )
     RETURNING r.id
    """
)

__all__ = [
    "_CANCEL_RUN",
    "_CANCEL_TARGETS_END",
    "_CANCEL_TARGETS_START",
    "_COMPLETE_EMPTY_RUN",
    "_DEFER_RUNS",
    "_HAS_DELIVERABLE_TARGET",
]

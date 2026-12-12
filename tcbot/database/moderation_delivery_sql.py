# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Raw SQL statements owned by moderation delivery.

Only :mod:`tcbot.database.moderation_delivery` imports these statements. They
are plain text constants with no application imports so the database layer
stays a dependency leaf.
"""

from __future__ import annotations

from sqlalchemy import text

# ───────────────────────────── Claims ───────────────────────────── #

# * Claim order is last-touched first-out, not oldest-created first: a
# * deferred run bumps updated_at on both claim and defer, so gate-deferred
# * or disconnected runs rotate behind fresh queued runs instead of
# * occupying the same oldest slots every tick and starving new deliveries.
_RUN_CLAIM = text(
    """
    WITH picked AS (
        SELECT id
          FROM moderation_enforcement_runs
         WHERE status = 'queued'
           AND operation IN ('apply', 'revoke', 'reconcile')
           AND (
               operation <> 'reconcile'
               OR created_at <= now() - make_interval(secs => :reconcile_grace_seconds)
           )
         ORDER BY updated_at, created_at
         FOR UPDATE SKIP LOCKED
         LIMIT :limit
    )
    UPDATE moderation_enforcement_runs AS r
       SET status = 'running',
           started_at = COALESCE(r.started_at, now()),
           updated_at = now()
      FROM picked
     WHERE r.id = picked.id
    RETURNING r.id, r.action_id, r.operation
    """
)

_CLAIM_ONE_RUN = text(
    """
    UPDATE moderation_enforcement_runs
       SET status = 'running',
           started_at = COALESCE(started_at, now()),
           updated_at = now()
     WHERE id = :run_id AND status = 'queued'
    RETURNING id, action_id, operation
    """
)

_TARGET_CLAIM = text(
    """
    WITH picked AS (
        SELECT t.id
          FROM moderation_enforcement_targets AS t
          JOIN moderation_enforcement_runs AS r ON r.id = t.run_id
         WHERE t.run_id = :run_id
           AND EXISTS (
               SELECT 1
                 FROM connected_chats AS cc
                WHERE cc.chat_id = t.chat_id
                  AND (cc.is_active OR cc.chat_id = :primary_chat_id)
           )
           AND (
               (
                   t.status = 'pending'
                   AND (
                       r.operation <> 'reconcile'
                       OR r.created_at
                           <= now() - make_interval(secs => :reconcile_grace_seconds)
                   )
               )
               OR (t.status = 'failed' AND t.next_retry_at IS NOT NULL
                   AND t.next_retry_at <= now()
                   AND EXISTS (
                       SELECT 1
                         FROM connected_chats AS cc
                        WHERE cc.chat_id = t.chat_id
                          AND (cc.is_active OR cc.chat_id = :primary_chat_id)
                   ))
           )
         ORDER BY t.id
         FOR UPDATE OF t SKIP LOCKED
         LIMIT :limit
    )
    UPDATE moderation_enforcement_targets AS t
       SET status = 'in_progress', updated_at = now()
      FROM picked
     WHERE t.id = picked.id
    RETURNING t.id, t.chat_id, t.attempt_count
    """
)

# * The caller reads the current attempt under this lock so a stale worker
# * cannot record an outcome against a newer claim.
_TARGET_LOCK = text(
    """
    SELECT status, attempt_count
      FROM moderation_enforcement_targets
     WHERE id = :target_id
       FOR UPDATE
    """
)

_ATTEMPT_INSERT = text(
    """
    INSERT INTO moderation_enforcement_attempts (
        target_id, attempt_number, outcome, error_kind, error_code, error_detail
    )
    VALUES (
        :target_id, :attempt_number, :outcome, :error_kind, :error_code,
        :error_detail
    )
    """
)

# * The attempt fence is part of the update, not only of the read above: a
# * newer attempt must stay owned by the worker that claimed it.
_TARGET_UPDATE = text(
    """
    UPDATE moderation_enforcement_targets
       SET status = :status,
           first_attempt_at = COALESCE(first_attempt_at, now()),
           last_attempt_at = now(),
           completed_at = CASE WHEN :status IN ('succeeded', 'skipped', 'failed')
                               THEN now() ELSE NULL END,
           last_error_kind = :error_kind,
           last_error_code = :error_code,
           last_error_detail = :error_detail,
           next_retry_at = CASE
               WHEN CAST(:retry_after_seconds AS double precision) IS NOT NULL
                   THEN now() + make_interval(
                       secs => CAST(:retry_after_seconds AS double precision)
                   )
               ELSE NULL
           END,
           updated_at = now()
     WHERE id = :target_id
       AND status = 'in_progress'
       AND attempt_count = :expected_attempt
    """
)

# * Released claims are target-scoped and fenced by the attempt the worker
# * actually claimed. A run-scoped release could terminalise another worker's
# * in-flight delivery.
_RELEASE_CLAIMED = text(
    """
    WITH claimed AS (
        SELECT target_id, attempt_count
          FROM unnest(
              CAST(:target_ids AS bigint[]),
              CAST(:attempts AS integer[])
          ) AS claimed(target_id, attempt_count)
    )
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
      FROM claimed
     WHERE t.id = claimed.target_id
       AND t.attempt_count = claimed.attempt_count
       AND t.status = 'in_progress'
    """
)

# * Auth-dead refund: the delivery never reached Telegram, so the claim's
# * attempt increment is handed back instead of spent. Fenced by the claimed
# * attempt and by the absence of an attempt row for that number
# * (complete_target inserts the row and settles atomically, so a present
# * row means the outcome already landed and must not be rewound). The
# * in_progress -> failed trigger branch never assigns attempt_count, so
# * the decremented value survives; reclaim re-increments it.
_REFUND_CLAIMED = text(
    """
    WITH claimed AS (
        SELECT target_id, attempt_count
          FROM unnest(
              CAST(:target_ids AS bigint[]),
              CAST(:attempts AS integer[])
          ) AS claimed(target_id, attempt_count)
    )
    UPDATE moderation_enforcement_targets AS t
       SET status = 'failed',
           attempt_count = t.attempt_count - 1,
           next_retry_at = now(),
           last_error_kind = 'auth_dead_refund',
           last_error_code = NULL,
           last_error_detail =
               'MTProto auth session invalidated before delivery; attempt refunded',
           updated_at = now()
      FROM claimed
     WHERE t.id = claimed.target_id
       AND t.attempt_count = claimed.attempt_count
       AND claimed.attempt_count >= 1
       AND t.status = 'in_progress'
       AND NOT EXISTS (
           SELECT 1
             FROM moderation_enforcement_attempts AS a
            WHERE a.target_id = t.id
              AND a.attempt_number = t.attempt_count
       )
    """
)

# ───────────────────────────── Queueing ─────────────────────────── #

_QUEUE_RUN = text(
    """
    INSERT INTO moderation_enforcement_runs (
        action_id, operation, idempotency_key, requested_by_user_id, status
    )
    VALUES (:action_id, :operation, :idempotency_key, :requested_by_user_id, 'queued')
    ON CONFLICT (idempotency_key) DO NOTHING
    RETURNING id
    """
)

_RUN_BY_KEY = text(
    """
    SELECT id, status, action_id, operation
      FROM moderation_enforcement_runs
     WHERE idempotency_key = :idempotency_key
    """
)

# * Scope includes connected groups, the inactive primary and the origin.
# * The predicate admits the primary; other inactive chats are never queued.
_QUEUE_TARGETS = text(
    """
    INSERT INTO moderation_enforcement_targets (run_id, chat_id)
    SELECT :run_id, cc.chat_id
      FROM connected_chats AS cc
     WHERE cc.chat_id = ANY(:chat_ids)
       AND (cc.is_active OR cc.chat_id = :primary_chat_id)
    ON CONFLICT (run_id, chat_id) DO NOTHING
    """
)

_JOIN_ACTION_LOCK = text(
    """
    SELECT status
      FROM moderation_actions
     WHERE id = :action_id
       FOR UPDATE
    """
)

_JOIN_REPAIR_LATEST = text(
    """
    SELECT id, status, idempotency_key
      FROM moderation_enforcement_runs
     WHERE action_id = :action_id
       AND operation = 'apply'
       AND idempotency_key LIKE :prefix
     ORDER BY id DESC
     LIMIT 1
    """
)

_JOIN_REPAIR_VERSION = text(
    """
    SELECT COALESCE(
        max(split_part(idempotency_key, ':' || 'v', 2)::integer),
        0
    )
      FROM moderation_enforcement_runs
     WHERE action_id = :action_id
       AND operation = 'apply'
       AND idempotency_key LIKE :prefix
    """
)

_CORRECTIVE_LATEST = text(
    """
    SELECT id, status, idempotency_key
      FROM moderation_enforcement_runs
     WHERE action_id = :action_id
       AND operation = :operation
       AND idempotency_key LIKE :prefix
     ORDER BY id DESC
     LIMIT 1
    """
)

_CORRECTIVE_VERSION = text(
    """
    SELECT COALESCE(
        max(ltrim(substring(idempotency_key from '[^:]*$'), 'v')::integer),
        0
    )
      FROM moderation_enforcement_runs
     WHERE action_id = :action_id
       AND operation = :operation
       AND idempotency_key LIKE :prefix
    """
)

_KICK_ACTION_EXISTS = text(
    """
    SELECT 1
      FROM moderation_actions
     WHERE id = :action_id
       AND action_type = 'kick'
       AND scope_type = 'chat'
       AND chat_id = :chat_id
    """
)

_CONNECT_REPLAY_ACTIONS = text(
    """
    SELECT a.id, a.target_user_id, a.action_type
      FROM moderation_actions AS a
     WHERE a.status = 'active'
       AND a.action_type IN ('ban', 'mute')
       AND a.scope_type = 'community'
       AND a.target_user_id = ANY(:user_ids)
       AND (a.expires_at IS NULL OR a.expires_at > now())
    """
)

# ─────────────────────────── Delivery gate ──────────────────────── #

# * A target that can still reach Telegram: pending, owned by a live worker,
# * or due for retry, in an active connected chat (or the configured primary
# * group). An in-progress target is owned work, not absent work: cancelling
# * its run would terminalise another worker's delivery.
_HAS_DELIVERABLE_TARGET = text(
    """
    SELECT EXISTS (
        SELECT 1
          FROM moderation_enforcement_targets AS t
         WHERE t.run_id = :run_id
           AND (
                t.status IN ('pending', 'in_progress')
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

# * Target counts with no connected-chat condition: the empty-claim branch
# * uses them to tell a truly empty run from retryable work whose chats are
# * disconnected. Retryable work is deferred, never cancelled, because a
# * cancelled run clears its deadlines and reconnect replay only re-queues
# * applies, so a lost revoke would never be re-driven.
_RUN_TARGET_DISPOSITION = text(
    """
    SELECT
        count(*) AS total_rows,
        count(*) FILTER (
            WHERE status = 'pending'
               OR (status = 'failed' AND next_retry_at IS NOT NULL)
        ) AS retryable_rows
      FROM moderation_enforcement_targets
     WHERE run_id = :run_id
    """
)

# * Cancellation records the requested reason even when the trigger already
# * moved the run to a terminal status. Status changes only while the run is
# * active and no other worker owns an in-progress target.
_CANCEL_RUN = text(
    """
    UPDATE moderation_enforcement_runs
       SET status = CASE
               WHEN status IN ('queued', 'running', 'failed', 'partial')
                    AND NOT EXISTS (
                        SELECT 1
                          FROM moderation_enforcement_targets AS t
                         WHERE t.run_id = :run_id
                           AND t.status = 'in_progress'
                    )
               THEN 'cancelled'
               ELSE status
           END,
           finished_at = CASE
               WHEN status IN ('queued', 'running', 'failed', 'partial')
                    AND NOT EXISTS (
                        SELECT 1
                          FROM moderation_enforcement_targets AS t
                         WHERE t.run_id = :run_id
                           AND t.status = 'in_progress'
                    )
               THEN now()
               ELSE finished_at
           END,
           metadata = CASE
               WHEN metadata ? 'cancel_reason' THEN metadata
               ELSE metadata || jsonb_build_object(
                   'cancel_reason', CAST(:error_detail AS text)
               )
           END,
           updated_at = now()
     WHERE id = :run_id
    RETURNING status
    """
)

# * Only the pending targets this cancellation starts are terminalised. The
# * run's targets are locked first so a worker cannot claim one between the
# * ownership check and the cancellation.
_CANCEL_TARGETS_LOCK = text(
    """
    SELECT id, status
      FROM moderation_enforcement_targets
     WHERE run_id = :run_id
     ORDER BY id
       FOR UPDATE
    """
)

_CANCEL_TARGETS_START = text(
    """
    UPDATE moderation_enforcement_targets
       SET status = 'in_progress', updated_at = now()
     WHERE run_id = :run_id AND status = 'pending'
    RETURNING id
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
     WHERE id = ANY(:target_ids) AND status = 'in_progress'
    """
)

# * A cancelled run is terminal, so a failed target that still carries a
# * retry deadline could never fire. Clear those deadlines when the run is
# * cancelled; the target status and its error detail stay for the report.
_CLEAR_CANCELLED_RETRIES = text(
    """
    UPDATE moderation_enforcement_targets
       SET next_retry_at = NULL,
           updated_at = now()
     WHERE run_id = :run_id
       AND status = 'failed'
       AND next_retry_at IS NOT NULL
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

_COMPLETE_EMPTY_RUN = text(
    """
    UPDATE moderation_enforcement_runs
       SET status = 'completed', finished_at = now(), updated_at = now()
     WHERE id = :run_id
       AND status IN ('queued', 'running')
       AND NOT EXISTS (
           SELECT 1 FROM moderation_enforcement_targets WHERE run_id = :run_id
       )
    """
)

# ─────────────────────── Recovery and requeueing ────────────────── #

# * The inactive primary group keeps retries; disconnected groups stay excluded.
_REQUEUE_RUNS = text(
    """
    UPDATE moderation_enforcement_runs AS r
       SET status = 'queued',
           finished_at = NULL,
           updated_at = now()
     WHERE (
               r.status = 'running'
               AND r.updated_at < now() - make_interval(secs => :stale_seconds)
           )
        OR (
               r.status IN ('failed', 'partial', 'completed')
               AND EXISTS (
                   SELECT 1
                     FROM moderation_enforcement_targets AS t
                      JOIN connected_chats AS cc ON cc.chat_id = t.chat_id
                     WHERE t.run_id = r.id
                      AND t.status = 'failed'
                      AND t.next_retry_at IS NOT NULL
                      AND t.next_retry_at <= now()
                      AND (cc.is_active OR cc.chat_id = :primary_chat_id)
               )
           )
    RETURNING r.id
    """
)

# * One database-owned stale-target recovery, shared with pg_cron.
_STALE_RECOVERY = text(
    """
    SELECT reconcile_stuck_enforcement_targets(
        make_interval(secs => :stale_seconds),
        :max_attempts
    )
    """
)

# ───────────────────────────── Reporting ────────────────────────── #

_RUN_ACTION = text(
    """
    SELECT a.id AS action_id,
           a.target_user_id,
           a.action_type,
           a.status AS action_status,
           a.action_origin,
            a.expires_at,
           now() AS server_now,
           r.operation,
           r.requested_by_user_id,
           r.idempotency_key AS run_idempotency_key,
           a.actor_user_id AS actor_user_id,
           EXISTS (
               SELECT 1
                 FROM moderation_actions AS n
                WHERE n.target_user_id = a.target_user_id
                  AND n.action_type = a.action_type
                  AND n.scope_type = 'community'
                  AND n.status = 'active'
                  AND (n.expires_at IS NULL OR n.expires_at > now())
                  AND n.id > a.id
           ) AS newer_active,
           EXISTS (
               SELECT 1
                 FROM moderation_actions AS b
                WHERE b.target_user_id = a.target_user_id
                  AND b.action_type = 'ban'
                  AND b.scope_type = 'community'
                  AND b.status = 'active'
                  AND (b.expires_at IS NULL OR b.expires_at > now())
           ) AS active_ban,
           (
               SELECT n.id
                 FROM moderation_actions AS n
                WHERE n.target_user_id = a.target_user_id
                  AND n.action_type = a.action_type
                  AND n.scope_type = 'community'
                  AND n.status = 'active'
                  AND (n.expires_at IS NULL OR n.expires_at > now())
                  AND n.id > a.id
                ORDER BY n.id DESC
                LIMIT 1
           ) AS newer_action_id,
           (
               SELECT b.id
                 FROM moderation_actions AS b
                WHERE b.target_user_id = a.target_user_id
                  AND b.action_type = 'ban'
                  AND b.scope_type = 'community'
                  AND b.status = 'active'
                  AND (b.expires_at IS NULL OR b.expires_at > now())
                ORDER BY b.id DESC
                LIMIT 1
           ) AS active_ban_action_id,
           EXISTS (
               SELECT 1
                 FROM moderation_actions AS m
                WHERE m.target_user_id = a.target_user_id
                  AND m.action_type = 'mute'
                  AND m.scope_type = 'community'
                  AND m.status = 'active'
                  AND (m.expires_at IS NULL OR m.expires_at > now())
           ) AS active_mute,
           (
               SELECT m.id
                 FROM moderation_actions AS m
                WHERE m.target_user_id = a.target_user_id
                  AND m.action_type = 'mute'
                  AND m.scope_type = 'community'
                  AND m.status = 'active'
                  AND (m.expires_at IS NULL OR m.expires_at > now())
                ORDER BY m.id DESC
                LIMIT 1
           ) AS active_mute_action_id,
           EXISTS (
               SELECT 1
                 FROM moderation_enforcement_targets AS t
                WHERE t.run_id = r.id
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
                         AND (
                              cc.is_active
                              OR cc.chat_id = :primary_chat_id
                         )
                  )
           ) AS has_claimable_target
      FROM moderation_enforcement_runs AS r
      JOIN moderation_actions AS a ON a.id = r.action_id
     WHERE r.id = :run_id
    """
)

_TERMINAL_WARN_CLEARS = text(
    """
    SELECT a.target_user_id AS target_user_id, t.chat_id AS chat_id
      FROM moderation_enforcement_runs AS r
      JOIN moderation_actions AS a ON a.id = r.action_id
      JOIN moderation_enforcement_targets AS t
        ON t.run_id = r.id AND t.status IN ('succeeded', 'skipped')
     WHERE r.operation = 'apply'
       AND r.status IN ('completed', 'partial', 'failed')
       AND a.action_type = 'ban'
       AND a.action_origin = 'automated'
       AND a.status = 'active'
       AND EXISTS (
           SELECT 1
             FROM moderation_actions AS w
            WHERE w.action_type = 'warn'
              AND w.target_user_id = a.target_user_id
              AND w.chat_id = t.chat_id
              AND w.status = 'completed'
              AND (w.expires_at IS NULL OR w.expires_at > now())
       )
     ORDER BY r.finished_at, r.id, t.id
     LIMIT :limit
    """
)

_RUN_REPORT = text(
    """
    SELECT r.id, r.action_id, r.operation, r.status, r.target_count,
           r.succeeded_count, r.failed_count, r.skipped_count,
           r.started_at, r.finished_at
      FROM moderation_enforcement_runs AS r
     WHERE r.id = :run_id
    """
)

_TARGET_REPORT = text(
    """
    SELECT t.id, t.chat_id, t.status, t.attempt_count, t.last_error_kind,
           t.last_error_detail, t.next_retry_at, tc.title
      FROM moderation_enforcement_targets AS t
      LEFT JOIN telegram_chats AS tc ON tc.chat_id = t.chat_id
     WHERE t.run_id = :run_id
     ORDER BY t.id
    """
)

# * Only runs a person may still have to act on.
_UNSETTLED_RUNS = text(
    """
    SELECT r.id, r.action_id, r.operation, r.status, r.target_count,
           r.succeeded_count, r.failed_count, r.skipped_count,
           a.action_type, a.target_user_id, a.status AS action_status,
           r.created_at, r.updated_at,
           count(t.id) FILTER (WHERE t.status = 'failed') AS failed_targets,
           count(t.id) FILTER (
               WHERE t.status = 'failed' AND t.next_retry_at IS NULL
           ) AS exhausted_targets
      FROM moderation_enforcement_runs AS r
      JOIN moderation_actions AS a ON a.id = r.action_id
      LEFT JOIN moderation_enforcement_targets AS t ON t.run_id = r.id
     WHERE r.status IN ('queued', 'running', 'partial', 'failed')
     GROUP BY r.id, a.action_type, a.target_user_id, a.status
     ORDER BY r.updated_at DESC, r.id DESC
     LIMIT :limit
    """
)

_REDRIVE_RUN_LOCK = text(
    """
    SELECT status
      FROM moderation_enforcement_runs
     WHERE id = :run_id
       FOR UPDATE
    """
)

# * Replay brings the retry deadline forward; the trigger accepts failed ->
# * failed when it changes and attempt history is preserved.
_REDRIVE_TARGETS = text(
    """
    UPDATE moderation_enforcement_targets
       SET next_retry_at = now(),
           updated_at = now()
     WHERE run_id = :run_id
       AND status = 'failed'
       AND (
           CAST(:include_permanent AS boolean)
           OR last_error_kind IS DISTINCT FROM 'permanent'
       )
       AND (CAST(:chat_id AS bigint) IS NULL OR chat_id = :chat_id)
    RETURNING id
    """
)

_REDRIVE_FAILED_COUNTS = text(
    """
    SELECT count(*) FILTER (WHERE status = 'failed') AS failed,
           count(*) FILTER (
               WHERE status = 'failed' AND last_error_kind = 'permanent'
           ) AS permanent
      FROM moderation_enforcement_targets
     WHERE run_id = :run_id
       AND (CAST(:chat_id AS bigint) IS NULL OR chat_id = :chat_id)
    """
)

_REDRIVE_RUN = text(
    """
    UPDATE moderation_enforcement_runs
       SET status = 'queued',
           finished_at = NULL,
           updated_at = now()
     WHERE id = :run_id
    """
)

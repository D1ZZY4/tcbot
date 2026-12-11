# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Critical enforcement SQL clauses stay pinned without a live database.

The full ledger suite needs PostgreSQL and is deselected in a default run.
These compile-only checks keep the load-bearing clauses visible so a future
edit cannot silently drop locking, idempotency, or scoped targeting.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from pathlib import Path

import pytest

from tcbot.database import moderation_delivery as ledger
from tests.postgres_support import compile_sql


def test_run_claim_locks_and_skips_rows() -> None:
    sql = compile_sql(ledger._RUN_CLAIM)
    assert "status = 'queued'" in sql
    assert "FOR UPDATE SKIP LOCKED" in sql
    assert "ORDER BY updated_at, created_at" in sql
    # * A dormant kick reconcile must not be claimed before its grace ends.
    assert ":reconcile_grace_seconds" in sql


def test_target_claim_admits_due_retries_only_in_active_or_primary_chats() -> None:
    sql = compile_sql(ledger._TARGET_CLAIM)
    assert "FOR UPDATE OF t SKIP LOCKED" in sql
    assert "next_retry_at <= now()" in sql
    assert "cc.is_active OR cc.chat_id = :primary_chat_id" in sql
    assert "r.operation <> 'reconcile'" in sql
    assert ":reconcile_grace_seconds" in sql


def test_run_queue_is_idempotent() -> None:
    sql = compile_sql(ledger._QUEUE_RUN)
    assert "ON CONFLICT (idempotency_key) DO NOTHING" in sql


def test_deliverable_target_counts_a_live_claim() -> None:
    """An in-progress target is owned work, not an absent target."""
    sql = compile_sql(ledger._HAS_DELIVERABLE_TARGET)
    assert "t.status IN ('pending', 'in_progress')" in sql


def test_cancellation_never_terminalises_another_workers_claim() -> None:
    """Cancel only terminalises the pending targets it started itself."""
    sql = compile_sql(ledger._CANCEL_TARGETS_END)
    assert "id = ANY(:target_ids)" in sql
    assert "status = 'in_progress'" in sql
    run_sql = compile_sql(ledger._CANCEL_RUN)
    assert "t.status = 'in_progress'" in run_sql
    assert "metadata ? 'cancel_reason'" in run_sql


def test_python_and_sql_delivery_limits_agree() -> None:
    """The attempt ceiling and stale window cannot drift between layers."""
    sql = (
        Path(__file__).resolve().parents[1]
        / "tcbot"
        / "database"
        / "schema"
        / "functions"
        / "moderation.sql"
    ).read_text(encoding="utf-8")
    assert f"p_max_attempts integer DEFAULT {ledger.MAX_ATTEMPTS}" in sql
    assert (
        f"p_stale_after interval DEFAULT "
        f"'{_interval_literal(ledger.STALE_AFTER)}'::interval"
    ) in sql


def _interval_literal(value: object) -> str:
    """Render a timedelta in the canonical ``HH:MM:SS`` interval form."""
    assert isinstance(value, timedelta)
    total = int(value.total_seconds())
    hours, remainder = divmod(total, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def test_target_queue_scopes_to_primary_or_active_chats() -> None:
    sql = compile_sql(ledger._QUEUE_TARGETS)
    assert "cc.chat_id = ANY(:chat_ids)" in sql
    assert "(cc.is_active OR cc.chat_id = :primary_chat_id)" in sql
    assert "ON CONFLICT (run_id, chat_id) DO NOTHING" in sql


def test_exhausted_targets_are_never_requeued() -> None:
    """The SQL recovery keeps an exhausted target terminal.

    The canonical schema body owns the attempt ceiling and the
    ``attempts_exhausted`` outcome; it is shared with pg_cron.
    """
    sql = (
        Path(__file__).resolve().parents[1]
        / "tcbot"
        / "database"
        / "schema"
        / "functions"
        / "moderation.sql"
    ).read_text(encoding="utf-8")
    start = sql.index("reconcile_stuck_enforcement_targets")
    body = " ".join(sql[start : sql.index("$$;", start)].split())
    assert "t.attempt_count < p_max_attempts THEN now() ELSE NULL" in body
    assert "'worker_timeout'" in body
    assert "'attempts_exhausted'" in body
    assert "DEFAULT '00:30:00'" in body


def test_bulk_redrive_skips_permanent_failures() -> None:
    sql = compile_sql(ledger._REDRIVE_TARGETS)
    assert "last_error_kind IS DISTINCT FROM 'permanent'" in sql
    assert "include_permanent" in sql


def test_retry_deadline_uses_the_database_clock() -> None:
    sql = compile_sql(ledger._TARGET_UPDATE)
    assert "now() + make_interval" in sql


def test_a_cancelled_run_clears_dead_retry_deadlines() -> None:
    """A terminal run must not leave a retry deadline nothing can consume."""
    sql = compile_sql(ledger._CLEAR_CANCELLED_RETRIES)
    assert "next_retry_at = NULL" in sql
    assert "status = 'failed'" in sql
    assert "run_id = :run_id" in sql


def test_complete_target_rejects_a_non_terminal_status() -> None:
    """Completion only accepts outcomes the target state machine permits."""
    with pytest.raises(ValueError, match="unknown enforcement target status"):
        asyncio.run(
            ledger.complete_target(
                1, expected_attempt=1, status="pending", outcome="succeeded"
            )
        )


def test_complete_target_rejects_a_non_terminal_outcome() -> None:
    """An attempt outcome must be terminal even when the target status is valid."""
    with pytest.raises(ValueError, match="unknown enforcement outcome"):
        asyncio.run(
            ledger.complete_target(
                1, expected_attempt=1, status="succeeded", outcome="pending"
            )
        )

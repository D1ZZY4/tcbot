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

import pytest

from tcbot.database import enforcement_ledger as ledger
from tests.postgres_support import compile_sql


def test_run_claim_locks_and_skips_rows() -> None:
    sql = compile_sql(ledger._RUN_CLAIM)
    assert "status = 'queued'" in sql
    assert "FOR UPDATE SKIP LOCKED" in sql
    assert "ORDER BY created_at" in sql


def test_target_claim_admits_due_retries_only_in_active_or_primary_chats() -> None:
    sql = compile_sql(ledger._TARGET_CLAIM)
    assert "FOR UPDATE SKIP LOCKED" in sql
    assert "next_retry_at <= now()" in sql
    assert "cc.is_active OR cc.chat_id = :primary_chat_id" in sql


def test_run_queue_is_idempotent() -> None:
    sql = compile_sql(ledger._QUEUE_RUN)
    assert "ON CONFLICT (idempotency_key) DO NOTHING" in sql


def test_target_queue_scopes_to_primary_or_active_chats() -> None:
    sql = compile_sql(ledger._QUEUE_TARGETS)
    assert "cc.chat_id = ANY(:chat_ids)" in sql
    assert "(cc.is_active OR cc.chat_id = :primary_chat_id)" in sql
    assert "ON CONFLICT (run_id, chat_id) DO NOTHING" in sql


def test_exhausted_targets_are_never_requeued() -> None:
    sql = compile_sql(ledger._REQUEUE_TARGETS)
    assert "t.attempt_count < :max_attempts THEN now() ELSE NULL" in sql
    assert "'worker_timeout'" in sql
    assert "'attempts_exhausted'" in sql


def test_bulk_redrive_skips_permanent_failures() -> None:
    sql = compile_sql(ledger._REDRIVE_TARGETS)
    assert "last_error_kind IS DISTINCT FROM 'permanent'" in sql
    assert "include_permanent" in sql


def test_retry_deadline_uses_the_database_clock() -> None:
    sql = compile_sql(ledger._TARGET_UPDATE)
    assert "now() + make_interval" in sql


def test_complete_target_rejects_a_non_terminal_status() -> None:
    """Completion only accepts outcomes the target state machine permits."""
    with pytest.raises(ValueError, match="unknown enforcement target status"):
        asyncio.run(ledger.complete_target(1, status="pending", outcome="succeeded"))


def test_complete_target_rejects_a_non_terminal_outcome() -> None:
    """An attempt outcome must be terminal even when the target status is valid."""
    with pytest.raises(ValueError, match="unknown enforcement outcome"):
        asyncio.run(ledger.complete_target(1, status="succeeded", outcome="pending"))

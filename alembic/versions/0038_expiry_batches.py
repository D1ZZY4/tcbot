# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Batch the expiry sweep and index the queued-run claim.

The daily expiry sweep expired every due decision and queued every revoke
inside one transaction, so a large backlog rolled back entirely on timeout
and retried from zero. The canonical batch functions bound each call, and
the scheduler loop commits progress per batch. The claim index covers the
worker's oldest-first queued scan.

Revision ID: 0038_expiry_batches
Revises: 0037_erasure_guard_columns
Create Date: 2026-12-11

The revision id stays within Alembic's 32-character ``alembic_version``
column, so the version update cannot truncate after the DDL has run.
"""

from __future__ import annotations

from alembic import op
from tcbot.database.schema import apply_schema

revision: str = "0038_expiry_batches"
down_revision: str | None = "0037_erasure_guard_columns"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    """Install the batch expiry functions and the queued-claim index."""
    apply_schema(op.get_bind())
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_moderation_enforcement_runs_claim "
        "ON moderation_enforcement_runs (created_at, id) "
        "WHERE status = 'queued'"
    )


def downgrade() -> None:
    """Drop the claim index; leave the additive batch functions installed.

    The batch functions are pure additions with no effect on older code
    paths, and the canonical schema files no longer describe their absence.
    """
    op.execute("DROP INDEX IF EXISTS ix_moderation_enforcement_runs_claim")

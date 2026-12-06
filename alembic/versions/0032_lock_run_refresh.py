# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Lock the run row before the delivery counters are recomputed.

The refresh triggers counted targets and then updated the run row without
holding the run lock, so concurrent settlements could write a stale
snapshot back over a competitor's committed counters and strand the run in
a non-terminal state. The canonical functions now lock the run row first.
This revision also reapplies the schema policies, which now revoke EXECUTE
on SECURITY DEFINER functions from PUBLIC and the exposed API roles.

Revision ID: 0032_lock_run_refresh
Revises: 0031_drop_blank_reason_check
Create Date: 2026-12-06

The revision id stays within Alembic's 32-character ``alembic_version``
column, so the version update cannot truncate after the DDL has run.
"""

from __future__ import annotations

from alembic import op
from tcbot.database.schema import apply_schema

revision: str = "0032_lock_run_refresh"
down_revision: str | None = "0031_drop_blank_reason_check"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    """Reinstall the canonical refresh functions and access policies."""
    apply_schema(op.get_bind())


def downgrade() -> None:
    """Leave the locked refresh functions and revocations in place.

    Downgrading the counters lock or re-granting EXECUTE to PUBLIC would
    reintroduce the race and the definer-function exposure, so the
    canonical objects stay until a later revision replaces them.
    """

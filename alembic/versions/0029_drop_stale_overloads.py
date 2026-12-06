# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Drop function overloads superseded by earlier signature changes.

PostgreSQL keeps a function with the old argument list after a new overload is
created, so a one-argument call can become ambiguous when both signatures
provide defaults. The pg_cron reconcile job made exactly that call and failed
permanently on an upgraded database. This revision drops the superseded
signatures and reapplies the canonical functions.

Revision ID: 0029_drop_stale_overloads
Revises: 0028_remove_broadcast_parse_mode
Create Date: 2026-12-06

The revision id stays within Alembic's 32-character ``alembic_version``
column, so the version update cannot truncate after the DDL has run.
"""

from __future__ import annotations

from alembic import op
from tcbot.database.schema import apply_schema

revision: str = "0029_drop_stale_overloads"
down_revision: str | None = "0028_remove_broadcast_parse_mode"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    """Drop the old signatures, then reinstall the canonical functions."""
    # * Drop the old scheduler entry point before the reconcile helper: the
    # * superseded one-argument body calls the superseded one-argument helper.
    op.execute("DROP FUNCTION IF EXISTS run_scheduled_job(text) CASCADE")
    op.execute(
        "DROP FUNCTION IF EXISTS reconcile_stuck_enforcement_targets(interval) CASCADE"
    )
    apply_schema(op.get_bind())


def downgrade() -> None:
    """Leave the canonical signatures in place; the old overloads are retired."""

# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Drop the unused broadcast campaign schema.

The `/tcbroadcast` command never wrote these tables: campaigns, targets,
and attempts were declared schema with SQL helpers but no application
writer. The command itself is removed with the feature, so the tables,
their six PL/pgSQL helpers, the `community.broadcast` permission, and the
retention rows go as well. The permission grants are deleted before the
definition because the grants carry a foreign key without cascade, and
the retention rows are deleted in the same transaction because a surviving
`broadcast_attempts` policy would make the daily retention sweep fail on
the missing relation.

Revision ID: 0033_drop_broadcast
Revises: 0032_lock_run_refresh
Create Date: 2026-12-06

The revision id stays within Alembic's 32-character ``alembic_version``
column, so the version update cannot truncate after the DDL has run.
"""

from __future__ import annotations

from alembic import op
from tcbot.database.schema import apply_schema

revision: str = "0033_drop_broadcast"
down_revision: str | None = "0032_lock_run_refresh"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    """Remove the broadcast permission, helpers, and tables."""
    op.execute(
        "DELETE FROM role_permissions WHERE permission_key = 'community.broadcast'"
    )
    op.execute(
        "DELETE FROM permission_definitions "
        "WHERE permission_key = 'community.broadcast'"
    )
    op.execute(
        "DELETE FROM retention_policies WHERE target_table IN "
        "('broadcast_attempts', 'broadcast_campaigns', 'broadcast_targets')"
    )
    # * Tables first: their triggers depend on the guard functions, so a
    # * function drop before the table failed with DependentObjectsStillExist
    # * on any database that still carried the triggers. CASCADE removes the
    # * triggers (and any table-bound helper) with the table it belongs to;
    # * the standalone function drops below then clean up the rest.
    op.execute("DROP TABLE IF EXISTS broadcast_attempts CASCADE")
    op.execute("DROP TABLE IF EXISTS broadcast_targets CASCADE")
    op.execute("DROP TABLE IF EXISTS broadcast_campaigns CASCADE")
    op.execute("DROP FUNCTION IF EXISTS guard_broadcast_attempt()")
    op.execute("DROP FUNCTION IF EXISTS guard_broadcast_campaign()")
    op.execute("DROP FUNCTION IF EXISTS prepare_broadcast_target()")
    op.execute("DROP FUNCTION IF EXISTS queue_broadcast_campaign(bigint)")
    op.execute("DROP FUNCTION IF EXISTS refresh_broadcast_campaign()")
    op.execute("DROP FUNCTION IF EXISTS validate_broadcast_audience_filter(jsonb)")
    apply_schema(op.get_bind())


def downgrade() -> None:
    """Leave the broadcast schema dropped.

    The tables held no application-written rows (no command ever wrote
    them), so there is no data to restore. Restoring the schema means
    reverting the feature removal itself; a downgrade past this revision
    therefore leaves the canonical objects absent, matching the no-op
    downgrade precedents at 0029 and 0032.
    """

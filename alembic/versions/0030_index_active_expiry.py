# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Index the active-decision expiry sweep.

The daily expiry sweep and the in-force reads filter moderation_actions by
status and deadline. Without a dedicated index a large permanent-ban
population makes the deadline filter a scan over every active row. The
partial index covers only active decisions that carry a deadline.

Revision ID: 0030_index_active_expiry
Revises: 0029_drop_stale_overloads
Create Date: 2026-12-06

The revision id stays within Alembic's 32-character ``alembic_version``
column, so the version update cannot truncate after the DDL has run.
"""

from __future__ import annotations

from alembic import op

revision: str = "0030_index_active_expiry"
down_revision: str | None = "0029_drop_stale_overloads"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    """Create the partial expiry index for active decisions."""
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_moderation_actions_active_expiry "
        "ON moderation_actions (expires_at) "
        "WHERE status = 'active' AND expires_at IS NOT NULL"
    )


def downgrade() -> None:
    """Drop the partial expiry index."""
    op.execute("DROP INDEX IF EXISTS ix_moderation_actions_active_expiry")

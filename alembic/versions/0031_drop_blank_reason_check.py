# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Allow a blank stored reason on moderation actions.

A skipped reason is stored empty and rendered with a localized fallback
by each reader, so the non-blank check from the era when every decision
had to carry prose now rejects legitimate rows. Dropping it aligns the
schema with the application contract; the column stays NOT NULL.

Revision ID: 0031_drop_blank_reason_check
Revises: 0030_index_active_expiry
Create Date: 2026-12-06

The revision id stays within Alembic's 32-character ``alembic_version``
column, so the version update cannot truncate after the DDL has run.
"""

from __future__ import annotations

from alembic import op

revision: str = "0031_drop_blank_reason_check"
down_revision: str | None = "0030_index_active_expiry"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    """Drop the non-blank reason check."""
    op.execute(
        "ALTER TABLE moderation_actions "
        "DROP CONSTRAINT IF EXISTS ck_moderation_actions_reason"
    )


def downgrade() -> None:
    """Restore the non-blank reason check.

    Fails on any database that already carries a skipped (blank) reason,
    which is the expected state after this revision has run.
    """
    op.execute(
        "ALTER TABLE moderation_actions "
        "ADD CONSTRAINT ck_moderation_actions_reason "
        "CHECK (btrim(reason) <> '')"
    )

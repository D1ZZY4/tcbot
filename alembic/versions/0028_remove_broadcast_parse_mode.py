# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Drop the last parse-mode remnant from the broadcast persistence.

The rich transport owns all formatting and no application code reads or
writes ``broadcast_campaigns.parse_mode``; the column, its check
constraint, and the immutability clause of the campaign guard are all
that remain. This revision removes the column and reinstalls the schema
objects so the guard function no longer references it.

Revision ID: 0028_remove_broadcast_parse_mode
Revises: 0027_placeholder_identity_repair
Create Date: 2026-12-03
"""

from __future__ import annotations

from alembic import op
from tcbot.database.schema import apply_schema

revision: str = "0028_remove_broadcast_parse_mode"
down_revision: str | None = "0027_placeholder_identity_repair"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    """Drop the parse-mode column and redeploy the campaign guard.

    A fresh database builds ``broadcast_campaigns`` from the current
    metadata, which no longer declares the column, so both drops are
    conditional. The guard function is reinstalled afterwards: an old
    deployment holds a ``guard_broadcast_campaign`` body that reads
    ``NEW.parse_mode`` and would fail on the next campaign write.
    """
    # * Guarded on the table existing: after the broadcast schema was
    # * dropped (0033), a from-scratch replay reaches this revision with
    # * no broadcast_campaigns table to alter.
    op.execute(
        "DO $$ BEGIN "
        "IF to_regclass('broadcast_campaigns') IS NOT NULL THEN "
        "EXECUTE 'ALTER TABLE broadcast_campaigns "
        "DROP CONSTRAINT IF EXISTS ck_broadcast_campaigns_parse_mode'; "
        "EXECUTE 'ALTER TABLE broadcast_campaigns DROP COLUMN IF EXISTS parse_mode'; "
        "END IF; END $$"
    )
    apply_schema(op.get_bind())


def downgrade() -> None:
    """Restore the nullable column and its check constraint.

    No stored values survive the drop, so the recreated column starts
    empty and remains unused by the application.
    """
    op.execute(
        "DO $$ BEGIN "
        "IF to_regclass('broadcast_campaigns') IS NOT NULL THEN "
        "EXECUTE 'ALTER TABLE broadcast_campaigns "
        "ADD COLUMN IF NOT EXISTS parse_mode text'; "
        "EXECUTE 'ALTER TABLE broadcast_campaigns "
        "ADD CONSTRAINT ck_broadcast_campaigns_parse_mode CHECK "
        "(parse_mode IS NULL OR parse_mode IN "
        "(''HTML'', ''Markdown'', ''MarkdownV2''))'; "
        "END IF; END $$"
    )

# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Install the consolidated moderation delivery schema.

The moderation delivery SQL now owns one revoke queue writer, reads the
primary chat from ``community_settings`` instead of a session GUC, shares the
stale-target recovery window with the worker, and no longer exposes the
unused ``enqueue_reconcile_run`` helper. The loader replaces the current
functions and views in place, so this revision drops the retired function and
reapplies the canonical SQL files.

Revision ID: 0026_moderation_delivery
Revises: 0025_expiry_note
Create Date: 2026-12-02
"""

from __future__ import annotations

from alembic import op
from tcbot.database.schema import apply_schema

revision: str = "0026_moderation_delivery"
down_revision: str | None = "0025_expiry_note"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    """Drop the retired reconcile helper and reinstall the canonical schema."""
    op.execute(
        "DROP FUNCTION IF EXISTS enqueue_reconcile_run(bigint, bigint, integer) CASCADE"
    )
    apply_schema(op.get_bind())


def downgrade() -> None:
    """Leave the consolidated schema in place; rollback needs an explicit decision."""

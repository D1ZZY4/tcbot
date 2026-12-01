# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Reapply the correction to the expired-mute appeal note.

``expire_due_moderation_actions`` wrote ``Ban expired`` for both an expired
ban and an expired mute. The function now writes the note that names the
actual action type. The loader replaces functions in place, so this revision
reinstalls the current SQL objects on an upgraded database.

Revision ID: 0025_expiry_note
Revises: 0024_reapply_schema
Create Date: 2026-12-02
"""

from __future__ import annotations

from alembic import op
from tcbot.database.schema import apply_schema

revision: str = "0025_expiry_note"
down_revision: str | None = "0024_reapply_schema"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    """Reinstall the current functions, views, triggers, policies, and seed data."""
    apply_schema(op.get_bind())


def downgrade() -> None:
    """Leave the corrected note in place; rollback needs an explicit decision."""

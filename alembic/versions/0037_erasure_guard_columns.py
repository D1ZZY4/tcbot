# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Guard the erased-identity marker column.

``guard_erased_user_identity`` documents ``erased_at`` as one-way, but the
trigger was column-scoped without it. An update that only cleared the marker
never fired the guard, and the next harvest could repopulate a profile the
erasure had removed. The reapply installs the trigger over the marker column
as well, so the database enforces the contract the function states.

Revision ID: 0037_erasure_guard_columns
Revises: 0036_remove_transfer_permission
Create Date: 2026-12-08

The revision id stays within Alembic's 32-character ``alembic_version``
column, so the version update cannot truncate after the DDL has run.
"""

from __future__ import annotations

from alembic import op
from tcbot.database.schema import apply_schema

revision: str = "0037_erasure_guard_columns"
down_revision: str | None = "0036_remove_transfer_permission"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    """Reinstall the schema objects with the complete guard trigger."""
    apply_schema(op.get_bind())


def downgrade() -> None:
    """Leave the stricter guard installed.

    It only refuses an update that would clear the erasure marker. Reverting
    would reopen the hole, and the canonical schema files no longer describe
    the weaker trigger.
    """

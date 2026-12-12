# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Leave duplicate delivery targets stranded during a chat repoint.

A retryable failed target on the retired chat collided with the row the
same run already had for the new chat when ``repoint_chat_records``
updated it in place, aborting the whole migration. The canonical
function now guards the moving update with not-exists, so the duplicate
stays as failed history on the retired chat (its attempts are
append-only and cannot move) while the survivor delivers under the new
chat id.

Revision ID: 0040_repoint_duplicate_targets
Revises: 0039_repoint_delivery_targets
Create Date: 2026-12-11

The revision id stays within Alembic's 32-character ``alembic_version``
column, so the version update cannot truncate after the DDL has run.
"""

from __future__ import annotations

from alembic import op
from tcbot.database.schema import apply_schema

revision: str = "0040_repoint_duplicate_targets"
down_revision: str | None = "0039_repoint_delivery_targets"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    """Install the duplicate-folding repoint function."""
    apply_schema(op.get_bind())


def downgrade() -> None:
    """No-op: the canonical schema files describe the current functions."""

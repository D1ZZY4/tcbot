# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Mint a fresh revoke episode after a terminally failed expired revoke.

``queue_revoke_enforcement_for_expired_actions`` and its batched twin
suppressed every later episode while any non-cancelled revoke run
existed, so a timed restriction whose revoke run failed with exhausted
targets stayed enforced in Telegram past its expiry until an operator
redrove it. Only a queued, running, or completed revoke now suppresses
a new episode; cancelled, failed, and partial runs mint the next
version on a later sweep. A completed revoke already delivered the
lift, so it still suppresses.

Revision ID: 0041_expired_revoke_episodes
Revises: 0040_repoint_duplicate_targets
Create Date: 2026-12-11

The revision id stays within Alembic's 32-character ``alembic_version``
column, so the version update cannot truncate after the DDL has run.
"""

from __future__ import annotations

from alembic import op
from tcbot.database.schema import apply_schema

revision: str = "0041_expired_revoke_episodes"
down_revision: str | None = "0040_repoint_duplicate_targets"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    """Install the episode-minting expiry revoke functions."""
    apply_schema(op.get_bind())


def downgrade() -> None:
    """No-op: the canonical schema files describe the current functions."""

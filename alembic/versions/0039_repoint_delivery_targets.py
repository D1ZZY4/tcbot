# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Scope pg_cron job names by schema and move delivery rows on repoint.

pg_cron job names were bare registry keys, so two project schemas on one
database unscheduled each other's jobs. The drift report now joins on the
schema-prefixed name. A chat repoint also moves pending enforcement
targets and pending review-card tasks to the new chat id, which the
target guard now permits inside the repoint transaction only.

Revision ID: 0039_repoint_delivery_targets
Revises: 0038_expiry_batches
Create Date: 2026-12-11

The revision id stays within Alembic's 32-character ``alembic_version``
column, so the version update cannot truncate after the DDL has run.
"""

from __future__ import annotations

from alembic import op
from tcbot.database.schema import apply_schema

revision: str = "0039_repoint_delivery_targets"
down_revision: str | None = "0038_expiry_batches"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    """Install the scoped drift join, the target guard move, and the repoint."""
    apply_schema(op.get_bind())


def downgrade() -> None:
    """No-op: the canonical schema files describe the current functions."""

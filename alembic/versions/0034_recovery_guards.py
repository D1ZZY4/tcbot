# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Create any missing declared tables and indexes, then refresh schema objects.

The community-schema revision builds tables from the metadata of the
day it executes, and most later revisions only reinstall the SQL
objects. A deployment that passed that revision before a table entered
the metadata would therefore reach head without the table (and a
schema built from older metadata can likewise miss a later index), so
this revision creates every declared table and index that is absent.
It is idempotent where everything already exists.

The same revision drops the retired ``broadcast_campaign`` audit
entity type from the audit check constraint, but only when no audit
row uses it: a deployment whose history still names the value keeps
the wider constraint instead of failing validation. It also reinstalls
the canonical SQL objects, which carries the database-side ban gate
for role assignments.

Revision ID: 0034_recovery_guards
Revises: 0033_drop_broadcast
Create Date: 2026-12-06

The revision id stays within Alembic's 32-character ``alembic_version``
column, so the version update cannot truncate after the DDL has run.
"""

from __future__ import annotations

from sqlalchemy import text

from alembic import op
from tcbot.database.base import metadata
from tcbot.database.schema import apply_schema

revision: str = "0034_recovery_guards"
down_revision: str | None = "0033_drop_broadcast"
branch_labels: str | None = None
depends_on: str | None = None

_AUDIT_ENTITY_TYPES = (
    "community_profile",
    "connected_chat",
    "chat_settings",
    "join_request",
    "role_definition",
    "role_assignment",
    "promotion_request",
    "moderation_case",
    "moderation_action",
    "moderation_appeal",
    "evidence_upload",
    "evidence_item",
    "enforcement_run",
    "enforcement_target",
    "automation_policy",
    "automation_run",
    "scheduled_job",
    "scheduled_job_run",
    "telegram_user",
    "retention_policy",
)


def upgrade() -> None:
    """Create missing tables and indexes, retire the stale audit value."""
    bind = op.get_bind()
    metadata.create_all(bind, checkfirst=True)
    for table in metadata.tables.values():
        for index in table.indexes:
            index.create(bind, checkfirst=True)
    in_use = bind.execute(
        text(
            "SELECT count(*) FROM audit_events WHERE entity_type = 'broadcast_campaign'"
        )
    ).scalar()
    if not in_use:
        values = ", ".join(f"'{name}'" for name in _AUDIT_ENTITY_TYPES)
        op.execute(
            "ALTER TABLE audit_events DROP CONSTRAINT IF EXISTS "
            "ck_audit_events_entity_type"
        )
        op.execute(
            "ALTER TABLE audit_events ADD CONSTRAINT ck_audit_events_entity_type "
            f"CHECK (entity_type IN ({values}))"
        )
    apply_schema(bind)


def downgrade() -> None:
    """Leave the created objects and refreshed schema in place.

    Downgrading past this revision restores nothing: the created tables
    and indexes are the declared schema, and the wider audit constraint
    only widened validation. This matches the no-op downgrade precedents
    at 0029, 0032, and 0033.
    """

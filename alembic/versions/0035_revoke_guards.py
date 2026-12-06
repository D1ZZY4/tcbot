# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Drop unused SECURITY DEFINER helpers and refresh the canonical schema objects.

The ``mtproto_state_*`` helpers and the two ``promotion_requests_*`` decision
helpers had no caller left: the application writes the shared session table
through the lease-aware storage class and decides promotion requests through
the queue helpers, which re-check the actor inside their own transactions.
Keeping dead definer functions around leaves a parallel write surface whose
only protection is the EXECUTE revoke in ``policies.sql``. The retention
prune stays: the daily sweep still calls it.

The drops run before ``apply_schema`` so the refreshed SQL files cannot
recreate what this revision removes. The same refresh installs the guarded
reuse branch of ``queue_revoke_enforcement`` (a cancelled run is terminal, a
foreign action or operation is refused, and targets are topped up on reuse).
No CASCADE: a hidden dependent must fail loudly instead of being dropped.

Revision ID: 0035_revoke_guards
Revises: 0034_recovery_guards
Create Date: 2026-12-07

The revision id stays within Alembic's 32-character ``alembic_version``
column, so the version update cannot truncate after the DDL has run.
"""

from __future__ import annotations

from alembic import op
from tcbot.database.schema import apply_schema

revision: str = "0035_revoke_guards"
down_revision: str | None = "0034_recovery_guards"
branch_labels: str | None = None
depends_on: str | None = None

_DROPPED_FUNCTIONS: tuple[str, ...] = (
    "mtproto_state_claim(text,text,integer)",
    "mtproto_state_delete(text)",
    "mtproto_state_find_by_phone(text)",
    "mtproto_state_find_by_username(text)",
    "mtproto_state_get(text)",
    "mtproto_state_put(text,bytea,bigint,text,text[],text,bigint,bigint,"
    "integer,integer,integer,integer,text)",
    "promotion_requests_approve(text,bigint,text)",
    "promotion_requests_reject(text,bigint,text)",
)


def upgrade() -> None:
    """Drop the retired definer surface and reinstall the current SQL objects."""
    for signature in _DROPPED_FUNCTIONS:
        op.execute(f"DROP FUNCTION IF EXISTS {signature}")
    apply_schema(op.get_bind())


def downgrade() -> None:
    """Leave the retired functions dropped; restoring them means reverting the removal.

    The canonical schema files no longer define them, so a downgrade that
    recreated them would be undone by the next ``apply_schema`` anyway.
    """

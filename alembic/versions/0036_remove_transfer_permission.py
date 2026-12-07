# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Remove the retired Transfer Owner permission.

The `/transferowner` command is gone, so `roles.transfer_ownership` names no
capability. The permission grants are deleted before the definition because
the grants carry a foreign key without cascade. The downgrade restores both
rows for a database rolled back to the revision that still shipped the
command.

Revision ID: 0036_remove_transfer_permission
Revises: 0035_revoke_guards
Create Date: 2026-12-07
"""

from __future__ import annotations

from alembic import op

revision: str = "0036_remove_transfer_permission"
down_revision: str | None = "0035_revoke_guards"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    """Delete the permission and its Owner grant."""
    op.execute(
        "DELETE FROM role_permissions WHERE permission_key = 'roles.transfer_ownership'"
    )
    op.execute(
        "DELETE FROM permission_definitions "
        "WHERE permission_key = 'roles.transfer_ownership'"
    )


def downgrade() -> None:
    """Restore the permission and its Owner grant."""
    op.execute(
        "INSERT INTO permission_definitions "
        "(permission_key, resource, description) VALUES "
        "('roles.transfer_ownership', 'roles', 'Transfer federation ownership.') "
        "ON CONFLICT (permission_key) DO NOTHING"
    )
    op.execute(
        "INSERT INTO role_permissions (role_key, permission_key) VALUES "
        "('owner', 'roles.transfer_ownership') "
        "ON CONFLICT (role_key, permission_key) DO NOTHING"
    )

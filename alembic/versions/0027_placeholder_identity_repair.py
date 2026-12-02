# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Clear stored placeholder names from the Telegram identity cache.

Before the write boundary refused a placeholder, a moderation action against a
numeric target could store the ID itself as ``telegram_users.first_name``. Every
reader then treated it as a real name, so a ban log or profile showed the ID in
the nickname slot.

The repair clears only the exact fallback shapes the application writes: a bare
value equal to the row's own ID, the legacy ``User <id>`` form, and an empty or
whitespace-only name. A different number, or a real name that happens to start
with ``User``, is left untouched. The row, its username, its last name, its
erasure marker, and all history stay in place, so the repair is safe to repeat.

Revision ID: 0027_placeholder_identity_repair
Revises: 0026_moderation_delivery
Create Date: 2026-12-02
"""

from __future__ import annotations

from alembic import op

revision: str = "0027_placeholder_identity_repair"
down_revision: str | None = "0026_moderation_delivery"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    """Clear the exact placeholder shapes from the stored first name."""
    op.execute(
        """
        UPDATE telegram_users
        SET first_name = NULL
        WHERE first_name IS NOT NULL
          AND (
               btrim(first_name) = ''
            OR btrim(first_name) = user_id::text
            OR btrim(first_name) = 'User ' || user_id::text
          )
        """
    )


def downgrade() -> None:
    """Restore nothing: the cleared placeholders carried no information."""

# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Role assignment against a real PostgreSQL server.

A user holds one active role. The assignment that grants a role revokes
the role it replaces in the same transaction, so the role a user holds
after a promotion is the one the promotion granted. These checks run
against the schema, because the guards that enforce the invariant live
there.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy.exc import IntegrityError

from tcbot.database import engine as engine_module
from tcbot.database import users_cache, users_roles
from tcbot.database.base import role_assignments
from tcbot.modules.helper.pipelines import promote_steps
from tests.postgres_support import reset_community, seed_action, seed_users

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


@pytest.fixture
async def roles_db(postgres_db: str) -> AsyncIterator[str]:
    """Start from a community without staff assignments."""
    await reset_community()
    await seed_users(1, 2, 42)
    yield postgres_db
    await reset_community()


class _FakeBot:
    """A bot that accepts the messages the promotion sends."""

    def __init__(self) -> None:
        self.sent: list[tuple[int, str]] = []

    async def send_message(self, chat_id: int, text: str, **kwargs: Any) -> Any:
        _ = kwargs
        self.sent.append((chat_id, text))
        return type("M", (), {"message_id": 1})()


async def test_a_promotion_replaces_the_previous_role(roles_db: str) -> None:
    """A developer promoted to admin holds the admin role afterwards."""
    await users_roles.set_role(42, "developer", 1)

    await users_roles.add_admin(42, 1)

    assert await users_roles.get_effective_role(42, fresh=True) == "admin"
    assert await users_roles.role_count("developer") == 0
    assert await users_roles.role_count("admin") == 1


async def test_a_role_assignment_creates_missing_identity_rows(
    roles_db: str,
) -> None:
    """An uncached target and granter do not fail a role assignment."""
    await users_roles.set_role(77, "developer", 88)

    assert await users_roles.get_effective_role(77, fresh=True) == "developer"
    assert await users_cache.get_user(77) is not None
    assert await users_cache.get_user(88) is not None


async def test_the_admin_promotion_keeps_the_granted_role(
    roles_db: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The promotion path must not revoke the role it just granted.

    The assignment already revoked the role the target held before it,
    in the same transaction. A second revocation afterwards would also
    revoke the admin role it had just written, and the promoted user
    would end up with no role at all while the command reported success.
    """
    await users_roles.set_role(42, "moderator", 1)

    async def _send_log(_bot: Any, _text: str, **kwargs: Any) -> Any:
        _ = kwargs
        return None

    monkeypatch.setattr(promote_steps, "send_log", _send_log)

    # * Production passes the freshly read role so the assignment can revoke
    # * the tier it replaces. Direct callers must do the same.
    ok, _text = await promote_steps.assign_admin(
        _FakeBot(),  # type: ignore[arg-type]
        1,
        "Founder",
        42,
        "Target",
        "en-US",
        current_role="moderator",
    )

    assert ok is True
    assert await users_roles.get_effective_role(42, fresh=True) == "admin"


async def test_a_banned_user_cannot_receive_a_role(roles_db: str) -> None:
    """The ban check is part of the role write, not only a caller read."""
    await seed_action("ban", 42, actor_user_id=1)

    with pytest.raises(ValueError, match="actively banned"):
        await users_roles.add_admin(42, 1)

    assert await users_roles.get_effective_role(42, fresh=True) is None


async def test_a_demotion_clears_the_role(roles_db: str) -> None:
    """A demote revokes the assignment and leaves no role behind."""
    await users_roles.add_admin(42, 1)

    revoked = await users_roles.remove_role(42)

    assert revoked is True
    assert await users_roles.get_effective_role(42, fresh=True) is None


async def test_a_role_gained_after_authorization_is_not_revoked(
    roles_db: str,
) -> None:
    """A demote authorized for a lower tier must not strip a newer Admin role."""
    await users_roles.set_role(42, "moderator", 1)
    expected = "moderator"
    # * The target is promoted between the rank read and the write.
    await users_roles.change_role(42, "admin", 1)

    revoked = await users_roles.remove_role(42, expected_role=expected)

    assert revoked is False
    assert await users_roles.get_effective_role(42, fresh=True) == "admin"


async def test_a_user_holds_at_most_one_active_role(roles_db: str) -> None:
    """The database refuses a second active role for one user."""
    await users_roles.add_admin(42, 1)

    with pytest.raises(IntegrityError) as excinfo:
        await engine_module.run(
            role_assignments.insert().values(
                user_id=42,
                role_key="developer",
                assigned_by_user_id=1,
                status="active",
            )
        )

    assert "uq_role_assignments_active_user" in (
        engine_module.constraint_name(excinfo.value)
    )


async def test_the_configured_owner_takes_ownership_over_an_existing_role(
    roles_db: str,
) -> None:
    """An owner seed replaces a lower role the configured owner already holds.

    A restored database can carry a staff assignment for the configured
    owner while the owner row is absent. The one-active-role index would
    refuse the owner insert, and the community would boot without an owner
    while the seed failure stayed silent.
    """
    await users_roles.set_role(42, "developer", 1)

    await users_roles.ensure_initial_owner(42)

    assert await users_roles.get_owner_id(fresh=True) == 42
    assert await users_roles.get_effective_role(42, fresh=True) == "owner"


async def test_a_demote_never_revokes_the_owner_assignment(roles_db: str) -> None:
    """``remove_role`` leaves the Founder role alone; only ``set_owner`` swaps it."""
    await users_roles.ensure_initial_owner(42)

    removed = await users_roles.remove_role(42)

    assert removed is False
    assert await users_roles.get_owner_id(fresh=True) == 42
    assert await users_roles.get_effective_role(42, fresh=True) == "owner"

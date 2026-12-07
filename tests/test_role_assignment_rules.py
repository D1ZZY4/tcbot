# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Role assignment rules and the queued-request decision."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from tcbot import database as db
from tcbot.modules.helper.pipelines import promote_request, promote_steps

# ─────────────────────────── Promotion rules ───────────────────────────── #


def _bot() -> Any:
    """Return a bot double that swallows every send."""

    class _Bot:
        id = 999

        async def send_message(self, *args: Any, **kwargs: Any) -> Any:
            _ = (args, kwargs)
            return None

    return _Bot()


def _install_promote(
    monkeypatch: pytest.MonkeyPatch,
    *,
    executor_role: str = "owner",
    current_role: str | None = None,
    banned: bool = False,
) -> dict[str, Any]:
    """Install the collaborators of the promotion path."""
    seen: dict[str, Any] = {"added": [], "roles": [], "enqueued": []}

    async def _add_admin(
        user_id: int,
        promoted_by: int,
        *,
        expected_role: str | None = None,
        expect_no_role: bool = False,
    ) -> None:
        seen["added"].append((user_id, promoted_by))

    async def _set_role(
        user_id: int,
        role: str,
        assigned_by: int,
        *,
        expected_role: str | None = None,
        expect_no_role: bool = False,
    ) -> None:
        _ = assigned_by
        seen["roles"].append((user_id, role))

    async def _remove_role(user_id: int, **kwargs: Any) -> bool:
        _ = (user_id, kwargs)
        return True

    async def _upsert(*args: Any, **kwargs: Any) -> None:
        _ = (args, kwargs)

    async def _ban(user_id: int) -> Any:
        _ = user_id
        return {"_id": "b1"} if banned else None

    async def _enqueue(target_id: int, *args: Any, **kwargs: Any) -> str:
        _ = (args, kwargs)
        seen["enqueued"].append(target_id)
        return "req-1"

    async def _owner(*args: Any, **kwargs: Any) -> int:
        _ = (args, kwargs)
        return 1

    async def _locale(user_id: int) -> str:
        _ = user_id
        return "en-US"

    async def _effective_role(user_id: int, *, fresh: bool = False) -> str | None:
        _ = fresh
        return executor_role if user_id == 1 else current_role

    monkeypatch.setattr(db.users_roles, "add_admin", _add_admin)
    monkeypatch.setattr(db.users_roles, "set_role", _set_role)
    monkeypatch.setattr(db.users_roles, "remove_role", _remove_role)
    monkeypatch.setattr(db.users_roles, "get_owner_id", _owner)
    monkeypatch.setattr(db.users_roles, "get_effective_role", _effective_role)
    monkeypatch.setattr(db.users_cache, "upsert_user", _upsert)
    monkeypatch.setattr(db.bans_db, "get_active_ban", _ban)
    monkeypatch.setattr(db.queues_db, "enqueue", _enqueue)
    monkeypatch.setattr(promote_request, "locale_for_user", _locale)
    _ = current_role
    return seen


def test_available_roles_follow_the_executor_rank() -> None:
    """The Owner assigns every role; an Admin only the sub-roles."""
    assert promote_steps.Promote.available_roles_for("owner") == [
        "admin",
        "developer",
        "moderator",
    ]
    assert promote_steps.Promote.available_roles_for("admin") == [
        "developer",
        "moderator",
    ]
    assert promote_steps.Promote.available_roles_for("developer") == []
    assert promote_steps.Promote.available_roles_for("moderator") == []


def test_owner_assigns_admin_directly(monkeypatch: pytest.MonkeyPatch) -> None:
    """A Owner promotion of Admin writes the admin record."""
    seen = _install_promote(monkeypatch)
    ok, _text = asyncio.run(
        promote_steps.Promote.execute(
            _bot(), 1, "Owner", 42, "Target", "admin", "en-US"
        )
    )
    assert ok is True
    assert seen["added"] == [(42, 1)]
    assert seen["enqueued"] == []


def test_admin_promotion_to_admin_queues_a_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An Admin may not grant Admin; the request goes to the Owner."""
    seen = _install_promote(monkeypatch, executor_role="admin")
    ok, _text = asyncio.run(
        promote_steps.Promote.execute(
            _bot(), 1, "Admin", 42, "Target", "admin", "en-US"
        )
    )
    assert ok is True
    assert seen["added"] == []
    assert seen["enqueued"] == [42]


def test_admin_assigns_a_subrole_directly(monkeypatch: pytest.MonkeyPatch) -> None:
    """An Admin may grant Developer and Moderator directly."""
    seen = _install_promote(monkeypatch, executor_role="admin")
    ok, _text = asyncio.run(
        promote_steps.Promote.execute(
            _bot(),
            1,
            "Admin",
            42,
            "Target",
            "developer",
            "en-US",
        )
    )
    assert ok is True
    assert seen["roles"] == [(42, "developer")]


def test_developer_may_not_assign_any_role(monkeypatch: pytest.MonkeyPatch) -> None:
    """A Developer has no assignment rights."""
    seen = _install_promote(monkeypatch, executor_role="developer")
    ok, _text = asyncio.run(
        promote_steps.Promote.execute(
            _bot(),
            1,
            "Developer",
            42,
            "Target",
            "moderator",
            "en-US",
        )
    )
    assert ok is False
    assert seen["roles"] == []
    assert seen["added"] == []


def test_promotion_refuses_a_higher_ranked_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A target that already outranks the new role is refused."""
    seen = _install_promote(monkeypatch, current_role="admin")
    ok, _text = asyncio.run(
        promote_steps.Promote.execute(
            _bot(),
            1,
            "Owner",
            42,
            "Target",
            "developer",
            "en-US",
        )
    )
    assert ok is False
    assert seen["roles"] == []


def test_promotion_refuses_the_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    """The Owner role is never assignable through a promotion."""
    seen = _install_promote(monkeypatch, current_role="owner")
    ok, _text = asyncio.run(
        promote_steps.Promote.execute(
            _bot(),
            1,
            "Owner",
            42,
            "Target",
            "developer",
            "en-US",
        )
    )
    assert ok is False
    assert seen["roles"] == []

# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Stats role counts: role_count helper and Stats.main count-only role reads."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest

from tcbot import database as db
from tcbot.database import users_roles
from tcbot.modules.helper.pipelines.stats_panels import Stats
from tests.postgres_support import reset_community, seed_users

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


@pytest.fixture
async def role_db(postgres_db: str) -> AsyncIterator[str]:
    """Start from an empty role assignment table."""
    await reset_community()
    await seed_users(1, 11, 12, 13)
    yield postgres_db
    await reset_community()


async def test_role_count_counts_only_the_requested_role(role_db: str) -> None:
    """The count helper filters on the role instead of counting every row."""
    await users_roles.set_role(11, "developer", 1)
    await users_roles.set_role(12, "developer", 1)
    await users_roles.set_role(13, "moderator", 1)

    assert await users_roles.role_count("developer") == 2
    assert await users_roles.role_count("moderator") == 1
    assert await users_roles.role_count("admin") == 0


def _stub_stats_reads(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Stub every Stats.main DB read; record any all_by_role calls."""
    called_all_by_role: list[str] = []

    async def _owner_id() -> int | None:
        return 0

    async def _admin_count() -> int:
        return 5

    async def _role_count(role: str) -> int:
        return {"developer": 2, "moderator": 3}[role]

    async def _fail_all_by_role(role: str) -> list[object]:
        called_all_by_role.append(role)
        return []

    async def _ban_count() -> int:
        return 4

    async def _group_count() -> int:
        return 2

    async def _user_count() -> int:
        return 100

    async def _not_owner(_user_id: int) -> bool:
        return False

    async def _no_role(_user_id: int) -> str | None:
        return None

    monkeypatch.setattr(db.users_roles, "get_owner_id", _owner_id)
    monkeypatch.setattr(db.users_roles, "admin_count", _admin_count)
    monkeypatch.setattr(db.users_roles, "role_count", _role_count)
    monkeypatch.setattr(db.users_roles, "all_by_role", _fail_all_by_role)
    monkeypatch.setattr(db.users_roles, "is_owner", _not_owner)
    monkeypatch.setattr(db.users_roles, "get_effective_role", _no_role)
    monkeypatch.setattr(db.bans_db, "active_ban_count", _ban_count)
    monkeypatch.setattr(db.groups_db, "active_group_count", _group_count)
    monkeypatch.setattr(db.users_cache, "total_users", _user_count)
    return called_all_by_role


def test_stats_main_uses_role_counts_not_docs(monkeypatch: pytest.MonkeyPatch) -> None:
    called_all_by_role = _stub_stats_reads(monkeypatch)

    text, _btn = asyncio.run(Stats.main(viewer_id=1))

    assert called_all_by_role == []
    assert 'align="center"' in text
    assert "<th>" not in text
    assert '<td valign="middle"><b>Admin</b></td><td valign="middle">5</td>' in text
    assert '<td valign="middle"><b>Developer</b></td><td valign="middle">2</td>' in text
    assert '<td valign="middle"><b>Moderator</b></td><td valign="middle">3</td>' in text
    assert (
        '<td valign="middle"><b>Users tracked</b></td>'
        '<td valign="middle">100</td>' in text
    )
    assert (
        '<td valign="middle"><b>Connected Chats</b></td>'
        '<td valign="middle">2</td>' in text
    )

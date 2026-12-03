# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Active federation decisions are community-scoped in every consumer."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from sqlalchemy.dialects import postgresql

from tcbot.database import moderation_delivery_sql, mutes_db
from tcbot.database.bans_db import _lifecycle as ban_lifecycle
from tcbot.database.bans_db import _queries as ban_queries

_DIALECT = postgresql.dialect()


def _sql(stmt: Any) -> str:
    return str(stmt.compile(dialect=_DIALECT, compile_kwargs={"literal_binds": True}))


def test_connect_replay_selects_only_community_decisions() -> None:
    """A chat-scoped legacy ban must not abort the replay transaction."""
    sql = str(moderation_delivery_sql._CONNECT_REPLAY_ACTIONS)
    assert "a.scope_type = 'community'" in sql


def test_unban_revoke_selects_only_community_decisions() -> None:
    """An unban must lift the community ban, never a chat-scoped row."""
    stmt = ban_lifecycle._open_ban_id_select(user_id=1, expected_action_id=7)
    sql = _sql(stmt)
    assert "scope_type = 'community'" in sql


def test_appeal_verdicts_select_only_community_decisions() -> None:
    """A review card resolves the community ban it was filed against."""
    sql = str(moderation_delivery_sql._RUN_ACTION)
    assert "b.scope_type = 'community'" in sql
    assert "n.scope_type = 'community'" in sql


def test_active_ban_projection_is_community_scoped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[Any] = []

    async def _db_call(op: Any, *, timeout: float | None = None) -> Any:
        return await op()

    async def _fetch_all(stmt: Any) -> list[dict[str, Any]]:
        captured.append(stmt)
        return []

    monkeypatch.setattr(ban_queries, "db_call", _db_call)
    monkeypatch.setattr(ban_queries, "fetch_all", _fetch_all)

    assert asyncio.run(ban_queries.active_ban_user_ids()) == []
    assert "scope_type = 'community'" in _sql(captured[0])


def test_active_mute_projection_is_community_scoped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[Any] = []

    async def _db_call(op: Any, *, timeout: float | None = None) -> Any:
        return await op()

    async def _fetch_all(stmt: Any) -> list[dict[str, Any]]:
        captured.append(stmt)
        return []

    monkeypatch.setattr(mutes_db, "db_call", _db_call)
    monkeypatch.setattr(mutes_db, "fetch_all", _fetch_all)

    assert asyncio.run(mutes_db.active_mute_docs()) == []
    assert "scope_type = 'community'" in _sql(captured[0])

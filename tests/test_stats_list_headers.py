# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Stats list headers are real rich blocks, not bare text before a table."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from tcbot import database as db
from tcbot.modules.helper.pipelines.stats_panels import (
    BanViews,
    ChatViews,
    PeopleViews,
    SearchViews,
)


def _stub_users(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _total() -> int:
        return 1

    async def _page(*_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        return [
            {
                "user_id": 42,
                "first_name": "Target",
                "username": None,
                "first_seen_at": None,
                "last_seen_at": None,
            }
        ]

    monkeypatch.setattr(db.users_cache, "total_users", _total)
    monkeypatch.setattr(db.users_cache, "all_users_page", _page)


def _stub_chats(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _groups() -> list[dict[str, Any]]:
        return [
            {
                "chat_id": -100,
                "title": "Group",
                "added_by": 42,
                "added_date": None,
            }
        ]

    async def _mentions(_ids: list[int]) -> dict[int, tuple[str, str | None]]:
        return {42: ("Staff", None)}

    monkeypatch.setattr(db.groups_db, "active_groups", _groups)
    monkeypatch.setattr(db.users_cache, "get_mention_data_batch", _mentions)


def _stub_bans(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _count() -> int:
        return 1

    async def _page(*_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        return [
            {
                "target_user_id": 42,
                "reason": "spam",
                "ban_id": "ban0000042",
                "timestamp": None,
            }
        ]

    async def _names(_ids: list[int]) -> dict[int, str]:
        return {42: "Target"}

    monkeypatch.setattr(db.bans_db, "active_ban_count", _count)
    monkeypatch.setattr(db.bans_db, "active_bans_page", _page)
    monkeypatch.setattr(db.users_cache, "get_first_names_batch", _names)


def test_users_header_is_a_paragraph(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_users(monkeypatch)
    text, _btn = asyncio.run(PeopleViews.users_list(1, locale="en-US"))
    assert text.startswith("<p>")
    assert "Users" in text
    assert "<table" in text


def test_chats_header_is_a_paragraph(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_chats(monkeypatch)
    text, _btn = asyncio.run(ChatViews.chats_list(1, locale="en-US"))
    assert text.startswith("<p>")
    assert "<table" in text


def test_bans_header_is_a_paragraph(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_bans(monkeypatch)
    text, _btn = asyncio.run(BanViews.bans_list(1, locale="en-US"))
    assert text.startswith("<p>")
    assert "<table" in text


def test_search_header_is_a_paragraph(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_bans(monkeypatch)
    results = [
        {
            "target_user_id": 42,
            "reason": "spam",
            "ban_id": "ban0000042",
            "timestamp": None,
        }
    ]
    text, _btn = asyncio.run(
        SearchViews.search_results("target", results, locale="en-US")
    )
    assert text.startswith("<p>")
    assert "<table" in text

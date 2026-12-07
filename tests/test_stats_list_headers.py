# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Stats lists lead with a rich heading, one table, and a page footer."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from tcbot import cfg
from tcbot import database as db
from tcbot.modules.helper.menus.stats.bans import BanViews
from tcbot.modules.helper.menus.stats.chats import ChatViews
from tcbot.modules.helper.menus.stats.search import SearchViews
from tcbot.modules.helper.menus.stats.users import PeopleViews
from tcbot.utils.text import esc


def _stub_users(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _total() -> int:
        return 1

    async def _page(*_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        return [
            {
                "user_id": 42,
                "first_name": "Target",
                "username": "target",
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


def _stub_bans(monkeypatch: pytest.MonkeyPatch, *, username: str | None = None) -> None:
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

    async def _mentions(_ids: list[int]) -> dict[int, tuple[str, str | None]]:
        return {42: ("Target", username)}

    monkeypatch.setattr(db.bans_db, "active_ban_count", _count)
    monkeypatch.setattr(db.bans_db, "active_bans_page", _page)
    monkeypatch.setattr(db.users_cache, "get_mention_data_batch", _mentions)


def test_users_list_leads_with_heading_and_footer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_users(monkeypatch)
    text, _btn = asyncio.run(PeopleViews.users_list(1, locale="en-US"))
    assert text.startswith(
        '<table><tr><td align="center"><b>Users</b> - '
        f"<b>{esc(cfg.community_name)}</b></td></tr></table>"
    )
    assert "<table" in text
    assert "<footer>1 total · page 1/1</footer>" in text
    # * First seen is not part of the compact list.
    assert "First seen" not in text
    assert "Last seen date" in text
    assert "Last seen time" in text
    assert "https://t.me/target" in text


def test_chats_header_is_a_paragraph(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_chats(monkeypatch)
    text, _btn = asyncio.run(ChatViews.chats_list(1, locale="en-US"))
    assert text.startswith("<table")
    assert "<b>Connected Chats</b>" in text
    assert '<th align="center" valign="middle">Time</th>' in text
    assert "<footer>1 total · page 1/1</footer>" in text


def test_chats_empty_state_leads_with_a_heading(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An empty list uses the same titled shape as the other list panes."""

    async def _groups() -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(db.groups_db, "active_groups", _groups)

    text, _btn = asyncio.run(ChatViews.chats_list(1, locale="en-US"))

    assert text.startswith("<table")
    assert "<b>Connected Chats</b>" in text
    assert "<p>No connected groups yet.</p>" in text


def test_bans_list_leads_with_heading_and_footer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_bans(monkeypatch, username="target")
    text, _btn = asyncio.run(BanViews.bans_list(1, locale="en-US"))
    assert text.startswith("<table")
    assert "<b>User Bans</b>" in text
    assert "<table" in text
    assert '<th align="center" valign="middle">Time</th>' in text
    assert '<td valign="top"><i>spam</i></td>' in text
    assert "<footer>1 total · page 1/1</footer>" in text
    assert "https://t.me/target" in text
    assert "tg://user?id=42" not in text


def test_bans_list_skips_a_refused_mention_without_a_username(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A private-chat panel must not send a tg://user button it cannot use."""
    _stub_bans(monkeypatch, username=None)
    text, _btn = asyncio.run(BanViews.bans_list(1, locale="en-US"))
    assert "Target" in text
    assert "tg://user?id=42" not in text


def test_search_results_lead_with_heading_and_summary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_bans(monkeypatch, username="target")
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
    assert text.startswith("<table")
    assert "<b>Search Results</b>" in text
    assert "<p>1 found for target</p>" in text
    assert "<table" in text
    assert "https://t.me/target" in text

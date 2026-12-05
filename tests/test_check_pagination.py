# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Server-side pagination of /check drill-downs (skip/limit + exact total)."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from tcbot import database as db
from tcbot.modules.helper.pipelines import check_common, check_events, check_panels


async def _fake_name(uid: int) -> str:
    return "Alice"


async def _no_names(ids: list[int]) -> dict[int, str]:
    return {}


async def _group_titles(ids: list[int]) -> dict[int, str]:
    return {22: "Group"}


def _ban_doc(ban_id: str) -> dict[str, Any]:
    return {
        "is_active": True,
        "ban_id": ban_id,
        "timestamp": None,
        "reason": "spam",
    }


class _SliceDB:
    """Records the skip/limit each listing helper receives and serves slices."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.calls: list[tuple[int, int, int | None]] = []

    async def fetch(
        self, user_id: int, *, skip: int = 0, limit: int | None = None
    ) -> list[dict[str, Any]]:
        self.calls.append((user_id, skip, limit))
        if limit is None:
            return self.rows
        return self.rows[skip : skip + limit]


def test_ban_list_render_passes_skip_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_db = _SliceDB([_ban_doc(f"b{i}") for i in range(1, 24)])

    async def _count(user_id: int) -> int:
        return 23

    monkeypatch.setattr(check_common, "name", _fake_name)
    monkeypatch.setattr(db.bans_db, "user_bans", fake_db.fetch)
    monkeypatch.setattr(db.bans_db, "user_ban_count", _count)

    text, _markup = asyncio.run(check_panels.Check.bans_list(42, 2, None))
    assert fake_db.calls == [(42, 10, 5)]
    assert "23 total" in text
    assert "page 3/5" in text


def test_ban_list_render_uses_a_record_table(monkeypatch: pytest.MonkeyPatch) -> None:
    """A ban history is one table with a numbered row per record."""
    fake_db = _SliceDB([_ban_doc("b1")])

    async def _count(user_id: int) -> int:
        return 1

    monkeypatch.setattr(check_common, "name", _fake_name)
    monkeypatch.setattr(db.bans_db, "user_bans", fake_db.fetch)
    monkeypatch.setattr(db.bans_db, "user_ban_count", _count)

    text, _markup = asyncio.run(check_panels.Check.bans_list(42, 0, None))

    assert "<table" in text
    assert '<td align="center" valign="middle"><b>1</b></td>' in text
    assert "<code>b1</code>" in text
    assert "<mark>Active</mark>" in text
    assert "spam" in text
    assert '<th align="center" valign="middle">Date</th>' in text
    assert '<th align="center" valign="middle">Time</th>' in text
    assert "<footer>1 total · page 1/1</footer>" in text


def test_ban_list_render_clamps_out_of_range_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_db = _SliceDB([_ban_doc(f"b{i}") for i in range(1, 4)])

    async def _count(user_id: int) -> int:
        return 3

    monkeypatch.setattr(check_common, "name", _fake_name)
    monkeypatch.setattr(db.bans_db, "user_bans", fake_db.fetch)
    monkeypatch.setattr(db.bans_db, "user_ban_count", _count)

    text, _markup = asyncio.run(check_panels.Check.bans_list(42, 99, None))
    assert fake_db.calls == [(42, 0, 5)]
    assert "3 total" in text
    assert "page 1/1" in text


def test_ban_list_render_count_fail_falls_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_db = _SliceDB([_ban_doc("b1"), _ban_doc("b2")])

    async def _boom(user_id: int) -> int:
        raise RuntimeError("count down")

    monkeypatch.setattr(check_common, "name", _fake_name)
    monkeypatch.setattr(db.bans_db, "user_bans", fake_db.fetch)
    monkeypatch.setattr(db.bans_db, "user_ban_count", _boom)

    text, _markup = asyncio.run(check_panels.Check.bans_list(42, 0, None))
    assert fake_db.calls == [(42, 0, 5)]
    assert "2 total" in text


def test_kick_list_marks_a_failed_delivery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A kick that is still stranded is not rendered as a normal record."""
    rows = [
        {
            "timestamp": None,
            "actor_user_id": 7,
            "reason": "spam",
            "chat_id": 22,
            "status": "failed",
        }
    ]

    async def _fetch(
        user_id: int, *, skip: int = 0, limit: int | None = None
    ) -> list[dict[str, Any]]:
        return rows

    async def _count(user_id: int) -> int:
        return 1

    monkeypatch.setattr(check_common, "name", _fake_name)
    monkeypatch.setattr(db.kicks_db, "user_kicks", _fetch)
    monkeypatch.setattr(db.kicks_db, "user_kick_count", _count)
    monkeypatch.setattr(db.groups_db, "get_group_titles", _group_titles)
    monkeypatch.setattr(db.users_cache, "get_first_names_batch", _no_names)

    text, _markup = asyncio.run(check_panels.Check.kicks_list(42, 0, None))

    assert "<details>" in text
    assert "<b>1. Group</b>" in text
    assert "did not complete" in text
    assert "<mark>Pending</mark>" in text


def test_event_list_never_renders_the_chat_id_as_the_group_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missed title lookup uses the localized group fallback, not the id."""

    async def _fetch(
        user_id: int, *, skip: int = 0, limit: int | None = None
    ) -> list[dict[str, Any]]:
        return [
            {
                "timestamp": None,
                "actor_user_id": 7,
                "reason": "spam",
                "chat_id": 22,
                "status": "completed",
            }
        ]

    async def _count(user_id: int) -> int:
        return 1

    async def _missing_titles(ids: list[int]) -> dict[int, str]:
        return {}

    monkeypatch.setattr(check_common, "name", _fake_name)
    monkeypatch.setattr(db.kicks_db, "user_kicks", _fetch)
    monkeypatch.setattr(db.kicks_db, "user_kick_count", _count)
    monkeypatch.setattr(db.groups_db, "get_group_titles", _missing_titles)
    monkeypatch.setattr(db.users_cache, "get_first_names_batch", _no_names)

    text, _markup = asyncio.run(check_panels.Check.kicks_list(42, 0, "en-US"))

    assert "<b>1. Unknown group</b>" in text
    assert "<b>1. 22</b>" not in text


def test_mute_list_renders_duration_details(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A mute history renders one expandable card per record with its duration."""
    rows = [
        {
            "timestamp": None,
            "actor_user_id": 7,
            "reason": "spam",
            "chat_id": 22,
            "requested_duration_secs": 259200,
            "duration_secs": 259200,
        }
    ]

    async def _fetch(
        user_id: int, *, skip: int = 0, limit: int | None = None
    ) -> list[dict[str, Any]]:
        return rows

    async def _count(user_id: int) -> int:
        return 1

    monkeypatch.setattr(check_common, "name", _fake_name)
    monkeypatch.setattr(db.mutes_db, "user_mutes", _fetch)
    monkeypatch.setattr(db.mutes_db, "user_mute_count", _count)
    monkeypatch.setattr(db.groups_db, "get_group_titles", _group_titles)
    monkeypatch.setattr(db.users_cache, "get_first_names_batch", _no_names)

    text, _markup = asyncio.run(check_panels.Check.mutes_list(42, 0, None))

    assert "<details>" in text
    assert "<b>1. Group</b>" in text
    assert "<code>" in text
    assert "Duration" in text
    assert "<footer>1 total · page 1/1</footer>" in text


def test_appeal_list_marks_pending_and_bolds_approved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pending appeals stay marked; an approved appeal is bold, not italic."""
    rows = [
        {**_ban_doc("b1"), "is_active": True},
        {**_ban_doc("b2"), "is_active": False},
    ]

    async def _fetch(
        user_id: int, *, skip: int = 0, limit: int | None = None
    ) -> list[dict[str, Any]]:
        return rows

    async def _count(user_id: int) -> int:
        return 2

    monkeypatch.setattr(check_common, "name", _fake_name)
    monkeypatch.setattr(db.bans_db, "user_appealable_bans", _fetch)
    monkeypatch.setattr(db.bans_db, "user_appeal_count", _count)

    text, _markup = asyncio.run(check_panels.Check.appeals_list(42, 0, None))

    assert "<mark>Pending</mark>" in text
    assert "<b>Approved</b>" in text
    assert "<i>Approved</i>" not in text


def test_warns_in_group_uses_server_side_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [
        {
            "timestamp": None,
            "admin_id": 1,
            "reason": f"r{i}",
            "user_id": 42,
            "chat_id": 22,
        }
        for i in range(1, 9)
    ]
    calls: list[tuple[int, int, int, int | None, bool]] = []

    async def _get_warns(
        user_id: int,
        chat_id: int,
        *,
        skip: int = 0,
        limit: int | None = None,
        newest_first: bool = False,
    ) -> list[dict[str, Any]]:
        calls.append((user_id, chat_id, skip, limit, newest_first))
        ordered = rows[::-1] if newest_first else rows
        if limit is None:
            return ordered
        return ordered[skip : skip + limit]

    async def _count(user_id: int, chat_id: int) -> int:
        return 8

    monkeypatch.setattr(check_events, "name", _fake_name)
    monkeypatch.setattr(db.warns_db, "warn_count", _count)
    monkeypatch.setattr(db.warns_db, "get_warns", _get_warns)
    monkeypatch.setattr(db.groups_db, "get_group_titles", _group_titles)
    monkeypatch.setattr(db.users_cache, "get_first_names_batch", _no_names)

    text, _markup = asyncio.run(check_panels.Check.warns_in_group(42, 22, 1, None))
    assert calls == [(42, 22, 5, 5, True)]
    assert "8 total" in text
    assert "page 2/2" in text
    assert text.index("r3") < text.index("r2") < text.index("r1")

# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Ban detail cards use real rich structure instead of bullet runs."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any, cast

from tcbot import database as db
from tcbot.database.documents import BanDoc
from tcbot.modules.helper.ban_info import build_ban_detail, build_ban_summary
from tcbot.utils.i18n import t


def test_ban_detail_renders_a_headerless_label_value_table(monkeypatch: Any) -> None:
    async def _mention(_uid: int) -> tuple[str, None]:
        return "Admin", None

    monkeypatch.setattr(db.users_cache, "get_user_mention_data", _mention)

    ban = {
        "target_user_id": 42,
        "actor_user_id": 7,
        "reason": "spam",
        "ban_id": "abc123",
        "is_active": True,
        "timestamp": datetime(2026, 11, 22, tzinfo=UTC),
    }
    text, _link = asyncio.run(build_ban_detail(cast("BanDoc", ban), "Target", "en-US"))

    assert text.startswith("<table")
    # * The shared panel title carries its divider.
    assert "<hr/>" in text
    # * The title, the identity table, and the notes table.
    assert text.count("<table") == 3
    # * Headerless label/value rows: the bold label is the row heading.
    assert "<th>" not in text
    assert '<td valign="middle"><b>User</b></td>' in text
    assert "<blockquote><i>spam</i><cite>Admin</cite></blockquote>" in text
    assert (
        '<td valign="middle"><b>Ban ID</b></td>'
        '<td valign="middle"><code>abc123</code></td>' in text
    )
    assert (
        '<td valign="middle"><b>Status</b></td>'
        '<td valign="middle"><mark>Active</mark></td>' in text
    )
    assert "<code>abc123</code>" in text
    assert "<li>" not in text


def test_a_missing_reason_keeps_its_italic_emphasis(monkeypatch: Any) -> None:
    """The no-reason fallback must render as rich markup on a rich surface."""

    async def _mention(_uid: int) -> tuple[str, None]:
        return "Admin", None

    monkeypatch.setattr(db.users_cache, "get_user_mention_data", _mention)
    ban = cast("BanDoc", {"target_user_id": 42, "actor_user_id": 7, "ban_id": "abc"})

    detail, _link = asyncio.run(build_ban_detail(ban, "Target", "en-US"))
    summary, _link = asyncio.run(build_ban_summary(ban, 42, "Target", None, "en-US"))

    assert "<i>no reason</i>" in detail
    assert "<i>no reason</i>" in summary


def test_a_missing_name_uses_the_localized_fallback(monkeypatch: Any) -> None:
    """A cached numeric placeholder must not render as the person's name."""

    async def _mention(_uid: int) -> tuple[str, None]:
        return "", None

    monkeypatch.setattr(db.users_cache, "get_user_mention_data", _mention)
    ban = cast("BanDoc", {"target_user_id": 42, "actor_user_id": 7, "ban_id": "abc"})

    detail, _link = asyncio.run(build_ban_detail(ban, None, "en-US"))

    # * Check panels pass mention_url=False, so a user without a username
    # * renders as the localized label text, never as their numeric ID.
    assert '<td valign="middle">Unknown user</td>' in detail
    assert detail.count("Unknown user") >= 2
    assert ">42</tg-button>" not in detail
    assert ">7</tg-button>" not in detail


def test_a_caller_supplied_numeric_name_is_not_a_nickname(monkeypatch: Any) -> None:
    """A fallback passed by the caller is an ID, not a display name."""

    async def _mention(_uid: int) -> tuple[str, None]:
        return "Admin", None

    monkeypatch.setattr(db.users_cache, "get_user_mention_data", _mention)
    ban = cast("BanDoc", {"target_user_id": 42, "actor_user_id": 7, "ban_id": "abc"})

    detail, _link = asyncio.run(build_ban_detail(ban, "42", "en-US"))
    summary, _link = asyncio.run(build_ban_summary(ban, 42, "42", "7", "en-US"))

    for text in (detail, summary):
        # * The panel renders the localized label as plain text (see above);
        # * the numeric fallback must never become a mention label.
        assert "Unknown user" in text
        assert ">42</tg-button>" not in text
        assert ">7</tg-button>" not in text


def test_ban_summary_is_a_status_card(monkeypatch: Any) -> None:
    """The /checkme summary states the verdict before the record details."""

    async def _mention(_uid: int) -> tuple[str, None]:
        return "Admin", None

    monkeypatch.setattr(db.users_cache, "get_user_mention_data", _mention)
    ban = cast(
        "BanDoc",
        {
            "target_user_id": 42,
            "actor_user_id": 7,
            "reason": "spam",
            "ban_id": "abc123",
            "is_active": True,
            "timestamp": datetime(2026, 11, 22, tzinfo=UTC),
        },
    )

    text, _link = asyncio.run(build_ban_summary(ban, 42, "Target", None, "en-US"))

    assert text.startswith("<table")
    assert t("checking.checkme.status_title", "en-US", plain=True) in text
    assert "<mark>You are currently banned</mark>" in text
    assert "<blockquote><i>spam</i><cite>Admin</cite></blockquote>" in text
    assert "<footer>Tap Details for more.</footer>" in text

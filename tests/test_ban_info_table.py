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


def test_ban_detail_renders_a_headerless_label_value_table(monkeypatch: Any) -> None:
    async def _mention(_uid: int) -> tuple[str, None]:
        return "Admin", None

    monkeypatch.setattr(db.users_cache, "get_user_mention_data", _mention)

    ban = {
        "target_user_id": 42,
        "actor_user_id": 7,
        "reason": "spam",
        "ban_id": "abc123",
        "timestamp": datetime(2026, 11, 22, tzinfo=UTC),
    }
    text, _link = asyncio.run(build_ban_detail(cast("BanDoc", ban), "Target", "en-US"))

    assert text.startswith("<h3>Ban Information</h3>")
    assert "<hr/>" in text
    assert "<table" in text
    # * The bold label is the column heading; a repeated header would be noise.
    assert "<th>" not in text
    assert "<td><b>User</b></td>" in text
    assert "<td><b>Reason</b></td><td>spam</td>" in text
    assert "<td><b>Ban ID</b></td><td><code>abc123</code></td>" in text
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

    assert ">Unknown user</tg-button>" in detail
    assert detail.count(">Unknown user</tg-button>") >= 2

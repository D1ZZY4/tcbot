# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Checkme callbacks must not render another user's ban card."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from tcbot import cfg
from tcbot import database as db
from tcbot.modules import check as checkme
from tcbot.modules.helper.context import Ctx
from tcbot.utils.i18n import t
from tcbot.utils.text import esc


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


def _update_q(uid: int, ban_id: str) -> Any:
    async def _answer(*args: Any, **kwargs: Any) -> None:
        return None

    q = SimpleNamespace(
        data=f"checkme_detail:{ban_id}",
        answer=_answer,
        from_user=SimpleNamespace(id=uid),
    )
    user = SimpleNamespace(id=uid, first_name="User", is_bot=False)
    chat = SimpleNamespace(id=-1001, type="supergroup")
    return SimpleNamespace(
        callback_query=q,
        effective_user=user,
        effective_chat=chat,
        effective_message=SimpleNamespace(chat=chat),
    )


def test_checkme_detail_refuses_other_user_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ban = {"ban_id": "b1", "target_user_id": 22, "actor_user_id": 11, "is_active": True}

    async def _get_ban(ban_id: str) -> Any:
        return ban

    monkeypatch.setattr(db.bans_db, "get_ban", _get_ban)
    rendered: list[str] = []

    async def _locale(update: Any) -> str:
        return "en-US"

    async def _render(ban: Any, locale: Any = None) -> tuple[str, None]:
        rendered.append("ok")
        return "ok", None

    monkeypatch.setattr(checkme, "locale_for_update", _locale)
    monkeypatch.setattr(checkme, "build_ban_detail", _render)
    update = _update_q(99, "b1")
    ctx = SimpleNamespace(bot=SimpleNamespace(username="tbot"), user_data={})
    _run(checkme.on_checkme_detail(update, ctx))  # type: ignore[arg-type]
    assert rendered == []


def test_checkme_back_keeps_an_unknown_name_anonymous(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cache miss must render the unknown label, never the numeric ID."""
    ban = {
        "ban_id": "b1",
        "target_user_id": 22,
        "actor_user_id": 11,
        "is_active": True,
    }

    async def _get_ban(ban_id: str) -> Any:
        return ban

    async def _first_name(uid: int, fallback: str) -> str:
        return fallback

    async def _mention(uid: int) -> tuple[str, None]:
        return "", None

    async def _locale(update: Any) -> str:
        return "en-US"

    async def _ack(*args: Any, **kwargs: Any) -> None:
        return None

    rendered: list[str] = []

    async def _edit(q: Any, text: str, **kwargs: Any) -> None:
        rendered.append(text)

    monkeypatch.setattr(db.bans_db, "get_ban", _get_ban)
    monkeypatch.setattr(db.users_cache, "get_first_name", _first_name)
    monkeypatch.setattr(db.users_cache, "get_user_mention_data", _mention)
    monkeypatch.setattr(checkme, "locale_for_update", _locale)
    monkeypatch.setattr(checkme, "answer_ack", _ack)
    monkeypatch.setattr(checkme, "safe_edit_cb", _edit)

    query = SimpleNamespace(
        data="checkme_back:b1",
        answer=_ack,
        from_user=SimpleNamespace(id=22),
    )
    ctx = Ctx(client=SimpleNamespace(username="tbot"), callback_query=query)
    _run(checkme.on_checkme_back(ctx))  # type: ignore[arg-type]

    assert len(rendered) == 1
    assert t("common.action.unknown_user", "en-US", plain=True) in rendered[0]
    assert ">22</tg-button>" not in rendered[0]


def test_checkme_back_refuses_a_lifted_ban(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ban lifted while the detail card is open must not render as active."""
    ban = {
        "ban_id": "b1",
        "target_user_id": 22,
        "actor_user_id": 11,
        "is_active": False,
    }

    async def _get_ban(ban_id: str) -> Any:
        return ban

    async def _locale(update: Any) -> str:
        return "en-US"

    async def _ack(*args: Any, **kwargs: Any) -> None:
        return None

    notices: list[str] = []

    async def _error(q: Any, text: str, **kwargs: Any) -> None:
        notices.append(text)

    async def _edited(q: Any, text: str, **kwargs: Any) -> None:
        raise AssertionError("a lifted ban must not render the summary")

    monkeypatch.setattr(db.bans_db, "get_ban", _get_ban)
    monkeypatch.setattr(checkme, "locale_for_update", _locale)
    monkeypatch.setattr(checkme, "answer_ack", _ack)
    monkeypatch.setattr(checkme, "cb_error_edit", _error)
    monkeypatch.setattr(checkme, "safe_edit_cb", _edited)

    query = SimpleNamespace(
        data="checkme_back:b1",
        answer=_ack,
        from_user=SimpleNamespace(id=22),
    )
    ctx = Ctx(client=SimpleNamespace(username="tbot"), callback_query=query)
    _run(checkme.on_checkme_back(ctx))  # type: ignore[arg-type]

    assert notices == [t("checking.error.ban_inactive", "en-US", plain=True)]


def test_the_owner_gets_the_staff_card(monkeypatch: pytest.MonkeyPatch) -> None:
    """The configured Owner is staff even without a stored role assignment."""

    async def _role(user_id: int) -> None:
        return None

    async def _ban(user_id: int) -> None:
        return None

    async def _owner(user_id: int, *, fresh: bool = False) -> bool:
        return True

    async def _locale(update: Any) -> str:
        return "en-US"

    rendered: list[str] = []

    async def _reply(msg: Any, text: str, **kwargs: Any) -> None:
        rendered.append(text)

    monkeypatch.setattr(db.users_roles, "get_effective_role", _role)
    monkeypatch.setattr(db.bans_db, "get_active_ban", _ban)
    monkeypatch.setattr(db.users_roles, "is_owner", _owner)
    monkeypatch.setattr(checkme, "locale_for_update", _locale)
    monkeypatch.setattr(checkme, "reply_rich", _reply)

    user = SimpleNamespace(id=7, first_name="Owner", username="owner", is_bot=False)
    chat = SimpleNamespace(id=-1001, type="supergroup")
    message = SimpleNamespace(from_user=user, chat=chat, id=1, text="/checkme")
    ctx = Ctx(client=SimpleNamespace(), message=message)
    _run(checkme.cmd_checkme(ctx))

    assert len(rendered) == 1
    assert t("checking.checkme.staff_badge", "en-US", plain=True) in rendered[0]
    assert "<b>Owner</b>" in rendered[0]
    assert f"<b>{esc(cfg.community_name)}</b>" in rendered[0]

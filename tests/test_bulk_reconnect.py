# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Bulk reconnect scan: joined groups are re-prompted exactly when needed."""

from __future__ import annotations

import asyncio
import inspect
from types import SimpleNamespace
from typing import Any

import pytest

from tcbot import database as db
from tcbot.modules import connect
from tcbot.modules.helper.decorators import ratelimit as ratelimit_mod


def _chat(chat_id: int, title: str = "Group") -> Any:
    return SimpleNamespace(
        id=chat_id,
        title=title,
        type=SimpleNamespace(value="supergroup"),
    )


class _Bot:
    def __init__(self, chats: list[Any]) -> None:
        self._chats = chats

    async def get_dialogs(self) -> Any:
        for chat in self._chats:
            yield SimpleNamespace(chat=chat)


def _wire(
    monkeypatch: pytest.MonkeyPatch,
    *,
    chats: list[Any],
    connected: list[int],
    pending: dict[int, Any],
    send_fail: set[int] | None = None,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "sent": [],
        "added": [],
        "edited": [],
    }

    async def _locale(_ctx: Any) -> str:
        return "en-US"

    async def _status(_msg: Any, text: str, **_kwargs: Any) -> Any:
        return SimpleNamespace(id=1, text=text)

    async def _safe_edit(status: Any, text: str, **_kwargs: Any) -> None:
        record["edited"].append(text)

    async def _reply(_msg: Any, text: str, **_kwargs: Any) -> None:
        record["edited"].append(text)

    async def _send(bot: Any, chat_id: int, *_args: Any, **_kwargs: Any) -> Any:
        if send_fail and chat_id in send_fail:
            raise RuntimeError("send refused")
        record["sent"].append(chat_id)
        return SimpleNamespace(id=500 + chat_id)

    async def _add_pending(
        chat_id: int, _title: str, _owner_id: int, _message_id: int
    ) -> None:
        record["added"].append(chat_id)

    async def _active_groups() -> list[dict[str, Any]]:
        return [{"chat_id": chat_id} for chat_id in connected]

    async def _get_pending(chat_id: int) -> Any:
        return pending.get(chat_id)

    async def _fan_out(coros: list[Any], **_kwargs: Any) -> list[Any]:
        results: list[Any] = []
        for coro in coros:
            try:
                results.append(await coro)
            except Exception as exc:
                results.append(exc)
        return results

    async def _gather(coros: list[Any], **_kwargs: Any) -> list[Any]:
        return await _fan_out(coros)

    async def _exempt(_uid: int) -> bool:
        # * The owner tier bypasses the per-handler throttle; the wrapper in
        # * this stack is the outermost one, so the test stubs its exemption.
        return True

    async def _owner_id(*, fresh: bool = False) -> int:
        _ = fresh
        return 1

    monkeypatch.setattr(ratelimit_mod, "_is_exempt", _exempt)
    monkeypatch.setattr(db.users_roles, "get_owner_id", _owner_id)
    monkeypatch.setattr(db.users_roles, "cache_effective_role", lambda *_a, **_k: None)
    monkeypatch.setattr(connect, "locale_for_update", _locale)
    monkeypatch.setattr(connect, "reply_rich_result", _status)
    monkeypatch.setattr(connect, "reply_rich", _reply)
    monkeypatch.setattr(connect, "safe_edit", _safe_edit)
    monkeypatch.setattr(connect, "send_text", _send)
    monkeypatch.setattr(connect, "fan_out", _fan_out)
    monkeypatch.setattr(connect, "gather_bounded", _gather)
    monkeypatch.setattr(
        connect,
        "cfg",
        SimpleNamespace(is_infrastructure_chat=lambda _cid: False),
    )
    monkeypatch.setattr(db.groups_db, "active_groups", _active_groups)
    monkeypatch.setattr(db.groups_db, "get_pending", _get_pending)
    monkeypatch.setattr(db.groups_db, "add_pending", _add_pending)
    return record


def _ctx() -> Any:
    msg = SimpleNamespace(chat=SimpleNamespace(id=7, type="private"))
    return SimpleNamespace(
        effective_message=msg,
        effective_user=SimpleNamespace(id=1, first_name="Owner"),
        callback_query=None,
        bot=_Bot([]),
        user_data={},
    )


def _run(ctx: Any) -> None:
    asyncio.run(inspect.unwrap(connect.cmd_reconnect)(ctx))


def test_unconnected_groups_receive_the_connect_prompt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record = _wire(
        monkeypatch,
        chats=[_chat(-101), _chat(-102), _chat(-103)],
        connected=[-102],
        pending={},
    )
    ctx = _ctx()
    ctx.bot = _Bot([_chat(-101), _chat(-102), _chat(-103)])

    _run(ctx)

    assert record["sent"] == [-101, -103]
    assert record["added"] == [-101, -103]


def test_a_pending_prompt_is_not_sent_twice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record = _wire(
        monkeypatch,
        chats=[_chat(-101), _chat(-102)],
        connected=[],
        pending={-102: {"owner_id": 1, "message_id": 5}},
    )
    ctx = _ctx()
    ctx.bot = _Bot([_chat(-101), _chat(-102)])

    _run(ctx)

    assert record["sent"] == [-101]


def test_a_failed_send_is_reported_and_not_recorded_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record = _wire(
        monkeypatch,
        chats=[_chat(-101), _chat(-102)],
        connected=[],
        pending={},
        send_fail={-102},
    )
    ctx = _ctx()
    ctx.bot = _Bot([_chat(-101), _chat(-102)])

    _run(ctx)

    assert record["sent"] == [-101]
    assert record["added"] == [-101]
    assert "Failed: <code>1</code>" in record["edited"][-1]


def test_basic_groups_and_channels_are_ignored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    basic = SimpleNamespace(id=-201, title="Basic", type=SimpleNamespace(value="group"))
    channel = SimpleNamespace(
        id=-202, title="Channel", type=SimpleNamespace(value="channel")
    )
    record = _wire(
        monkeypatch,
        chats=[basic, channel, _chat(-101)],
        connected=[],
        pending={},
    )
    ctx = _ctx()
    ctx.bot = _Bot([basic, channel, _chat(-101)])

    _run(ctx)

    assert record["sent"] == [-101]

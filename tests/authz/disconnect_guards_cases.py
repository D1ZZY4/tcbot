# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Disconnect and force-remove guards: group isolation and ghost prevention."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from tcbot import cfg
from tcbot import database as db
from tcbot.modules import disconnecting as disc
from tcbot.modules.helper import identity
from tcbot.modules.helper.menus import replies
from tcbot.modules.helper.rich.button import ANONYMOUS_BOT_ID
from tcbot.utils.i18n import t

if TYPE_CHECKING:
    from collections.abc import Iterator


class _FakeChat:
    def __init__(self, chat_id: int, chat_type: str = "supergroup") -> None:
        self.id = chat_id
        self.type = chat_type
        self.title = "Group"


class _FakeUser:
    def __init__(self, uid: int) -> None:
        self.id = uid
        self.first_name = "Admin"
        self.username = "admin"
        self.is_bot = False


class _FakeMsg:
    def __init__(self, text: str, chat: _FakeChat) -> None:
        self.text = text
        self.chat = chat
        self.reply_to_message = None
        self.entities: tuple = ()
        self.replies: list[str] = []

    async def reply_text(self, text: str, **_kwargs: Any) -> str:
        self.replies.append(text)
        return text


class _FakeBot:
    def __init__(self) -> None:
        self.left: list[int] = []
        self.messages: list[str] = []

    async def leave_chat(self, chat_id: int) -> bool:
        self.left.append(chat_id)
        return True

    async def send_message(self, _chat_id: int, text: str, **_kwargs: Any) -> Any:
        self.messages.append(text)
        return SimpleNamespace(id=1)


class _FakeCtx:
    def __init__(self, msg: _FakeMsg, user: _FakeUser, chat: _FakeChat) -> None:
        self.effective_message = msg
        self.effective_user = user
        self.effective_chat = chat
        self.bot = _FakeBot()
        self.user_data: dict[str, Any] = {}
        self.callback_query = None


@pytest.fixture(autouse=True)
def _stub_reads(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Keep guard tests off the database and off the live locale catalog."""

    async def _owner_id(*, fresh: bool = False) -> int:
        return 999

    async def _role(_uid: int, *, fresh: bool = False) -> str:
        return "admin"

    async def _locale(_ctx: object) -> str:
        return "en-US"

    monkeypatch.setattr(db.users_roles, "get_owner_id", _owner_id)
    monkeypatch.setattr(db.users_roles, "get_effective_role", _role)
    monkeypatch.setattr(disc, "locale_for_update", _locale)
    yield


def _config(**overrides: Any) -> SimpleNamespace:
    base: dict[str, Any] = {
        "community_name": cfg.community_name,
        "logs": cfg.logs,
        "is_infrastructure_chat": lambda _chat_id: False,
        "is_primary_group": lambda _chat_id: False,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _ctx(
    uid: int,
    text: str = "/tcdisconnect",
    *,
    chat_id: int = -100123,
    chat_type: str = "supergroup",
) -> _FakeCtx:
    chat = _FakeChat(chat_id, chat_type)
    return _FakeCtx(_FakeMsg(text, chat), _FakeUser(uid), chat)


def _run(ctx: _FakeCtx, *, force: bool = False) -> None:
    handler = disc.cmd_rmtc if force else disc.cmd_tcdisconnect
    asyncio.run(handler(ctx))  # type: ignore[arg-type]


async def _connected(_chat_id: int, *, fresh: bool = False) -> bool:
    return True


async def _deactivated(_chat_id: int) -> bool:
    return True


def _allow_group(monkeypatch: pytest.MonkeyPatch, *, connected: bool = True) -> None:
    async def _is_connected(_chat_id: int, *, fresh: bool = False) -> bool:
        return connected

    monkeypatch.setattr(disc.db.groups_db, "is_connected", _is_connected)
    monkeypatch.setattr(disc.db.groups_db, "deactivate_group", _deactivated)
    monkeypatch.setattr(disc, "can_manage_group", _can_manage)


async def _can_manage(*_args: Any, **_kwargs: Any) -> bool:
    return True


def test_tcdisconnect_private_chat_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = _ctx(101, chat_id=1001, chat_type="private")
    calls: list[str] = []

    async def _no_call(*_args: Any, **_kwargs: Any) -> Any:
        calls.append("db")
        return True

    monkeypatch.setattr(disc.db.groups_db, "is_connected", _no_call)
    monkeypatch.setattr(disc.db.groups_db, "deactivate_group", _no_call)
    _run(ctx)
    assert ctx.effective_message.replies == [replies.err_group_only(plain=True)]
    assert calls == []
    assert ctx.bot.left == []


def test_tcdisconnect_infrastructure_chat_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(disc, "cfg", _config(is_infrastructure_chat=lambda _cid: True))
    calls: list[str] = []

    async def _no_call(*_args: Any, **_kwargs: Any) -> Any:
        calls.append("db")
        return True

    monkeypatch.setattr(disc.db.groups_db, "is_connected", _no_call)
    monkeypatch.setattr(disc.db.groups_db, "deactivate_group", _no_call)
    ctx = _ctx(102)
    _run(ctx)
    assert ctx.effective_message.replies == [
        t("disconnecting.state.infrastructure_refused", "en-US", plain=True)
    ]
    assert calls == []


def test_tcdisconnect_status_failure_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _raises(*_args: Any, **_kwargs: Any) -> bool:
        raise RuntimeError("db down")

    monkeypatch.setattr(disc.db.groups_db, "is_connected", _raises)
    monkeypatch.setattr(disc.db.groups_db, "deactivate_group", _deactivated)
    ctx = _ctx(103)
    _run(ctx)
    assert ctx.effective_message.replies == [
        t("disconnecting.state.status_failed", "en-US", plain=True)
    ]
    assert ctx.bot.left == []


def test_tcdisconnect_not_connected_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow_group(monkeypatch, connected=False)
    ctx = _ctx(104)
    _run(ctx)
    assert ctx.effective_message.replies == [
        t(
            "disconnecting.state.not_connected",
            "en-US",
            community=cfg.community_name,
        )
    ]
    assert ctx.bot.left == []


@pytest.mark.parametrize(
    ("uid", "key"),
    [
        (ANONYMOUS_BOT_ID, "anon_admin"),
        (105, "not_authorized"),
    ],
)
def test_tcdisconnect_unauthorized_cannot_deactivate(
    monkeypatch: pytest.MonkeyPatch, uid: int, key: str
) -> None:
    _allow_group(monkeypatch)

    async def _refuse(*_args: Any, **_kwargs: Any) -> bool:
        return False

    monkeypatch.setattr(disc, "can_manage_group", _refuse)
    ctx = _ctx(uid)
    _run(ctx)
    assert ctx.effective_message.replies == [
        t(f"disconnecting.state.{key}", "en-US", plain=True)
    ]
    assert ctx.bot.left == []


def test_tcdisconnect_deactivate_failure_never_leaves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _allow_group(monkeypatch)

    async def _raises(*_args: Any) -> bool:
        raise RuntimeError("write failed")

    monkeypatch.setattr(disc.db.groups_db, "deactivate_group", _raises)
    ctx = _ctx(106)
    _run(ctx)
    assert ctx.effective_message.replies == [
        t("disconnecting.state.deactivate_failed", "en-US", plain=True)
    ]
    assert ctx.bot.left == []


def test_tcdisconnect_deactivated_group_leaves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _allow_group(monkeypatch)
    ctx = _ctx(107)
    _run(ctx)
    assert ctx.bot.left == [-100123]
    assert ctx.effective_message.replies == [
        t(
            "disconnecting.state.disconnected",
            "en-US",
            community=cfg.community_name,
        )
    ]


@pytest.mark.parametrize("text", ["/rmtc", "/rmtc not-a-number"])
def test_rmtc_usage_refused(monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    calls: list[int] = []

    async def _deactivate(chat_id: int) -> bool:
        calls.append(chat_id)
        return True

    monkeypatch.setattr(disc.db.groups_db, "deactivate_group", _deactivate)
    ctx = _ctx(108, text)
    _run(ctx, force=True)
    assert ctx.effective_message.replies == [t("disconnecting.state.usage", "en-US")]
    assert calls == []


def test_rmtc_primary_group_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(disc, "cfg", _config(is_primary_group=lambda _cid: True))
    calls: list[int] = []

    async def _deactivate(chat_id: int) -> bool:
        calls.append(chat_id)
        return True

    monkeypatch.setattr(disc.db.groups_db, "deactivate_group", _deactivate)
    ctx = _ctx(109, "/rmtc -100999", chat_id=-1002)
    _run(ctx, force=True)
    assert ctx.effective_message.replies == [
        t("disconnecting.state.primary_refused", "en-US", plain=True)
    ]
    assert calls == []
    assert ctx.bot.left == []


def test_rmtc_infrastructure_chat_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(disc, "cfg", _config(is_infrastructure_chat=lambda _cid: True))
    calls: list[int] = []

    async def _deactivate(chat_id: int) -> bool:
        calls.append(chat_id)
        return True

    monkeypatch.setattr(disc.db.groups_db, "deactivate_group", _deactivate)
    ctx = _ctx(110, "/rmtc -100999")
    _run(ctx, force=True)
    assert ctx.effective_message.replies == [
        t("disconnecting.state.infrastructure_refused", "en-US", plain=True)
    ]
    assert calls == []


def test_rmtc_db_failure_never_leaves(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _raises(_chat_id: int) -> bool:
        raise RuntimeError("write failed")

    monkeypatch.setattr(disc.db.groups_db, "deactivate_group", _raises)
    ctx = _ctx(111, "/rmtc -100999")
    _run(ctx, force=True)
    assert ctx.effective_message.replies == [
        t("disconnecting.state.rmtc_failed", "en-US", plain=True)
    ]
    assert ctx.bot.left == []


def test_rmtc_missing_group_replies_not_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _false(_chat_id: int) -> bool:
        return False

    monkeypatch.setattr(disc.db.groups_db, "deactivate_group", _false)
    ctx = _ctx(112, "/rmtc -100999")
    _run(ctx, force=True)
    assert ctx.effective_message.replies == [replies.err_group_not_found(plain=True)]
    assert ctx.bot.left == []


def test_rmtc_removed_group_leaves(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(disc.db.groups_db, "deactivate_group", _deactivated)
    ctx = _ctx(113, "/rmtc -100999")
    _run(ctx, force=True)
    assert ctx.bot.left == [-100999]
    assert "-100999" in ctx.effective_message.replies[0]
    # * The audit card has a separate Group ID row; the title must not be the ID.
    assert "<td><b>Group</b></td><td>Unknown group</td>" in ctx.bot.messages[-1]


def test_rmtc_cancelled_log_send_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    """A cancellation inside the parallel delivery must not look like success."""
    monkeypatch.setattr(disc.db.groups_db, "deactivate_group", _deactivated)

    async def _cancelled(*_args: Any, **_kwargs: Any) -> Any:
        raise asyncio.CancelledError

    monkeypatch.setattr(disc, "send_log", _cancelled)
    ctx = _ctx(114, "/rmtc -100999")
    with pytest.raises(asyncio.CancelledError):
        _run(ctx, force=True)


@pytest.mark.parametrize(
    ("uid", "refusal"),
    [
        (115, "staff_only"),
        (ANONYMOUS_BOT_ID, "anon_admin"),
    ],
)
def test_rmtc_non_staff_refused(
    monkeypatch: pytest.MonkeyPatch, uid: int, refusal: str
) -> None:
    """The force-remove command must refuse below-admin and anonymous callers."""

    async def _role(_uid: int, *, fresh: bool = False) -> str:
        return "moderator"

    monkeypatch.setattr(db.users_roles, "get_effective_role", _role)
    calls: list[int] = []

    async def _deactivate(chat_id: int) -> bool:
        calls.append(chat_id)
        return True

    monkeypatch.setattr(disc.db.groups_db, "deactivate_group", _deactivate)
    ctx = _ctx(uid, "/rmtc -100999")
    _run(ctx, force=True)
    expected = getattr(replies, f"refuse_{refusal}")
    assert ctx.effective_message.replies == [expected("en-US", plain=True)]
    assert calls == []
    assert ctx.bot.left == []


def test_tcdisconnect_uses_fresh_status_and_same_chat_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stale status read or a mismatched deactivation would diverge state."""
    captured: dict[str, object] = {}

    async def _is_connected(chat_id: int, *, fresh: bool = False) -> bool:
        captured["status_chat_id"] = chat_id
        captured["fresh"] = fresh
        return True

    async def _deactivate(chat_id: int) -> bool:
        captured["deactivated_chat_id"] = chat_id
        return True

    monkeypatch.setattr(disc.db.groups_db, "is_connected", _is_connected)
    monkeypatch.setattr(disc.db.groups_db, "deactivate_group", _deactivate)
    monkeypatch.setattr(disc, "can_manage_group", _can_manage)
    ctx = _ctx(116)
    _run(ctx)
    assert captured == {
        "status_chat_id": -100123,
        "fresh": True,
        "deactivated_chat_id": -100123,
    }
    assert ctx.bot.left == [-100123]


def test_tcdisconnect_logs_the_disconnection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A successful disconnect must be recorded in the federation log."""
    _allow_group(monkeypatch)
    logged: list[str] = []

    async def _log(_bot: Any, text: str, **_kwargs: Any) -> Any:
        logged.append(text)
        return SimpleNamespace(id=1)

    monkeypatch.setattr(disc, "send_log", _log)
    ctx = _ctx(117)
    _run(ctx)
    assert len(logged) == 1
    assert "-100123" in logged[0]


def test_tcdisconnect_cancelled_log_send_propagates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancellation in the disconnect delivery must not look like success."""
    _allow_group(monkeypatch)

    async def _cancelled(*_args: Any, **_kwargs: Any) -> Any:
        raise asyncio.CancelledError

    monkeypatch.setattr(disc, "send_log", _cancelled)
    ctx = _ctx(118)
    with pytest.raises(asyncio.CancelledError):
        _run(ctx)


class _MemberProbe:
    """``get_chat_member`` double recording probes and returning one status."""

    def __init__(self, status: str) -> None:
        self._status = status
        self.probes: list[tuple[int, int]] = []

    async def get_chat_member(self, chat_id: int, user_id: int) -> SimpleNamespace:
        self.probes.append((chat_id, user_id))
        return SimpleNamespace(status=self._status)


def _stub_staff_and_ban(
    monkeypatch: pytest.MonkeyPatch,
    *,
    staff: bool,
    ban: object,
) -> None:
    async def _is_staff(_uid: int, *, fresh: bool = False) -> bool:
        return staff

    async def _active_ban(_uid: int) -> object:
        if isinstance(ban, BaseException):
            raise ban
        return ban

    monkeypatch.setattr(db.users_roles, "is_staff", _is_staff)
    monkeypatch.setattr(db.bans_db, "get_active_ban", _active_ban)


def test_can_manage_group_refuses_a_banned_staff_holder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A retained role must not admit a banned Admin to group management."""
    _stub_staff_and_ban(monkeypatch, staff=True, ban={"id": 3})
    probe = _MemberProbe("member")

    allowed = asyncio.run(identity.can_manage_group(probe, -100123, 201))  # type: ignore[arg-type]

    assert allowed is False


def test_can_manage_group_admits_clean_staff_without_a_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_staff_and_ban(monkeypatch, staff=True, ban=None)
    probe = _MemberProbe("member")

    allowed = asyncio.run(identity.can_manage_group(probe, -100123, 202))  # type: ignore[arg-type]

    assert allowed is True
    assert probe.probes == []


def test_can_manage_group_staff_ban_read_failure_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_staff_and_ban(monkeypatch, staff=True, ban=RuntimeError("db blip"))
    probe = _MemberProbe("member")

    allowed = asyncio.run(identity.can_manage_group(probe, -100123, 203))  # type: ignore[arg-type]

    assert allowed is False


def test_can_manage_group_banned_creator_keeps_creator_authority(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Telegram ownership is independent of federation ban state."""
    _stub_staff_and_ban(monkeypatch, staff=True, ban={"id": 3})
    probe = _MemberProbe("owner")

    allowed = asyncio.run(identity.can_manage_group(probe, -100123, 204))  # type: ignore[arg-type]

    assert allowed is True
    assert probe.probes == [(-100123, 204)]


def test_can_manage_group_non_staff_creator_still_admitted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_staff_and_ban(monkeypatch, staff=False, ban=None)
    probe = _MemberProbe("owner")

    allowed = asyncio.run(identity.can_manage_group(probe, -100123, 205))  # type: ignore[arg-type]

    assert allowed is True


def test_rmtc_decorators_keep_the_required_order() -> None:
    """The rate limiter must wrap the staff gate, which wraps execution logging."""
    current = disc.cmd_rmtc
    markers: list[str] = []
    while hasattr(current, "__wrapped__"):
        freevars = current.__code__.co_freevars
        if "_limiter" in freevars:
            markers.append("ratelimiter")
        elif "min_role" in freevars:
            markers.append("staff_only")
        current = current.__wrapped__
    # * The legacy test adapter is outermost and owns neither marker.
    assert markers == ["ratelimiter", "staff_only"]
    assert current.__name__ == "cmd_rmtc"

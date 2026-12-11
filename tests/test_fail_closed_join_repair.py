# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""A fail-closed join never leaves a member banned without a repair run."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from pyrogram.errors import BadRequest

from tcbot import cfg
from tcbot import database as db
from tcbot.modules import greeting


class _Bot:
    """Fake bot whose ban and unban calls can be scripted."""

    def __init__(
        self, ban_error: BaseException | None, unban_errors: list[BaseException | None]
    ) -> None:
        self.ban_error = ban_error
        self.unban_errors = list(unban_errors)
        self.bans: list[tuple[int, int]] = []
        self.unbans: list[tuple[int, int]] = []

    async def ban_chat_member(self, chat_id: int, user_id: int) -> None:
        self.bans.append((chat_id, user_id))
        if self.ban_error is not None:
            raise self.ban_error

    async def unban_chat_member(self, chat_id: int, user_id: int) -> None:
        self.unbans.append((chat_id, user_id))
        error = self.unban_errors.pop(0) if self.unban_errors else None
        if error is not None:
            raise error


def _wire(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    seen: dict[str, Any] = {"kicks": [], "runs": []}

    async def _kick(user_id: int, chat_id: int, actor: int, reason: str) -> int:
        seen["kicks"].append((user_id, chat_id, actor, reason))
        # * The production helper queues the reconcile run inside the same
        # * transaction as the kick row, so recording the row records the run.
        seen["runs"].append((7, chat_id, actor))
        return 7

    monkeypatch.setattr(db.kicks_db, "log_repair_kick", _kick)
    return seen


@pytest.mark.asyncio
async def test_a_transient_mute_lookup_is_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A brief mute-store failure must not skip join-time mute enforcement."""
    calls = 0

    async def _mute(user_id: int) -> dict[str, object] | None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("stalled")
        return {"until_date": None, "server_now": datetime.now(UTC)}

    monkeypatch.setattr(db.mutes_db, "get_active_mute", _mute)

    result = await greeting._mute_state_with_retry(42)

    assert calls == 2
    assert result is not None
    assert result.get("until_date") is None
    assert isinstance(result.get("server_now"), datetime)


@pytest.mark.asyncio
async def test_join_enforcement_uses_the_mute_retry_helper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A join must call the retrying mute read, not the raw database helper."""
    seen: list[int] = []

    async def _harvest(*_args: Any, **_kwargs: Any) -> None:
        return None

    async def _ban(_user_id: int) -> None:
        return None

    async def _mute(user_id: int) -> dict[str, object] | None:
        seen.append(user_id)
        return {"until_date": None, "server_now": datetime.now(UTC)}

    async def _demote(*_args: Any, **_kwargs: Any) -> None:
        return None

    class _Bot:
        def __init__(self) -> None:
            self.restricted: list[int] = []

        async def restrict_chat_member(
            self, chat_id: int, user_id: int, **_: Any
        ) -> None:
            self.restricted.append(user_id)

    async def _owner_id(*_args: Any, **_kwargs: Any) -> int:
        return 999

    monkeypatch.setattr(db.users_cache, "harvest_user_identity", _harvest)
    monkeypatch.setattr(greeting, "_ban_state_with_retry", _ban)
    monkeypatch.setattr(greeting, "_mute_state_with_retry", _mute)
    monkeypatch.setattr(greeting, "demote_before_enforcement", _demote)
    monkeypatch.setattr(db.users_roles, "get_owner_id", _owner_id)

    bot = _Bot()
    member = SimpleNamespace(
        id=42, is_bot=False, first_name="M", username=None, last_name=None
    )
    chat = SimpleNamespace(id=-100, title="Group")
    msg = SimpleNamespace(chat=chat)

    await greeting._handle_member(member, msg, chat, bot, "en-US", greet=False)

    assert seen == [42]
    assert bot.restricted == [42]


@pytest.mark.asyncio
async def test_an_unverifiable_mute_removes_the_joiner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A mute-store outage must not leave a muted member with full rights."""
    seen = _wire(monkeypatch)

    async def _harvest(*_args: Any, **_kwargs: Any) -> None:
        return None

    async def _ban(_user_id: int) -> None:
        return None

    async def _mute(_user_id: int) -> None:
        raise RuntimeError("mute store unavailable")

    monkeypatch.setattr(db.users_cache, "harvest_user_identity", _harvest)
    monkeypatch.setattr(greeting, "_ban_state_with_retry", _ban)
    monkeypatch.setattr(greeting, "_mute_state_with_retry", _mute)

    bot = _Bot(None, [None])
    member = SimpleNamespace(
        id=42, is_bot=False, first_name="M", username=None, last_name=None
    )
    chat = SimpleNamespace(id=-100, title="Group")
    replies: list[str] = []

    async def _reply(*_args: Any, **_kwargs: Any) -> None:
        replies.append("welcome")

    monkeypatch.setattr(greeting, "reply_rich", _reply)

    await greeting._handle_member(
        member, SimpleNamespace(chat=chat), chat, bot, "en-US"
    )  # type: ignore[arg-type]

    assert bot.bans == [(-100, 42)]
    assert bot.unbans == [(-100, 42)]
    assert replies == []
    assert seen == {"kicks": [], "runs": []}


@pytest.mark.asyncio
async def test_a_clean_fail_closed_removal_needs_no_repair(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _wire(monkeypatch)
    bot = _Bot(None, [None])

    await greeting._fail_closed_join(bot, -100, 42, "new_member")  # type: ignore[arg-type]

    assert bot.bans == [(-100, 42)]
    assert bot.unbans == [(-100, 42)]
    assert seen == {"kicks": [], "runs": []}


@pytest.mark.asyncio
async def test_a_failed_ban_queues_a_repair(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A non-benign ban failure queues the durable repair like a timeout."""
    seen = _wire(monkeypatch)
    bot = _Bot(RuntimeError("ban refused"), [])

    await greeting._fail_closed_join(bot, -100, 42, "new_member")  # type: ignore[arg-type]

    assert bot.bans == [(-100, 42)]
    assert bot.unbans == []
    owner = cfg.initial_owner_id
    assert seen == {
        "kicks": [
            (42, -100, owner, "Fail-closed removal: rejoin could not be delivered")
        ],
        "runs": [(7, -100, owner)],
    }


@pytest.mark.asyncio
async def test_an_ambiguous_ban_timeout_queues_a_repair(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A client deadline cannot undo an RPC Telegram may already have applied."""
    seen = _wire(monkeypatch)
    bot = _Bot(TimeoutError(), [])

    await greeting._fail_closed_join(bot, -100, 42, "new_member")  # type: ignore[arg-type]

    assert bot.bans == [(-100, 42)]
    assert len(seen["kicks"]) == 1
    assert len(seen["runs"]) == 1


@pytest.mark.asyncio
async def test_a_transient_unban_is_retried_without_a_repair(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _wire(monkeypatch)
    bot = _Bot(None, [RuntimeError("stalled"), None])

    await greeting._fail_closed_join(bot, -100, 42, "new_member")  # type: ignore[arg-type]

    assert len(bot.unbans) == 2
    assert seen == {"kicks": [], "runs": []}


@pytest.mark.asyncio
async def test_a_stranded_member_gets_a_durable_repair(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _wire(monkeypatch)
    bot = _Bot(None, [RuntimeError("stalled"), RuntimeError("still stalled")])

    await greeting._fail_closed_join(bot, -100, 42, "join_request_approved")  # type: ignore[arg-type]

    assert len(bot.unbans) == 2
    assert len(seen["kicks"]) == 1
    assert seen["kicks"][0][0:2] == (42, -100)
    assert seen["runs"] == [(7, -100, seen["kicks"][0][2])]


@pytest.mark.asyncio
async def test_a_benign_refusal_needs_no_repair(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _wire(monkeypatch)
    refusal = BadRequest("USER_NOT_PARTICIPANT")
    bot = _Bot(None, [refusal, refusal])

    await greeting._fail_closed_join(bot, -100, 42, "new_member")  # type: ignore[arg-type]

    assert seen == {"kicks": [], "runs": []}


@pytest.mark.asyncio
async def test_cancellation_after_the_ban_still_queues_a_repair(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _wire(monkeypatch)
    bot = _Bot(None, [asyncio.CancelledError()])

    with pytest.raises(asyncio.CancelledError):
        await greeting._fail_closed_join(bot, -100, 42, "new_member")  # type: ignore[arg-type]

    assert len(seen["kicks"]) == 1
    assert len(seen["runs"]) == 1


@pytest.mark.asyncio
async def test_a_repair_queue_outage_does_not_hide_the_removal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _wire(monkeypatch)

    async def _fail(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(db.kicks_db, "log_repair_kick", _fail)
    bot = _Bot(None, [RuntimeError("stalled"), RuntimeError("still stalled")])

    await greeting._fail_closed_join(bot, -100, 42, "new_member")  # type: ignore[arg-type]

    assert len(bot.unbans) == 2


@pytest.mark.asyncio
async def test_a_mute_repair_uses_the_decision_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An active mute carries its decision id, so its repair is actionable."""
    queued: list[tuple[int, int, int | None]] = []

    async def _queue(
        action_id: int, chat_id: int, requested_by_user_id: int | None = None
    ) -> int:
        queued.append((action_id, chat_id, requested_by_user_id))
        return 11

    monkeypatch.setattr(db.moderation_delivery, "queue_join_enforcement", _queue)

    await greeting._queue_join_repair(
        {
            "id": 17,
            "user_id": 42,
            "until_date": None,
            "server_now": datetime.now(UTC),
        },
        -100,
        42,  # type: ignore[arg-type]
    )

    assert queued == [(17, -100, None)]


@pytest.mark.asyncio
async def test_a_failed_join_restriction_queues_a_repair(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A muted joiner must not keep full rights when the restrict call fails."""
    queued: list[tuple[int, int, int | None]] = []

    async def _harvest(*_args: Any, **_kwargs: Any) -> None:
        return None

    async def _ban(_user_id: int) -> None:
        return None

    async def _mute(_user_id: int) -> dict[str, object]:
        return {
            "id": 17,
            "user_id": 42,
            "until_date": None,
            "server_now": datetime.now(UTC),
        }

    async def _demote(*_args: Any, **_kwargs: Any) -> None:
        return None

    async def _queue(
        action_id: int, chat_id: int, requested_by_user_id: int | None = None
    ) -> int:
        queued.append((action_id, chat_id, requested_by_user_id))
        return 12

    class _Bot:
        async def restrict_chat_member(
            self, chat_id: int, user_id: int, **_: Any
        ) -> None:
            raise RuntimeError("Telegram refused")

    monkeypatch.setattr(db.users_cache, "harvest_user_identity", _harvest)
    monkeypatch.setattr(greeting, "_ban_state_with_retry", _ban)
    monkeypatch.setattr(greeting, "_mute_state_with_retry", _mute)

    async def _owner_id(*_args: Any, **_kwargs: Any) -> int:
        return 999

    monkeypatch.setattr(greeting, "demote_before_enforcement", _demote)
    monkeypatch.setattr(db.users_roles, "get_owner_id", _owner_id)
    monkeypatch.setattr(db.moderation_delivery, "queue_join_enforcement", _queue)

    member = SimpleNamespace(
        id=42, is_bot=False, first_name="M", username=None, last_name=None
    )
    chat = SimpleNamespace(id=-100, title="Group")

    await greeting._handle_member(
        member, SimpleNamespace(chat=chat), chat, _Bot(), "en-US", greet=False
    )  # type: ignore[arg-type]

    assert queued == [(17, -100, None)]


@pytest.mark.asyncio
async def test_a_protected_owner_is_not_removed_on_a_fail_closed_ban(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ban/mute lookups failing do not override the protected Owner rule."""

    async def _harvest(*_args: Any, **_kwargs: Any) -> None:
        return None

    async def _ban(_user_id: int) -> None:
        raise RuntimeError("ban store unavailable")

    async def _mute(_user_id: int) -> None:
        return None

    async def _role(_user_id: int, *, fresh: bool) -> str:
        return "owner"

    monkeypatch.setattr(db.users_cache, "harvest_user_identity", _harvest)
    monkeypatch.setattr(greeting, "_ban_state_with_retry", _ban)
    monkeypatch.setattr(greeting, "_mute_state_with_retry", _mute)
    monkeypatch.setattr(db.users_roles, "get_effective_role", _role)

    bot = _Bot(None, [None])
    member = SimpleNamespace(
        id=42, is_bot=False, first_name="M", username=None, last_name=None
    )
    chat = SimpleNamespace(id=-100, title="Group")

    await greeting._handle_member(
        member,
        SimpleNamespace(chat=chat),
        chat,
        bot,
        "en-US",  # type: ignore[arg-type]
    )

    assert bot.bans == []
    assert bot.unbans == []


@pytest.mark.asyncio
async def test_a_failed_mute_reapply_does_not_welcome(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A member still holding posting rights must not receive a welcome."""

    async def _harvest(*_args: Any, **_kwargs: Any) -> None:
        return None

    async def _ban(_user_id: int) -> None:
        return None

    async def _mute(_user_id: int) -> dict[str, object]:
        return {
            "id": 17,
            "user_id": 42,
            "until_date": None,
            "server_now": datetime.now(UTC),
        }

    async def _demote(*_args: Any, **_kwargs: Any) -> None:
        return None

    async def _queue(*_args: Any) -> int:
        return 12

    async def _reply(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("a failed restriction must not be welcomed")

    class _Bot:
        async def restrict_chat_member(
            self, chat_id: int, user_id: int, **_: Any
        ) -> None:
            raise RuntimeError("Telegram refused")

    async def _owner_id(*_args: Any, **_kwargs: Any) -> int:
        return 999

    monkeypatch.setattr(db.users_cache, "harvest_user_identity", _harvest)
    monkeypatch.setattr(greeting, "_ban_state_with_retry", _ban)
    monkeypatch.setattr(greeting, "_mute_state_with_retry", _mute)
    monkeypatch.setattr(greeting, "demote_before_enforcement", _demote)
    monkeypatch.setattr(db.users_roles, "get_owner_id", _owner_id)
    monkeypatch.setattr(db.moderation_delivery, "queue_join_enforcement", _queue)
    monkeypatch.setattr(greeting, "reply_rich", _reply)

    member = SimpleNamespace(
        id=42, is_bot=False, first_name="M", username=None, last_name=None
    )
    chat = SimpleNamespace(id=-100, title="Group")

    await greeting._handle_member(
        member,
        SimpleNamespace(chat=chat),
        chat,
        _Bot(),
        "en-US",
        greet=True,  # type: ignore[arg-type]
    )


@pytest.mark.asyncio
async def test_the_active_mute_projection_carries_the_decision_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A real mute reader must supply the id the repair queue needs."""

    async def _fetch_one(_stmt: Any) -> dict[str, Any]:
        return {
            "id": 17,
            "target_user_id": 42,
            "expires_at": None,
            "created_at": "stamp",
            "server_now": datetime.now(UTC),
        }

    async def _db_call(op: Any) -> Any:
        return await op()

    monkeypatch.setattr(db.mutes_db, "fetch_one", _fetch_one)
    monkeypatch.setattr(db.mutes_db, "db_call", _db_call)

    mute = await db.mutes_db.get_active_mute(42)

    assert mute is not None
    assert mute["id"] == 17


@pytest.mark.asyncio
async def test_an_unverifiable_owner_is_never_banned_on_join(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A None demote verdict plus a failed Owner read must not ban immediately.

    The demote helper returns None for both a roleless target and a failed
    role read. When the fresh Owner check also fails, the join path queues
    the durable repair (the worker re-checks before delivery) instead of
    banning a possibly protected Owner.
    """
    queued: list[tuple[int, int, int | None]] = []

    async def _harvest(*_args: Any, **_kwargs: Any) -> None:
        return None

    async def _ban(_user_id: int) -> dict[str, Any]:
        return {"id": 31, "ban_id": "BAN-0031"}

    async def _mute(_user_id: int) -> None:
        return None

    async def _demote(*_args: Any, **_kwargs: Any) -> None:
        return None

    async def _owner_down(*_args: Any, **_kwargs: Any) -> int:
        raise RuntimeError("owner store unavailable")

    async def _queue(
        action_id: int, chat_id: int, requested_by_user_id: int | None = None
    ) -> int:
        queued.append((action_id, chat_id, requested_by_user_id))
        return 13

    monkeypatch.setattr(db.users_cache, "harvest_user_identity", _harvest)
    monkeypatch.setattr(greeting, "_ban_state_with_retry", _ban)
    monkeypatch.setattr(greeting, "_mute_state_with_retry", _mute)
    monkeypatch.setattr(greeting, "demote_before_enforcement", _demote)
    monkeypatch.setattr(db.users_roles, "get_owner_id", _owner_down)
    monkeypatch.setattr(db.moderation_delivery, "queue_join_enforcement", _queue)

    bot = _Bot(None, [])
    member = SimpleNamespace(
        id=42, is_bot=False, first_name="M", username=None, last_name=None
    )
    chat = SimpleNamespace(id=-100, title="Group")

    await greeting._handle_member(
        member,
        SimpleNamespace(chat=chat),
        chat,
        bot,
        "en-US",
        greet=False,  # type: ignore[arg-type]
    )

    assert bot.bans == []
    assert queued == [(31, -100, None)]


@pytest.mark.asyncio
async def test_the_configured_owner_is_not_removed_when_both_reads_fail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An outage cannot fail-close the configured Owner out of the group.

    The ban read and the role read fail together. The configured initial
    Owner stays exempt without the store, while every other joiner still
    takes the fail-closed removal.
    """

    async def _harvest(*_args: Any, **_kwargs: Any) -> None:
        return None

    async def _ban(_user_id: int) -> None:
        raise RuntimeError("ban store unavailable")

    async def _mute(_user_id: int) -> None:
        return None

    async def _role_down(_user_id: int, *, fresh: bool) -> str:
        raise RuntimeError("role store unavailable")

    monkeypatch.setattr(db.users_cache, "harvest_user_identity", _harvest)
    monkeypatch.setattr(greeting, "_ban_state_with_retry", _ban)
    monkeypatch.setattr(greeting, "_mute_state_with_retry", _mute)
    monkeypatch.setattr(db.users_roles, "get_effective_role", _role_down)

    bot = _Bot(None, [None])
    owner_id = cfg.initial_owner_id
    member = SimpleNamespace(
        id=owner_id, is_bot=False, first_name="M", username=None, last_name=None
    )
    chat = SimpleNamespace(id=-100, title="Group")

    await greeting._handle_member(
        member,
        SimpleNamespace(chat=chat),
        chat,
        bot,
        "en-US",
        greet=False,  # type: ignore[arg-type]
    )

    assert bot.bans == []
    assert bot.unbans == []


@pytest.mark.asyncio
async def test_the_owner_probe_falls_back_to_the_configured_owner_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed role read exempts only the configured initial Owner."""

    async def _role_down(_user_id: int, *, fresh: bool) -> str:
        raise RuntimeError("role store unavailable")

    monkeypatch.setattr(db.users_roles, "get_effective_role", _role_down)

    owner_id = cfg.initial_owner_id
    assert await greeting._protected_owner_on_failure(owner_id, "new_member") is True
    assert (
        await greeting._protected_owner_on_failure(owner_id + 1, "new_member") is False
    )

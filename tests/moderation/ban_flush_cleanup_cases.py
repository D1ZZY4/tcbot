# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Ban proof-flush cleanup race: a stale flush task must not clear a successor session."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from pyrogram import ContinuePropagation
from pyrogram.types import Chat, Message

from tcbot import database as db
from tcbot.modules.helper.handlers import ConversationHandler
from tcbot.modules.helper.pipelines import (
    ban_proof_handlers,
    ban_session,
)
from tcbot.modules.helper.pipelines.proof_session import (
    ProofSession,
    ProofSessionRegistry,
)
from tcbot.modules.helper.scope import flow_scope
from tcbot.utils.time_and_date import monotonic


class _DummyBot:
    username = "testbot"


class _FakeCallbackQuery:
    def __init__(self) -> None:
        self.message = SimpleNamespace(chat=SimpleNamespace(id=_FakeChat.id), id=5)

    async def answer(self, *args: Any, **kwargs: Any) -> None:
        return None


class _FakeChat:
    id = 11
    type = "supergroup"


class _FakeUser:
    id = 22


class _FakeUpdate:
    def __init__(self) -> None:
        self.effective_chat = _FakeChat()
        self.effective_user = _FakeUser()
        # * Real Message: on_done_proof narrows to Message before the
        # * rank re-check (inaccessible messages abort the tap).
        self.effective_message = Message(
            id=5,
            date=datetime.now(UTC),
            chat=Chat(id=_FakeChat.id, type=_FakeChat.type),
        )
        self.callback_query = _FakeCallbackQuery()


class _FakeCtx:
    def __init__(self, user_data: dict[str, Any]) -> None:
        self.user_data = user_data
        self.bot = _DummyBot()  # type: ignore[assignment]


def _prefilled_scope() -> dict[str, Any]:
    scope = dict.fromkeys(ban_session.BAN_USER_DATA_KEYS, "value")
    scope["ban_prompt_chat_id"] = _FakeChat.id
    scope["ban_prompt_msg_id"] = 5
    return scope


def _ctx_for(update: Any, payload: dict[str, Any]) -> _FakeCtx:
    """Return a ctx whose conversation scope holds ``payload``.

    The flow payload lives in the (chat, user) scope, so a test that wants
    a live conversation has to seed that scope instead of a global
    per-user dictionary.
    """
    ctx = _FakeCtx({})
    flow_scope(ctx, update).update(payload)  # type: ignore[arg-type]
    return ctx


def _install_flush_sleep_spy(
    monkeypatch: pytest.MonkeyPatch, events: list[asyncio.Event]
) -> None:
    """Route the module's asyncio.sleep calls through caller-provided gates."""
    real_sleep = asyncio.sleep
    index = 0

    async def _spy(delay: float, *args: Any, **kwargs: Any) -> None:
        nonlocal index
        if delay == 0:
            await real_sleep(0)
            return
        await events[index].wait()
        index += 1

    monkeypatch.setattr(ban_session.asyncio, "sleep", _spy)


def _flush_sleep_scenario(
    monkeypatch: pytest.MonkeyPatch,
    *,
    with_successor: bool,
) -> tuple[ProofSessionRegistry, ProofSession | None]:
    """Run the real ``_flush_session`` up to a bound session and cancel it mid-window.

    The key may hold a successor by the time the flush resolves; returning the
    registry plus the surviving session lets tests assert the successor state.
    """
    key = (11, 22)
    now = monotonic()
    first = ProofSession(
        scope=_prefilled_scope(),
        last_arrival=now,
        deadline=now + 60,
    )
    successor = None
    if with_successor:
        successor = ProofSession(
            scope=_prefilled_scope(),
            last_arrival=now,
            deadline=now + 60,
        )

    events = [asyncio.Event() for _ in range(2)]
    _install_flush_sleep_spy(monkeypatch, events)
    registry = ProofSessionRegistry()
    monkeypatch.setattr(ban_session, "proof_sessions", registry)

    async def _scenario() -> tuple[ProofSessionRegistry, Any]:
        registry[key] = first
        task = asyncio.create_task(ban_session._flush_session(key, _DummyBot()))  # type: ignore[arg-type]
        await asyncio.sleep(0)
        events[0].set()
        await asyncio.sleep(0)
        first.flushing = True
        task.cancel()
        if successor is not None:
            registry.pop(key, None)
            ban_session._clear_ban_state(first.scope)
            registry[key] = successor
        events[1].set()
        try:
            await task
        except asyncio.CancelledError:
            pass
        else:
            raise AssertionError("_flush_session should have been cancelled")
        return registry, successor

    return asyncio.run(_scenario())


def test_flush_finally_does_not_clear_successor_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry, successor = _flush_sleep_scenario(monkeypatch, with_successor=True)
    assert successor is not None
    assert registry[(_FakeChat.id, _FakeUser.id)] is successor
    assert successor.scope == _prefilled_scope()


def test_flush_finally_clears_own_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry, successor = _flush_sleep_scenario(monkeypatch, with_successor=False)
    assert successor is None
    assert len(registry) == 0


def test_reentry_cancels_an_idle_proof_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A second /tcban must not archive evidence against the first target."""
    key = (_FakeChat.id, _FakeUser.id)
    registry = ProofSessionRegistry()
    monkeypatch.setattr(ban_session, "proof_sessions", registry)
    old_scope = {"ban_target_id": 33, "ban_reason": "old"}
    registry[key] = ProofSession(scope=old_scope)

    accepted = asyncio.run(
        ban_session.replace_live_proof_session({}, _FakeChat.id, _FakeUser.id)
    )

    assert accepted is True
    assert key not in registry
    assert old_scope == {}


def test_reentry_refuses_a_session_that_is_executing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling mid-fan-out would leave a ban record with no enforcement."""
    key = (_FakeChat.id, _FakeUser.id)
    registry = ProofSessionRegistry()
    monkeypatch.setattr(ban_session, "proof_sessions", registry)
    session = ProofSession(scope={"ban_target_id": 33}, flushing=True)
    registry[key] = session

    accepted = asyncio.run(
        ban_session.replace_live_proof_session({}, _FakeChat.id, _FakeUser.id)
    )

    assert accepted is False
    assert registry[key] is session
    assert session.cancelled is False


def test_done_proof_finally_guard_regression(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key = (_FakeChat.id, _FakeUser.id)
    update = _FakeUpdate()
    ctx = _FakeCtx({})
    scope = flow_scope(ctx, update)  # type: ignore[arg-type]
    scope.update(_prefilled_scope())
    first = ProofSession(
        msgs=[object()],  # type: ignore[list-item]
        meta={"ban_target_id": 33, "ban_admin_id": 44},
        scope=scope,
    )
    successor = ProofSession(scope=_prefilled_scope())
    registry = ProofSessionRegistry()
    monkeypatch.setattr(ban_session, "proof_sessions", registry)
    monkeypatch.setattr(ban_proof_handlers, "proof_sessions", registry)

    async def _replace_while_executing(*args: Any, **kwargs: Any) -> None:
        registry.pop(key, None)
        ban_session._clear_ban_state(first.scope)
        registry[key] = successor

    async def _scenario() -> object:
        registry[key] = first
        monkeypatch.setattr(ban_proof_handlers, "execute_ban", _replace_while_executing)

        async def _owner(uid: int, *, fresh: bool = False) -> str | None:
            return "owner"

        monkeypatch.setattr(db.users_roles, "get_effective_role", _owner)
        return await ban_proof_handlers.on_done_proof(update, ctx)  # type: ignore[arg-type]

    outcome = asyncio.run(_scenario())
    assert outcome == ConversationHandler.END
    assert registry[key] is successor
    assert successor.scope == _prefilled_scope()


# ─────────────────── Post-flush zombie guards ─────────────────── #
# * After the silence flush executes the ban it clears the ban keys but
# * cannot END the conversation (background task, no handler context).
# * Updates arriving afterwards must end the zombie silently: no nagging,
# * no orphan session, no false timeout text.


class _ZombieMessage:
    def __init__(self) -> None:
        self.replies: list[str] = []

    async def reply_text(self, text: str, *args: Any, **kwargs: Any) -> None:
        self.replies.append(text)


class _ZombieQuery:
    def __init__(self) -> None:
        self.answers: list[dict[str, Any]] = []

    async def answer(self, *args: Any, **kwargs: Any) -> None:
        self.answers.append(dict(kwargs))


class _ZombieBot:
    def __init__(self) -> None:
        self.edits: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    async def edit_message_reply_markup(self, *args: Any, **kwargs: Any) -> None:
        self.edits.append((args, kwargs))


class _ZombieUpdate:
    def __init__(
        self,
        *,
        message: Any = None,
        query: Any = None,
    ) -> None:
        self.effective_message = message
        self.effective_chat = _FakeChat()
        self.effective_user = _FakeUser()
        self.callback_query = query


class _ZombieCtx:
    def __init__(self, user_data: dict[str, Any], bot: Any = None) -> None:
        self.user_data = user_data
        self.bot = bot if bot is not None else _ZombieBot()


async def _fake_locale(update: Any) -> str:
    return "en-US"


def test_zombie_text_passes_to_other_flows() -> None:
    msg = _ZombieMessage()
    update = _ZombieUpdate(message=msg)
    with pytest.raises(ContinuePropagation):
        asyncio.run(
            ban_proof_handlers.on_proof_unexpected(update, _ZombieCtx({}))  # type: ignore[arg-type]
        )
    assert msg.replies == []


def test_zombie_media_passes_to_the_owning_flow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Idle ban media must reach a kick, mute, or warn proof step."""
    registry = ProofSessionRegistry()
    monkeypatch.setattr(ban_session, "proof_sessions", registry)
    update = _ZombieUpdate(message=object())
    with pytest.raises(ContinuePropagation):
        asyncio.run(
            ban_proof_handlers.on_proof_received(update, _ZombieCtx({}))  # type: ignore[arg-type]
        )
    assert len(registry) == 0


def test_zombie_done_tap_releases_other_flows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ban_session, "proof_sessions", ProofSessionRegistry())
    query = _ZombieQuery()
    update = _ZombieUpdate(query=query)
    # * No prompt identity is recorded, so fail-closed freshness refuses the
    # * empty-scope ban and passes the shared callback to its real owner.
    with pytest.raises(ContinuePropagation):
        asyncio.run(
            ban_proof_handlers.on_done_proof(update, _ZombieCtx({}))  # type: ignore[arg-type]
        )
    assert query.answers == []


def test_done_proof_answers_once_when_rank_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refused recheck must not try to answer the callback a second time."""

    class _CountingQuery(_FakeCallbackQuery):
        def __init__(self) -> None:
            super().__init__()
            self.answer_count = 0

        async def answer(self, *args: Any, **kwargs: Any) -> None:
            self.answer_count += 1

    key = (_FakeChat.id, _FakeUser.id)
    registry = ProofSessionRegistry()
    registry[key] = ProofSession(
        msgs=[object()],  # type: ignore[list-item]
        meta={"ban_target_id": 33, "ban_admin_id": 44},
        scope=_prefilled_scope(),
    )
    monkeypatch.setattr(ban_session, "proof_sessions", registry)
    monkeypatch.setattr(ban_proof_handlers, "proof_sessions", registry)

    async def _refuse(*args: Any, **kwargs: Any) -> bool:
        return False

    monkeypatch.setattr(ban_proof_handlers, "recheck_executor_rank", _refuse)
    update = _FakeUpdate()
    query = _CountingQuery()
    update.callback_query = query  # type: ignore[assignment]
    ctx = _ctx_for(update, _prefilled_scope())

    outcome = asyncio.run(
        ban_proof_handlers.on_done_proof(update, ctx)  # type: ignore[arg-type]
    )
    assert outcome == ConversationHandler.END
    assert query.answer_count == 1
    assert key not in registry


def test_zombie_timeout_silent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ban_session, "proof_sessions", ProofSessionRegistry())
    bot = _ZombieBot()
    msg = _ZombieMessage()
    update = _ZombieUpdate(message=msg)
    outcome = asyncio.run(
        ban_proof_handlers.on_proof_timeout(update, _ZombieCtx({}, bot))  # type: ignore[arg-type]
    )
    assert outcome == ConversationHandler.END
    assert bot.edits == []
    assert msg.replies == []


def test_live_unexpected_still_nags(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "tcbot.modules.helper.pipelines.ban_proof_handlers.locale_for_update",
        _fake_locale,
    )
    msg = _ZombieMessage()
    update = _ZombieUpdate(message=msg)
    ctx = _ZombieCtx({})
    flow_scope(ctx, update).update({"ban_target_id": 33})  # type: ignore[arg-type]
    outcome = asyncio.run(ban_proof_handlers.on_proof_unexpected(update, ctx))  # type: ignore[arg-type]
    assert outcome == ban_session.WAITING_PROOF
    assert len(msg.replies) == 1


# ─────────────── Timeout must not cancel a running ban ───────────────
# * The conversation fallback fires for any prefixed command the moderator
# * sends while the proof window is open. The auto-flush starts a few
# * seconds after the last proof media, so a command sent in that window
# * reaches the timeout handler while the ban is already executing.
# * Cancelling there would cancel the in-flight fan-out after the ban
# * record and the federation log were written: the federation would carry
# * a ban that no group enforces.


def _timeout_scenario(
    monkeypatch: pytest.MonkeyPatch, *, flushing: bool
) -> tuple[ProofSessionRegistry, ProofSession]:
    """Run the timeout handler against a session and report the registry."""
    registry = ProofSessionRegistry()
    monkeypatch.setattr(ban_session, "proof_sessions", registry)
    monkeypatch.setattr(ban_proof_handlers, "proof_sessions", registry)
    update = _ZombieUpdate(message=_ZombieMessage())
    ctx = _ZombieCtx({})
    scope = flow_scope(ctx, update)  # type: ignore[arg-type]
    scope.update({"ban_target_id": 33})
    session = ProofSession(scope=scope, flushing=flushing)
    key = (_FakeChat.id, _FakeUser.id)
    registry[key] = session

    async def _scenario() -> object:
        registry[key] = session
        return await ban_proof_handlers.on_proof_timeout(update, ctx)  # type: ignore[arg-type]

    outcome = asyncio.run(_scenario())
    assert outcome == ConversationHandler.END
    return registry, session


def test_proof_timeout_keeps_a_running_ban_alive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The timeout must not cancel a ban that is already executing."""
    registry, session = _timeout_scenario(monkeypatch, flushing=True)
    key = (_FakeChat.id, _FakeUser.id)
    assert registry.get(key) is session
    assert session.cancelled is False
    assert session.flush_task is None


def test_proof_timeout_cancels_an_idle_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A session that has not started flushing is still cancelled."""
    registry, session = _timeout_scenario(monkeypatch, flushing=False)
    key = (_FakeChat.id, _FakeUser.id)
    assert key not in registry
    assert session.cancelled is True


def test_cancel_refuses_a_session_that_is_already_flushing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancel that lost the race leaves the executing ban and its prompt."""
    registry = ProofSessionRegistry()
    monkeypatch.setattr(ban_session, "proof_sessions", registry)
    scope = {"ban_target_id": 33}
    session = ProofSession(scope=scope, flushing=True)
    key = (_FakeChat.id, _FakeUser.id)
    registry[key] = session

    cancelled = asyncio.run(ban_session._cancel_proof_session(scope))

    assert cancelled is False
    assert registry[key] is session
    assert session.cancelled is False
    assert scope == {"ban_target_id": 33}


def test_cancel_ignores_a_flush_that_finished_during_the_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A flush that completes during the answer owns the prompt result."""
    key = (_FakeChat.id, _FakeUser.id)
    registry = ProofSessionRegistry()
    monkeypatch.setattr(ban_session, "proof_sessions", registry)
    monkeypatch.setattr(ban_proof_handlers, "proof_sessions", registry)
    update = _FakeUpdate()
    ctx = _ctx_for(update, _prefilled_scope())
    scope = flow_scope(ctx, update)  # type: ignore[arg-type]
    registry[key] = ProofSession(scope=scope, flushing=False)

    edits: list[Any] = []

    async def _edit(*args: Any, **kwargs: Any) -> bool:
        edits.append((args, kwargs))
        return True

    class _FinishingQuery(_FakeCallbackQuery):
        async def answer(self, *args: Any, **kwargs: Any) -> None:
            registry.pop(key, None)
            ban_session._clear_ban_state(scope)

    update.callback_query = _FinishingQuery()  # type: ignore[assignment]
    monkeypatch.setattr(ban_proof_handlers, "safe_edit_cb", _edit)

    outcome = asyncio.run(
        ban_proof_handlers.on_cancel_proof(update, ctx)  # type: ignore[arg-type]
    )

    assert outcome == ConversationHandler.END
    assert edits == []

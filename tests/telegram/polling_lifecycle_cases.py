# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""The polling lifecycle must never report success without a live client."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from tcbot import __main__ as main_mod
from tcbot import alive as alive_mod
from tcbot.database import mtproto as mtproto_mod
from tcbot.database import pg_cron
from tcbot.database import scheduler as sched_mod
from tcbot.workers import review_cards
from tcbot.workers.enforcement import core as enforcement


class _Client:
    """Minimal client double with a configurable connection state."""

    def __init__(self, *, connected: bool) -> None:
        self.is_connected = connected


def _stub_startup(
    monkeypatch: pytest.MonkeyPatch, client: _Client, idled: list[bool]
) -> None:
    """Replace startup and shutdown work, leaving the lifecycle under test."""

    async def _ready(_client: Any) -> None:
        return None

    async def _false() -> bool:
        return False

    async def _start(*args: Any, **kwargs: Any) -> None:
        _ = (args, kwargs)
        return

    async def _shutdown() -> None:
        return None

    async def _idle() -> None:
        assert alive_mod._polling_active is True
        idled.append(True)

    monkeypatch.setattr(mtproto_mod, "client", lambda: client)
    monkeypatch.setattr(mtproto_mod, "_fatal_event", None)
    monkeypatch.setattr(mtproto_mod, "_fatal_reason", None)
    monkeypatch.setattr(sched_mod, "_sched_fatal", None)
    monkeypatch.setattr(sched_mod, "_sched_fatal_reason", "")
    monkeypatch.setattr(sched_mod, "_sched_stopping", False)
    monkeypatch.setattr(main_mod, "register_handlers", lambda _client: None)
    monkeypatch.setattr(main_mod, "init_shared_subsystems", _ready)
    monkeypatch.setattr(main_mod, "configure_enforcement", lambda _client: None)
    monkeypatch.setattr(main_mod, "configure_review_cards", lambda _client: None)
    monkeypatch.setattr(pg_cron, "sync_schedules", _false)
    monkeypatch.setattr(sched_mod, "start", _start)
    monkeypatch.setattr(main_mod, "_shutdown_subsystems", _shutdown)
    monkeypatch.setattr(main_mod, "idle", _idle)

    def _discard(coro: Any) -> None:
        coro.close()

    monkeypatch.setattr(main_mod, "_startup_tasks", SimpleNamespace(spawn=_discard))
    monkeypatch.setattr(enforcement, "configure", lambda _bot: None)
    monkeypatch.setattr(review_cards, "configure", lambda _bot: None)


def test_a_disconnected_client_fails_the_polling_lifecycle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Startup must not exit cleanly when the client dropped before polling."""
    idled: list[bool] = []
    _stub_startup(monkeypatch, _Client(connected=False), idled)

    with pytest.raises(RuntimeError, match="disconnected before the polling loop"):
        asyncio.run(main_mod._run_polling())

    assert idled == []
    assert alive_mod._polling_active is False


def test_a_connected_client_enters_the_polling_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ordinary startup still reaches idle() with a live client."""
    idled: list[bool] = []
    _stub_startup(monkeypatch, _Client(connected=True), idled)

    asyncio.run(main_mod._run_polling())

    assert idled == [True]
    assert alive_mod._polling_active is False


def test_the_primary_group_must_be_a_supergroup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A basic group or channel cannot host per-user federation moderation."""
    monkeypatch.setattr(main_mod, "cfg", SimpleNamespace(main_group=-100))

    class _GroupClient:
        async def get_chat(self, _chat_id: int, **_kwargs: Any) -> Any:
            return SimpleNamespace(type=SimpleNamespace(value="group"))

    with pytest.raises(RuntimeError, match="must be a supergroup"):
        asyncio.run(main_mod._validate_primary_group(_GroupClient()))  # type: ignore[arg-type]


def test_an_unset_primary_group_needs_no_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A deployment without MAIN_GROUP keeps its previous startup path."""
    monkeypatch.setattr(main_mod, "cfg", SimpleNamespace(main_group=0))

    class _NoLookupClient:
        async def get_chat(self, _chat_id: int, **_kwargs: Any) -> Any:
            raise AssertionError("an unset primary group must not be looked up")

    asyncio.run(main_mod._validate_primary_group(_NoLookupClient()))  # type: ignore[arg-type]


def test_the_primary_group_read_uses_the_lightweight_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Readiness only needs the chat type, not the full channel payload."""
    monkeypatch.setattr(main_mod, "cfg", SimpleNamespace(main_group=-100))
    calls: list[bool] = []

    class _Client:
        async def get_chat(self, _chat_id: int, *, force_full: bool = True) -> Any:
            calls.append(force_full)
            return SimpleNamespace(type=SimpleNamespace(value="supergroup"))

    asyncio.run(main_mod._validate_primary_group(_Client()))  # type: ignore[arg-type]

    assert calls == [False]


def test_a_forum_primary_group_is_accepted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Kurigram reports a forum-enabled supergroup as ``forum``."""
    monkeypatch.setattr(main_mod, "cfg", SimpleNamespace(main_group=-100))

    class _ForumClient:
        async def get_chat(self, _chat_id: int, **_kwargs: Any) -> Any:
            return SimpleNamespace(type=SimpleNamespace(value="forum"))

    asyncio.run(main_mod._validate_primary_group(_ForumClient()))  # type: ignore[arg-type]


def test_a_transient_primary_group_lookup_is_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cold peer-cache write must not abort the boot on its first stall."""
    monkeypatch.setattr(main_mod, "cfg", SimpleNamespace(main_group=-100))
    monkeypatch.setattr(main_mod, "_PRIMARY_LOOKUP_RETRY_DELAY_S", 0.0)
    attempts: list[int] = []

    class _FlakyClient:
        async def get_chat(self, _chat_id: int, **_kwargs: Any) -> Any:
            attempts.append(1)
            if len(attempts) == 1:
                raise TimeoutError("storage round trip exceeded the budget")
            return SimpleNamespace(type=SimpleNamespace(value="supergroup"))

    asyncio.run(main_mod._validate_primary_group(_FlakyClient()))  # type: ignore[arg-type]

    assert len(attempts) == 2


def test_a_persistent_primary_group_lookup_failure_is_fatal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A group Telegram never returns still refuses the startup gate."""
    monkeypatch.setattr(main_mod, "cfg", SimpleNamespace(main_group=-100))
    monkeypatch.setattr(main_mod, "_PRIMARY_LOOKUP_RETRY_DELAY_S", 0.0)
    attempts: list[int] = []

    class _DownClient:
        async def get_chat(self, _chat_id: int, **_kwargs: Any) -> Any:
            attempts.append(1)
            raise TimeoutError("storage round trip exceeded the budget")

    with pytest.raises(RuntimeError, match="could not be read"):
        asyncio.run(main_mod._validate_primary_group(_DownClient()))  # type: ignore[arg-type]

    assert len(attempts) == main_mod._PRIMARY_LOOKUP_ATTEMPTS


def test_workers_are_configured_before_the_scheduler_starts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The scheduler must receive workers that already hold the live bot.

    The review-card and enforcement jobs resolve their bot through a module
    global. Passing the callables into ``start()`` before configuring them
    would register schedules that skip every tick because no bot is attached.
    """
    order: list[str] = []
    idled: list[bool] = []
    _stub_startup(monkeypatch, _Client(connected=True), idled)

    async def _init(_client: Any) -> None:
        order.append("init")

    def _configure_enforcement(_client: Any) -> None:
        order.append("configure_enforcement")

    def _configure_review_cards(_client: Any) -> None:
        order.append("configure_review_cards")

    async def _sync() -> bool:
        order.append("pg_cron")
        return False

    async def _start(*args: Any, **kwargs: Any) -> None:
        order.append("scheduler")
        _ = (args, kwargs)

    monkeypatch.setattr(main_mod, "init_shared_subsystems", _init)
    monkeypatch.setattr(main_mod, "configure_enforcement", _configure_enforcement)
    monkeypatch.setattr(main_mod, "configure_review_cards", _configure_review_cards)
    monkeypatch.setattr(pg_cron, "sync_schedules", _sync)
    monkeypatch.setattr(sched_mod, "start", _start)

    asyncio.run(main_mod._run_polling())

    assert order == [
        "init",
        "configure_enforcement",
        "configure_review_cards",
        "pg_cron",
        "scheduler",
    ]


def test_a_scheduler_death_after_readiness_stops_polling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A dead scheduler must exit non-zero instead of polling without sweeps."""
    idled: list[bool] = []
    _stub_startup(monkeypatch, _Client(connected=True), idled)

    async def _hang() -> None:
        await asyncio.Event().wait()

    async def _fatal() -> str:
        return "APScheduler background task crashed: boom"

    monkeypatch.setattr(main_mod, "idle", _hang)
    monkeypatch.setattr(sched_mod, "wait_for_fatal", _fatal)

    with pytest.raises(RuntimeError, match="Scheduler stopped"):
        asyncio.run(main_mod._run_polling())

    assert alive_mod._polling_active is False
